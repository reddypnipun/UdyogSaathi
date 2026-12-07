"""extract_quote passes the message date to the model so "Friday tak" can become valid_until. OWNER: Pallavi.
Runs offline: the LLM is a recorder that returns a fixed QuoteDraft."""
from datetime import date, datetime, timezone
from decimal import Decimal as D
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


# ---------------------------------------------------------------- is_written comes from the channel, not the model
class SaysWrittenLLM(RecordingLLM):
    """The live mistake: the extract model marks a voice transcript as written."""

    def __init__(self, written=True):
        super().__init__()
        self.written = written

    def extract(self, model, system, text):
        return super().extract(model, system, text).model_copy(update={"is_written": self.written})


def run_extract(channel=None, model_says=True):
    store = InMemoryStore()
    raw_id = None
    if channel is not None:
        raw_id = "r1"
        store.raw[raw_id] = RawInput(id=raw_id, party_id="s1", channel=channel, text="SS 304 sheet 198500 per ton",
                                     received_at=datetime(2026, 12, 8, 10))
    c = SimpleNamespace(llm=SaysWrittenLLM(model_says), store=store, event=ev(datetime(2026, 12, 8, 10), raw_id))
    res = extract_quote(ExtractIn(text="SS 304 sheet 198500 per ton", party_kind="supplier"), c)
    assert res.ok
    return res.data["is_written"]


def test_voice_note_draft_is_not_written_whatever_the_model_says():
    assert run_extract(Channel.voice, model_says=True) is False


def test_text_and_photo_messages_are_written():
    assert run_extract(Channel.text, model_says=False) is True
    assert run_extract(Channel.photo, model_says=False) is True


def test_no_stored_message_keeps_the_model_value():
    assert run_extract(None, model_says=True) is True
    assert run_extract(None, model_says=False) is False


# ---------------------------------------------------------------- enquiry deadline: model reads days, code adds them
from agent.tools.read_tools import (EnquiryRead, ExtractEnquiryIn, deadline_from_days,  # noqa: E402
                                    extract_enquiry)


class DaysLLM:
    """Returns an EnquiryRead with the given deadline_days; records which schema and text it was asked for."""

    def __init__(self, days):
        self.days, self.asked = days, []

    def extract(self, model, system, text):
        self.asked.append((model, text))
        return EnquiryRead(product="MS brackets", qty=500, place="Pune", buyer_price=D("120"), deadline_days=self.days)


def test_deadline_from_days_counts_from_the_message_date():
    assert deadline_from_days(10, date(2026, 12, 8)) == date(2026, 12, 18)  # "10 din mein"
    assert deadline_from_days(7, date(2026, 12, 28)) == date(2027, 1, 4)  # "ek hafte mein", across the year
    assert deadline_from_days(0, date(2026, 12, 8)) == date(2026, 12, 8)  # "aaj hi"
    assert deadline_from_days(None, date(2026, 12, 8)) is None  # no deadline said
    assert deadline_from_days(10, None) is None  # no date to count from: unknown, not today


def test_extract_enquiry_turns_deadline_days_into_a_date_in_code():
    llm = DaysLLM(14)  # "within 2 weeks"
    c = SimpleNamespace(llm=llm, store=InMemoryStore(), event=ev(datetime(2026, 12, 8, 10)))
    res = extract_enquiry(ExtractEnquiryIn(text="1000 brackets to Pune within 2 weeks, 120 per piece"), c)
    assert res.ok and res.data["deadline"] == "2026-12-22"
    assert "deadline_days" not in res.data  # the result is the EnquiryDraft contract
    assert llm.asked[0][0] is EnquiryRead  # the model is asked for days, never a date
    assert "deadline" not in EnquiryRead.model_fields


def test_extract_enquiry_without_days_or_date_leaves_deadline_empty():
    for days, event in ((None, ev(datetime(2026, 12, 8, 10))),
                        (10, SimpleNamespace(raw_input_id=None, created_at=None))):
        c = SimpleNamespace(llm=DaysLLM(days), store=InMemoryStore(), event=event)
        assert extract_enquiry(ExtractEnquiryIn(text="500 brackets Pune"), c).data["deadline"] is None
