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
| Priyanshu (Y2/Y3 progress) | Mock files for /runs, /owner/outbox, /parties | Approved 2026-12-06: `web/mock/runs.json`, `owner_outbox.json`, `parties.json` | Screens need them in mock mode; shapes are existing models, nothing new. |
| Priyanshu (Y3) | Mock files for /enquiries/{id}/price and GET/PUT /settings | Approved 2026-12-06: `web/mock/price_point.json` (engine.price_check at Rs 120 on `enquiry_result.json`), `settings.json` | Same: existing models only. |
| Priyanshu (Y3) | Party names instead of ids in costing labels | Approved 2026-12-06: the `cost_enquiry` tool writes party names in breakdown labels, reasons and options | Text only, no field change; engine stays pure. |
| Priyanshu (Y3) | Re-cost stored results when Settings change | Passed to Tarang (`PUT /settings` is his route) | `price_check` already uses the new Settings; only the stored price chips are old. |

## Changes after the baseline
| Date | Change | Contract impact |
|---|---|---|
| 2026-12-07 | T3.2 action tools (Tarang, approved by Nipun). Business name from `UNIT_NAME` configuration (quotes and rate requests refused without it). Product = recipe-book name, material = name with an owner-confirmed rate; free text never reaches a buyer or supplier. Full G7 inventory (`confidential_values`) and field-aware G7 (`guardrails.check_outbound_fields`: quantity, selling price and validity date exempt only in their own template field); `check_outbound` unchanged. The field-aware check also catches numbers of 31 or less outside the public fields. Draft and decision use the same check; a stored quote that cannot be verified against its trusted data is refused (422, rejected), never sent on a strict pass. `POST /approvals/{id}/decide` refuses an expired quote or one with no readable `valid_until` (422, stored as rejected, nothing sent). `request_rates` result adds `skipped`, `duplicates`, `over_limit`; its approval args are `{material, qty_hint}`. Validity counted from the enquiry date; prices in whole paise | No model, protocol, schema or route shape change; one new 422 reason. Set `UNIT_NAME` in each environment (`.env.example`). Quotes for a product without a recipe, and rate requests for a material without a confirmed rate, are refused with a question for the owner. Pending quotes drafted before this change may be refused at approval (no readable validity or not verifiable): draft them again. |
| 2026-12-07 | `AgentStore.add_approval` is insert-only: a stored id (pending or decided) raises `ValueError` and nothing changes; atomic in both stores (SqlStore: UNIQUE id, rolled back). Both stores keep and return copies of approvals, so only `decide_approval` changes one. `approvals.decide` sends the exact record G7 checked (Tarang, approved by Nipun) | A revised message needs a new approval with a new id (the tools already use `new_id("appr")`). Code that changed an approval by re-adding it, or by changing a returned object, must not; no route or response shape changes. |
| 2026-12-07 | T2.3 SqlStore (`api/store_sql.py`). `AgentStore` adds `save_raw_input`, `list_parties`, `get_approval`, `list_approvals(status=None)` (oldest first), atomic `decide_approval(id, status, by, note=None)` (pending -> approved/rejected, `None` = not pending), `list_runs` (newest first), `steps_for(run_id)`, `owner_messages(limit=50)` (last N, oldest first), `save_settings` (never changes the owner number). `approvals.decide` runs G7 before claiming; a blocked approval is claimed as rejected (422), a lost race is 409. Owner number = configuration (`OWNER_PHONE`), never stored. `ApprovalRequest.args` / `AgentStep.payload` hold JSON values only. Database CHECK: a rate is never both confirmed and rejected; `add_rate` refuses one in both stores (Tarang, approved by Nipun) | Additive for callers. Routes, response shapes and status codes unchanged. The API no longer reads InMemoryStore internals, so SqlStore can be switched on in T3.1. Remaining store differences are listed in `docs/CONTRACTS.md` section 3. |
| 2026-12-07 | `Rate` and `FreightRate` add `rejected_by_owner: bool = False`; both flags true is invalid. `AgentStore` adds `get_rate(id)` and atomic `decide_rate(id, confirm)`; `rates_for` / `freight_rates` take `include_unconfirmed` / `include_rejected` (defaults keep confirmed-only). New `POST /rates/{id}/reject`; confirm is 409 on a rejected rate. `GET /rates` rows add `rejected_by_owner` and hide rejected rates unless `include_rejected=true`. WhatsApp `reject_rate:<id>` (Wrong) button (Tarang, approved by Nipun) | Additive; old data loads unchanged. `web/mock/rates.json` rows add `rejected_by_owner`. Dashboard: show a Rejected state, no Confirm on it, handle 409. SqlStore must implement `decide_rate` atomically. |
| 2026-12-07 | `GET/PUT /settings` return `owner_phone` masked; PUT keeps the stored owner number (Tarang, approved by Nipun) | Same fields. The dashboard must not offer to edit the owner number; the masked value can be sent back unchanged. |
| 2026-12-07 | `POST /approvals/{id}/decide` returns 502 when the approved message failed or its outcome is unknown; the approval stays approved, nothing is resent; `sent` documented (Tarang, approved) | New status code. Dashboard: show the 502 detail as "approved but not sent / may already be delivered"; do not offer to approve again. |
| 2026-12-07 | New `GET /simulate/outbox` (dry-run WhatsApp sends, at most 200), only with `SIMULATE_ENABLED=1` and dry run; `.env.example` adds `SIMULATE_ENABLED=0` (Tarang, approved) | Additive; local and demo only. |
| 2026-12-06 | New mock files `web/mock/runs.json`, `owner_outbox.json`, `parties.json`, `settings.json`, `price_point.json`; `test_contracts.py` checks every mock against the models | Additive. Priyanshu can move her temporary mocks from `web/src/lib/mock-extra.ts` and `mock-costing.ts` to these files. |
| 2026-12-06 | `GET /rates` rows add `party_name`, `landed_per_kg`, `reliability`, `stale` (Tarang, PR #15) | Additive; matches `web/mock/rates.json`. |
| 2026-12-05 | `cost_enquiry` uses only each supplier's latest rate per material (`engine.cost.latest_per_supplier`) | No signature change. A supplier's newer quote replaces the older one, so the demo shows amber after Sharma's voice note. |
| 2026-12-04 | `Settings` gets a validator (N3.4): floor 0-60%, cushion 0-10%, buffers 0-20%, target > floor, stretch > target | No field changed. `PUT /settings` now returns 422 for bad values. |
| 2026-12-04 | `W` also includes outbound freight when the seller pays (it is in `C`, so `W >= C` always) | Formula note in `docs/CONTRACTS.md` section 2. No signature change. |
| 2026-12-04 | LLM switched from the Claude API to the Gemini API (`agent/llm.py` `GeminiLLM`) | `LLMTurn` and `FakeLLM` unchanged, so every test and caller works as before. |
| 2026-12-04 | New tool `market_price` and route `GET /market` (CommodityPriceAPI live benchmark) | Additions only; tools table and REST table updated. |
| 2026-12-04 | New engine helpers (not in the public API): `freight.rank_transporters(..., reliability=None)`, `cost.screen_suspicious`, `cost.price_moves`, `cost.green_price` | None: `cost_enquiry`, `price_check`, `normalise`, `is_price_allowed` signatures unchanged. |
| 2026-12-06 | `GET /market` and the `market_price` tool convert USD to INR with the live Frankfurter (ECB) rate when no team rate is set; they add `inr_per_<currency>` and `fx_source` | Additions only; existing fields unchanged. |

## Versions
### contracts-v1 (pending sign-off)
- Baseline: models, engine API, store protocol, tools, REST routes and button ids exactly as in `docs/CONTRACTS.md`
  on 2026-12-04. `engine/tests/test_contracts.py` (9 tests) proves docs, models, seed data and engine API match.
