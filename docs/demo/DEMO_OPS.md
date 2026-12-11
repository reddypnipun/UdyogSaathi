# Demo operations (backend). OWNER: Tarang

How to start, check, reset and recover the backend for rehearsals and the pitch. The click-by-click story is
`docs/demo/DEMO_SCRIPT.md` (Priyanshu); this file is the operator side.

## 0. Pick a mode, and say it honestly

| Launcher | What runs | Inbound | Outbound | Speech-to-text |
|---|---|---|---|---|
| `--manual` (Assisted WhatsApp, the main demo) | real Gemini | the owner imports a same-day message (paste text, or upload a saved voice note) and **chooses its sender** | **the app sends nothing**: the owner approves, opens WhatsApp Click-to-Chat and presses Send themselves | real Groq if configured, else voice import is off |
| `--live` (simulated WhatsApp) | real Gemini | Simulate box (`POST /simulate/message`) | dry run, nothing sent; shown from `GET /simulate/outbox` | **fake** canned transcript |
| `--offline` (screens only) | scripted FakeLLM, no key | Simulate box | dry run | fake |

What to say, and what never to say:
- Imported messages are **owner-imported**, not verified by WhatsApp: the owner picked the sender. Never say the app
  received them from WhatsApp.
- "Sent" in manual mode is **the owner's own confirmation** ("I've sent it"), not verified delivery. Never say the app
  sent anything or that a message was delivered.
- Text goes to Gemini (Google) and, for voice notes, the audio goes to Groq: both are cloud processing.
- A transcript can be wrong (prices, quantities, steel terms). Rates stay unconfirmed until the owner checks and
  confirms them; a spoken rate stays "verbal" even after confirmation and keeps its uncertainty buffer.
- Values Gemini extracts from a message (rate, unit, quantity, validity, the buyer's price) are readings of the
  source; every calculated rupee and kg (landed cost, walk-away, suggested price, margin, the traffic light) comes
  from the tested engine. Gemini only reads and chooses tools. Nothing is production-ready
  or fully autonomous: it is a local, trusted demo.

## 1. Configuration (`.env`, placeholders only; never commit or show it)

| Variable | `--manual` | `--live` | `--offline` |
|---|---|---|---|
| `GEMINI_API_KEY=<your Gemini key>` | required | required | not needed |
| `MANUAL_WHATSAPP_CONTACTS=<party_id>=<digits>,...` | required for links (see below) | ignored | ignored |
| `STT_PROVIDER=groq` and `STT_API_KEY=<your Groq key>` | optional: turns voice-note import on | ignored (fake forced) | ignored (fake forced) |
| `ASSISTED_ENABLED` | forced to 1 | keep **0** in `.env` (see note) | keep 0 |
| `COMMODITY_PRICE_API_KEY` | optional (market benchmark) | optional | optional |

The launcher forces, whatever `.env` or the shell says: `WHATSAPP_DRY_RUN=1`, `LOCAL_MEDIA_ENABLED=0`,
`USE_FAKE_LLM` by mode, `OWNER_PHONE=910000000099` (fake demo number), `UNIT_NAME=Shree Ganesh Fabricators`, a new
`DATABASE_URL`; `--live`/`--offline` also `SIMULATE_ENABLED=1`, `WHATSAPP_OUTBOUND_MODE=cloud`, `STT_PROVIDER=fake`;
`--manual` also `SIMULATE_ENABLED=0`, `ASSISTED_ENABLED=1`, `WHATSAPP_OUTBOUND_MODE=manual`, and `STT_PROVIDER=groq`
only when Groq is configured (else fake, and voice import off).

Note: the launcher does not force `ASSISTED_ENABLED` off in `--live`/`--offline`. If `.env` says 1, text import is
also on there (the dashboard shows it, as `GET /capabilities` reports). Keep it 0 in `.env`; `--manual` sets it.

**Demo recipients (`--manual`).** `MANUAL_WHATSAPP_CONTACTS` registers consenting test numbers for existing parties,
e.g. `b_auto=91XXXXXXXXXX,t_patil=91XXXXXXXXXX` (8-15 digits, no `+`, comma separated). Only people who agreed to
receive demo messages; never a real customer. Party phones and the seed's made-up numbers are never used for a link.
An invalid register stops the launcher before anything is created (`Demo not started: MANUAL_WHATSAPP_CONTACTS is not
valid ...`, naming parties, never numbers). A party with no registered number can be imported from but not
approved to (422). The register is read once at start: change it, then restart.

**Clear stale shell overrides first.** Values already set in the shell win over `.env` for everything the launcher
does not force (keys, models, contacts, STT). Before starting, in the same Git Bash window:
```bash
unset GEMINI_API_KEY GOOGLE_API_KEY GEMINI_MODEL_CHAT GEMINI_MODEL_EXTRACT STT_PROVIDER STT_API_KEY \
      MANUAL_WHATSAPP_CONTACTS ASSISTED_ENABLED COMMODITY_PRICE_API_KEY
```
PowerShell: `Remove-Item Env:GEMINI_API_KEY, Env:GOOGLE_API_KEY, Env:GEMINI_MODEL_CHAT, Env:GEMINI_MODEL_EXTRACT,
Env:STT_PROVIDER, Env:STT_API_KEY, Env:MANUAL_WHATSAPP_CONTACTS, Env:ASSISTED_ENABLED, Env:COMMODITY_PRICE_API_KEY
-ErrorAction SilentlyContinue`. A new terminal window that never set them is just as good. The app passes only
`GEMINI_API_KEY` to the Gemini client; `GOOGLE_API_KEY` is cleared anyway because the Google SDK reads it when no
key is passed, and a leftover one from other Google tools only confuses diagnosis of a key problem.

## 2. Start the backend (Windows, Git Bash, repo root)
```bash
cd /c/College/GitHub/UdyogSaathi
source .venv/Scripts/activate            # PowerShell: .venv\Scripts\Activate.ps1
```
Then run **exactly one** of these (they are alternatives; the launcher refuses a second mode flag, and a second
server on the same port is refused too):
```bash
python -m scripts.demo_server --manual   # THE DEMO: Assisted WhatsApp (imports, owner sends by hand)
python -m scripts.demo_server --live     # fallback: simulated WhatsApp, fake STT
python -m scripts.demo_server --offline  # last resort: no API key, scripted; the agent does little
```
To change mode: Ctrl+C, then start the other one (new database; nothing carries over).
It prints the mode, speech-to-text, the WhatsApp line, the URL, the new database file and the `web/.env.local`
values. In `--manual` check two lines:
- `registered contacts: <party ids>` (never numbers). "none" = no WhatsApp link can be made.
- `voice-note import: ON (real transcription by Groq; the key is configured, not yet verified)` or `off (...)`.
  ON means configured, not working: a wrong key only shows up as a failed upload (502).

The API binds `127.0.0.1` only, one worker, no reload. It has no login: never expose it, never use a tunnel. In
`--manual` the links hold real numbers and quote text: keep the whole demo on this computer.

## 3. Start the frontend (second Git Bash window)
`web/.env.local`:
```
NEXT_PUBLIC_API_URL=http://127.0.0.1:8000
NEXT_PUBLIC_USE_MOCKS=0
NEXT_PUBLIC_SIM_OWNER_PHONE=910000000099
```
```bash
cd /c/College/GitHub/UdyogSaathi/web
npm run dev        # http://localhost:3000
```
Open the dashboard at `http://localhost:3000` (or `http://127.0.0.1:3000`). In `--manual` the API accepts browser
requests only from these two origins and only to a `127.0.0.1`/`localhost` API address (anything else: 403). Next.js
reads `.env.local` only at start: after changing it, stop and start `npm run dev`. `NEXT_PUBLIC_USE_MOCKS=1` shows
mock data: it never imports, transcribes or opens WhatsApp.

## 4. Check it is up
```bash
curl -s http://127.0.0.1:8000/health          # {"ok":true,"time":...}
curl -s http://127.0.0.1:8000/capabilities    # the mode switches (no numbers, contacts or keys)
curl -s http://127.0.0.1:8000/runs            # [] on a fresh database
```
Expected `/capabilities`:

| | `outbound_mode` | `assisted_import` | `owner_instructions` | `simulation` | `dry_run` | `audio_import` |
|---|---|---|---|---|---|---|
| `--manual`, Groq configured | manual | true | true | false | true | true |
| `--manual`, no Groq | manual | true | true | false | true | false |
| `--live` / `--offline` | cloud | false (if `.env` keeps 0) | false | true | true | false |

Dashboard: in `--manual` the header shows "Assisted WhatsApp", the **Import & instruct** page has a Text / Voice note
switch (Voice note only when `audio_import` is true), and the Simulate box is hidden. In `--live` the Simulate box
opens (Alt+S) with no "Owner phone not set" and no "Simulation is off".

## 5. Fresh run (reset) before each rehearsal
1. Stop the API: **Ctrl+C** in its terminal.
2. Start it again with the same mode. A new, empty, seeded SQLite file is created
   (`.demo-db/demo-<date>-<time>-<random>.db`); `DATABASE_URL` from `.env` is never used. Nothing is deleted.
3. Refresh the dashboard (F5). Agent activity, Approvals and Enquiries are empty; the rate book shows the seed.

**Every start is a new database.** Switching mode (or restarting) never carries over imports, confirmed rates,
enquiries or approvals: the story restarts from the beginning. Duplicate protection and the WhatsApp recipient
binding live in the API process: after a restart an approval from before needs a new draft and approval for a link.

## 6. Ambiguous outcomes and retries (imports, instructions, voice notes)
Each submission carries a request id; the dashboard keeps it, with the exact text or the exact file and sender, for a
retry while the page stays open.
- **"Outcome unknown"** (network error or the browser's 3-minute timeout): the server may still be working. Open
  Agent activity first. Retry only with the same submission (the page offers it): the server returns the first
  result, or says it is still being processed. Never paste or upload it again as a new import.
- **"Still being processed / transcribed" (409)**: wait and watch Agent activity; do not resend.
- **"Failed while it was processed"** (500, or a run ending `error` / `budget_exceeded`): it may have stored the
  message or done part of the work. Check Agent activity, Rate book, Enquiries and Approvals before any new import.
- **"Not processed" (503 agent unavailable, or 502 speech-to-text failed)**: nothing was stored; the same
  submission may be retried.
- Refreshing or closing the page loses the pending retry. Duplicate protection is lost when the API restarts.
- **Approvals**: approve once. After an error read the approval's state; never approve again. "Open WhatsApp" can be
  pressed again: the server re-checks the message every time.

## 7. When something goes wrong
| Symptom | What to do |
|---|---|
| `Demo not started: Live mode needs GEMINI_API_KEY` | Put the key in `.env` (never in git or chat), check the shell has no stale empty value (`unset`, section 1), start again. Or present with `--offline` + backup video. No silent fallback. |
| `Demo not started: MANUAL_WHATSAPP_CONTACTS is not valid (...)` | Fix the register in `.env` (format above; consenting numbers only; not the owner's number, not a seed number). |
| `Port 8000 ... is already in use` | Another API (or app) holds it. Find it: `netstat -ano \| grep :8000` (PowerShell: `Get-NetTCPConnection -LocalPort 8000`). Stop it yourself only if it is ours, or use `--port 8001` and set `NEXT_PUBLIC_API_URL=http://127.0.0.1:8001` (restart `npm run dev`). The launcher never kills anything. |
| 403 on every dashboard call (`--manual`) | The dashboard is not at `localhost:3000`/`127.0.0.1:3000`, or `NEXT_PUBLIC_API_URL` is not a `127.0.0.1`/`localhost` address. Fix and restart `npm run dev`. |
| HTTP 503 "The agent is not available" | Gemini not configured in that API process: check `.env` and the shell, restart. Nothing was stored. |
| Gemini 401/403 (run `error`, trace shows the code) | Wrong or revoked key. Fix `.env`, restart (new database). |
| A run ends in `error` (Gemini 429/503/timeout) | Wait ~30 s. Check what the run did before any new import (section 6). Free-tier quota is about 5 Gemini requests a minute; one message uses several. |
| Voice note: "Speech-to-text failed" (502) | Groq refused or timed out (bad key, quota, network, corrupt audio). Nothing stored; retry the same voice note once. Still failing: switch to the text path (a **written** message), or the fallback demo. Never retype a spoken quote as a text import: it would count as a firm written quote. |
| Voice note: "Not a supported voice note" / 415 | AMR, raw AAC, FLAC and other formats are refused. Use the WhatsApp `.opus`/`.ogg` file as saved, or m4a/mp3/wav/webm. |
| Voice note: too large (413) / empty / "No speech was transcribed" | Limit 16 MB. Use a clearer or shorter recording, or ask the supplier for a written quote. |
| Voice option missing on Import | `GET /capabilities` shows `audio_import: false`: Groq not configured (or a stale shell `STT_PROVIDER`). Set it in `.env`, `unset`, restart. |
| Slow processing | Transcription (up to ~60 s) plus several Gemini calls can take one to three minutes. Keep the page open; watch Agent activity; do not resubmit (section 6). |
| Approve answers 422 "no registered contact" | That recipient has no entry in `MANUAL_WHATSAPP_CONTACTS`. The approval stays pending. |
| "Link blocked by a safety check" (422, recorded refused) | The re-check at link time failed (expired, cost changed, below walk-away, leak check...). No link again for it; ask the agent for a new draft. |
| Link 409 "approved in an earlier server session" | The API restarted since approval. Draft and approve again. |
| WhatsApp tab did not open | The browser blocked the popup: use the "Open WhatsApp" button again (it asks the server again) or allow popups for `localhost:3000`. Nothing is sent until the owner presses Send in WhatsApp. |
| Dashboard shows "Reconnecting" | Check `/health`; if the API stopped, start it again (new database: the story restarts). |
| Network down | Gemini and Groq cannot run. Switch to the backup video from the current scene. `--offline` keeps screens up but the agent does not reason. |

## 8. Fallbacks (in this order)
1. **Voice fails, Gemini works:** stay in `--manual`, continue with a written supplier message (text import). Say the
   voice step failed; do not retype the voice note as text.
2. **`--manual` cannot run** (contacts, browser, WhatsApp): restart with `--live` and use the Simulate box story.
   New database: earlier records do not carry over; say so.
3. **Gemini fails:** backup video from the current scene. `--offline` only keeps screens alive; say so if used.

## 9. Outside the demo, and what was verified live earlier
- Meta WhatsApp Cloud API (webhook-verified senders, automatic sending): code and tests only; no working credentials.
- Cloud deployment, a public URL, login: none.
- PostgreSQL: the demo uses SQLite. Earlier team acceptance on Supabase (not re-run for this release): T3.1 and the
  T3.5 migration, then after PR #41 32/32 checks (concurrent delivery claims and approval decisions, persistence
  after reopening, atomic settings and costing-result updates, stale compare-and-set rejection, row locking,
  rollback). The new Assisted WhatsApp channels and delivery states are tested on SQLite only.
- CommodityPriceAPI: verified live earlier (HRC-STEEL benchmark retrieved, converted to INR via Frankfurter, shown
  on the dashboard); recheck the provider before relying on it. With `COMMODITY_PRICE_API_KEY` set the Rate book
  shows the benchmark card; without it `GET /market` answers 503 "not configured" and the card is hidden. It is
  information for the owner only: never a supplier quote and never a costing input.
