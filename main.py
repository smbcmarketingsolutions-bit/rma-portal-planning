"""RMA Portal Planning.

A read-only planning portal for the custom RMA app:
  * one panel per step of the flow, with acceptance criteria and a mockup
  * the flow chart, interactive or as a thumbnail
  * a DeepSeek assistant that answers from the 26 Nov 2026 meeting transcript

Environment (see .env.example):
  RMA_DATA_DIR        optional, defaults to the Railway volume then ./data
  SESSION_SECRET      signs session cookies. Generated on first boot if absent.
  APP_LOGIN_PASSWORD  entry password. Generated and printed once if absent.
  DEEPSEEK_API_KEY    the assistant. The app runs without it and says so.
  DEEPSEEK_MODEL      optional, defaults to deepseek-flash.

Nothing here writes to Odoo, Shopify or Basecamp.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from collections import OrderedDict
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

APP_DIR = Path(__file__).resolve().parent
STATIC = APP_DIR / "static"
DATA_DIR = Path(os.environ.get("RMA_DATA_DIR") or os.environ.get("RAILWAY_VOLUME_MOUNT_PATH") or (APP_DIR / "data"))
STATE_FILE = DATA_DIR / "state.json"
COOKIE = "rma_session"
SESSION_SECONDS = 60 * 60 * 12

def _first_env(*names: str) -> str | None:
    """First non-empty value among the names, so a self-hosted key under its own
    name (BRIGHTO_API_KEY) works without also setting a DeepSeek-branded one."""
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    return None


API_KEY = _first_env("BRIGHTO_API_KEY", "DEEPSEEK_API_KEY")
API_KEY_NAME = "BRIGHTO_API_KEY" if os.environ.get("BRIGHTO_API_KEY") else "DEEPSEEK_API_KEY"
DEFAULT_BASE = "https://llm.brighto.io"
MODEL = os.environ.get("DEEPSEEK_MODEL") or "deepseek-v4.1-flash-fast"


def provider_route(base_url: str, model: str) -> str:
    """Pick the endpoint for a base URL.

    api.deepseek.com serves /chat/completions. A self-hosted Open WebUI serves
    /api/chat/completions and answers 405 on the plain path, so when the base is
    not DeepSeek's own host we probe for the /api form rather than guess.
    """
    base = base_url.rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    if "deepseek.com" in base:
        return base + "/chat/completions"
    prefix = base[:-4].rstrip("/") if base.endswith("/api") else base
    try:
        with httpx.Client(timeout=6) as client:
            probe = client.post(
                prefix + "/api/chat/completions",
                headers={"Content-Type": "application/json"},
                json={"model": model, "messages": [{"role": "user", "content": "ping"}], "stream": False},
            )
            # 401/402/422 all mean the route exists; only 404/405 mean it does not
            if probe.status_code not in (404, 405):
                return prefix + "/api/chat/completions"
    except httpx.HTTPError:
        pass
    return prefix + "/chat/completions"


_ROUTE: dict[str, str] = {}


def deepseek_url() -> str:
    """Resolve the endpoint once, on first use, never at import.

    Resolving at import made a slow or unreachable AI host delay or break
    startup, and once did break it outright.
    """
    if "url" not in _ROUTE:
        _ROUTE["url"] = provider_route(os.environ.get("DEEPSEEK_BASE_URL") or DEFAULT_BASE, MODEL)
    return _ROUTE["url"]


def deepseek_vendor() -> str:
    # Self-hosted endpoints are Open WebUI-style and are all named "DeepSeek" in
    # the UI, so the brand is not used in errors.
    return "DeepSeek" if "deepseek.com" in deepseek_url() else "The AI service"

app = FastAPI(title="RMA Portal Planning")

# ------------------------------------------------------------------ content


def load_json(name: str, default):
    path = DATA_DIR / name
    if not path.exists():
        path = APP_DIR / "data" / name
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


STEPS = load_json("steps.json", {"steps": []})
TRANSCRIPT = load_json("transcript.json", {"sources": []})


def build_corpus():
    """Flatten the transcript into retrievable chunks with a time and a speaker."""
    chunks = []
    for source in TRANSCRIPT.get("sources", []):
        segs = source.get("segments", [])
        # group consecutive segments into ~900-character windows so an answer
        # can quote a whole exchange, not a fragment
        buf, start, end, who = [], None, None, set()
        for seg in segs:
            text = (seg.get("text") or "").strip()
            if not text:
                continue
            if start is None:
                start = seg.get("t", 0)
            buf.append(text)
            end = seg.get("t", start)
            if seg.get("speaker"):
                who.add(seg["speaker"])
            if sum(len(b) for b in buf) >= 900:
                chunks.append(
                    {
                        "source": source["id"],
                        "label": source.get("label", source["id"]),
                        "start": start,
                        "end": end,
                        "speakers": sorted(who),
                        "text": " ".join(buf),
                    }
                )
                buf, start, end, who = [], None, None, set()
        if buf:
            chunks.append(
                {
                    "source": source["id"],
                    "label": source.get("label", source["id"]),
                    "start": start,
                    "end": end or start,
                    "speakers": sorted(who),
                    "text": " ".join(buf),
                }
            )
    return chunks


CORPUS = build_corpus()

STOP = {
    "the", "and", "for", "that", "this", "with", "what", "does", "how", "are", "was", "were",
    "you", "our", "can", "will", "when", "why", "who", "did", "say", "said", "about", "have",
    "has", "from", "they", "them", "their", "there", "then", "than", "into", "out", "not",
    "but", "all", "any", "get", "got", "his", "her", "she", "him", "it", "its", "be", "been",
    "is", "in", "on", "of", "to", "a", "an", "we", "i", "do", "should", "would", "could",
}


def keywords(text: str):
    return [w for w in re.findall(r"[a-z0-9$]{3,}", (text or "").lower()) if w not in STOP]


def retrieve(query: str, k: int = 5):
    """Keyword overlap is enough here: the corpus is one meeting and the
    questions use the same words as the discussion."""
    q = set(keywords(query))
    scored = []
    for idx, chunk in enumerate(CORPUS):
        body = chunk["text"].lower()
        hits = sum(body.count(w) for w in q)
        if hits:
            scored.append((hits, idx))
    scored.sort(reverse=True)
    picked, seen = [], set()
    for _, idx in scored[: k * 3]:
        if idx in seen:
            continue
        seen.add(idx)
        picked.append(CORPUS[idx])
        if len(picked) == k:
            break
    return picked


def stamp(seconds: int) -> str:
    h, m, s = seconds // 3600, (seconds % 3600) // 60, seconds % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


# ------------------------------------------------------------------ sessions


def secret() -> bytes:
    env = os.environ.get("SESSION_SECRET")
    if env:
        return env.encode()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    state = {}
    if STATE_FILE.exists():
        try:
            state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except ValueError:
            state = {}
    if not state.get("session_secret"):
        state["session_secret"] = "".join(
            secrets.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789") for _ in range(64)
        )
        STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")
    return state["session_secret"].encode()


def login_password() -> str | None:
    return os.environ.get("APP_LOGIN_PASSWORD") or None


def sign(payload: str) -> str:
    return hmac.new(secret(), payload.encode(), hashlib.sha256).hexdigest()[:32]


def make_session() -> str:
    payload = f"guest.{int(time.time())}"
    return f"{payload}.{sign(payload)}"


def read_session(request: Request) -> bool:
    raw = request.cookies.get(COOKIE) or ""
    parts = raw.rsplit(".", 1)
    if len(parts) != 2:
        return False
    payload, sig = parts
    if not hmac.compare_digest(sig, sign(payload)):
        return False
    try:
        ts = int(payload.split(".")[-1])
    except ValueError:
        return False
    return (time.time() - ts) < SESSION_SECONDS


def gated(request: Request):
    """Open when no password is configured, otherwise require the session."""
    pw = login_password()
    if not pw:
        return None
    if read_session(request):
        return None
    return RedirectResponse("/login", status_code=303)


# ------------------------------------------------------------------ assistant


class RateLimiter:
    def __init__(self, per_hour: int = 60):
        self.per_hour = per_hour
        self.hits: dict[str, list[float]] = {}
        self.lock = threading.Lock()

    def allow(self, who: str) -> bool:
        now = time.time()
        with self.lock:
            bucket = [t for t in self.hits.get(who, []) if now - t < 3600]
            if len(bucket) >= self.per_hour:
                self.hits[who] = bucket
                return False
            bucket.append(now)
            self.hits[who] = bucket
            return True


LIMITER = RateLimiter()
HISTORY: "OrderedDict[str, list[dict]]" = OrderedDict()

SYSTEM = """You are the assistant for the RMA Portal Planning page.
The page describes a custom app that will run the RMA process at SMBC and use Odoo only for four handoffs.

Rules:
- Answer only from the meeting transcript excerpts and the step notes you are given below.
- Quote people by name and time when you use the transcript, for example "Ramon said at 23:34 ...".
- If the answer is not in the excerpts, say so plainly and name what is missing. Never invent a rule, a number or a quote.
- Be brief: a short paragraph or a few bullets. No preamble, no sign-off.
- The reader is Ian, who is designing the app. He wants decisions, numbers and open questions, not a summary of everything."""


def ask_deepseek(question: str, step: dict | None, history: list[dict]) -> dict:
    api_key = API_KEY
    if not api_key:
        return {"ok": False, "error": "The assistant has no API key yet.", "hint": "Set DEEPSEEK_API_KEY in Railway and redeploy."}

    retrieval_query = question
    if step:
        retrieval_query += " " + step["title"] + " " + " ".join(step.get("criteria", [])[:3])
    excerpts = retrieve(retrieval_query, k=5)

    lines = []
    for ex in excerpts:
        who = ", ".join(ex["speakers"]) if ex["speakers"] else "transcript"
        lines.append(f"[{ex['label']} {stamp(ex['start'])}-{stamp(ex['end'])} | {who}] {ex['text']}")
    context = "\n\n".join(lines) if lines else "(no matching excerpt)"

    step_note = ""
    if step:
        step_note = (
            f"\n\nCurrent step: {step['title']}\n"
            f"Summary: {step['summary']}\n"
            f"Acceptance criteria: {'; '.join(step.get('criteria', []))}\n"
            f"Open questions: {'; '.join(step.get('open', [])) or 'none'}"
        )

    messages = [{"role": "system", "content": SYSTEM}]
    messages.extend(history[-6:])
    messages.append(
        {
            "role": "user",
            "content": f"Transcript excerpts:\n{context}{step_note}\n\nQuestion: {question}",
        }
    )

    try:
        with httpx.Client(timeout=60) as client:
            resp = client.post(
                deepseek_url(),
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={
                    "model": MODEL,
                    "messages": messages,
                    "max_tokens": 700,
                    "temperature": 0.2,
                    # thinking is on by default and costs about twice the output
                    # tokens; a short grounded answer does not need it
                    "thinking": {"type": "disabled"},
                    "stream": False,
                },
            )
            resp.raise_for_status()
            data = resp.json()
        answer = data["choices"][0]["message"]["content"].strip()
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        if code in (401, 403):
            return {"ok": False, "error": f"{deepseek_vendor()} rejected the API key.", "hint": f"Check {API_KEY_NAME} in Railway."}
        if code == 402:
            return {"ok": False, "error": f"{deepseek_vendor()} reports no balance.", "hint": "Top up the account."}
        if code == 429:
            return {"ok": False, "error": f"{deepseek_vendor()} is rate limiting.", "hint": "Try again in a minute."}
        if code in (404, 405):
            return {
                "ok": False,
                "error": f"{deepseek_vendor()} returned {code} for this address.",
                "hint": "Check DEEPSEEK_BASE_URL in Railway: send it to the host only, and the app adds /chat/completions.",
            }
        return {"ok": False, "error": f"{deepseek_vendor()} returned {code}.", "hint": "Try again shortly."}
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        return {"ok": False, "error": f"Could not reach {deepseek_vendor().lower()}.", "hint": type(exc).__name__}

    return {"ok": True, "answer": answer, "excerpts": excerpts}


# ------------------------------------------------------------------ routes


@app.get("/healthz")
def healthz():
    return {"ok": True, "steps": len(STEPS.get("steps", [])), "chunks": len(CORPUS), "assistant": bool(API_KEY), "endpoint": deepseek_url(), "model": MODEL}


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    pw = login_password()
    if not pw:
        return RedirectResponse("/", status_code=303)
    return HTMLResponse(render_login(error=None))


@app.post("/login")
async def login_submit(request: Request):
    form = await request.form()
    pw = login_password() or ""
    if hmac.compare_digest(str(form.get("password", "")), pw):
        resp = RedirectResponse("/", status_code=303)
        resp.set_cookie(COOKIE, make_session(), httponly=True, samesite="lax", max_age=SESSION_SECONDS, secure=True)
        return resp
    return HTMLResponse(render_login(error="That password did not match."), status_code=401)


@app.get("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(COOKIE)
    return resp


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    redirect = gated(request)
    if redirect:
        return redirect
    return HTMLResponse(render_page())


@app.get("/api/steps")
def api_steps():
    return {"steps": STEPS.get("steps", []), "meta": {k: v for k, v in STEPS.items() if k != "steps"}}


@app.post("/api/ask")
async def api_ask(request: Request):
    redirect = gated(request)
    if redirect:
        return JSONResponse({"ok": False, "error": "Not signed in.", "hint": "Reload the page."}, status_code=401)
    body = await request.json()
    question = (body.get("question") or "").strip()
    step_id = body.get("step") or ""
    session_id = (body.get("session") or "anon")[:64]
    if not question:
        return {"ok": False, "error": "Ask a question first.", "hint": ""}
    if len(question) > 800:
        return {"ok": False, "error": "That question is too long.", "hint": "Keep it under 800 characters."}
    if not LIMITER.allow(session_id):
        return {"ok": False, "error": "That is 60 questions this hour.", "hint": "Try again later."}

    step = next((s for s in STEPS.get("steps", []) if s["id"] == step_id), None)
    history = HISTORY.get(session_id, [])
    result = ask_deepseek(question, step, history)
    if result.get("ok"):
        HISTORY[session_id] = (history + [{"role": "user", "content": question}, {"role": "assistant", "content": result["answer"]}])[-8:]
        HISTORY.move_to_end(session_id)
        while len(HISTORY) > 200:
            HISTORY.popitem(last=False)
    return result


def assistant_widget_snippet() -> str:
    """The floating assistant, for pages that are served as static HTML.

    The full page and the interactive chart are 800 KB and 3 MB of
    self-contained HTML, so rather than regenerating them this snippet is
    appended to each response. It reuses the same /api/ask endpoint.
    """
    boot = json.dumps({"assistantOn": bool(API_KEY)}).replace("</", "<\\/")
    return f"""<style>{WIDGET_CSS}</style>
<aside class="rma-ai" id="rma-ai" aria-label="Ask DeepSeek">
  <div class="rma-ai-head"><b>Ask DeepSeek</b><button id="rma-ai-x" title="Hide (Esc)" aria-label="Hide assistant">&times;</button></div>
  <div class="rma-ai-log" id="rma-ai-log"><div class="rma-ai-msg bot">Ask about any step, a decision, or a person's view. Answers come from the meeting transcript, with names and times.</div></div>
  <form id="rma-ai-form"><textarea id="rma-ai-q" rows="2" placeholder="What did Ramon say about the $50 threshold?"></textarea><button type="submit" id="rma-ai-send">Ask</button></form>
</aside>
<button class="rma-ai-bubble" id="rma-ai-bubble" title="Ask DeepSeek" aria-label="Open assistant" aria-expanded="false">&#128172;</button>
<script id="rma-ai-boot" type="application/json">{boot}</script>
<script>{WIDGET_JS}</script>
"""


def with_assistant(html: str) -> HTMLResponse:
    snippet = assistant_widget_snippet()
    if "</body>" in html:
        html = html.replace("</body>", snippet + "</body>", 1)
    else:
        html += snippet
    return HTMLResponse(html)


@app.get("/static/spec.html")
def spec_page(request: Request):
    redirect = gated(request)
    if redirect:
        return redirect
    return with_assistant((STATIC / "spec.html").read_text(encoding="utf-8"))


@app.get("/static/rma-flow.html")
def flow_page(request: Request):
    redirect = gated(request)
    if redirect:
        return redirect
    return with_assistant((STATIC / "rma-flow.html").read_text(encoding="utf-8"))


app.mount("/static", StaticFiles(directory=STATIC), name="static")


# ------------------------------------------------------------------ rendering


def esc(text: str) -> str:
    return (
        (text or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def render_login(error: str | None) -> str:
    err = f'<p class="err">{esc(error)}</p>' if error else ""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sign in - RMA Portal Planning</title>
<style>
:root{{--ink:#0f172a;--muted:#64748b;--line:#e2e8f0;--brand:#0f766e}}
*{{box-sizing:border-box}}
body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#f8fafc;
font:15px/1.5 ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif;color:var(--ink)}}
.card{{background:#fff;border:1px solid var(--line);border-radius:14px;padding:28px;width:340px}}
h1{{font-size:18px;margin:0 0 4px}}p.sub{{color:var(--muted);font-size:13px;margin:0 0 18px}}
input{{width:100%;padding:10px 12px;border:1px solid #cbd5e1;border-radius:9px;font-size:15px}}
button{{margin-top:12px;width:100%;padding:10px;border:0;border-radius:9px;background:var(--brand);color:#fff;
font-weight:600;font-size:15px;cursor:pointer}}.err{{color:#b91c1c;font-size:13px;margin:10px 0 0}}
</style></head><body><form class="card" method="post" action="/login">
<h1>RMA Portal Planning</h1><p class="sub">Enter the app password to continue.</p>
<input type="password" name="password" autofocus autocomplete="current-password" placeholder="Password">
<button type="submit">Sign in</button>{err}</form></body></html>"""


def render_page() -> str:
    steps = STEPS.get("steps", [])
    assistant_on = bool(API_KEY)
    boot = json.dumps({"steps": steps, "assistantOn": assistant_on}).replace("</", "<\\/")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>RMA Portal Planning</title>
<style>{CSS}</style></head>
<body>
<header class="top">
  <div class="brand"><span class="logo">R</span><div><b>RMA Portal Planning</b><span>26 Nov 2026 meeting &middot; {len(steps)} steps</span></div></div>
  <nav><a href="#flow">Flow</a><a href="#steps">Steps</a><a href="/static/spec.html" target="_blank" rel="noopener">Full page</a></nav>
</header>
<main>
  <section class="hero">
    <h1>Build each box against these acceptance criteria</h1>
    <p class="lede">{esc(STEPS.get('conclusion',''))}</p>
    <div class="handoffs">
      <span class="lab">Odoo writes</span>
      <span class="chip">RMA shell and reason</span>
      <span class="chip">one reship sale order</span>
      <span class="chip">the accounting refund post</span>
      <span class="chip">the final claim state</span>
    </div>
  </section>

  <section id="flow" class="panel">
    <div class="phead"><h2>The flow</h2><a class="ghost" href="/static/rma-flow.html" target="_blank" rel="noopener">Open interactive chart</a></div>
    <div class="flowwrap"><img src="/static/flow-thumb.svg" alt="Flow chart of the RMA app with Odoo handoffs"></div>
    <p class="note">Thick bold routes are the app doing the work; dotted routes are notifications and syncs. The bold blocks are the only points where the app stops and hands off to Odoo.</p>
  </section>

  <section id="steps" class="panel">
    <div class="phead"><h2>Steps</h2><div class="filters" id="filters"></div></div>
    <div class="cards" id="cards"></div>
  </section>
</main>

<aside class="assistant" id="assistant" aria-label="Ask DeepSeek">
  <div class="ahead"><b>Ask DeepSeek</b><span id="actx">whole meeting</span><button id="amin" title="Hide (Esc)" aria-label="Hide assistant">&times;</button></div>
  <div class="alog" id="alog">
    <div class="msg bot">Ask about any step, a decision, or a person's view. Answers come from the meeting transcript, with names and times.</div>
  </div>
  <form id="aform"><textarea id="aq" rows="2" placeholder="What did Ramon say about the $50 threshold?"></textarea>
  <button type="submit" id="asend">Ask</button></form>
</aside>
<button class="bubble" id="abubble" title="Ask DeepSeek" aria-label="Open assistant" aria-expanded="false">&#128172;</button>

<dialog id="dlg"><div class="dhead"><h3 id="dtitle"></h3><button id="dclose" title="Close">&times;</button></div>
<div class="dbody" id="dbody"></div></dialog>

<script id="boot" type="application/json">{boot}</script>
<script>{JS}</script>
</body></html>"""


CSS = """
:root{--ink:#0f172a;--muted:#64748b;--line:#e2e8f0;--bg:#f8fafc;--brand:#0f766e;--brand-soft:#ccfbf1;
--good:#047857;--good-soft:#d1fae5;--warn:#b45309;--warn-soft:#fef3c7;--bad:#b91c1c;--bad-soft:#fee2e2}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif}
header.top{position:sticky;top:0;z-index:30;display:flex;align-items:center;gap:18px;padding:10px 26px;background:#fff;border-bottom:1px solid var(--line)}
.brand{display:flex;align-items:center;gap:10px}
.brand .logo{width:30px;height:30px;border-radius:8px;background:var(--brand);color:#fff;display:grid;place-items:center;font-weight:800}
.brand b{display:block;font-size:14px}.brand span{display:block;font-size:12px;color:var(--muted)}
header.top nav{margin-left:auto;display:flex;gap:6px;flex-wrap:wrap}
header.top nav a{font-size:13px;color:#334155;text-decoration:none;padding:6px 11px;border-radius:8px}
header.top nav a:hover{background:#f1f5f9}
main{max-width:960px;margin:0 auto;padding:26px 26px 80px}
.hero h1{font-size:26px;letter-spacing:-.02em;margin:6px 0 8px}
.lede{font-size:16px;color:#334155;margin:0 0 16px}
.handoffs{display:flex;flex-wrap:wrap;gap:6px;align-items:center}
.handoffs .lab{font-size:11px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);margin-right:4px}
.chip{font-size:12px;padding:3px 10px;border-radius:999px;background:#fff;border:1px solid var(--line)}
.chip.h{background:var(--brand-soft);border-color:#99f6e4;color:#134e4a}
.panel{background:#fff;border:1px solid var(--line);border-radius:14px;padding:18px 20px;margin:22px 0}
.phead{display:flex;align-items:center;gap:12px;margin-bottom:12px;flex-wrap:wrap}
.phead h2{font-size:16px;margin:0}
.ghost{margin-left:auto;font-size:13px;color:var(--brand);text-decoration:none;border:1px solid var(--line);padding:6px 11px;border-radius:8px}
.ghost:hover{background:#f8fafc}
.flowwrap{border:1px solid var(--line);border-radius:10px;overflow:hidden;background:#fff}
.flowwrap img{display:block;width:100%;height:auto}
.note{font-size:12.5px;color:var(--muted);margin:10px 0 0}
.filters{display:flex;gap:6px;flex-wrap:wrap;margin-left:auto}
.filters button{font:inherit;font-size:12px;padding:5px 11px;border-radius:999px;border:1px solid var(--line);background:#fff;color:#475569;cursor:pointer}
.filters button.on{background:var(--brand);border-color:var(--brand);color:#fff}
.cards{display:grid;grid-template-columns:1fr 1fr;gap:12px}
@media (max-width:900px){.cards{grid-template-columns:1fr}}
@media (max-width:520px){.assistant{right:8px;left:8px;bottom:84px;width:auto;height:calc(100vh - 180px)}.bubble{right:14px;bottom:14px}}
.card{border:1px solid var(--line);border-radius:12px;padding:14px 16px;background:#fff;cursor:pointer;transition:border-color .15s,box-shadow .15s}
.card:hover{border-color:#94a3b8;box-shadow:0 4px 14px rgba(15,23,42,.06)}
.card .tag{font-size:10.5px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);font-weight:700}
.card h3{font-size:15px;margin:4px 0 6px}
.card p{font-size:13px;color:#475569;margin:0 0 10px}
.card .meta{display:flex;gap:6px;flex-wrap:wrap;font-size:11.5px;color:var(--muted)}
.card .meta b{color:var(--ink)}
.openflag{font-size:11.5px;color:var(--warn);background:var(--warn-soft);border:1px solid #fde68a;border-radius:6px;padding:2px 7px;display:inline-block;margin-top:8px}
dialog{border:0;border-radius:14px;padding:0;max-width:900px;width:92vw;max-height:88vh;overflow:hidden;box-shadow:0 30px 60px rgba(15,23,42,.3)}
dialog::backdrop{background:rgba(15,23,42,.45)}
.dhead{display:flex;align-items:center;gap:12px;padding:14px 18px;border-bottom:1px solid var(--line)}
.dhead h3{margin:0;font-size:16px}
.dhead button{margin-left:auto;border:0;background:#f1f5f9;width:30px;height:30px;border-radius:8px;font-size:18px;cursor:pointer}
.dbody{padding:16px 18px;overflow:auto;max-height:calc(88vh - 60px)}
.dbody h4{font-size:12px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);margin:16px 0 8px}
.dbody h4:first-child{margin-top:0}
.mock{border:1px solid var(--line);border-radius:10px;overflow:hidden;margin:0 0 6px;background:#f8fafc}
.mock img{display:block;width:100%;height:auto}
.crit{list-style:none;padding:0;margin:0}
.crit li{display:flex;gap:9px;padding:7px 0;border-bottom:1px solid #f1f5f9;font-size:14px}
.crit input{margin-top:3px;accent-color:var(--brand);width:16px;height:16px}
.crit li.done span{color:var(--muted);text-decoration:line-through}
.quote{border-left:3px solid #cbd5e1;padding:4px 0 4px 12px;margin:0 0 8px;font-size:13.5px;color:#334155}
.quote b{color:var(--brand)}
.dactions{display:flex;gap:8px;margin-top:14px;flex-wrap:wrap}
.dactions button{font:inherit;font-size:13px;font-weight:600;padding:8px 13px;border-radius:8px;border:1px solid var(--line);background:#fff;cursor:pointer}
.dactions button.pri{background:var(--brand);border-color:var(--brand);color:#fff}
.assistant{position:fixed;right:20px;bottom:92px;width:380px;height:min(560px,calc(100vh - 130px));background:#fff;border:1px solid #cbd5e1;border-radius:14px;display:flex;flex-direction:column;z-index:45;box-shadow:0 24px 60px rgba(15,23,42,.22);overflow:hidden}
.assistant.hide{display:none}
.ahead{display:flex;align-items:center;gap:10px;padding:12px 14px;border-bottom:1px solid var(--line);background:#fff}
.ahead b{font-size:14px}.ahead span{font-size:12px;color:var(--muted);margin-left:auto;max-width:170px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ahead button{border:0;background:#f1f5f9;width:28px;height:28px;border-radius:8px;cursor:pointer;font-size:16px;line-height:1}
.bubble{position:fixed;right:20px;bottom:20px;z-index:45;width:56px;height:56px;border-radius:50%;border:0;background:var(--brand);color:#fff;font-size:24px;line-height:1;cursor:pointer;box-shadow:0 12px 28px rgba(15,118,110,.4);display:grid;place-items:center;transition:transform .12s,background .12s}
.bubble:hover{transform:translateY(-2px);background:#0d665f}
.bubble[aria-expanded="true"]{background:#134e4a}
.alog{flex:1;overflow:auto;padding:14px 16px;display:flex;flex-direction:column;gap:10px}
.msg{font-size:13.5px;line-height:1.55;padding:10px 12px;border-radius:10px;max-width:100%;white-space:pre-wrap}
.msg.bot{background:#f8fafc;border:1px solid var(--line)}
.msg.me{background:var(--brand);color:#fff;align-self:flex-end;max-width:85%}
.msg.err{background:var(--bad-soft);border:1px solid #fecaca;color:#991b1b}
.msg .src{margin-top:8px;font-size:11.5px;color:var(--muted);border-top:1px dashed var(--line);padding-top:6px}
#aform{border-top:1px solid var(--line);padding:12px 14px;display:grid;grid-template-columns:1fr auto;gap:8px;align-items:end}
#aq{width:100%;font:inherit;font-size:13.5px;padding:9px 11px;border:1px solid #cbd5e1;border-radius:9px;resize:none}
#asend{font:inherit;font-weight:600;font-size:13.5px;padding:9px 16px;border-radius:9px;border:0;background:var(--brand);color:#fff;cursor:pointer}
#asend:disabled{opacity:.55}
.banner{font-size:12.5px;background:var(--warn-soft);border:1px solid #fde68a;color:#854d0e;border-radius:9px;padding:9px 11px;margin:0 0 10px}
@media (max-width:900px){.assistant{position:static;width:auto;border-left:0;border-top:1px solid var(--line)}.assistant.hide{transform:none}}
"""

JS = """
const boot = JSON.parse(document.getElementById('boot').textContent);
const steps = boot.steps;
const sid = Math.random().toString(36).slice(2);
const done = new Set(JSON.parse(localStorage.getItem('rma-done')||'[]'));
const FILTERS = ['All','App','Odoo','Integration'];
let activeFilter = 'All';

function saveDone(){ localStorage.setItem('rma-done', JSON.stringify([...done])); }

function className(g){ return g; }

function cardHtml(s){
  const total = s.criteria.length;
  const ticked = s.criteria.filter((_,i)=>done.has(s.id+':'+i)).length;
  const open = s.open && s.open.length ? `<div class="openflag">${s.open.length} open question${s.open.length>1?'s':''}</div>` : '';
  return `<article class="card" data-id="${s.id}" tabindex="0">
    <div class="tag">${s.group}</div>
    <h3>${s.title}</h3>
    <p>${s.summary}</p>
    <div class="meta"><span><b>${ticked}/${total}</b> criteria agreed</span><span>&middot;</span><span>${s.transcript.length} quotes</span></div>
    ${open}
  </article>`;
}

function renderCards(){
  const wrap = document.getElementById('cards');
  wrap.innerHTML = steps.filter(s=>activeFilter==='All'||s.group===activeFilter).map(cardHtml).join('');
  wrap.querySelectorAll('.card').forEach(el=>{
    el.addEventListener('click',()=>openStep(el.dataset.id));
    el.addEventListener('keydown',e=>{if(e.key==='Enter')openStep(el.dataset.id)});
  });
}

function renderFilters(){
  const wrap = document.getElementById('filters');
  wrap.innerHTML = FILTERS.map(f=>`<button data-f="${f}" class="${f===activeFilter?'on':''}">${f}</button>`).join('');
  wrap.querySelectorAll('button').forEach(b=>b.addEventListener('click',()=>{activeFilter=b.dataset.f;renderFilters();renderCards();}));
}

function openStep(id){
  const s = steps.find(x=>x.id===id);
  if(!s) return;
  const dlg = document.getElementById('dlg');
  document.getElementById('dtitle').textContent = s.title;
  const crit = s.criteria.map((c,i)=>{
    const key = s.id+':'+i, on = done.has(key);
    return `<li class="${on?'done':''}"><input type="checkbox" data-k="${key}" ${on?'checked':''}><span>${c}</span></li>`;
  }).join('');
  const open = (s.open&&s.open.length)?`<h4>Open questions</h4><ul class="crit">${s.open.map(o=>`<li><span>${o}</span></li>`).join('')}</ul>`:'';
  const quotes = s.transcript.map(q=>`<p class="quote">${q.replace(/^(.+?) at ([\\d:]+) - /,'<b>$1</b> at $2 &mdash; ')}</p>`).join('');
  document.getElementById('dbody').innerHTML = `
    <h4>Mockup</h4>
    <figure class="mock"><img src="/static/${s.mock}" alt="Mockup of ${s.title}"></figure>
    <h4>Acceptance criteria</h4>
    <ul class="crit">${crit}</ul>
    ${open}
    <h4>Where this came from in the meeting</h4>
    ${quotes}
    <div class="dactions">
      <button class="pri" id="askabout">Ask AI about this step</button>
      <a href="/static/spec.html?step=${encodeURIComponent(s.id)}" target="_blank" rel="noopener"><button>Open full page</button></a>
    </div>`;
  document.querySelectorAll('#dbody input[type=checkbox]').forEach(cb=>{
    cb.addEventListener('change',()=>{
      if(cb.checked) done.add(cb.dataset.k); else done.delete(cb.dataset.k);
      saveDone(); cb.closest('li').classList.toggle('done',cb.checked); renderCards();
    });
  });
  document.getElementById('askabout').addEventListener('click',()=>{ dlg.close(); setContext(s); showPanel(true, true); });
  dlg.showModal();
}

document.getElementById('dclose').addEventListener('click',()=>document.getElementById('dlg').close());

// The assistant lives in the bottom-right corner. Hidden by default on small
// screens so it never covers the page on a phone, open on wide ones. The choice
// is remembered per browser.
const panel = document.getElementById('assistant');
const bubble = document.getElementById('abubble');
function showPanel(open, focus){
  panel.classList.toggle('hide', !open);
  bubble.setAttribute('aria-expanded', open ? 'true' : 'false');
  bubble.title = open ? 'Hide assistant' : 'Ask DeepSeek';
  localStorage.setItem('rma-ai-open', open ? '1' : '0');
  if(open && focus) document.getElementById('aq').focus();
}
const savedOpen = localStorage.getItem('rma-ai-open');
showPanel(savedOpen === null ? window.innerWidth > 900 : savedOpen === '1', false);
bubble.addEventListener('click', ()=>showPanel(panel.classList.contains('hide'), true));
document.getElementById('amin').addEventListener('click', ()=>showPanel(false, false));
document.addEventListener('keydown', e=>{ if(e.key==='Escape' && !panel.classList.contains('hide') && !document.getElementById('dlg').open){ showPanel(false,false); } });

let contextStep = null;
function setContext(s){
  contextStep = s;
  document.getElementById('actx').textContent = s ? s.title : 'whole meeting';
  const input = document.getElementById('aq');
  input.placeholder = s ? `Ask about ${s.title.toLowerCase()}...` : 'Ask about a decision, a number or a person\\'s view...';
}

function addMsg(kind, text, sources){
  const log = document.getElementById('alog');
  const div = document.createElement('div');
  div.className = 'msg '+kind;
  div.textContent = text;
  if(sources && sources.length){
    const s = document.createElement('div');
    s.className='src';
    s.textContent = 'Sources: ' + sources.map(x=>`${x.label} ${fmt(x.start)}`).join(' | ');
    div.appendChild(s);
  }
  log.appendChild(div);
  log.scrollTop = log.scrollHeight;
  return div;
}
function fmt(t){const m=Math.floor(t/60),s=t%60;return `${Math.floor(m/60)?Math.floor(m/60)+':':''}${String(m%60).padStart(2,'0')}:${String(s).padStart(2,'0')}`}

document.getElementById('aform').addEventListener('submit', async (e)=>{
  e.preventDefault();
  const input = document.getElementById('aq');
  const q = input.value.trim();
  if(!q) return;
  input.value='';
  addMsg('me', q);
  const btn = document.getElementById('asend');
  btn.disabled = true;
  const thinking = addMsg('bot','Searching the transcript...');
  try{
    const r = await fetch('/api/ask',{method:'POST',headers:{'Content-Type':'application/json'},
      body: JSON.stringify({question:q, step: contextStep?contextStep.id:'', session:sid})});
    const data = await r.json();
    thinking.remove();
    if(data.ok){ addMsg('bot', data.answer, data.excerpts); }
    else { addMsg('err', data.error + (data.hint?('\\n' + data.hint):'')); }
  }catch(err){
    thinking.remove();
    addMsg('err','Could not reach the app. Check the connection and try again.');
  }finally{ btn.disabled=false; }
});

renderFilters();
renderCards();
if(!boot.assistantOn){
  const log = document.getElementById('alog');
  log.innerHTML = '<div class="banner">The assistant has no API key yet. Add BRIGHTO_API_KEY in Railway and redeploy.</div>' + log.innerHTML;
}
"""


WIDGET_CSS = """
.rma-ai{position:fixed;right:20px;bottom:92px;width:380px;height:min(560px,calc(100vh - 130px));background:#fff;color:#0f172a;
border:1px solid #cbd5e1;border-radius:14px;display:flex;flex-direction:column;z-index:2147483000;overflow:hidden;
box-shadow:0 24px 60px rgba(15,23,42,.22);font:15px/1.55 ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif;text-align:left}
.rma-ai.hide{display:none}
.rma-ai-head{display:flex;align-items:center;gap:10px;padding:12px 14px;border-bottom:1px solid #e2e8f0;font-size:14px;font-weight:700}
.rma-ai-head button{margin-left:auto;border:0;background:#f1f5f9;color:#0f172a;width:28px;height:28px;border-radius:8px;cursor:pointer;font-size:16px;line-height:1}
.rma-ai-log{flex:1;overflow:auto;padding:14px 16px;display:flex;flex-direction:column;gap:10px}
.rma-ai-msg{font-size:13.5px;line-height:1.55;padding:10px 12px;border-radius:10px;max-width:100%;white-space:pre-wrap}
.rma-ai-msg.bot{background:#f8fafc;border:1px solid #e2e8f0}
.rma-ai-msg.me{background:#0f766e;color:#fff;align-self:flex-end;max-width:85%}
.rma-ai-msg.err{background:#fee2e2;border:1px solid #fecaca;color:#991b1b}
.rma-ai-msg .src{margin-top:8px;font-size:11.5px;color:#64748b;border-top:1px dashed #e2e8f0;padding-top:6px}
#rma-ai-form{border-top:1px solid #e2e8f0;padding:12px 14px;display:grid;grid-template-columns:1fr auto;gap:8px;align-items:end}
#rma-ai-q{width:100%;font:inherit;font-size:13.5px;padding:9px 11px;border:1px solid #cbd5e1;border-radius:9px;resize:none}
#rma-ai-send{font:inherit;font-weight:600;font-size:13.5px;padding:9px 16px;border-radius:9px;border:0;background:#0f766e;color:#fff;cursor:pointer}
#rma-ai-send:disabled{opacity:.55}
.rma-ai-bubble{position:fixed;right:20px;bottom:20px;z-index:2147483000;width:56px;height:56px;border-radius:50%;border:0;background:#0f766e;color:#fff;
font-size:24px;line-height:1;cursor:pointer;box-shadow:0 12px 28px rgba(15,118,110,.4);display:grid;place-items:center;transition:transform .12s,background .12s}
.rma-ai-bubble:hover{transform:translateY(-2px);background:#0d665f}
.rma-ai-bubble[aria-expanded="true"]{background:#134e4a}
@media (max-width:520px){.rma-ai{right:8px;left:8px;bottom:84px;width:auto;height:calc(100vh - 180px)}.rma-ai-bubble{right:14px;bottom:14px}}
"""

WIDGET_JS = """
(function(){
  var boot = JSON.parse(document.getElementById('rma-ai-boot').textContent);
  var panel = document.getElementById('rma-ai');
  var bubble = document.getElementById('rma-ai-bubble');
  var log = document.getElementById('rma-ai-log');
  var input = document.getElementById('rma-ai-q');
  var btn = document.getElementById('rma-ai-send');
  var sid = (function(){
    try{
      var s = localStorage.getItem('rma-ai-sid');
      if(!s){ s = Math.random().toString(36).slice(2); localStorage.setItem('rma-ai-sid', s); }
      return s;
    }catch(e){ return Math.random().toString(36).slice(2); }
  })();

  function show(open, focus){
    panel.classList.toggle('hide', !open);
    bubble.setAttribute('aria-expanded', open ? 'true' : 'false');
    bubble.title = open ? 'Hide assistant' : 'Ask DeepSeek';
    try{ localStorage.setItem('rma-ai-open', open ? '1' : '0'); }catch(e){}
    if(open && focus) input.focus();
  }
  var saved = null;
  try{ saved = localStorage.getItem('rma-ai-open'); }catch(e){}
  show(saved === null ? window.innerWidth > 900 : saved === '1', false);

  bubble.addEventListener('click', function(){ show(panel.classList.contains('hide'), true); });
  document.getElementById('rma-ai-x').addEventListener('click', function(){ show(false, false); });
  document.addEventListener('keydown', function(e){
    if(e.key === 'Escape' && !panel.classList.contains('hide')) show(false, false);
  });

  function fmt(t){ var m = Math.floor(t/60), s = t%60; return (m >= 60 ? Math.floor(m/60)+':' : '') + String(m%60).padStart(2,'0') + ':' + String(s).padStart(2,'0'); }

  function add(kind, text, sources){
    var div = document.createElement('div');
    div.className = 'rma-ai-msg ' + kind;
    div.textContent = text;
    if(sources && sources.length){
      var s = document.createElement('div');
      s.className = 'src';
      s.textContent = 'Sources: ' + sources.map(function(x){ return x.label + ' ' + fmt(x.start); }).join(' | ');
      div.appendChild(s);
    }
    log.appendChild(div);
    log.scrollTop = log.scrollHeight;
    return div;
  }

  // Questions typed into a step card on the main page carry the step id.
  var step = '';
  try{ step = new URLSearchParams(location.search).get('step') || ''; }catch(e){}

  document.getElementById('rma-ai-form').addEventListener('submit', async function(e){
    e.preventDefault();
    var q = input.value.trim();
    if(!q) return;
    input.value = '';
    add('me', q);
    btn.disabled = true;
    var thinking = add('bot', 'Searching the transcript...');
    try{
      var r = await fetch('/api/ask', {method:'POST', headers:{'Content-Type':'application/json'},
        credentials:'same-origin',
        body: JSON.stringify({question:q, step:step, session:sid})});
      if(r.status === 401){ thinking.remove(); add('err', 'Your session expired. Reload the page and sign in again.'); return; }
      var data = await r.json();
      thinking.remove();
      if(data.ok){ add('bot', data.answer, data.excerpts); }
      else { add('err', data.error + (data.hint ? ('\\n' + data.hint) : '')); }
    }catch(err){
      thinking.remove();
      add('err', 'Could not reach the app. Check the connection and try again.');
    }finally{ btn.disabled = false; }
  });

  if(!boot.assistantOn){
    log.insertAdjacentHTML('afterbegin', '<div class="rma-ai-msg err">The assistant has no API key yet. Add BRIGHTO_API_KEY in Railway and redeploy.</div>');
  }
})();
"""


if __name__ == "__main__":
    print(f"steps={len(STEPS.get('steps', []))} chunks={len(CORPUS)} assistant={'on' if API_KEY else 'off'}")
    pw = login_password()
    if not pw:
        print("APP_LOGIN_PASSWORD not set: the portal is open to anyone with the URL.")