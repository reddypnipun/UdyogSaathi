"""Deterministic BUSINESS dates for tests whose outcome depends on rate validity (test-only; OWNER: Tarang).

The seed rate book (engine/seed/steel_brackets.json) has fixed validity dates. On BUSINESS_DAY its pattern is the one
the tests were written for: Sharma Steel, Raipur Ispat and Jindal Traders are fresh, Gupta Metals is stale on purpose,
and both transporter rates are valid. Tests that cost seed rates through the application therefore pin the business
date instead of reading the real calendar.

Only business time is pinned, per test, through pytest's monkeypatch (restored after each test):
  pin_decision_day   the existing seams api.approvals._today and api.main._today (quote expiry, re-costing at decision
                     time, stale flags and alerts).
  pin_module_clock   the `datetime` name ONE application module imported (`from datetime import datetime`), replaced
                     by a subclass whose now()/today() return the fixed business moment (a plain datetime). combine()
                     also returns plain datetimes; everything else (construction, fromisoformat, min/max, arithmetic,
                     isinstance, timezone handling) is the real datetime. The
                     standard library, other modules, time.time() and time.monotonic() are untouched.
The caller checks with assert_clock_used() that the pinned clock was actually read, so a refactor that moves the
timestamp elsewhere fails loudly instead of silently returning to the real calendar.

No application module is imported when this module is imported: every import happens inside the helpers.
"""
from __future__ import annotations

import importlib
from datetime import date, datetime

BUSINESS_DAY = date(2026, 12, 4)
NOW = datetime(2026, 12, 4, 10, 0)


def pin_decision_day(monkeypatch, day: date = BUSINESS_DAY) -> None:
    """api.approvals._today and api.main._today return `day` (the decision date and the routes' 'today')."""
    approvals = importlib.import_module("api.approvals")
    main = importlib.import_module("api.main")
    monkeypatch.setattr(approvals, "_today", lambda: day)
    monkeypatch.setattr(main, "_today", lambda: day)


def fixed_datetime(now: datetime = NOW) -> type:
    """A datetime subclass whose now() and today() return `now` (a naive local moment, as datetime.now() gives).
    now(tz) converts that same local moment to `tz`, exactly as datetime.now(tz) relates to datetime.now().
    `reads` counts the calls, for assert_clock_used()."""
    if now.tzinfo is not None:
        raise ValueError("the business moment is a naive local time, like datetime.now()")

    class BusinessDatetime(datetime):
        reads = 0

        @classmethod
        def now(cls, tz=None):
            cls.reads += 1
            return datetime.fromtimestamp(now.timestamp(), tz) if tz is not None else now

        @classmethod
        def today(cls):
            cls.reads += 1
            return now

        @classmethod
        def combine(cls, date_part, time_part, tzinfo=True):  # plain datetimes, as the real class returns them
            return (datetime.combine(date_part, time_part) if tzinfo is True
                    else datetime.combine(date_part, time_part, tzinfo))

        @classmethod
        def utcnow(cls):  # not used by the patched modules; refuse rather than read the real clock
            raise AssertionError("utcnow() is not pinned by business_clock")

    BusinessDatetime.__name__ = BusinessDatetime.__qualname__ = "datetime"
    return BusinessDatetime


def pin_module_clock(monkeypatch, module_name: str, now: datetime = NOW) -> type:
    """Replace the `datetime` name in one application module with fixed_datetime(now). Returns the class (its
    `reads` counter says whether the module read the clock)."""
    module = importlib.import_module(module_name)
    current = getattr(module, "datetime", None)
    if not (isinstance(current, type) and issubclass(current, datetime)):  # the class itself (or an outer test double)
        raise AssertionError(f"{module_name} does not import datetime by name; pinning it would do nothing")
    clock = fixed_datetime(now)
    monkeypatch.setattr(module, "datetime", clock)
    return clock


def assert_clock_used(clock: type, what: str) -> None:
    """The pinned clock was read at least once (only for tests that are expected to go through it)."""
    assert clock.reads > 0, f"{what} never read the pinned business clock; the test would follow the real calendar"
