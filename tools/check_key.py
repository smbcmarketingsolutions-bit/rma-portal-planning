import os
import sys

import httpx

sys.path.insert(0, r"C:\AI Agent - SMBC\rma-portal-planning")
import main  # noqa: E402  (only for the retrieval text)

key = os.environ.get("DEEPSEEK_API_KEY", "")
print("key present:", bool(key), "| length:", len(key), "| prefix:", key[:3] + "..." if key else "-")

payload = {
    "model": "deepseek-flash",
    "messages": [
        {"role": "system", "content": "Reply with the single word: pong"},
        {"role": "user", "content": "ping"},
    ],
    "max_tokens": 10,
    "stream": False,
}
try:
    r = httpx.post(
        "https://api.deepseek.com/chat/completions",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json=payload,
        timeout=40,
    )
    print("status:", r.status_code)
    print("body:", r.text[:600])
except httpx.HTTPError as exc:
    print("transport error:", type(exc).__name__, exc)

try:
    bal = httpx.get(
        "https://api.deepseek.com/user/balance",
        headers={"Authorization": f"Bearer {key}"},
        timeout=30,
    )
    print("balance status:", bal.status_code, "body:", bal.text[:300])
except httpx.HTTPError as exc:
    print("balance transport error:", type(exc).__name__)