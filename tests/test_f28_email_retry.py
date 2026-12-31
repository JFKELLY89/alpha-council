"""F28: one bounded morning-email retry.

Dec 30, 2026: the laptop woke at 08:20 but WiFi was still down at 08:45;
the whole morning chain ran-and-failed (ten WARNs) and the day's email
was simply gone, because the F25 catch-up only re-runs a chain that
never ran. These tests pin the bounded retry: plan once, fire via the
pulse, never retry twice, never fire after the morning window, and
never break a pulse whose session predates the feature.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from alpha_council.liveness import (
    PulseConfig,
    SchedulerPulse,
    plan_email_retry,
)

ET = ZoneInfo("America/New_York")

# Wed Dec 30 2026, 08:47 ET - the morning the edition was lost.
MORNING = datetime(2026, 12, 30, 8, 47, tzinfo=ET).astimezone(timezone.utc)
# Late enough that a +15 min retry would land past the 15:00 ET window.
LATE = datetime(2026, 12, 30, 14, 50, tzinfo=ET).astimezone(timezone.utc)


# -- the pure plan -------------------------------------------------------


def test_delivered_means_no_retry():
    plan = plan_email_retry(delivered=True, attempted=False,
                            now_utc=MORNING, retry_minutes=15)
    assert plan.action == "none"
    assert plan.retry_at is None


def test_failed_chain_schedules_one_retry_15_minutes_out():
    plan = plan_email_retry(delivered=False, attempted=False,
                            now_utc=MORNING, retry_minutes=15)
    assert plan.action == "schedule"
    assert plan.retry_at == MORNING + timedelta(minutes=15)


def test_second_failure_is_exhausted_not_rescheduled():
    plan = plan_email_retry(delivered=False, attempted=True,
                            now_utc=MORNING, retry_minutes=15)
    assert plan.action == "exhausted"
    assert plan.retry_at is None


def test_no_retry_scheduled_past_the_morning_window():
    plan = plan_email_retry(delivered=False, attempted=False,
                            now_utc=LATE, retry_minutes=15)
    assert plan.action == "too_late"
    assert plan.retry_at is None


def test_retry_minutes_zero_disables():
    plan = plan_email_retry(delivered=False, attempted=False,
                            now_utc=MORNING, retry_minutes=0)
    assert plan.action == "none"


# -- the pulse fires it ---------------------------------------------------


class FakeDb:
    def __init__(self) -> None:
        self.events: list[tuple] = []

    async def log_event(self, level, component, event_type, message,
                        context=None, decision_id=None) -> None:
        self.events.append((level, component, event_type, message))

    def types(self) -> list[str]:
        return [e[2] for e in self.events]


class RetrySession:
    def __init__(self, due) -> None:
        self.email_retry_at = due
        self.calls = 0

    async def run_morning_email_retry(self) -> None:
        # The real session method clears its own flag first thing.
        self.email_retry_at = None
        self.calls += 1


def make_pulse(session, db=None, tmp_path=None):
    sched = SimpleNamespace(briefing_time="08:45", scan_times=[])
    beacon = str(tmp_path / "beacon.txt") if tmp_path else "data/x.txt"
    return SchedulerPulse(session, db or FakeDb(), sched,
                          PulseConfig(beacon_path=beacon))


def test_pulse_fires_a_due_retry():
    now = datetime.now(timezone.utc)
    sess = RetrySession(due=now - timedelta(seconds=5))
    pulse = make_pulse(sess)
    asyncio.run(pulse._maybe_email_retry(now))
    assert sess.calls == 1
    assert sess.email_retry_at is None


def test_pulse_waits_for_the_due_time():
    now = datetime.now(timezone.utc)
    sess = RetrySession(due=now + timedelta(minutes=5))
    pulse = make_pulse(sess)
    asyncio.run(pulse._maybe_email_retry(now))
    assert sess.calls == 0
    assert sess.email_retry_at is not None


def test_pulse_ignores_sessions_with_nothing_pending():
    now = datetime.now(timezone.utc)
    sess = RetrySession(due=None)
    pulse = make_pulse(sess)
    asyncio.run(pulse._maybe_email_retry(now))
    assert sess.calls == 0


def test_pulse_survives_a_retry_that_raises():
    now = datetime.now(timezone.utc)

    class Exploding(RetrySession):
        async def run_morning_email_retry(self) -> None:
            raise RuntimeError("boom")

    db = FakeDb()
    sess = Exploding(due=now - timedelta(seconds=1))
    pulse = make_pulse(sess, db=db)
    asyncio.run(pulse._maybe_email_retry(now))
    assert "MORNING_EMAIL_RETRY_FAILED" in db.types()


def test_sessions_without_the_attribute_are_fine():
    class Bare:
        pass

    pulse = make_pulse(Bare())
    asyncio.run(pulse._maybe_email_retry(datetime.now(timezone.utc)))


# -- the session wiring ----------------------------------------------------
# Real TradingSession methods driven on a SimpleNamespace, the idiom
# test_morning_email.py already uses for premarket_brief.

from alpha_council.scheduler import TradingSession  # noqa: E402


def make_fake_session(*, sent_today: bool, smtp: bool = True,
                      attempted: bool = False, retry_minutes: int = 15):
    logged: list[tuple] = []

    async def log(level, event_type, message, context=None):
        logged.append((level, event_type))

    async def _sent_today():
        return sent_today

    email = SimpleNamespace(
        settings=SimpleNamespace(has_smtp=lambda: smtp),
        cfg={"retry_minutes": retry_minutes})
    fake = SimpleNamespace(
        morning_email=email, log=log, logged=logged,
        email_retry_at=None, email_retry_attempted=attempted,
        _morning_email_sent_today=_sent_today)
    return fake


def test_after_email_judges_delivery_by_the_sent_event(monkeypatch):
    # run() returned True (a local copy was written) but SMTP is
    # configured and nothing was SENT - exactly the case a bool-based
    # check would get wrong. The retry must still be scheduled.
    monkeypatch.setattr("alpha_council.scheduler.utc_now", lambda: MORNING)
    fake = make_fake_session(sent_today=False)
    asyncio.run(TradingSession._after_morning_email(fake, True))
    assert fake.email_retry_attempted is True
    assert fake.email_retry_at == MORNING + timedelta(minutes=15)
    assert ("INFO", "MORNING_EMAIL_RETRY_SCHEDULED") in fake.logged


def test_after_email_sent_means_no_retry(monkeypatch):
    monkeypatch.setattr("alpha_council.scheduler.utc_now", lambda: MORNING)
    fake = make_fake_session(sent_today=True)
    asyncio.run(TradingSession._after_morning_email(fake, True))
    assert fake.email_retry_at is None
    assert fake.email_retry_attempted is False
    assert fake.logged == []


def test_after_email_second_failure_is_exhausted(monkeypatch):
    monkeypatch.setattr("alpha_council.scheduler.utc_now", lambda: MORNING)
    fake = make_fake_session(sent_today=False, attempted=True)
    asyncio.run(TradingSession._after_morning_email(fake, False))
    assert fake.email_retry_at is None
    assert ("WARN", "MORNING_EMAIL_RETRY_EXHAUSTED") in fake.logged


def test_retry_rechecks_delivery_before_rerunning():
    # An F25 wake catch-up may have re-run the chain and sent the
    # edition between scheduling and firing - never send it twice.
    fake = make_fake_session(sent_today=True)
    fake.email_retry_at = MORNING
    calls = []

    async def premarket_brief():
        calls.append("chain")
    fake.premarket_brief = premarket_brief
    asyncio.run(TradingSession.run_morning_email_retry(fake))
    assert calls == []
    assert fake.email_retry_at is None
    assert ("INFO", "MORNING_EMAIL_RETRY_SKIPPED") in fake.logged


def test_retry_reruns_the_chain_when_still_undelivered():
    fake = make_fake_session(sent_today=False)
    fake.email_retry_at = MORNING
    calls = []

    async def premarket_brief():
        calls.append("chain")
    fake.premarket_brief = premarket_brief
    asyncio.run(TradingSession.run_morning_email_retry(fake))
    assert calls == ["chain"]
    assert ("INFO", "MORNING_EMAIL_RETRY") in fake.logged
