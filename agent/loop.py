"""The agent loop. OWNER: Pallavi.

run_agent(event) is the ONLY entry point. The API calls it for every AgentEvent
(WhatsApp message, dashboard enquiry, approval decision, schedule tick).

    event -> memory.build_context -> [LLM turn -> guardrails -> tools -> results]* -> final
                                                     |
                                   external action => ApprovalRequest (run ends: waiting_approval)

The LLM decides WHICH tool to call. Code decides WHETHER it may (guardrails) and
computes every number (engine). A human approves every external action.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from agent import guardrails
from agent.enquiry_resolution import allowed_enquiry_ids, leaked_ids
from agent.memory import build_context, owner_resolution
from agent.owner_price import OwnerPrice, owner_price_instruction
from agent.registry import ToolContext, ToolRegistry
from agent.store import now
from shared.models import AgentEvent, AgentRun, AgentStep, EventKind, StepType, ToolResult

SYSTEM_PROMPT = (Path(__file__).parent / "prompts" / "system.md").read_text(encoding="utf-8")


def _collect_numbers(obj, out: set) -> None:
    """Remember every number a tool returned, for guardrail G6."""
    from decimal import Decimal
    if isinstance(obj, dict):
        for v in obj.values():
            _collect_numbers(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _collect_numbers(v, out)
    elif isinstance(obj, (int, float, Decimal)) and not isinstance(obj, bool):
        out.add(Decimal(str(obj)).normalize())
    elif isinstance(obj, str):
        out |= guardrails.numbers_in(obj)


def _norm(v):
    """Compare drafts by value: 9000 == 9000.0 == "9000", list order ignored."""
    from decimal import Decimal, InvalidOperation
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, (int, float, Decimal, str)):
        try:
            return Decimal(str(v)).normalize()
        except InvalidOperation:
            return v
    if isinstance(v, list):
        return sorted((_norm(x) for x in v), key=str)
    return v


def _same_draft(a: dict, b) -> bool:
    if not isinstance(b, dict):
        return False
    return all(_norm(a.get(k)) == _norm(b.get(k)) for k in set(a) | set(b))


def check_staged_draft(name: str, args: dict, extracted: list[dict]) -> guardrails.Block | None:
    """stage_rate may only file a draft that extract_quote returned in this run, unchanged (law 1: the model
    never writes rate fields itself). Found live: extract_quote hit a 429, and the model built its own draft
    from the message and passed it to stage_rate."""
    if name != "stage_rate":
        return None
    if any(_same_draft(d, args.get("draft")) for d in extracted):
        return None
    return guardrails.Block("G12", "stage only the draft extract_quote returned in this run, unchanged; "
                                   "if extract_quote failed, tell the owner instead")


APPROX_WORDS = {"approx", "approx.", "approximately", "around", "about", "lagbhag", "aaspaas", "takriban",
                "takreeban", "taqreeban", "लगभग", "आसपास", "तकरीबन"}
# Words skipped when looking next to the rate number: currency, unit and particles ("approx Rs 84", "84 rupaye ke aas
# paas"). The approx word must then be the very next word on either side.
FILLER_WORDS = {"rs", "rs.", "₹", "inr", "rupaye", "rupay", "rupees", "rupee", "rupiya", "ke", "ka", "ki", "kilo",
                "kg", "per", "/kg", "रुपये", "रुपया", "के", "का", "किलो"}
# Steel product names, synonyms on one name: "MS sheet (chadar)" is one material, "angle aur flat" is two.
MATERIAL_NAMES = {"angle": "angle", "channel": "channel", "flat": "flat", "patti": "flat", "plate": "plate",
                  "sheet": "sheet", "chadar": "sheet", "sariya": "rebar", "rebar": "rebar", "tmt": "rebar",
                  "pipe": "pipe", "tube": "pipe", "beam": "beam", "girder": "beam", "joist": "beam",
                  "coil": "coil", "wire": "wire"}
_TOKEN = re.compile(r"\d+(?:\.\d+)?|[^\W\d_]+\.?|₹", re.UNICODE)


def _tokens(text: str) -> list[str]:
    t = (text or "").lower().replace(",", "")
    t = re.sub(r"\b(aas)\s+(paas)\b", r"\1\2", t)  # "aas paas" -> "aaspaas"
    t = re.sub(r"\b(lag)\s+(bhag)\b", r"\1\2", t)
    t = t.replace("आस पास", "आसपास")
    return _TOKEN.findall(t)


def _rate_is_approx(rate, sources: tuple) -> bool:
    """An approximation word right next to the rate as written (currency, unit and particle words skipped): "approx 84", "lagbhag 62",
    "84 ke aas paas". The draft's rate is the anchor; its whole-rupee part also matches ("84 rupaye 20 paise").
    "delivery around Friday" is not about the rate. A rate written only in words ("लगभग चौरासी") has no number to
    anchor on: the prompt rule (confidence_notes) covers it."""
    from decimal import Decimal, InvalidOperation
    try:
        r = Decimal(str(rate))
    except (InvalidOperation, ValueError):
        return False
    anchors = {r.normalize(), r.to_integral_value()}
    for src in sources:
        toks = [w for w in _tokens(src) if w not in FILLER_WORDS]
        for i, tok in enumerate(toks):
            try:
                if Decimal(tok).normalize() not in anchors:
                    continue
            except InvalidOperation:
                continue
            near = toks[max(0, i - 1):i] + toks[i + 1:i + 2]
            if any(w.rstrip(".") in APPROX_WORDS or w in APPROX_WORDS for w in near):
                return True
    return False


def _material_count(material: str) -> int:
    words = re.findall(r"[^\W\d_]+", material.lower())
    return len({MATERIAL_NAMES[w] for w in words if w in MATERIAL_NAMES})


def check_stage_certainty(name: str, args: dict, sources: tuple) -> guardrails.Block | None:
    """G11 backstop for a supplier rate (red-team P4.1), after the prompt rules in extract_quote.md:
      - the extract model was unsure (confidence_notes on a supplier draft: noisy audio, a heard-as-84-or-94 rate);
      - the material names two different known materials ("MS angle, MS flat"): one rate must never stand for two
        ("MS angle, IS 2062" is one material with its grade);
      - the message calls the rate itself approximate ("approx 84", "lagbhag 62"; not "delivery around Friday").
    Each would be staged as a plain rate and read back like a firm one, so it is refused and the model asks the
    owner instead. Transporter drafts are not checked here: their combined loading charge legitimately has a note."""
    if name != "stage_rate":
        return None
    d = args.get("draft")
    if not isinstance(d, dict) or d.get("party_kind") != "supplier":
        return None
    if (d.get("confidence_notes") or "").strip():
        return guardrails.Block("G11", f"the rate was not read clearly ({str(d['confidence_notes'])[:120]}); "
                                       "do not stage it: tell the owner what was heard and ask for the rate")
    if isinstance(d.get("material"), str) and _material_count(d["material"]) > 1:
        return guardrails.Block("G11", "one rate cannot be filed for several materials; tell the owner which "
                                       "materials were quoted and ask for each rate separately")
    if d.get("rate") is not None and _rate_is_approx(d["rate"], sources):
        return guardrails.Block("G11", "the message gives an approximate rate; do not stage it: ask the owner "
                                       "for the firm rate")
    return None


ENQUIRY_FIELDS = ("product", "qty", "place", "freight_payer", "buyer_price", "spec")  # create_enquiry's inputs


def fill_enquiry_args(name: str, args: dict, drafts: list[dict]) -> tuple[dict, list[str]]:
    """create_enquiry: any field the model left out (or sent as null) is taken from the EnquiryDraft that
    extract_enquiry returned in this run (the latest one). A value the model did send is kept. Found live:
    extract_enquiry read buyer_price 120 and the model called create_enquiry without it."""
    if name != "create_enquiry" or not drafts:
        return args, []
    filled = {k: drafts[-1][k] for k in ENQUIRY_FIELDS if args.get(k) is None and drafts[-1].get(k) is not None}
    # The extractor is authoritative for this run, including an unknown deadline.
    if "deadline" in drafts[-1] and args.get("deadline") != drafts[-1]["deadline"]:
        filled["deadline"] = drafts[-1]["deadline"]
    return ({**args, **filled}, sorted(filled)) if filled else (args, [])


def check_owner_told(name: str, notified: bool) -> guardrails.Block | None:
    """G13: draft_quote only after notify_owner ran in this run, so the owner hears the light, suggested price and
    reason before a quote waits for approval. Found live: flash-lite went cost_enquiry -> draft_quote, skipping it."""
    if name != "draft_quote" or notified:
        return None
    return guardrails.Block("G13", "tell the owner first: notify_owner with the light at the buyer's price, "
                                   "the suggested price and the main reason, then draft_quote")


def owner_prices(event: AgentEvent, store=None) -> OwnerPrice:
    """The selling price the owner told us to quote in their own message: the PRICE numbers of the shared classifier
    (agent/owner_price.py, also used by G15), never a QUANTITY or UNKNOWN number, the buyer's price or a negated
    one. Product names of stored enquiries count as product words ("quote 500 brackets" names no price). Empty for
    any other event (a buyer's message, a dashboard enquiry): a buyer's number is never the owner's price."""
    if event.kind != EventKind.owner_message or not event.text:
        return OwnerPrice()
    products = [e.product for e in store.list_enquiries()] if store is not None else []
    return owner_price_instruction(event.text, products)


def set_quote_price(name: str, args, store, owner: OwnerPrice, notes: list[str]):
    """G14, run by registry.run on draft_quote's VALIDATED input (after G1 and the loop's checks, after G2, inside the
    registry's exception boundary). Returns the input to run with, or a ToolResult that refuses:
      - a price that is not a positive amount (0, negative) is refused, never replaced;
      - the owner named several prices in this message ("110 ya 118"): refused, the owner is asked which one;
      - the enquiry is not costed (unknown id included): unchanged, draft_quote itself refuses it;
      - the owner named exactly one price: that price is drafted; a different price from the model (the suggested
        one included) is replaced by the owner's price;
      - no owner price: the engine's suggested price is drafted; any other price is replaced by it.
    A replacement is added to `notes` for the trace.
    The floor check (G5, in draft_quote) still applies to the price that is drafted.
    Found live: the agent drafted at 120, the buyer's price, instead of the suggested 126.73."""
    if name != "draft_quote":
        return args
    asked = args.price_per_piece
    if not asked.is_finite() or asked <= 0:
        return ToolResult(ok=False, error=f"[G14] price_per_piece must be a positive amount in rupees, not {asked}; "
                                          "nothing was drafted")
    if owner.needs_clarification:
        return ToolResult(ok=False, error="[G14] the message does not authorize an affirmative per-piece price; ask the owner to clarify. Nothing was drafted")
    if owner.ambiguous:
        named = ", ".join(str(p) for p in owner.prices)
        return ToolResult(ok=False, error=f"[G14] the owner named several prices ({named}); ask the owner which one "
                                          "to quote. Nothing was drafted")
    result = store.get_result(args.enquiry_id)
    suggested = next((pp.price for pp in result.price_points if pp.name == "suggested"), None) if result else None
    if suggested is None:
        return args
    if owner.price is not None:
        target, why = owner.price, "the price the owner named in their message"
    else:
        target, why = suggested, "the suggested price: only the owner can name another price"
    if asked == target:
        return args
    notes.append(f"[G14] price {asked} replaced by {target}, {why}")
    return args.model_copy(update={"price_per_piece": target})


def owner_price_line(owner: OwnerPrice) -> str:
    """Context line: the selling price the owner named, as read in code (G14)."""
    if owner.needs_clarification:
        return "\nOWNER PRICE NEEDS CLARIFICATION: ask for an affirmative per-piece price before drafting a quote."
    if owner.ambiguous:
        return (f"\nOWNER NAMED SEVERAL PRICES ({', '.join(str(p) for p in owner.prices)}): ask the owner which one to "
                "quote with notify_owner; draft_quote is refused until they say.")
    if owner.price is not None:
        return f"\nOWNER'S PRICE (read in code from the owner's message): {owner.price} per piece."
    return ""


def check_enquiry_scope(name: str, args: dict, allowed: set[str] | None, resolution,
                        store) -> guardrails.Block | None:
    """G15: an enquiry tool may only use an enquiry this run may see. Owner message: the one resolved in code
    (enquiry_resolution), an id the owner typed, or one created in this run; when several fit, the owner must say
    which (never the newest by default). Buyer message: only that buyer's own enquiries (role isolation).
    While several enquiries fit, a message to the owner must not show internal enquiry ids. An id that names no
    enquiry is left to the tool (it answers "not found" and reveals nothing)."""
    if name == "notify_owner" and isinstance(args.get("text"), str) and leaked_ids(args["text"], resolution):
        return guardrails.Block("G15", "name the enquiries by buyer, product and quantity, not by internal ID")
    eid = args.get("enquiry_id")
    if not isinstance(eid, str):
        return None  # missing or malformed (a number, an object): G2 rejects it in registry.run, it never runs
    if allowed is None or eid in allowed or store.get_enquiry(eid) is None:
        return None
    if resolution is not None and resolution.status == "ambiguous":
        return guardrails.Block("G15", "several open enquiries fit; ask the owner which one (buyer, product, "
                                       "quantity) before using any")
    return guardrails.Block("G15", "this enquiry is not the one this message refers to; do not use it")


def llm_error_summary(e: Exception) -> str:
    """Trace line for a failed Gemini call: type and HTTP status (google-genai APIError.code), never the message
    (it can echo request content). Found live: ServerError alone did not say 504 timeout vs 503 overload."""
    code = getattr(e, "code", None) or getattr(e, "status_code", None)
    return f"LLM call failed: {type(e).__name__}" + (f" {code}" if code else "")


def busy_message(staged_rate_ids: list[str]) -> str:
    """What the owner hears when the LLM fails. A rate staged earlier in the run is still waiting: say so, because
    the read-back that would have asked them to confirm it was never sent."""
    msg = "I could not process the last message (AI service busy). Please look at it on the dashboard."
    if staged_rate_ids:
        msg += f" A rate from it is saved and waiting for your confirmation there ({', '.join(staged_rate_ids)})."
    return msg


def describe_approval(store, tool: str, args: dict, approval_id: str) -> str:
    """'quote to Pune Auto Components (appr_9)'. No price: the exact text is on the approval preview."""
    if tool == "draft_quote":
        e = store.get_enquiry(args.get("enquiry_id", ""))
        buyer = store.get_party(e.buyer_id) if e and e.buyer_id else None
        return f"quote to {buyer.name if buyer else 'the buyer'} ({approval_id})"
    if tool == "request_rates":
        return f"rate request ({approval_id})"
    return f"{tool.replace('_', ' ')} ({approval_id})"


def approval_summary(approvals: list[str]) -> str:
    """Closing line written in code once the run waits for approval (no extra Gemini turn: faster, and found
    live that turn could fail after the quote was already drafted)."""
    return "Waiting for your approval: " + "; ".join(approvals) + "."


def final_text(text: str, stage_refused: list[str], staged: bool) -> str:
    """The run's final message. If stage_rate refused every draft in this run, say plainly that NO rate was saved,
    whatever the model wrote (it may claim the rate was filed). Reasons are the tool errors, e.g. "missing: gst_mode"."""
    if not stage_refused or staged:
        return text
    note = "Rate NOT saved: " + "; ".join(dict.fromkeys(stage_refused)) + "."
    return f"{note} {text}".strip() if text else note


def run_agent(event: AgentEvent, store, llm, registry: ToolRegistry) -> AgentRun:
    run = AgentRun(id=store.new_id("run"), event_id=event.id, status="running", started_at=now())
    store.save_run(run)
    idx = 0

    def step(t: StepType, summary: str, name=None, payload=None):
        nonlocal idx
        store.add_step(AgentStep(run_id=run.id, idx=idx, type=t, name=name, summary=summary,
                                 payload=payload or {}, at=now()))
        idx += 1

    party = store.get_party(event.party_id) if event.party_id else None
    allowed = guardrails.allowed_tools(event.kind.value, party.type.value if party else None)
    tools = registry.claude_tools(allowed)
    seen: set = set()
    if event.text:
        seen |= guardrails.numbers_in(event.text)  # numbers the sender said may be repeated back
    ctx = ToolContext(run_id=run.id, event=event, store=store, llm=llm,
                      settings=store.settings(), seen_numbers=seen)
    owner_price = owner_prices(event, store)  # the price the owner named in this message (G14)
    resolution = owner_resolution(event, store)  # owner messages only: which enquiry they mean (code, not LLM)
    allowed_enquiries = allowed_enquiry_ids(store, event, party.type.value if party else None, resolution)
    if resolution is not None:
        step(StepType.tool_result, f"enquiry resolution: {resolution.status} ({resolution.source})",
             name="resolve_enquiry", payload={"status": resolution.status, "source": resolution.source,
                                              "candidates": [e.id for e in resolution.candidates]})
        for e in resolution.candidates:  # quantities shown in the context may be said back to the owner (G6)
            seen |= guardrails.numbers_in(str(e.qty))
    messages: list[dict] = [{"role": "user", "content": build_context(event, store, resolution)
                             + owner_price_line(owner_price)}]

    transcripts: list[str] = []  # voice transcripts read in this run: extract tools may read them (G10)
    extracted: list[dict] = []  # QuoteDrafts extract_quote returned in this run: the only ones stage_rate may file
    stage_refused: list[str] = []  # why stage_rate refused a draft in this run (missing fields, G12, ...)
    staged = False  # stage_rate saved a rate in this run
    staged_rate_ids: list[str] = []
    notified = False  # notify_owner succeeded in this run (G13)
    approvals: list[str] = []  # what waits for the owner, for the closing line
    enquiry_drafts: list[dict] = []  # EnquiryDrafts extract_enquiry returned in this run (fill create_enquiry)
    price_notes: list[str] = []  # G14 price replacements, for the trace

    def prepare(name, args, ctx_):  # G14, inside registry.run: after G2 validation, within its exception boundary
        return set_quote_price(name, args, store, owner_price, price_notes)

    for _ in range(guardrails.MAX_STEPS):
        try:
            turn = llm.chat(SYSTEM_PROMPT, messages, tools)
        except Exception as e:  # noqa: BLE001 - quota (429), overload, network: end the run, tell the owner
            # Found live: a 429 escaped run_agent, the run stayed "running" and the owner heard nothing.
            run.status = "error"
            step(StepType.error, llm_error_summary(e)[:300], name="llm")
            store.outbox_owner(busy_message(staged_rate_ids), run.id)
            break
        run.steps += 1
        run.input_tokens += turn.input_tokens
        run.output_tokens += turn.output_tokens
        step(StepType.llm, (turn.text or f"calls {[u['name'] for u in turn.tool_uses]}")[:300])

        if turn.stop_reason == "refusal":
            run.status = "error"
            step(StepType.error, "model declined; owner notified")
            store.outbox_owner("I could not handle the last message. Please look at it on the dashboard.", run.id)
            break
        if turn.stop_reason != "tool_use":
            run.status = "waiting_approval" if run.status == "waiting_approval" else "done"
            run.final_text = final_text(turn.text, stage_refused, staged)
            step(StepType.final, run.final_text[:300])
            break

        messages.append({"role": "assistant", "content": turn.content})
        results = []
        for use in turn.tool_uses:  # parallel calls: run all, return all results in ONE user message
            use = dict(use)
            use["input"], filled = fill_enquiry_args(use["name"], use["input"] or {}, enquiry_drafts)
            payload = {"input": use["input"]} | ({"filled_from_extract_enquiry": filled} if filled else {})
            step(StepType.tool_call, f"{use['name']}({json.dumps(use['input'], default=str)[:200]})",
                 name=use["name"], payload=payload)
            block = (guardrails.before_tool(use["name"], use["input"], allowed)
                     or guardrails.check_read_source(use["name"], use["input"], event.text, tuple(transcripts))
                     or check_enquiry_scope(use["name"], use["input"], allowed_enquiries, resolution, store)
                     or check_staged_draft(use["name"], use["input"], extracted)
                     or check_stage_certainty(use["name"], use["input"], (event.text, *transcripts))
                     or check_owner_told(use["name"], notified))
            if block:
                res = ToolResult(ok=False, error=f"[{block.guardrail}] {block.reason}")
                step(StepType.guardrail_block, block.reason, name=block.guardrail)
            else:
                price_notes.clear()
                res = registry.run(use["name"], use["input"], ctx, prepare)
                if res.ok:
                    _collect_numbers(res.model_dump(mode="json").get("data"), ctx.seen_numbers)
                    if use["name"] == "extract_quote" and isinstance(res.data, dict):
                        extracted.append(res.data)
                    if use["name"] == "extract_enquiry" and isinstance(res.data, dict):
                        enquiry_drafts.append(res.data)
                    if use["name"] == "notify_owner":
                        notified = True
                    if (use["name"] == "create_enquiry" and allowed_enquiries is not None
                            and isinstance(res.data, dict) and res.data.get("enquiry_id")):
                        allowed_enquiries.add(res.data["enquiry_id"])  # made in this run: it may use it
                    if use["name"] == "transcribe_voice" and isinstance(res.data, dict) and res.data.get("transcript"):
                        transcripts.append(res.data["transcript"])
                if res.error and res.error.startswith("[G"):
                    step(StepType.guardrail_block, res.error, name=res.error[1:4].strip("]"))
                if res.pending_approval_id:
                    run.status = "waiting_approval"
                    approvals.append(describe_approval(store, use["name"], use["input"], res.pending_approval_id))
                    step(StepType.approval_requested, f"waiting for owner: {res.pending_approval_id}",
                         payload={"approval_id": res.pending_approval_id})
            if use["name"] == "stage_rate":
                if res.ok:
                    staged = True
                    if isinstance(res.data, dict) and res.data.get("rate_id"):
                        staged_rate_ids.append(res.data["rate_id"])
                else:
                    stage_refused.append(res.error or "refused")
            step(StepType.tool_result, (res.error or json.dumps(res.data, default=str))[:300],
                 name=use["name"], payload=res.model_dump(mode="json") | ({"price_set": price_notes[-1]}
                                                                         if price_notes and not block else {}))
            results.append({"type": "tool_result", "tool_use_id": use["id"],
                            "content": res.model_dump_json(), "is_error": not res.ok})
        messages.append({"role": "user", "content": results})

        if run.status == "waiting_approval":
            # The external action is drafted and the owner was told: close in code, no extra Gemini turn.
            run.final_text = final_text(approval_summary(approvals), stage_refused, staged)
            step(StepType.final, run.final_text[:300])
            break

        if run.input_tokens + run.output_tokens > guardrails.MAX_TOKENS_PER_RUN:
            run.status = "budget_exceeded"
            break
    else:
        run.status = "budget_exceeded"

    if run.status == "budget_exceeded":
        step(StepType.error, "step/token budget reached; handed to owner", name="G9")
        store.outbox_owner("I stopped early on this message (too many steps). Please check the dashboard.", run.id)
    run.ended_at = now()
    store.save_run(run)
    return run
