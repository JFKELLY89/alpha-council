"""F25: scheduler pulse - beacon, thaw detection, wake catch-up.

The Dec 22-25 2026 freeze: Modern Standby froze the event loop whenever
the lid closed; at each wake APScheduler skipped every overdue job under
the 300 s misfire grace, warnings went only to stderr, and the DB-mtime
guard proxy stayed fresh because the position monitor beat in every
awake window. These tests pin the three fixes: a beacon written by the
loop itself, thaw detection with catch-up, and JOB_MISSED visibility.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from alpha_council.liveness import (
    PulseConfig,
    SchedulerPulse,
    make_missed_listener,
    market_open_now,
    minutes_to_next_slot,
    thaw_gap,
)

ET = ZoneInfo("America/New_York")

# Monday Dec 28 2026: an ordinary full trading day.
MONDAY = datetime(2026, 12, 28, 10, 30, tzinfo=ET)
SATURDAY = datetime(2026, 12, 26, 12, 0, tzinfo=ET)


class FakeDb:
    def __init__(self, briefed: bool = False) -> None:
        self.events: list[tuple] = []
        self.briefed = briefed

    async def log_event(self, level, component, event_type, message,
                        context=None, decision_id=None) -> None:
        self.events.append((level, component, event_type, message, context))

    async def fetchone(self, sql, params=None):
        if "PREMARKET_BRIEF" in sql:
            return {"present": 1} if self.briefed else None
        return None

    def types(self) -> list[str]:
        return [e[2] for e in self.events]


class FakeSession:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def premarket_brief(self) -> None:
        self.calls.append("brief")

    async def refresh_discovery(self) -> None:
        self.calls.append("discovery")

    async def full_scan(self) -> None:
        self.calls.append("scan")


def make_pulse(db=None, session=None, scan_times=None,
               beacon_path="data/scheduler_heartbeat.txt"):
    sched = SimpleNamespace(briefing_time="08:45",
                            scan_times=scan_times or [])
    pulse = SchedulerPulse(session or FakeSession(), db or FakeDb(),
                           sched, PulseConfig(beacon_path=beacon_path))
    return pulse


# -- pure helpers -------------------------------------------------------


def test_thaw_gap_normal_tick_is_none():
    prev = datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc)
    now = datetime(2026, 12, 28, 10, 1, 2, tzinfo=timezone.utc)
    assert thaw_gap(prev, now, 60, 300) is None


def test_thaw_gap_detects_a_freeze():
    prev = datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc)
    now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    gap = thaw_gap(prev, now, 60, 300)
    assert gap == pytest.approx(7200.0)


def test_minutes_to_next_slot():
    now = MONDAY  # 10:30
    assert minutes_to_next_slot(now, ["09:40", "10:45"]) == pytest.approx(15.0)
    assert minutes_to_next_slot(now, ["09:40"]) is None
    assert minutes_to_next_slot(now, []) is None


def test_market_open_now_weekday_and_weekend():
    assert market_open_now(MONDAY) is True
    assert market_open_now(SATURDAY) is False
    before_open = MONDAY.replace(hour=8, minute=30)
    assert market_open_now(before_open) is False


# -- beacon -------------------------------------------------------------


def test_beacon_write_creates_parseable_stamp(tmp_path):
    beacon = tmp_path / "hb.txt"
    pulse = make_pulse(beacon_path=str(beacon))
    now = datetime.now(timezone.utc)
    pulse.write_beacon(now)
    assert beacon.exists()
    assert datetime.fromisoformat(
        beacon.read_text(encoding="utf-8")) == now


@pytest.mark.asyncio
async def test_pulse_run_writes_beacon_and_stops(tmp_path):
    beacon = tmp_path / "hb.txt"
    pulse = make_pulse(beacon_path=str(beacon))
    task = asyncio.create_task(pulse.run())
    await asyncio.sleep(0.05)
    assert beacon.exists()
    pulse.stop()
    await asyncio.wait_for(task, timeout=2)


# -- thaw handling ------------------------------------------------------


@pytest.mark.asyncio
async def test_thaw_on_weekend_logs_and_does_nothing(tmp_path):
    db, session = FakeDb(), FakeSession()
    pulse = make_pulse(db, session, beacon_path=str(tmp_path / "hb"))
    await pulse._on_thaw(7200.0, now_et=SATURDAY)
    assert db.types() == ["WAKE_RESUMED"]
    assert db.events[0][0] == "INFO"  # market closed: not a WARN
    assert session.calls == []


@pytest.mark.asyncio
async def test_thaw_midmorning_runs_brief_and_scan(tmp_path):
    db, session = FakeDb(briefed=False), FakeSession()
    pulse = make_pulse(db, session, scan_times=["09:40"],
                       beacon_path=str(tmp_path / "hb"))
    await pulse._on_thaw(7200.0, now_et=MONDAY)
    assert session.calls == ["brief", "discovery", "scan"]
    assert db.events[0][0] == "WARN"  # market open: a freeze costs scans
    assert "WAKE_CATCHUP" in db.types()


@pytest.mark.asyncio
async def test_thaw_skips_brief_when_already_briefed(tmp_path):
    db, session = FakeDb(briefed=True), FakeSession()
    pulse = make_pulse(db, session, scan_times=[],
                       beacon_path=str(tmp_path / "hb"))
    await pulse._on_thaw(7200.0, now_et=MONDAY)
    assert session.calls == ["discovery", "scan"]


@pytest.mark.asyncio
async def test_thaw_defers_scan_when_cron_is_near(tmp_path):
    db, session = FakeDb(briefed=True), FakeSession()
    pulse = make_pulse(db, session, scan_times=["10:40"],
                       beacon_path=str(tmp_path / "hb"))
    await pulse._on_thaw(7200.0, now_et=MONDAY)  # 10:30, slot in 10 min
    assert session.calls == []
    catchup = [e for e in db.events if e[2] == "WAKE_CATCHUP"]
    assert catchup and "deferred" in catchup[0][3]


@pytest.mark.asyncio
async def test_thaw_before_briefing_time_touches_nothing(tmp_path):
    db, session = FakeDb(briefed=False), FakeSession()
    pulse = make_pulse(db, session, scan_times=["09:40"],
                       beacon_path=str(tmp_path / "hb"))
    early = MONDAY.replace(hour=8, minute=30)
    await pulse._on_thaw(7200.0, now_et=early)
    assert session.calls == []  # the 08:45 cron is still ahead; let it run


@pytest.mark.asyncio
async def test_thaw_after_brief_ceiling_scans_but_never_briefs(tmp_path):
    db, session = FakeDb(briefed=False), FakeSession()
    pulse = make_pulse(db, session, scan_times=[],
                       beacon_path=str(tmp_path / "hb"))
    late = MONDAY.replace(hour=15, minute=30)
    await pulse._on_thaw(7200.0, now_et=late)
    assert session.calls == ["discovery", "scan"]  # no 15:30 "morning" email


# -- misfire visibility -------------------------------------------------


@pytest.mark.asyncio
async def test_missed_listener_logs_to_db():
    db = FakeDb()
    listener = make_missed_listener(db, asyncio.get_running_loop(), 300)
    listener(SimpleNamespace(
        job_id="scan_3",
        scheduled_run_time=datetime(2026, 12, 28, 9, 40, tzinfo=ET)))
    await asyncio.sleep(0.05)
    assert db.types() == ["JOB_MISSED"]
    level, _, _, message, context = db.events[0]
    assert level == "WARN" and "scan_3" in message
    assert context["trading_day"] is True


@pytest.mark.asyncio
async def test_missed_listener_is_info_on_a_holiday_weekend():
    db = FakeDb()
    listener = make_missed_listener(db, asyncio.get_running_loop(), 300)
    listener(SimpleNamespace(
        job_id="position_monitor",
        scheduled_run_time=datetime(2026, 12, 26, 9, 40, tzinfo=ET)))
    await asyncio.sleep(0.05)
    assert db.events[0][0] == "INFO"
