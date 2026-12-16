# Contracts (change only with a team heads-up and a `contract` PR)

## 1. Data models - `shared/models.py`
Parties/inputs: `Party`, `RawInput`. LLM output: `QuoteDraft`, `EnquiryDraft`. Engine: `Rate`, `FreightRate`, `Recipe`,
`Settings`, `Enquiry`, `CostLine`, `PricePoint`, `EnquiryResult`, `Missing`. Business: `Quote`, `Delivery`, `Alert`.
Agent: `AgentEvent`, `EventKind`, `AgentRun`, `AgentStep`, `StepType`, `ApprovalRequest`, `MemoryNote`, `ToolResult`.
T3.4: `DeliveryStatus` (enum) and read-only `ApprovalRequest.delivery_status`, `delivery_message_id`,
`delivery_error`, `delivery_updated_at` (filled by the store; `add_approval` ignores them).
Assisted WhatsApp (batch 1): `Channel.manual_text` = a written message the owner copied from their own WhatsApp and
imported with `POST /assisted/import`, naming its sender from the party book. Owner-provided, not webhook-verified,
still untrusted. Stored as text in SqlStore's `raw_inputs.channel` (no schema change); counts as written.
Assisted WhatsApp (batch 3): the existing `Channel.dashboard` = an instruction the owner typed in the dashboard
(`POST /owner/instruction`); never `manual_text`, which stays an imported message from another party. No model change.
Assisted WhatsApp (batch 4, approved by Nipun): `Channel.manual_voice` = a voice note the owner saved from their own
WhatsApp and uploaded with `POST /assisted/import-audio`, naming its sender; `RawInput.text` is the real provider's
transcript, `media_id`/`media_url` stay null (no audio is kept). Owner-provided, not webhook-verified, still untrusted,
and SPOKEN: written-vs-spoken is an allow-list (`read_tools.WRITTEN_CHANNELS` = text, photo, dashboard, simulate,
manual_text); every other channel (voice, manual_voice, any future one) is spoken, so `is_written=False`: never
`is_firm`, freight `is_verbal`, and the verbal buffers stay after the owner confirms the read-back (G12 confirms the
reading, not a written commitment). Stored as text in `raw_inputs.channel` (no schema change).
Assisted WhatsApp (batch 2, manual outbound): `DeliveryStatus.awaiting_manual_send` (approved; the app sent nothing;
the owner sends it from their own WhatsApp) and `owner_confirmed_sent` (the owner says they sent it: their statement,
not verified delivery). Stored as text in `approval_deliveries.delivery_status` (no schema change).
Money/weight: `Decimal`, serialised as strings in JSON.

## 2. Engine API - `engine/__init__.py` (Nipun)
```
normalise(draft: QuoteDraft, quoted_on: date, party: Party, kg_per_piece=None) -> Rate | FreightRate | Missing
cost_enquiry(enquiry, rates, freight_rates, recipe, settings, today, supplier_cities=None) -> EnquiryResult | Missing
price_check(result: EnquiryResult, price: Decimal, settings) -> PricePoint
is_price_allowed(result, price) -> bool
```
Formulas:
```
freight_per_kg = (trip + loading + unloading + waiting) / actual_load_kg
landed_per_kg  = rate_ex_gst + freight_per_kg (ex_works only) + loading_per_kg + terms(=0) (+GST if not claimable)
Inbound transporter quotes are eligible only from the supplier's recorded city to the workshop city. Seller-paid outbound
freight uses an explicitly entered per-piece amount when present; otherwise a current transporter quote must match from
the workshop city to the buyer's place. The workshop city comes from the workspace directory initially and can be
corrected in Settings; older workspaces without a city must supply it or an explicit freight amount. Delivered supplier
rates never take an additional inbound transporter charge. Unknown locations or routes return Missing rather than a guess.
best_landed: over each supplier's LATEST rate only (a newer quote replaces the older one), stale rates skipped
C = kg_per_piece * best_landed + conversion + outbound_freight_per_piece
W = material*(1+buf_mat) + freight*(1+buf_freight) + conversion + outbound   buf_mat = 3% unless firm & written
floor = W/(1-floor_pct) = walk-away;  suggested = W/(1-target_pct);  stretch = W/(1-stretch_pct)
green: W <= p*(1-floor-cushion)   amber: W <= p*(1-floor)   red: otherwise
Worked example: p=120, floor 15%, cushion 2 -> green up to W=99.60, amber to 102.00, red above.
```

## 3. Agent store - `agent/store.py` (Tarang implements SqlStore)
`AgentStore` protocol: parties, raw inputs, rates, freight, recipes, settings, enquiries, results, notes, runs, steps,
approvals, `outbox_owner`, `new_id`. Two implementations: `InMemoryStore` (reference, tests, evals, offline demo) and
`SqlStore` (`api/store_sql.py`, SQLAlchemy 2.0: SQLite file locally, PostgreSQL on Supabase). Since T3.1 the
running app uses SqlStore when `DATABASE_URL` is set and InMemoryStore when it is empty (`api/deps.get_store()`).
The API and agent use protocol methods only.

Reads and writes added in T2.3 (ordering is part of the contract):
- `list_parties() -> Party[]`: in the order stored (seed order).
- `save_raw_input(raw)`: insert, or replace the input with the same id in place (it keeps its position in
  `recent_messages`). Inbound messages are saved once, with the fake transcript when there is one; `transcribe_voice`
  saves the real transcript through it.
- `list_runs() -> AgentRun[]`: newest first by `started_at`; equal times keep the order saved. `save_run` replaces the
  run with the same id (a run is saved at its start and again at its end).
- `steps_for(run_id) -> AgentStep[]`: one run's steps in the order added.
- `add_approval(a) -> id` is **insert-only**: an id that is already stored (pending or decided) raises `ValueError`
  and the stored approval, decision fields included, stays exactly as it was. The check is atomic (SqlStore: the
  UNIQUE id constraint, the failed insert rolls back; InMemoryStore: the approval lock). A revised message is a new
  approval with a new id (`new_id("appr")`). Stores keep their own copy and return copies, so changing the object
  passed in or any returned approval never changes the stored preview, recipient or args; only `decide_approval`
  changes an approval, and only its four decision fields. So the text G7 checks is the text that is sent.
- `get_approval(id) -> ApprovalRequest | None`; `list_approvals(status=None) -> ApprovalRequest[]`: oldest first;
  `None` = all; an unknown status = `[]`.
- `decide_approval(id, status, by, note=None) -> ApprovalRequest | None`: atomic `pending -> approved | rejected`,
  writing `status`, `decided_at`, `decided_by`, `owner_note` together. Returns the stored, decided record to the one
  caller that moved it, `None` when the approval is missing or no longer pending (HTTP 409). Any other target status
  is a `ValueError`. SqlStore: `UPDATE approvals SET ... WHERE id=:id AND status='pending'`, committed before it
  returns; InMemoryStore: one store lock around the check and the change.
- `owner_messages(limit=50) -> str[]`: the last `limit` owner messages, oldest first (`limit <= 0` = `[]`).
  `outbox_owner(text, run_id)` is unchanged; SqlStore keeps the `run_id` with each message.
- `save_settings(settings)`: stores the business settings; `settings.owner_phone` is ignored.

Added in T3.3/T3.5 (approved by Nipun):
- `list_enquiries() -> Enquiry[]`: newest first by `created_at`; equal times: the later stored first.
- `save_settings_and_results(expected, settings, results) -> bool`: compare-and-set. Only if the stored settings
  still equal `expected` (`owner_phone` not compared) are `settings` and every result written, together; otherwise
  `False` and nothing is written. SqlStore: one write transaction (SQLite `BEGIN IMMEDIATE`; PostgreSQL the settings
  row `FOR UPDATE`), rolled back as a whole on any error. InMemoryStore: one lock, also taken by `save_settings`.
  Guarantee: two settings updates through this method never commit results computed for settings that are no
  longer current. Not covered: an agent run that costs an enquiry with the settings it read just before an update
  commits saves that result afterwards (`save_result` is not checked against the settings).
- `materials() -> str[]`: each material name with a stored rate (any state), first spelling kept, sorted
  case-insensitively.
- `price_history() -> [{material, month "YYYY-MM", avg_rate_per_kg Decimal, source}]`: monthly averages, oldest
  month first, exactly as loaded; `source` says where they came from (`"seed:steel_brackets.json"`). The shape
  `engine.cost.price_moves` and `screen_suspicious` read. Both stores load it from the seed; there is no method to
  add history yet. Side effect: `cost_enquiry` (which already looked for `price_history`) now screens rates 20% or
  more under the 3-month average (N4.2); no seed rate is that low.

Added in T3.4 (approved by Nipun):
- `record_delivery(approval_id, status, message_id=None, error=None) -> bool`: an approval's delivery record, kept
  apart from the approval (its preview, recipient, args and decision never change). Atomic, one-way:
  `sending` (the one send claim) or `not_attempted` only on an approved approval with no record; `refused` only on a
  rejected one with no record; `dry_run` / `accepted` / `failed` / `unknown` only from `sending`. True = this call
  made the change. SqlStore: one transaction; the first record is an INSERT on the `approval_id` primary key, later
  ones a guarded `UPDATE ... WHERE delivery_status = 'sending'`. InMemoryStore: the approval lock.
- Approvals read back with their record (`delivery_*` fields; `None` = no record).
- Assisted batch 2 (approved by Nipun), `agent.store.delivery_move_allowed`, both stores: `awaiting_manual_send` only as
  the first record of an approved approval (like `sending`); `owner_confirmed_sent` only from `awaiting_manual_send`;
  `refused` also from `awaiting_manual_send` (approved, link re-check failed), not only as the first record of a
  rejected one. Nothing moves out of `owner_confirmed_sent` or `refused`. SqlStore: later records are an UPDATE
  guarded on the status read in the same transaction (was: guarded on `sending`).

Owner identity: the owner's number is configuration (`OWNER_PHONE`, passed to the store at start-up), never stored
data. `settings().owner_phone` is that number; `save_settings` cannot change it; SqlStore has no owner column.

Free-form values: `ApprovalRequest.args` and `AgentStep.payload` hold JSON values only (str, int, float, bool, null,
list, object). Money goes in as a string (`"126.73"`). SqlStore refuses anything else (Decimal, datetime, NaN) with
`TypeError` instead of converting it.

Returned objects: approvals are copies in both stores. For other models InMemoryStore returns its live objects and
SqlStore returns copies. Change stored data only through store methods; changing a returned object is not a write.

Storage (SqlStore): one table per stored model plus `rate_ids` (one id = one rate, material or freight), `id_counter`
and `meta` (seed marker). Money and weights: `NUMERIC` without precision on PostgreSQL, the Decimal's text on SQLite
(SQLite's own NUMERIC is floating point); exact both ways. Timestamps: ISO-8601 text (naive and timezone-aware values
come back exactly). Ids: one counter, `prefix_N` like InMemoryStore; an id ending in `_N` that is stored moves the
counter past N, so generated ids never repeat. `seed()` loads `engine/seed/steel_brackets.json` once, in one
transaction, never overwriting a row (`deliveries` are not loaded). Schema: `create_all`, which only adds missing
tables; an existing table with missing columns is refused (`SchemaMismatchError`), never altered.
Migration for T3.5 (automatic, non-destructive, no column changes): the new `price_history` table is created on the
next start; `seed()` loads the seed's history once under its own marker (`seed_price_history:<file>` in `meta`)
even when the database was seeded before, and re-seeds nothing else. New settings fields are stored in `meta`
(`settings.price_move_threshold_pct`), not as `settings` columns, so older databases (Supabase included) open
unchanged; no stored value = the default.
Migration for T3.4 (automatic, non-destructive): the new `approval_deliveries` table is created on the next start; no
existing table or row changes. Approvals decided before T3.4 have no record: `delivery_status` null, reported as
"not known", never as sent. Each method is one short transaction; nothing is
held across a send or an agent run. PostgreSQL: the T3.1 store (schema, seed, protocol methods) passed live
verification on Supabase. T3.5 at commit 751fd51 also passed live on Supabase: schema initialisation (the
`price_history` table on an existing database), the backfill of exactly the three seed history rows, and repeated
seeding (no duplicates). PR #41 then fixed the atomic delivery claim on PostgreSQL, and a later live Supabase
verification passed 32/32 checks: concurrent delivery claims and approval decisions, persistence after reopening,
the atomic `save_settings_and_results` (settings and costing-result updates, stale compare-and-set rejection, row
locking) and transaction rollback (earlier team acceptance results, not re-run for the Assisted WhatsApp release).
Not verified on a live PostgreSQL server: the Assisted WhatsApp channels (`manual_text`, `manual_voice`) and manual
delivery states (`awaiting_manual_send`, `owner_confirmed_sent`); stored as text with no schema change and covered
by the automated store tests on InMemoryStore and SQLite only.

Tests: `api/tests/test_store_contract.py` runs every protocol method on both stores; `api/tests/test_store_flows.py`
runs the app flows (webhook/simulate, agent runs, read-backs, buttons, approvals and send failures, settings,
end-to-end costing) on both; `api/tests/test_store_sql.py` covers SqlStore persistence, concurrency across store
instances and processes, rollback and the database rules. Older tests that inspect InMemoryStore internals stay
InMemory-only.

Rate decisions (Rate and FreightRate): awaiting (`confirmed_by_owner` and `rejected_by_owner` both false), confirmed,
or rejected; both true is invalid (model validator). Only an awaiting rate changes. Rejected rates stay stored for the
record and are never costed. A newer quote replaces an older one only once confirmed, so rejecting it leaves the older
confirmed quote in use under the usual validity rules.
- `rates_for(material, include_unconfirmed=False, include_rejected=False)`, `freight_rates(include_unconfirmed=False,
  include_rejected=False)`: default = confirmed only (what costing uses); the flags add awaiting / rejected rates.
- `get_rate(rate_id) -> Rate | FreightRate | None` (material or freight, any state).
- `decide_rate(rate_id, confirm) -> confirmed | rejected | already_confirmed | already_rejected | conflict | not_found`:
  atomic check-and-set. Repeat = `already_*` (no change), opposite = `conflict` (no change). SqlStore: one
  `UPDATE ... WHERE id=:id AND NOT confirmed_by_owner AND NOT rejected_by_owner` (1 row = won, 0 = re-read to classify).
- Database rule (SqlStore): `CHECK (NOT (confirmed_by_owner AND rejected_by_owner))` on `rates` and `freight_rates`,
  so even a direct database write cannot store both. `add_rate` refuses such a rate (`ValueError`) in both stores,
  also when it was built with `model_construct` (no validator), before taking an id.
- A rate id names one rate: SqlStore refuses a second rate (material or freight) with an id already used
  (`ValueError`); InMemoryStore would keep both, and `get_rate` would return the first.

## 4. Tools (name -> owner -> side effect)
| Tool | Owner | Side effect | Approval |
|---|---|---|---|
| transcribe_voice | Pallavi | none | no |
| extract_quote | Pallavi | none | no |
| extract_enquiry | Pallavi | none | no |
| stage_rate | Tarang (+Nipun normalise) | internal (unconfirmed rate) | no, owner confirms read-back |
| lookup_rates | Tarang | none | no |
| get_party_profile | Tarang | none | no |
| remember_note | Tarang | internal | no |
| create_enquiry | Tarang | internal | no |
| cost_enquiry | Nipun | internal (saves result) | no |
| price_check | Nipun | none | no |
| market_price | Tarang (+Nipun `engine/market.py`) | none (read-only benchmark) | no; not offered on supplier/transporter/buyer messages |
| notify_owner | Tarang | owner message | no (G4, G6) |
| draft_quote | Tarang | external | YES (G3, G5, G7, G8) |
| request_rates | Tarang | external | YES (G3, G7) |

Outbound action tools (T3.2). Each refusal is a tool error; no approval is created.
- Business name: `UNIT_NAME` configuration (one line, at most 80 characters, no control characters). Missing or
  invalid: `draft_quote` and `request_rates` are refused; nothing else is affected. Never a default name.
- Trusted names only. `draft_quote` writes the product as the recipe book names it (`find_recipe`: as written,
  tidied, singular, "MS"/"mild steel" forms; no near-matches); no recipe = refused. `request_rates` writes the
  material as the rate book names it, only if it has at least one OWNER-CONFIRMED rate (case and spacing may
  differ); unconfirmed or rejected rates do not count. Party names come from the party book. Limitation: a material
  with no confirmed rate yet cannot be requested; the owner confirms one rate first.
- `draft_quote`: validity = enquiry date + `valid_days` (default 3, 1-7), refused if already over on the event date;
  a real buyer with a usable number; a price in whole paise and at or above the walk-away (G5), no stale rates (G8).
  `request_rates`: up to 5 unique valid suppliers/transporters; `qty_hint` only "<amount> <unit>" or left out;
  result `data` lists `skipped` (with reason), `duplicates`, `over_limit`.
- G7 inventory (`action_tools.confidential_values`, one list for the draft and the decision): expected cost,
  worst cost, walk-away; every cost line's per-piece value, buffer (as %) and the numbers in its label (supplier
  rates); the floor, suggested and stretch prices; every price point's profit per piece and margin (as %); the
  numbers in reasons, options and warnings. Not secret: the buyer price point's own price.
- Field-aware G7 (`guardrails.check_outbound_fields`). A quote's preview is rendered with exact spans for its
  public fields: the buyer's quantity, the selling price and the validity date. A number is exempt only inside
  such a span at that exact position; every other number is checked, including numbers of 31 or less (small
  profits, costs, percentages; a zero value is ignored). Leak words are checked on the whole text. Malformed spans
  (not matching the text, splitting a number, covering words, overlapping) block. `check_outbound` (no spans) is
  unchanged: strict, and it still ignores numbers of 31 or less.
- At decision time (`POST /approvals/{id}/decide`, approve) a quote is checked on its exact stored preview, and is
  sent only if that preview is exactly what its trusted data renders now (enquiry, buyer, recipe name, `UNIT_NAME`,
  a price at or above the walk-away and the validity date from args) and passes the field-aware check. A preview
  that cannot be verified (older wording, changed data, a below-walk-away price, unreadable args) is refused even if
  no secret is found in it: 422, stored as rejected, "draft the quote again". A quote whose costing result is
  missing is refused the same way. The preview is never regenerated: the stored text is what is sent.
- Expiry: a quote is sent only until its `args.valid_until` (YYYY-MM-DD; valid until today = still valid today;
  the decision date is the server date). Expired, or no readable `valid_until` (e.g. a record from before T3.2) =
  422, the approval is stored as rejected, nothing is sent. Rejecting an expired quote works as usual. Rate
  requests have no expiry. No new status or field: `args` already held `valid_until`.
- Approval args: `send_quote` keeps `{enquiry_id, price_per_piece, valid_until}`; `request_rates` is
  `{material (rate book name), qty_hint (validated quantity or null)}`.

Approval-time checks added in T3.4 (all fail closed; a refusal is 422, the approval is stored as rejected through
`decide_approval`, its delivery record is `refused` with the reason, nothing is sent; a new draft and approval are
needed; the stored preview is never rewritten, repriced or regenerated):
- `send_quote`: expiry (above); the enquiry's saved `EnquiryResult` must exist; `valid_until` must be 1-7 days
  after the enquiry date; G5/G8 on the saved result; then the enquiry is costed again NOW (today's confirmed rates,
  current settings, today's date) through `api.main.recost_enquiries` (the agent's `cost_enquiry` tool, nothing
  written): not costable = refused; G8 (a stale rate that would have been best) and G5 (price below the CURRENT
  walk-away) on that result; G7 field-aware on the exact preview with the confidential values of BOTH results. The
  saved result is the latest saved costing, NOT an immutable snapshot from drafting time: a settings change re-costs
  and replaces it (T3.5). Only the approval's preview and args are fixed at drafting.
- Unsupported actions: only `send_quote` and `request_rates` are created by a tool (`agent/tools/action_tools.py`).
  Any other action allowed by the model (`send_message`, `award_order`) has no verifier and is refused the same way
  (422, rejected, `refused`); it never reaches `send_text`.
- `request_rates`: the recipient is a supplier/transporter with a usable number; args are exactly
  `{material, qty_hint}`; the material still has an owner-confirmed rate and is written as the rate book names it;
  `qty_hint` is a valid quantity or null; the preview is exactly the fixed template rendered from those, the party's
  name and the current `UNIT_NAME`; G7 word check. Older or hand-made requests are refused.
- Race windows (not closed): settings, rates or `UNIT_NAME` changing between these checks and the send; the send is
  not inside a transaction (none is held across the network call).

Delivery record and run status (T3.4):
- After an approve, the winner records `not_attempted` (no recipient on file) or claims `sending` BEFORE the one
  send attempt, then records `dry_run`, `accepted` (with WhatsApp's message id; not proof of delivery), `failed` or
  `unknown` (with a short sanitised reason: no body, phone, token or URL). A crash during the send leaves `sending`:
  "may have been sent", never "nothing sent". Nothing is ever resent automatically.
- A run in `waiting_approval` is settled once every approval of it is resolved: not pending, and no approved one
  still `sending` or without a record (the moment between the decision and the send claim). Then `error` if any
  approved message is not `accepted`/`dry_run` (failed, unknown, `not_attempted`), else `blocked` if a check
  refused one, else `done` (including owner rejections). Each decision settles after recording its own outcome, so
  the last one to finish settles the run. A refusal is written in two steps (rejected, then `refused`), so a later
  settlement may raise the status (done -> blocked -> error) but never lowers it. Steps are unchanged; the
  `approval_decided` event still runs and its failure never undoes the decision or causes a send.
- Limitations: settlement is serialised by one in-process lock (enough for the single-process demo); two API
  processes on one database can still interleave a read-and-save. A crash during a send leaves `sending`, and a
  crash between the decision and the send claim leaves an approved approval with no record: the run then stays
  `waiting_approval` (honest: the outcome is unknown); there is no automatic recovery or retry.

Manual outbound mode (Assisted WhatsApp batch 2, approved by Nipun; `api/manual.py`):
- `WHATSAPP_OUTBOUND_MODE`: `cloud` (unset/empty = default; unchanged: dry run unless `WHATSAPP_DRY_RUN=0`, then the
  Cloud API) or `manual`. Any other value (case and spaces count) is invalid and fails closed: no send of any kind,
  approve answers 503 (still pending; reject works), the manual routes and `/simulate` answer 404, CORS as manual.
  `ASSISTED_ENABLED` and this mode never turn each other on.
- Manual: the app never sends. `whatsapp._send` refuses every message before any network use whatever
  `WHATSAPP_DRY_RUN` says (recorded `failed`, "automatic WhatsApp sending is off"); after each run the owner's news is
  recorded `skipped` (no body) and read on the dashboard: `GET /owner/outbox`, `GET /rates`, `GET /approvals`. No
  owner WhatsApp number is needed. Every `/simulate` route answers 404. CORS allows only `http://127.0.0.1:3000` and
  `http://localhost:3000` (cloud mode: any origin, unchanged).
- Local request boundary (manual and invalid mode, every route, before any handler; cloud mode unchanged): **403**
  `{"detail": ...}` and nothing changed unless the `Host` is `127.0.0.1` or `localhost` (any port) and the `Origin` is
  absent (a local tool such as curl) or exactly one of the two dashboard origins. `Origin: null` is refused. A
  dashboard preflight still works; a preflight from elsewhere gets 403. Defence in depth against other websites
  and DNS rebinding in the owner's browser, NOT authentication: anything able to reach the port without a browser
  passes.
- Recipients: `MANUAL_WHATSAPP_CONTACTS` = `party_id=digits,...` (8-15 digits, no "+"; `.env` only, never committed):
  consenting demo/test contacts for existing suppliers, transporters and buyers. `Party.phone` and seed numbers are
  never used for a link. Read once per server process and then fixed. Invalid (malformed entry, duplicate party or
  number, unknown party, owner or other non-recipient type, the owner's own number, any made-up number of the demo
  seed `engine/seed/steel_brackets.json`, for whichever party): every manual approve and link answers 503, naming
  parties, never numbers. The seed-number rule applies to this register only, not to party phones. Passing does not
  prove who owns a number or that they agreed; whoever configures it is responsible. Not production contact
  management.
- Approve (`/decide`, or a WhatsApp `approve:` button): no registered contact for the recipient = 422, the approval
  stays pending, nothing recorded. Then every existing check (section 4) unchanged; then the atomic decision; then the
  record `awaiting_manual_send`; the registered number is bound to the approval for this server process. `sent` =
  `{"manual": true, "delivery_status": "awaiting_manual_send"}`. The agent's `approval_decided` text says the app sent
  nothing and that it is not known whether the owner has.
- Link: only for an approved approval with `awaiting_manual_send`, whose bound contact still equals the register (an
  approval from an earlier server process has no binding: 409, draft and approve it again; nothing recorded). Every
  request repeats the approval-time checks on the stored record (expiry, re-cost now, G5, G7, G8; the rate-request
  template, recipient and `UNIT_NAME`). A failure records `refused` (no link ever again for it; a link given earlier
  may already have been used) and answers 422. The URL is
  `https://wa.me/<registered digits>?text=<stored preview_text, UTF-8 percent-encoded, nothing left unencoded>`;
  never logged or put in a trace. Link requests, refusals and owner confirmations are serialised in-process and the
  approval is read again before a link is returned. Asking for a link never changes the record or proves anything
  was sent or that WhatsApp opened.
- Run settlement: `awaiting_manual_send` and `owner_confirmed_sent` count as done (not an error); an approved message
  whose link was refused makes the run `blocked`. Outcome lines: "approved; the app sent nothing: send it yourself on
  WhatsApp", "approved; you marked it as sent on WhatsApp (your confirmation, not verified by the app)".
- `GET /quotes`: a manual quote stays `approved` (`sent` only ever means the Cloud API accepted it); see
  `delivery_status`.
- Limits: the register binding and the serialisation are process-local (one worker, as the launcher runs); a restart
  needs a new approval for a link. Local only: links hold real numbers and quotes; the flag, CORS, the request
  boundary and the 127.0.0.1 binding are not authentication; never expose manual mode (no public tunnel).
- Dashboard (Batch 3, Tarang, after Priyanshu's handover): the mode comes from `GET /capabilities` only (never from a
  failed `/simulate` call; unknown = mode-dependent actions off). Manual mode: an "Assisted WhatsApp" label; an
  "Import & instruct" page (`POST /assisted/import`, `POST /owner/instruction`, a UUID per submission kept with its
  exact payload for a retry); "Approve & open WhatsApp" (decide once, then the link once; a failed link or a blocked
  tab never repeats the approval); a "Waiting for you to send on WhatsApp" list with "Open WhatsApp" and a confirmed
  "I've sent it"; the Simulate box hidden; the owner panel shown as dashboard "Agent notes". Labels:
  `awaiting_manual_send` "Approved — awaiting manual send", `owner_confirmed_sent` "Sent — owner confirmed, not
  independently verified", approved + `refused` "Link blocked by a safety check". Only a canonical
  `https://wa.me/<digits>?text=...` URL from the API is opened, and only for the attempt it was asked for: it is
  never kept in state, storage or a rendered link. Every later "Open WhatsApp" (reopen, popup fallback) POSTs the link
  route again, so the server re-checks it each time; offered only in known manual mode while the record is
  `awaiting_manual_send`. Mock data (`NEXT_PUBLIC_USE_MOCKS=1`) never opens a tab or WhatsApp: its link route answers
  a non-navigable placeholder and the screen says "mock: opens nothing".
- Owner instructions (batch 3, approved by Nipun; `api/assisted.py`): `POST /owner/instruction` runs one
  `owner_message` event exactly like the owner's own WhatsApp message (`whatsapp.run_inbound`, owner=True; raw input
  channel `dashboard`). The owner is the server's: the owner party of `OWNER_PHONE` if the party book has one, else
  none; the request can name no party, phone or role (extra fields 422). The owner's G1 tools and every guardrail are
  unchanged (G5 walk-away, G7 exact text and leaks, G13, G14, G15); an instruction approves nothing: anything to a
  supplier, transporter or buyer is still an `ApprovalRequest` decided separately. `/assisted/import` still refuses
  the owner as a sender, so it can never start an `owner_message`. Idempotency as `/assisted/import` in its own
  request_id namespace (process-local; lost on restart).
- Voice-note imports (batch 4, approved by Nipun; STT and `is_written` change approved by Pallavi): see
  `POST /assisted/import-audio` below. Transcription is always the real provider (`agent.stt.transcribe_groq`,
  language `hi` and the Hinglish prompt, as configured); never the fake canned transcripts, never a fallback. No
  agent run and nothing stored after a failed, empty or over-long transcription. The audio stays in memory for the
  request only (no temp file, no storage, no log; only its SHA-256 in the idempotency table); the transcript is
  stored as the `RawInput` text and so appears in Agent activity like a typed message. Dashboard: a Text / Voice
  note switch on Import, only when `audio_import` is true (never in mock mode); it shows the file name and size,
  the transcript ("what was heard"), and says the audio goes to Groq, the transcript to the agent, the source is
  owner-imported and unverified, and transcription can be wrong (prices, quantities, steel terms): check rates
  before confirming. A pending retry keeps the exact File object, sender and id in page memory only.

## 5. REST API - `api/main.py` (Tarang) used by `web/` (Priyanshu)
| Method + path | Returns | Ready |
|---|---|---|
| GET /health | {ok, time} | Day 1 |
| GET /rates?material=&include_unconfirmed=&include_rejected= | Rate[] (incl. `rejected_by_owner`) + `party_name`, `landed_per_kg` (the EFFECTIVE costing rate: GST in only when not claimable), `gst_per_kg`, `gross_landed_per_kg` (always incl. GST when the % is known), `freight_per_kg_applied`, `reliability`, `stale` (T2.4). `include_rejected` defaults to false. No/blank `material` = every stored material (it never defaults to one material) | Day 1 (seed); GST fields added with the live-MVP fixes |
| GET /freight-rates?include_unconfirmed=&include_rejected= | FreightRate[] (transporter quotations) + `party_name`, `reliability`, `stale`, `additional_charges`, `total_trip_cost` (engine.freight.all_in_trip) and `per_kg_at_capacity` (comparison only: trip cost ÷ capacity, not a shipment cost) | Live-MVP fixes: confirmed/rejected through the same authorized endpoints as material rates (`POST /rates/{id}/confirm|reject`, hosted `/hosted/rates/{id}/...`) |
| POST /rates/{id}/gst-treatment {gst_claimable} (hosted: POST /hosted/rates/{id}/gst-treatment) | The owner's explicit GST-recoverability correction for ONE material rate; returns the previous value. 404 unknown/freight, 409 rejected. Historical values are never changed silently; already-saved enquiry results are not rewritten (recost to apply). Hosted `POST /hosted/rates/{id}/confirm` additionally REQUIRES `{gst_claimable}` when confirming a new material rate (422 without it, written atomically with the confirmation; freight confirmations must not carry it) | Live-MVP fixes |
| draft_quote stale-costing guard | Before drafting, the enquiry is re-costed dry with today's rates/GST treatments/settings (agent cost tool, no LLM); the fresh result is persisted and the price must clear BOTH the stored and fresh walk-away/stale checks (G5/G8) and both confidential inventories (G7). A GST correction after costing therefore cannot let a quote proceed on outdated numbers | Gap-review fixes |
| costing result and price reads | Re-cost deterministically on each read with current rates, GST treatment, recipe, workshop route and settings. The read does not persist a result. If current inputs are missing or a potentially best rate is stale, result/price return 409 so old profitability lights are not displayed; costing-diagnosis explains what is needed. The agent price-check tool refreshes through its existing cost tool, without an LLM call | Current work |
| GET /enquiries/{id}/costing-diagnosis | {state: costed\|costable\|missing, missing: [engine fields], message}: why an enquiry has no result. Read-only dry cost, saves nothing. 404 unknown | Live-MVP fixes |
| POST /enquiries/{id}/recost {outbound_freight_per_piece?, freight_payer?, buyer_price?, place?, product?, qty?} | Recalculates ONE existing enquiry in place (upsert by id, never a duplicate) through the agent's cost_enquiry tool and persists the result. 422 with the still-missing fields when not yet costable; supplied details are kept on the enquiry | Live-MVP fixes |
| POST /rates/{id}/confirm | {ok}; 200 also when already confirmed, 409 if rejected, 404 unknown | Day 2 |
| POST /rates/{id}/reject | {ok}; 200 also when already rejected, 409 if confirmed, 404 unknown. A new rejection starts one agent run that asks the owner what was wrong | T2.2 |
| GET /parties | Party[] (no phone) | Day 1 |
| POST /enquiries {buyer_id, product, qty, place, freight_payer, outbound_freight_per_piece, buyer_price} | {enquiry_id, run_id}. Stores the enquiry once and starts one `enquiry_created` agent run on it (that run cannot create another enquiry). Nothing is defaulted: `product`, `qty` (> 0), `place`, `freight_payer` ("seller"/"buyer") are required; `buyer_id` and `buyer_price` (> 0) may be null. `outbound_freight_per_piece` (Rs per piece, >= 0) is optional and only allowed when `freight_payer` is "seller" (422 with "buyer"); when we pay freight and it is left out, costing returns Missing and the agent asks the owner. 422 when invalid, or `buyer_id` is not a buyer in the party book; nothing is stored then | Day 2; T3.3 |
| GET /enquiries/{id}/result | EnquiryResult from the store, for that enquiry only. **404** unknown enquiry; **409** `{detail}` the enquiry exists but has no result (not costed yet, or the engine is waiting for missing data from the owner). Never a mock | T3.3 real |
| GET /enquiries/{id}/price?p= | PricePoint = `engine.price_check` on the stored result. `p` must be a finite number > 0 (else 422); 404/409 as for /result. Read-only: a red price is reported, never drafted or sent | T3.3 |
| GET /enquiries | Enquiry[] stored, newest first (`created_at`; ties: the later stored first); `[]` when none | T3.3 |
| GET /alerts?material= | Alert[] ordered by (`created_at`, `id`); `[]` when there are none; never mocked, no market call. `material` optional (case-insensitive); without it every stored material. `stale_rate` (id `stale_rate:<rate id>`, `created_at` = the day after `valid_until`): each owner-confirmed, not rejected rate whose `valid_until` is before today, plus confirmed freight rates when no `material` is given. `price_move` (id `price_move:<material>:<YYYY-MM>`, `created_at` = the first day of the next month): `engine.cost.price_moves` on the stored `price_history`, when the month-on-month change is at or above `price_move_threshold_pct`, up or down; the message names both averages and the data's source. Limitation: the seed history has three months of MS angle only (moves +1.69%, -0.64%, so none at the 5% default) and there is no way to add history yet | T3.5 |
| GET /approvals?status=pending | ApprovalRequest[] oldest first, each with its read-only `delivery_status` (`not_attempted`, `sending`, `dry_run`, `accepted`, `failed`, `unknown`, `refused`, or null = no record), `delivery_message_id`, `delivery_error`, `delivery_updated_at` | Day 2; T3.4 |
| GET /quotes | Quote[] oldest first, derived from `send_quote` approvals and their delivery records (no separate store), each plus `delivery_status`, `delivery_message_id`, `delivery_error`. `id` = `approval_id`. `status`: `pending_approval` (`expired` once `valid_until` has passed), `rejected` (owner or a check), `sent` ONLY when WhatsApp accepted it, otherwise `approved` (dry run = simulated, failed, unknown or no record: see `delivery_status`). Approvals that cannot be read as a quote are left out | T3.4 |
| POST /approvals/{id}/decide {approved, note} | {ok, status, sent}; `sent` = `{dry_run: true}`, `{status: "sent", message_id}` (WhatsApp accepted it; not proof of delivery) or null (rejected / no recipient). 409 not pending (or another decision won first: only the winner can send), 422 a refused message (G3/G5/G7/G8, expired or no readable validity, not costable today, an unverifiable quote or rate request; checked on the stored record before the approval is claimed, see section 4; the approval is stored as rejected; if another decision won meanwhile it is a 409 and that decision stands), **502** `{detail: string}` when the approved message failed or its outcome is unknown: the approval stays approved and nothing is resent automatically; the detail says whether it was not sent or may already have been delivered (check before resending by hand) | Day 2 |
| POST /approvals/{id}/decide, manual mode (Assisted B2) | As above, but nothing is sent: `sent` = `{"manual": true, "delivery_status": "awaiting_manual_send"}`. Also **422** no registered contact for the recipient (still pending, nothing recorded) and **503** misconfigured contacts or an invalid `WHATSAPP_OUTBOUND_MODE` (still pending). Never 502 (no send) | Assisted B2 |
| POST /approvals/{id}/whatsapp-link (no body) | Manual mode only (else 404). 200 `{approval_id, url, recipient: {party_id, name, phone_masked}, delivery_status: "awaiting_manual_send"}` with `Cache-Control: no-store`; `url` = `https://wa.me/<digits>?text=<encoded approved text>`. May be repeated (same link; nothing changes). **404** unknown approval; **409** pending, rejected, refused, already marked sent, approved in another mode, or approved in an earlier server session (draft and approve again); **422** no registered contact, or the re-check failed (recorded `refused`: no link again); **503** misconfigured contacts. POST because a failed re-check writes `refused`. In manual mode every route (these three included) answers **403** to a foreign Host or Origin (section 4, local request boundary) | Assisted B2 |
| POST /approvals/{id}/manual-sent (no body) | Manual mode only (else 404). The owner says they sent it on WhatsApp: 200 `{ok: true, approval_id, delivery_status: "owner_confirmed_sent"}` (their statement, not verified). **404** unknown approval; **409** not `awaiting_manual_send` (pending, rejected, refused, already marked) | Assisted B2 |
| GET /runs | AgentRun[] newest first | Day 2 |
| GET /runs/{id}/steps | AgentStep[] | Day 2 |
| GET /owner/outbox | string[] (messages the agent sent the owner) | Day 2 |
| GET/PUT /settings | Settings with `owner_phone` masked (last 4 digits, "" if none). PUT never changes `owner_phone`: the configured owner number (`OWNER_PHONE`) is kept, so sending the masked GET body back is safe. PUT saves through `save_settings` (SqlStore: survives a restart). PUT takes all fields or only the ones to change; the merged settings are validated as a whole by `Settings` (engine rules, 0 allowed where the rule allows it) and saved only if valid: else 422 with a readable `detail` string and nothing changes. Unknown keys = 422. New optional field `price_move_threshold_pct` (a fraction: 0.05 = 5%, default 0.05, above 0 and at most 1; a prototype policy, not an industry standard; not used in costing); a body without it keeps the stored value. When a costing setting changes (`floor_pct`, `cushion_pct`, `target_pct`, `stretch_pct`, `buffer_volatile`, `buffer_verbal_freight`, `draft_wastage`; not `cost_of_money`, which the engine does not use, nor the threshold), every enquiry that has a result is re-costed with the new settings and today's rate book through the agent's `cost_enquiry` tool (no LLM, approval, message or new enquiry; uncosted enquiries stay uncosted), and the settings and new results are saved together (`save_settings_and_results`). **422** "Settings not changed" naming each enquiry that could not be re-costed and why: nothing is saved. **409** when the settings were changed by another update meanwhile: nothing is saved; reload and save again. Pending approvals are never changed: their price is re-checked against the current floor and stale rates at approval time in T3.4 | Day 3; T3.5 |
| GET /market?symbol= | {symbol, rate, unit, currency, as_of, rs_per_kg or null, note; when converted also inr_per_<currency>, fx_source} (503 if not configured) | Day 2 |
| POST /simulate/message {from_phone, text?, media_id?} | {raw_input_id, run_id, status}. The webhook's own path (`handle_inbound` -> `process_event`) with the configured LLM; a voice `media_id` gets a fake transcript only when `STT_PROVIDER=fake`. 404 unless simulation is enabled (below) | Day 2; T4.1 |
| POST /simulate/button {from_phone, button_id} | The WhatsApp button handler (`whatsapp.handle_button`): `button_id` is `confirm_rate:<id>`, `reject_rate:<id>`, `approve:<id>` or `reject:<id>`. 200: `{ok, button, outcome}` for a rate (`confirmed`, `rejected`, `already_confirmed`, `already_rejected`), `{ok, button, status, sent}` for an approval (as /decide; `decided_by` = `owner_whatsapp`). 403 not the owner (`OWNER_PHONE`), 422 unsupported button id or a refused message, 404 unknown rate, 409 rate conflict or approval not pending, 502 approved but not sent (the owner is also told by text, once). 404 unless simulation is enabled | T4.1 |
| GET /simulate/outbox | `[{seq, at, to (masked), kind: "text"/"buttons", body, buttons: [{id, title}]}]`, dry-run sends only, oldest first, at most 200 | T2.2 |
| GET/POST /webhook/whatsapp | Meta webhook | Day 1-2 |
| POST /assisted/import {party_id, text, request_id} | {raw_input_id, run_id, status, replayed}. Assisted WhatsApp: the owner pastes a same-day written message and picks its sender. `party_id` 1-64 of `[A-Za-z0-9_-]`; `text` 1-4096 characters, not only whitespace, stored exactly as pasted; `request_id` a UUID (8-4-4-4-12 hex, case-insensitive) chosen per submission; unknown keys = 422. The sender must be a supplier, transporter or buyer in the party book (404 unknown party; 422 any other type, or a party whose phone is `OWNER_PHONE`): it is always an `inbound_message` from that party (its G1 tools, G10, G15), never an `owner_message`. Saved as a `RawInput` with channel `manual_text`, `received_at` = import time (no original WhatsApp time is claimed), then the same path as a WhatsApp message (`whatsapp.run_inbound` -> `process_event`). 503 agent not available: nothing stored or claimed, the same `request_id` may be retried. Idempotency (process-local, at most 1000 ids, lost on restart, one worker): same id and content again = the first answer with `replayed: true` and no new run; 409 while it is still processing, if it failed after it was accepted (it may already have had effects: check Agent activity, rates, enquiries and approvals before importing again; never retried automatically), or if the id was used for another sender or text; 503 when every remembered id is still processing (nothing stored); the oldest finished id is forgotten first, one in progress never. 500 a failure after it was accepted (same detail as that 409). 404 unless `ASSISTED_ENABLED=1` AND dry run (also for well-formed JSON with invalid fields; a body that is not valid JSON may be answered 422 first; nothing is stored or claimed either way). Not authentication: local only | Assisted B1 |
| GET /capabilities | 200 `{outbound_mode: "cloud"/"manual"/"invalid", assisted_import, owner_instructions, simulation, dry_run, audio_import}` (booleans), `Cache-Control: no-store`, read per request. Each flag is the predicate that gates its route (`assisted.assisted_enabled`, `assisted.owner_instructions_enabled`, `main.simulation_enabled`, `whatsapp.is_dry_run`, `assisted.audio_import_enabled`), so it cannot disagree with them. `audio_import` (batch 4) = assisted mode AND `STT_PROVIDER=groq` AND a non-empty `STT_API_KEY`: configured, not verified (no provider request is made to answer it). Switches only: never numbers, contacts, owner phone or keys. In manual mode it is behind the local request boundary like every route. The dashboard treats a failed read as "mode unknown" | Assisted B3 |
| POST /owner/instruction {text, request_id} | {raw_input_id, run_id, status, replayed}. The owner's own instruction typed in the dashboard (e.g. ask for rates, draft a quote at a price): one `owner_message` run, raw input channel `dashboard`, text stored exactly. Only these two fields (unknown keys, e.g. a party, phone or role = 422); `text` and `request_id` as /assisted/import. The owner identity is the server's own (see section 4). Same idempotency, 409/500/503 rules and wording kind as /assisted/import, in a separate request_id namespace. 404 unless `WHATSAPP_OUTBOUND_MODE=manual` AND `ASSISTED_ENABLED=1` AND dry run. Not authentication: local only | Assisted B3 |
| POST /assisted/import-audio?party_id=&request_id= (body: the audio file's raw bytes) | {raw_input_id, run_id, status, replayed, transcript}. A same-day WhatsApp voice note the owner saved and uploaded, naming its sender. No multipart: the body is the file; `Content-Type` and any file name are ignored. `party_id` and `request_id` as /assisted/import (422 when invalid); same sender rules (404 unknown party, 422 any other type or the owner's phone: always an `inbound_message`, never an `owner_message`). Audio: at most 16 MiB (`AUDIO_MAX_BYTES` = WhatsApp's limit), enforced while streaming whatever `Content-Length` says (**413**); empty = **422**; the format comes from the first bytes: Ogg (`.opus`/`.ogg` voice notes), MP4/M4A, MP3, WAV, WebM (`AUDIO_FORMATS`), else **415** (e.g. AMR, raw AAC, FLAC, anything else). A signature is not proof of decodable audio. The provider gets the bytes as `voice.<ogg/m4a/mp3/wav/webm>` (server-made name). Then: replay check, 503 agent not available (nothing claimed), claim the id, transcribe. **502** speech-to-text failed or timed out (generic detail; no provider body or key), **422** no speech transcribed or transcript over 4096 characters: in these cases nothing is stored, no run starts and the id is released (the same request may be retried). Then one run as /assisted/import with channel `manual_voice`. Idempotency in its own namespace, bound to the sender and the SHA-256 of the audio (never the file name): same id and content = the first answer (transcript included) with `replayed: true`, no new transcription or run; 409 still processing, conflict, or failed after transcription (may have had effects; never retried); 500 a failure after transcription. A run that ends `error`/`budget_exceeded` is a 200 with that `status` (remembered as the answer), not success. 404 unless `audio_import` (above). Transcription and the run happen in a worker thread (polling keeps answering). Not authentication: local only | Assisted B4 |

Simulation gate (every `/simulate` route): 404 unless `SIMULATE_ENABLED=1` AND dry run (`WHATSAPP_DRY_RUN` not "0")
AND `WHATSAPP_OUTBOUND_MODE` is cloud (Assisted B2: never in manual or an invalid mode).
Simulated transport, real workflow: same handlers, checks, decisions and stores. Local and demo use only: the flags
are not authentication and the API has no login, so it must not be exposed publicly.

## 6. WhatsApp button ids (deterministic, no LLM, owner only)
`confirm_rate:<rate_id>`, `reject_rate:<rate_id>`, `approve:<approval_id>`, `reject:<approval_id>`. Each rate read-back has
Confirm (`confirm_rate:`) and Wrong (`reject_rate:`) for that exact rate; both use `decide_rate`. A new rejection, once
stored, sends the agent one `owner_message` event (rate id, party, material or route; no figures). A failed or uncertain
send after a WhatsApp Approve gets one plain owner message with the same explanation as the 502.

Owner identity: `owner_phone` comes from `OWNER_PHONE` at start-up and is used in full only inside the API (owner-only
buttons, owner notifications). The API is local-only; none of this is authentication.
