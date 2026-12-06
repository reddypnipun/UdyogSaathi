# Contracts (change only with a team heads-up and a `contract` PR)

## 1. Data models - `shared/models.py`
Parties/inputs: `Party`, `RawInput`. LLM output: `QuoteDraft`, `EnquiryDraft`. Engine: `Rate`, `FreightRate`, `Recipe`,
`Settings`, `Enquiry`, `CostLine`, `PricePoint`, `EnquiryResult`, `Missing`. Business: `Quote`, `Delivery`, `Alert`.
Agent: `AgentEvent`, `EventKind`, `AgentRun`, `AgentStep`, `StepType`, `ApprovalRequest`, `MemoryNote`, `ToolResult`.
Money/weight: `Decimal`, serialised as strings in JSON.

## 2. Engine API - `engine/__init__.py` (Nipun)
```
normalise(draft: QuoteDraft, quoted_on: date, party: Party, kg_per_piece=None) -> Rate | FreightRate | Missing
cost_enquiry(enquiry, rates, freight_rates, recipe, settings, today) -> EnquiryResult | Missing
price_check(result: EnquiryResult, price: Decimal, settings) -> PricePoint
is_price_allowed(result, price) -> bool
```
Formulas:
```
freight_per_kg = (trip + loading + unloading + waiting) / actual_load_kg
landed_per_kg  = rate_ex_gst + freight_per_kg (ex_works only) + loading_per_kg + terms(=0) (+GST if not claimable)
best_landed: over each supplier's LATEST rate only (a newer quote replaces the older one), stale rates skipped
C = kg_per_piece * best_landed + conversion + outbound_freight_per_piece
W = material*(1+buf_mat) + freight*(1+buf_freight) + conversion + outbound   buf_mat = 3% unless firm & written
floor = W/(1-floor_pct) = walk-away;  suggested = W/(1-target_pct);  stretch = W/(1-stretch_pct)
green: W <= p*(1-floor-cushion)   amber: W <= p*(1-floor)   red: otherwise
Worked example: p=120, floor 15%, cushion 2 -> green up to W=99.60, amber to 102.00, red above.
```

## 3. Agent store - `agent/store.py` (Tarang implements SqlStore)
`AgentStore` protocol: parties, raw inputs, rates, freight, recipes, settings, enquiries, results, notes, runs, steps,
approvals, `outbox_owner`, `new_id`. `InMemoryStore` is the reference implementation and the test double.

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
| request_rates | Tarang | external | YES (G3) |

## 5. REST API - `api/main.py` (Tarang) used by `web/` (Priyanshu)
| Method + path | Returns | Ready |
|---|---|---|
| GET /health | {ok, time} | Day 1 |
| GET /rates?material=&include_unconfirmed= | Rate[] + `party_name`, `landed_per_kg` (engine, null if Missing), `reliability`, `stale` (T2.4) | Day 1 (seed) |
| POST /rates/{id}/confirm | {ok} | Day 2 |
| GET /parties | Party[] (no phone) | Day 1 |
| POST /enquiries {buyer_id, product, qty, place, freight_payer, buyer_price} | {enquiry_id, run_id} | Day 2 |
| GET /enquiries/{id}/result | EnquiryResult (mock until Day 3) | Day 1 mock / Day 3 real |
| GET /enquiries/{id}/price?p= | PricePoint | Day 3 |
| GET /approvals?status=pending | ApprovalRequest[] | Day 2 |
| POST /approvals/{id}/decide {approved, note} | {ok, status, sent} | Day 2 |
| GET /runs | AgentRun[] newest first | Day 2 |
| GET /runs/{id}/steps | AgentStep[] | Day 2 |
| GET /owner/outbox | string[] (messages the agent sent the owner) | Day 2 |
| GET/PUT /settings | Settings | Day 3 |
| GET /market?symbol= | {symbol, rate, unit, currency, as_of, rs_per_kg or null, note; when converted also inr_per_<currency>, fx_source} (503 if not configured) | Day 2 |
| POST /simulate/message {from_phone, text?, media_id?} | {raw_input_id, run_id, status} | Day 2 |
| GET/POST /webhook/whatsapp | Meta webhook | Day 1-2 |

## 6. WhatsApp button ids (deterministic, no LLM, owner only)
`confirm_rate:<rate_id>`, `approve:<approval_id>`, `reject:<approval_id>`.
