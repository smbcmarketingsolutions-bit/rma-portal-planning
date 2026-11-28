# RMA Portal Planning

A read-only review portal for the custom RMA app described in the 26 November 2026
"Sales module party" meeting.

- One card per step of the flow: what it does, its acceptance criteria (tickable),
  its mockup, and the meeting quotes it came from.
- The flow chart: a static thumbnail for scanning, and the interactive chart in a
  separate tab.
- **Ask DeepSeek**: answers questions about any step or decision, grounded in the
  meeting transcript, quoting people by name and time.

It never writes to Odoo, Shopify or Basecamp. Nothing here is the RMA app itself;
this is the plan for building it.

## Live

Railway project **RMA portal planning**. The service holds no user data: ticking a
box stores in the browser's local storage, so the volume is only needed for
`data/state.json` (the generated session secret, which keeps people signed in
across a redeploy).

## Variables

Set these on the Railway service. All are optional except the API key if you want
the assistant. `.env.example` lists them with blank values.

| Variable | Purpose |
| --- | --- |
| `DEEPSEEK_API_KEY` | Assistant. Without it the portal still works and the chat says so. |
| `DEEPSEEK_BASE_URL` | The AI host. Defaults to `https://api.deepseek.com`. For the self-hosted proxy use `https://llm.brighto.io`; the app adds `/api/chat/completions` after probing for it. |
| `DEEPSEEK_MODEL` | Defaults to `deepseek-flash`. For the self-hosted proxy use the model id the proxy lists, for example `deepseek-v4.1-flash-fast`. |
| `APP_LOGIN_PASSWORD` | The password visitors type. **Leave blank and the portal is open to anyone with the URL.** |
| `SESSION_SECRET` | 64 letters and digits. Generated on first boot and kept in `data/state.json`. |
| `RMA_DATA_DIR` | Optional. Falls back to `RAILWAY_VOLUME_MOUNT_PATH`, then `./data`. |

Secrets are only ever read from the environment. Never commit a real key.

## Routes

| Path | What |
| --- | --- |
| `/` | The portal |
| `/static/spec.html` | The full box-by-box page (same content, longer form) |
| `/static/rma-flow.html` | The interactive flow chart |
| `/api/ask` | `POST {question, step, session}` → answer plus the excerpts used |
| `/healthz` | Step count, transcript chunk count, whether the assistant is on |

## Content

| Path | What |
| --- | --- |
| `data/steps.json` | Hand-written: the 15 steps, criteria, open questions, transcript quotes |
| `data/transcript.json` | Generated from the two meeting transcripts by `tools/build_profile.py` |
| `tools/rma-flow.workflow.json` | The flow chart definition, shared with the static thumbnail |
| `tools/build_thumb.py` | Draws `static/flow-thumb.svg` from the flow JSON |
| `static/frame-*.png` | The mockups, one per step |

Rebuild after editing content:

```bash
python tools/build_profile.py   # only if the transcripts change
python tools/build_thumb.py     # only if the flow JSON changes
```

## How the assistant works

`/api/ask` picks the five most relevant passages from the transcript by keyword
overlap with the question (plus the step's title and criteria when a step is
attached), sends them to DeepSeek with the step's criteria and open questions, and
returns the answer with the passages it used. The system prompt tells the model to
answer only from those passages, to quote people with a time, and to say plainly
when the answer is not there. Rate limit: 60 questions per browser session per hour.

## Deploying

Push to `main` deploys. A push restarts the service, which starts it on a fresh
disk, so `data/state.json` is lost unless the volume is attached; losing it only
signs everyone out. Ask Ian before pushing.