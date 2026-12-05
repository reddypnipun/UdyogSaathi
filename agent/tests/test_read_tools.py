"""extract_quote passes the message date to the model so "Friday tak" can become valid_until. OWNER: Pallavi.
Runs offline: the LLM is a recorder that returns a fixed QuoteDraft."""
import json
from datetime import date, datetime, timezone
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

from agent.store import InMemoryStore
from agent.tools.read_tools import ExtractIn, extract_quote, message_date, quote_input
from shared.models import AgentEvent, Channel, EventKind, QuoteDraft, RawInput


class RecordingLLM:
    def __init__(self):
        self.texts: list[str] = []

    def extract(self, model, system, text):
        self.texts.append(text)
        return QuoteDraft(party_kind="supplier", material="MS angle", rate=D("84"), unit="kg",
                          gst_mode="excluded", basis="delivered")


def ctx(event, store=None):
    return SimpleNamespace(llm=RecordingLLM(), store=store or InMemoryStore(), event=event)


def ev(created_at, raw_input_id=None):
    return AgentEvent(id="ev1", kind=EventKind.inbound_message, raw_input_id=raw_input_id, created_at=created_at)


def test_message_date_from_event_is_put_in_the_input():
    c = ctx(ev(datetime(2026, 12, 2, 10)))
    res = extract_quote(ExtractIn(text="MS angle 84 kilo, Friday tak", party_kind="supplier"), c)
    assert res.ok
    assert c.llm.texts == ["party_kind: supplier\nmessage date: 2026-12-02 (Wednesday)\n\nMS angle 84 kilo, Friday tak"]


def test_raw_input_received_at_wins_and_is_read_in_india_time():
    store = InMemoryStore()
    # 20:00 UTC on 1 Dec is 01:30 on 2 Dec in India
    store.raw["r1"] = RawInput(id="r1", party_id=None, channel=Channel.text, text="x",
                               received_at=datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc))
    c = ctx(ev(datetime(2026, 12, 9, 10), raw_input_id="r1"), store)
    assert message_date(c) == date(2026, 12, 2)


def test_no_date_known_means_no_date_line():
    c = SimpleNamespace(llm=RecordingLLM(), store=None, event=SimpleNamespace(raw_input_id=None, created_at=None))
    assert message_date(c) is None
    assert quote_input("transporter", "Ludhiana 2200", None) == "party_kind: transporter\n\nLudhiana 2200"


def test_eval_fixtures_are_valid_quote_drafts():
    path = Path(__file__).parent / "fixtures" / "extract_cases.json"
    cases = json.loads(path.read_text(encoding="utf-8"))["cases"]
    assert len(cases) == 20 and len({c["id"] for c in cases}) == 20
    for c in cases:
        QuoteDraft(party_kind=c["party_kind"], **c["expect"])
