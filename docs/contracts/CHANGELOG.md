# Contracts changelog

Every change to a contract (`shared/models.py`, `agent/store.py`, API routes in `api/main.py`, `web/mock/*.json`)
gets a line here in the same `contract` PR. Newest first.

## How the freeze works (N1.3)
1. By 12:30 on Day 1, each teammate reads `shared/models.py` and `docs/CONTRACTS.md` and posts any missing field
   using `docs/contracts/REQUEST_TEMPLATE.md`.
2. Nipun decides each one. A field is added only if a Day 1-3 task needs it. Existing field names never change.
3. Approved changes land in one `contract` PR that updates `shared/models.py`, `docs/CONTRACTS.md` and this file.
   `pytest -q agent api engine/tests/test_contracts.py` must pass.
4. When that PR is merged (or if there are no requests), Nipun tags the commit and posts "contracts frozen":
   ```powershell
   git checkout main
   git pull
   git tag -a contracts-v1 -m "Contracts frozen, Day 1"
   git push origin contracts-v1
   ```
5. Each teammate pulls `main` and says "imports fine" in the group chat.

## Requests received
| From | Request | Decision | Why |
|---|---|---|---|
| (none yet) | | | |

## Versions
### contracts-v1 (pending sign-off)
- Baseline: models, engine API, store protocol, tools, REST routes and button ids exactly as in `docs/CONTRACTS.md`
  on 2026-12-04. `engine/tests/test_contracts.py` (9 tests) proves docs, models, seed data and engine API match.
