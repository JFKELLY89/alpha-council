"""F25: the scheduler pulse - beacon, standby-thaw detection, catch-up.

What happened (Dec 22-25, 2026): Windows Modern Standby froze the event
loop every time the lid closed. On each wake APScheduler fired every
overdue cron at once, and the 300-second misfire grace skipped them all,
with warnings visible only on stderr. Four trading days passed without a
scan while the launcher guard (F15) correctly saw a fresh database: the
5-minute position monitor beat in every awake window, so the DB-mtime
proxy could not tell a frozen scheduler from a healthy one. Tuesday's
jobs all "fired" at 14:15:18 - the hibernate transition - proving the
loop was frozen from the lid close (~08:40) onward.

The pulse closes the three gaps:

* BEACON - ``data/scheduler_heartbeat.txt`` is rewritten every tick by
  the event loop itself, so the launcher can tell a wedged loop from a
  healthy one. The DB mtime cannot: any surviving writer refreshes it.
* THAW DETECTION - a tick that arrives much later than scheduled means
  the loop just thawed (standby, hibernate, or a stall). Logged as
  WAKE_RESUMED so reviews see every freeze.
* CATCH-UP - after a thaw on a trading day, run what the misfire policy
  rightly skipped: the 08:45 brief chain (only when it never ran today;
  a second run would re-send the morning email), then a discovery
  refresh and one full scan when the market is open now and the next
  cron slot is far enough away not to collide with a running scan.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

from alpha_council.utils.time import (
    et_now,
    is_trading_day,
    parse_et_time,
    session_close_time,
    to_et,
)

MARKET_OPEN = time(9, 30)

# After this ET time a caught-up "morning" brief helps nobody: the email
# would arrive near the close and the remaining scans can run without it.
BRIEF_CATCHUP_UNTIL = time(15, 0)


@dataclass
class PulseConfig:
    enabled: bool = True
    tick_seconds: int = 60
    wake_gap_seconds: int = 300
    beacon_path: str = "data/scheduler_heartbeat.txt"
    # A scan takes up to scan_budget_seconds (15 min). Catch-up only
    # scans when the next cron slot is further out than that, so two
    # full_scan coroutines never overlap (APScheduler's max_instances
    # cannot see a scan it did not start).
    min_lead_minutes: float = 16.0

    @classmethod
    def from_config(cls, scoring: dict[str, Any]) -> "PulseConfig":
        p = (scoring.get("schedule", {}) or {}).get("pulse", {}) or {}
        return cls(
            enabled=bool(p.get("enabled", True)),
            tick_seconds=int(p.get("tick_seconds", 60)),
            wake_gap_seconds=int(p.get("wake_gap_seconds", 300)),
            beacon_path=str(p.get("beacon_path",
                                  "data/scheduler_heartbeat.txt")),
            min_lead_minutes=float(
                p.get("catchup_scan_min_lead_minutes", 16.0)),
        )


def thaw_gap(prev: datetime, now: datetime, tick_seconds: int,
             wake_gap_seconds: int) -> float | None:
    """Seconds the loop was frozen, or None for an ordinary tick.

    A tick normally arrives ~tick_seconds after the previous one. One
    that arrives more than wake_gap_seconds late means the loop was not
    running wall-clock time in between.
    """
    gap = (now - prev).total_seconds()
    if gap > tick_seconds + wake_gap_seconds:
        return gap
    return None


def market_open_now(now_et: datetime) -> bool:
    d = now_et.date()
    if not is_trading_day(d):
        return False
    return MARKET_OPEN <= now_et.time() < session_close_time(d)


def minutes_to_next_slot(now_et: datetime,
                         slots: list[str]) -> float | None:
    """Minutes until the next HH:MM slot later today, None when none left."""
    best: float | None = None
    for hhmm in slots:
        t = parse_et_time(hhmm)
        cand = now_et.replace(hour=t.hour, minute=t.minute,
                              second=0, microsecond=0)
        delta = (cand - now_et).total_seconds() / 60.0
        if delta >= 0 and (best is None or delta < best):
            best = delta
    return best


def make_missed_listener(db: Any, loop: asyncio.AbstractEventLoop,
                         grace_seconds: int):
    """APScheduler EVENT_JOB_MISSED -> a system_events row.

    Before this, misfire skips went only to stderr, which is how four
    silently lost sessions needed a log-file autopsy to explain. WARN on
    a trading day, INFO otherwise (weekend/holiday wakes skip jobs that
    would have no-opped anyway).
    """

    def _listener(event: Any) -> None:
        when = getattr(event, "scheduled_run_time", None)
        job_id = getattr(event, "job_id", "?")
        trading = bool(when is not None and is_trading_day(when.date()))
        level = "WARN" if trading else "INFO"
        msg = (f"{job_id}: run scheduled {when} skipped by the misfire "
               f"policy (loop frozen or busy past the {grace_seconds}s "
               f"grace)")

        def _log() -> None:
            loop.create_task(db.log_event(
                level, "scheduler", "JOB_MISSED", msg[:400],
                {"job_id": job_id, "trading_day": trading}))

        try:
            loop.call_soon_threadsafe(_log)
        except RuntimeError:  # loop already closed during shutdown
            pass

    return _listener


class SchedulerPulse:
    """A 60-second heartbeat task owned by the event loop itself."""

    def __init__(self, session: Any, db: Any, sched_cfg: Any,
                 cfg: PulseConfig) -> None:
        self.session = session
        self.db = db
        self.sched = sched_cfg
        self.cfg = cfg
        self.beacon = Path(cfg.beacon_path)
        self._stop = asyncio.Event()

    # -- beacon ---------------------------------------------------------

    def write_beacon(self, now_utc: datetime) -> None:
        try:
            self.beacon.parent.mkdir(parents=True, exist_ok=True)
            self.beacon.write_text(now_utc.isoformat(), encoding="utf-8")
        except OSError:
            pass  # a beacon failure must never hurt the desk

    # -- lifecycle ------------------------------------------------------

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        prev = datetime.now(timezone.utc)
        self.write_beacon(prev)
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(),
                                       timeout=self.cfg.tick_seconds)
                break
            except asyncio.TimeoutError:
                pass
            now = datetime.now(timezone.utc)
            gap = thaw_gap(prev, now, self.cfg.tick_seconds,
                           self.cfg.wake_gap_seconds)
            prev = now
            self.write_beacon(now)
            if gap is not None:
                await self._on_thaw(gap)
            await self._maybe_email_retry(now)

    # -- thaw handling --------------------------------------------------

    async def _on_thaw(self, gap_seconds: float,
                       now_et: datetime | None = None) -> None:
        try:
            now_et = now_et or et_now()
            open_now = market_open_now(now_et)
            await self.db.log_event(
                "WARN" if open_now else "INFO", "liveness", "WAKE_RESUMED",
                f"event loop thawed after {gap_seconds / 60.0:.1f} min; "
                f"market {'OPEN - catching up' if open_now else 'closed'}",
                {"gap_seconds": round(gap_seconds, 1)})
            if not is_trading_day(now_et.date()):
                return
            await self._catch_up(now_et, open_now)
        except Exception as exc:  # noqa: BLE001 - pulse must survive
            try:
                await self.db.log_event(
                    "ERROR", "liveness", "WAKE_CATCHUP_FAILED",
                    str(exc)[:300], None)
            except Exception:  # noqa: BLE001
                pass

    async def _catch_up(self, now_et: datetime, open_now: bool) -> None:
        did: list[str] = []
        brief_time = parse_et_time(self.sched.briefing_time)
        if brief_time < now_et.time() < BRIEF_CATCHUP_UNTIL \
                and not await self._briefed_today(now_et):
            await self.session.premarket_brief()
            did.append("brief chain")
        if open_now:
            lead = minutes_to_next_slot(now_et, self.sched.scan_times)
            if lead is not None and lead <= self.cfg.min_lead_minutes:
                did.append(f"scan deferred to cron in {lead:.0f} min")
            else:
                await self.session.refresh_discovery()
                await self.session.full_scan()
                did.append("discovery + full scan")
        if did:
            await self.db.log_event(
                "INFO", "liveness", "WAKE_CATCHUP",
                "; ".join(did), {"actions": did})

    async def _briefed_today(self, now_et: datetime) -> bool:
        start_et = now_et.replace(hour=0, minute=0, second=0,
                                  microsecond=0)
        start_utc = start_et.astimezone(timezone.utc).isoformat()
        row = await self.db.fetchone(
            "SELECT 1 AS present FROM system_events "
            "WHERE event_type = 'PREMARKET_BRIEF' AND occurred_at >= ? "
            "LIMIT 1", (start_utc,))
        return row is not None

    # -- F28: the bounded morning-email retry -----------------------------

    async def _maybe_email_retry(self, now_utc: datetime) -> None:
        """Fire the session's pending email retry once it is due.

        The session decides and re-checks (it schedules on a failed
        chain and verifies delivery again before re-running); the pulse
        only supplies the clock. A session without the attribute - or
        with nothing pending - costs one getattr per tick.
        """
        due = getattr(self.session, "email_retry_at", None)
        if due is None or now_utc < due:
            return
        try:
            await self.session.run_morning_email_retry()
        except Exception as exc:  # noqa: BLE001 - pulse must survive
            try:
                await self.db.log_event(
                    "WARN", "liveness", "MORNING_EMAIL_RETRY_FAILED",
                    str(exc)[:300], None)
            except Exception:  # noqa: BLE001
                pass


# ---------------------------------------------------------------------------
# F28: one bounded morning-email retry (Dec 31, 2026). A chain that ran
# and failed used to cost the whole edition: Dec 30's four-minute WiFi
# gap at 08:45 lost the day's email even though connectivity was back by
# 08:50 - the catch-up above only covers a chain that NEVER ran. Decision
# logic lives here (pure, like watchdog_assess); the session owns the
# state and the pulse fires the attempt.
# ---------------------------------------------------------------------------


@dataclass
class EmailRetryPlan:
    action: str          # "none" | "schedule" | "exhausted" | "too_late"
    retry_at: datetime | None = None


def plan_email_retry(*, delivered: bool, attempted: bool,
                     now_utc: datetime,
                     retry_minutes: int = 15) -> EmailRetryPlan:
    """What to do about the email now that the morning chain finished.

    delivered: today's edition reached the operator (the SMTP send was
    logged; without SMTP, a local copy was produced this run).
    attempted: a retry was already scheduled today - the retry is
    bounded to exactly one, so a second failure is final.
    """
    if delivered or retry_minutes <= 0:
        return EmailRetryPlan("none")
    if attempted:
        return EmailRetryPlan("exhausted")
    retry_at = now_utc + timedelta(minutes=retry_minutes)
    if to_et(retry_at).time() > BRIEF_CATCHUP_UNTIL:
        return EmailRetryPlan("too_late")
    return EmailRetryPlan("schedule", retry_at)


# ---------------------------------------------------------------------------
# F26: the external watchdog's assessment (pure logic; scripts/watchdog.py
# is the runner, registered as its own scheduled task so a frozen or dead
# desk cannot silence it). F25 fixed RECOVERY; this fixes SILENCE - the
# Dec 22-25 outage ran four days because no component's job was to scream.
# ---------------------------------------------------------------------------

WATCHDOG_FROM_ET = time(9, 55)      # first judgment after the 09:40 scan
BEACON_STALE_SECONDS = 600.0        # same bar the launcher guard uses
WAKE_GRACE_SECONDS = 1800.0         # a thawed/restarted desk gets 30 min


@dataclass
class WatchdogFinding:
    alert: bool
    problems: list[str]
    note: str = ""


def watchdog_assess(*, trading_day: bool, now_et: datetime,
                    beacon_age_seconds: float | None,
                    scans_today: int, email_sent_today: bool,
                    smtp_configured: bool,
                    seconds_since_lifecycle: float | None,
                    alerted_today: bool) -> WatchdogFinding:
    """Decide whether the desk's silence is a problem worth an email.

    seconds_since_lifecycle: age of the newest SESSION_STARTED /
    WAKE_RESUMED / WAKE_CATCHUP event - a desk that just started or just
    thawed is recovering, not broken, and F25's catch-up needs minutes,
    not an alarm.
    """
    if not trading_day:
        return WatchdogFinding(False, [], "not a trading day")
    if now_et.time() < WATCHDOG_FROM_ET:
        return WatchdogFinding(False, [], "before the judgment window")
    if alerted_today:
        return WatchdogFinding(False, [], "already alerted today")

    problems: list[str] = []
    recovering = (seconds_since_lifecycle is not None
                  and seconds_since_lifecycle < WAKE_GRACE_SECONDS)

    if beacon_age_seconds is None:
        problems.append(
            "no scheduler beacon file - the desk has never started an "
            "F25 lineage (or data/ is unreadable)")
    elif beacon_age_seconds > BEACON_STALE_SECONDS:
        problems.append(
            f"scheduler beacon is {beacon_age_seconds / 60:.0f} minutes "
            "old (bar: 10) - the desk loop is frozen or down")
    elif scans_today == 0:
        if recovering:
            return WatchdogFinding(
                False, [], "no scan yet but the desk started or thawed "
                "minutes ago; catch-up is in flight")
        problems.append(
            "the desk loop is alive but no scan has run today - jobs are "
            "not firing")

    if (smtp_configured and not email_sent_today
            and not problems and not recovering):
        problems.append(
            "no morning email went out today (the 08:45 job) while scans "
            "are otherwise running")

    return WatchdogFinding(bool(problems), problems)
