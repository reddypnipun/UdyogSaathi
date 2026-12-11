"""extract_quote passes the message date to the model so "Friday tak" can become valid_until. OWNER: Pallavi.
Runs offline: the LLM is a recorder that returns a fixed QuoteDraft."""
from datetime import date, datetime, timezone
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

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


def test_an_imported_voice_note_is_not_written_whatever_the_model_says():
    assert run_extract(Channel.manual_voice, model_says=True) is False


@pytest.mark.parametrize("channel,written", [
    (Channel.text, True), (Channel.photo, True), (Channel.dashboard, True), (Channel.simulate, True),
    (Channel.manual_text, True), (Channel.voice, False), (Channel.manual_voice, False),
])
def test_every_channel_keeps_its_classification(channel, written):
    """Each existing channel as before the allow-list; both spoken channels are never written."""
    for model_says in (True, False):
        assert run_extract(channel, model_says=model_says) is written


def test_every_channel_is_classified_and_only_the_known_written_ones_are_written():
    from agent.tools.read_tools import WRITTEN_CHANNELS
    assert WRITTEN_CHANNELS == {Channel.text, Channel.photo, Channel.dashboard, Channel.simulate, Channel.manual_text}
    assert set(Channel) - WRITTEN_CHANNELS == {Channel.voice, Channel.manual_voice}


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


# ---------------------------------------------------------------- deadline: calendar date, weekday, days (code)
from agent.tools.read_tools import deadline_from_date, deadline_from_read, deadline_from_weekday  # noqa: E402

TUE = date(2026, 12, 8)  # a Tuesday


def read(**kw):
    return EnquiryRead(product="MS brackets", qty=500, **kw)


def test_calendar_date_is_kept_as_given():
    assert deadline_from_date(15, 12, None, TUE) == date(2026, 12, 15)  # "15 Dec" / "15/12"
    assert deadline_from_date(8, 12, None, TUE) == TUE  # today's date is still this year
    assert deadline_from_date(5, 1, None, TUE) == date(2027, 1, 5)  # "5 Jan": the next 5 January
    assert deadline_from_date(15, 12, 2026, None) == date(2026, 12, 15)  # year written: no message date needed
    assert deadline_from_date(1, 12, 2026, TUE) == date(2026, 12, 1)  # as given, even if already past


def test_bad_or_partial_calendar_date_is_unknown():
    assert deadline_from_date(31, 2, None, TUE) is None  # 31/02 is not a date
    assert deadline_from_date(15, 13, None, TUE) is None  # no month 13
    assert deadline_from_date(15, None, None, TUE) is None  # "15 tak": no month
    assert deadline_from_date(None, 12, None, TUE) is None
    assert deadline_from_date(15, 12, None, None) is None  # no year and no message date


def test_weekday_is_the_next_such_date():
    assert deadline_from_weekday("friday", TUE) == date(2026, 12, 11)  # "Friday tak"
    assert deadline_from_weekday("Monday", TUE) == date(2026, 12, 14)
    assert deadline_from_weekday("tuesday", TUE) == date(2026, 12, 15)  # same weekday: next week, not today
    assert deadline_from_weekday("friday", date(2026, 12, 31)) == date(2027, 1, 1)  # across the year
    assert deadline_from_weekday("friday", None) is None
    assert deadline_from_weekday("someday", TUE) is None


def test_deadline_from_read_takes_the_kind_that_was_said():
    assert deadline_from_read(read(deadline_days=10), TUE) == date(2026, 12, 18)  # "10 din mein"
    assert deadline_from_read(read(deadline_day=15, deadline_month=12), TUE) == date(2026, 12, 15)
    assert deadline_from_read(read(deadline_weekday="friday"), TUE) == date(2026, 12, 11)
    assert deadline_from_read(read(), TUE) is None  # "jaldi" / nothing said
    # a calendar date wins over a weekday and days; a half date is unknown, never filled from the others
    assert deadline_from_read(read(deadline_day=15, deadline_month=12, deadline_weekday="friday",
                                   deadline_days=3), TUE) == date(2026, 12, 15)
    assert deadline_from_read(read(deadline_day=15, deadline_days=3), TUE) is None
    assert deadline_from_read(read(deadline_weekday="friday", deadline_days=3), TUE) == date(2026, 12, 11)


def test_extract_enquiry_result_has_only_the_draft_contract():
    class DateLLM:
        def extract(self, model, system, text):
            return read(place="Pune", deadline_day=15, deadline_month=12)
    c = SimpleNamespace(llm=DateLLM(), store=InMemoryStore(), event=ev(datetime(2026, 12, 8, 10)))
    data = extract_enquiry(ExtractEnquiryIn(text="500 brackets Pune 15/12 tak"), c).data
    assert data["deadline"] == "2026-12-15"
    assert not {"deadline_days", "deadline_day", "deadline_month", "deadline_year", "deadline_weekday"} & set(data)
