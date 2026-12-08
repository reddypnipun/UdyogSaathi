# Demo operations (backend). OWNER: Tarang

How to start, reset and recover the backend for rehearsals and the pitch. The click-by-click story is
`docs/demo/DEMO_SCRIPT.md` (Priyanshu); this file is only the backend side.

**Say it honestly:** in the demo WhatsApp is **simulated** (dry run: nothing is sent to any phone; the owner's phone
panel shows what would have been sent, from `GET /simulate/outbox`) and speech-to-text uses a **fake transcript**
(`STT_PROVIDER=fake`). The agent's decisions are real Gemini calls in live mode; every number is from the engine.

## 1. Start (Windows, Git Bash, repo root)
```bash
cd /c/College/GitHub/UdyogSaathi
source .venv/Scripts/activate          # PowerShell: .venv\Scripts\Activate.ps1

python -m scripts.demo_server --live   # THE DEMO: real Gemini (GEMINI_API_KEY from .env), fake STT, simulated WhatsApp
python -m scripts.demo_server --offline  # no API key: scripted FakeLLM (UI checks, smoke tests); the agent does little
```
The launcher, whatever `.env` or the shell says:
- forces `WHATSAPP_DRY_RUN=1`, `SIMULATE_ENABLED=1`, `STT_PROVIDER=fake`, `LOCAL_MEDIA_ENABLED=0`,
  `USE_FAKE_LLM` by mode, `OWNER_PHONE=910000000099` (fake demo number), `UNIT_NAME=Shree Ganesh Fabricators`;
- creates a **new** SQLite database in `.demo-db/` (gitignored) and seeds it; `DATABASE_URL` from `.env` is ignored;
- serves on `http://127.0.0.1:8000` only (one worker, no reload). The API has no login: never expose it.

It prints the mode, URL, database file and the `web/.env.local` values. `.env` is only read, never changed.

## 2. Frontend (`web/.env.local`, then restart `npm run dev`)
```
NEXT_PUBLIC_API_URL=http://127.0.0.1:8000
NEXT_PUBLIC_USE_MOCKS=0
NEXT_PUBLIC_SIM_OWNER_PHONE=910000000099
```
These must match the launcher's output (port and owner number). Next.js reads them only at start.

## 3. Check it is up
```bash
curl -s http://127.0.0.1:8000/health          # {"ok":true,"time":...}
curl -s http://127.0.0.1:8000/runs            # [] on a fresh database
curl -s http://127.0.0.1:8000/enquiries       # []
```
Then open the Simulate box once (Alt+S): no "Owner phone not set" and no "Simulation is off".

## 4. Fresh run (reset) before each rehearsal
1. Stop the API: **Ctrl+C** in its terminal.
2. Start it again: `python -m scripts.demo_server --live`. A new, empty, seeded database is created
   (`.demo-db/demo-<date>-<time>-<random>.db`). Nothing is deleted; old files stay for troubleshooting (delete
   them by hand after the event if you want).
3. Refresh the dashboard (F5). Agent activity, Approvals and Enquiries are empty; the rate book shows the seed.

There is no reset endpoint and no script that deletes data.

## 5. When something goes wrong
| Symptom | What to do |
|---|---|
| `Demo not started: Live mode needs GEMINI_API_KEY` | Put the key in `.env` (never in git or chat), start again. Or present with `--offline` + backup video. No silent fallback exists. |
| `Port 8000 ... is already in use` | Another API (or app) holds it. Find it: `netstat -ano \| grep :8000` (PowerShell: `Get-NetTCPConnection -LocalPort 8000`). Stop it yourself only if it is ours, or use `--port 8001` and set `NEXT_PUBLIC_API_URL=http://127.0.0.1:8001` (restart `npm run dev`). The launcher never kills anything. |
| Simulate box: "Simulation is off" (404) | The API was not started with the launcher. Stop it, start `python -m scripts.demo_server --live`. |
| Simulate box: "Owner phone not set" / "Not the owner" | `NEXT_PUBLIC_SIM_OWNER_PHONE` must be `910000000099`; restart `npm run dev`. |
| HTTP 503 "The agent is not available" | Gemini not configured in that API process: check `.env`, restart with `--live`. |
| A run ends in `error` (Gemini 429/503/timeout) | The trace shows the type and code. Wait ~30 s, send the same simulate message once more (only if the run did nothing). Free-tier quota: about 5 Gemini requests a minute, a message uses about 5. |
| Network down | Live Gemini cannot run. Switch to the backup video (tab 4) from the current scene. `--offline` keeps the dashboard up but the agent does not reason. |
| Dashboard shows "Reconnecting" | Check `/health`; if the API stopped, start it again (fresh database: the story restarts from Scene 1). |

## 6. Fallbacks
- **Simulate box** is the demo transport (same agent path as a WhatsApp message: `POST /simulate/message`,
  owner buttons through `POST /simulate/button`).
- **Backup video**: recorded by Priyanshu from a clean run; keep it paused in tab 4; play it from the failing scene.
- **Offline mode**: only to keep screens alive; say so if used.

## 7. Not covered here (not done)
Real Meta WhatsApp, cloud deployment, a public URL, live PostgreSQL for the demo, live market prices: none of these
are used in the demo. `GET /market` answers 503 "not configured" without a CommodityPriceAPI key; the Rate book
benchmark card should show that state.
