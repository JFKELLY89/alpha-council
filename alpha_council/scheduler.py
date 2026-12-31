"""
Alpha Council v2.5 - the scheduler.

Drives the trading day. Every job is isolated: an exception inside one
never stops the scheduler, because a failed 11:30 scan must not cost you
the 13:30 scan and the position monitor that runs between them.

Three properties matter more than the timetable:

  ISOLATION. Each job body is wrapped. Failures land in system_events and
  the loop continues.

  NO OVERLAP. max_instances=1 per job. Two concurrent scans would evaluate
  the same candidate twice and could double-submit.

  BREADTH BEFORE LOOSENESS. The 11:00 and 14:00 jobs widen the search; the
  12:30 and 14:15 jobs relax quality. That ordering is the anti-zero-trade
  mechanism and it is enforced by the schedule itself.

Place at: alpha_council/scheduler.py
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from typing import Any, Awaitable, Callable, Sequence

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from alpha_council.agents.evidence import EvidenceBuilder
from alpha_council.agents.outcomes import recent_outcomes, symbol_session_history
from alpha_council.audit import rhetoric
from alpha_council.db.engine import Database
from alpha_council.intelligence.news import NewsIntelligence
from alpha_council.liveness import plan_email_retry
from alpha_council.models.candidate import CandidateFeatures
from alpha_council.journal.trade_journal import RejectionLog
from alpha_council.quant.scoring import IntelSummary, summarize_intel
from alpha_council.models.enums import DataConfidence, ExitReason
from alpha_council.orchestrator import (
    DecisionOutcome,
    Orchestrator,
    SessionSummary,
    TierManager,
)
from alpha_council.evolution.calibration import (
    STATE_KEY as CALIBRATION_STATE_KEY,
    calibration_cfg,
    rolling_summary,
    score_due,
)
from alpha_council.evolution.lessons import lessons_in_force
from alpha_council.models.enums import DiscoverySource
from alpha_council.quant.benchmark import compute_benchmark, sma_trend
from alpha_council.quant.discovery import Injection
from alpha_council.quant.scanner import FunnelScanner
from alpha_council.risk.constitution import PortfolioState, sector_of
from alpha_council.risk.governor import (
    GovernorState,
    assess_governor,
    governor_cfg,
)
from alpha_council.utils.ids import candidate_id as make_candidate_id
from alpha_council.utils.ids import scan_id as make_scan_id
from alpha_council.utils.time import (
    ET,
    competition_flatten_at,
    effective_cutoff_time,
    et_now,
    is_trading_day,
    minutes_to_close,
    parse_et_time,
    set_market_calendar,
    to_et,
    utc_now,
)

MISFIRE_GRACE = 300          # a job late by more than 5 minutes is skipped


@dataclass(slots=True)
class SchedulerConfig:
    scan_times: list[str] = field(default_factory=lambda: [
        "09:40", "10:15", "11:30", "13:30", "15:00"])
    discovery_refresh: str = "09:35"
    breadth_checks: list[str] = field(default_factory=lambda: ["11:00", "14:00"])
    tier_checks: list[str] = field(default_factory=lambda: ["12:30", "14:15"])
    monitor_seconds: int = 120
    event_loop_seconds: int = 300
    new_trade_cutoff: str = "15:35"
    briefing_time: str = "08:45"
    lessons_time: str = "16:15"
    flatten_time: str = "15:45"
    scan_budget_seconds: int = 900
    scan_warn_seconds: int = 420

    @classmethod
    def from_config(cls, scoring: dict[str, Any],
                    risk_cfg: dict[str, Any] | None = None
                    ) -> "SchedulerConfig":
        s = scoring.get("schedule", {})
        hard = (risk_cfg or {}).get("hard", {})
        return cls(
            scan_times=list(s.get("full_scans_et", cls().scan_times)),
            discovery_refresh=s.get("discovery_refresh_et", "09:35"),
            breadth_checks=list(s.get("breadth_check_et", ["11:00", "14:00"])),
            tier_checks=list(s.get("tier_check_et", ["12:30", "14:15"])),
            monitor_seconds=int(s.get("position_monitor_seconds", 120)),
            event_loop_seconds=int(s.get("event_loop_seconds", 300)),
            # The cutoff job and the Risk Constitution's RISK_AFTER_CUTOFF
            # gate must agree; two hardcoded copies had already drifted
            # (15:35 here, whatever risk_constitution.yaml said there).
            new_trade_cutoff=hard.get("new_trade_cutoff_et", "15:20"),
            briefing_time=s.get("briefing_et", "08:45"),
            lessons_time=s.get("lessons_et", "16:15"),
            scan_budget_seconds=int(s.get("scan_budget_seconds", 900)),
            scan_warn_seconds=int(s.get("scan_warn_seconds", 420)),
        )


class TradingSession:
    """Holds every service and exposes the scheduled jobs."""

    def __init__(self, *, db: Database, scanner: FunnelScanner,
                 orchestrator: Orchestrator, tiers: TierManager,
                 monitor: Any, shadows: Any, journal: Any, orders: Any,
                 market: Any, screeners: Any, budget: Any,
                 config: dict[str, Any], risk_config: dict[str, Any],
                 universe_config: dict[str, Any], control: Any = None,
                 news: NewsIntelligence | None = None,
                 sec: Any = None,
                 rejected_shadows: Any = None,
                 earnings: Any = None,
                 abstention_shadows: Any = None,
                 evolution: Any = None,
                 premarket: Any = None,
                 priors: Any = None,
                 sleeves: Any = None,
                 morning_email: Any = None,
                 max_trades: int | None = None, dry_run: bool = False):
        self.db = db
        self.scanner = scanner
        self.orchestrator = orchestrator
        self.tiers = tiers
        self.monitor = monitor
        self.shadows = shadows
        self.rejected_shadows = rejected_shadows
        self.journal = journal
        self.orders = orders
        self.market = market
        self.screeners = screeners
        self.budget = budget
        self.control = control
        self.news = news
        self.sec = sec
        # 2026-12-28: dated catalysts in, abstentions measured.
        self.earnings = earnings
        self.abstention_shadows = abstention_shadows
        self._abstention_marked_at: datetime | None = None
        self.evolution = evolution
        self.premarket = premarket
        self.priors = priors
        self.sleeves = sleeves
        self.morning_email = morning_email
        self._account_equity = 0.0      # whole-account, pre-sleeve-adjust
        self._sleeve_pnl_total = 0.0
        self.session_briefing: str | None = None
        self.config = config
        self.risk_config = risk_config
        self.universe_config = universe_config
        self.max_trades = max_trades
        self.dry_run = dry_run

        self.summary = SessionSummary(
            session_id=f"sess_{to_et(utc_now()):%Y%m%d}",
            started_at=utc_now())
        self.cutoff_reached = False
        self.halted = False
        self._scan_lock = asyncio.Lock()
        # Effectiveness batch (2026-12-11): one regime computation per ET
        # date, and once-per-day logging latches for the loss governor.
        self._regime: dict[str, Any] | None = None
        self._regime_date: str | None = None
        self._gov_logged: set[str] = set()
        # F28 (2026-12-31): one bounded morning-email retry per day.
        # In-memory on purpose: a restart or a new day clears it.
        self.email_retry_at: datetime | None = None
        self.email_retry_attempted = False

    # ---- guards ------------------------------------------------------

    @property
    def trades_remaining(self) -> bool:
        if self.max_trades is None:
            return True
        return self.summary.trades_opened < self.max_trades

    def can_open(self) -> tuple[bool, str]:
        if self.halted:
            return False, "session halted"
        if self.cutoff_reached:
            return False, "past the new-trade cutoff"
        if not self.trades_remaining:
            return False, f"trade ceiling {self.max_trades} reached"
        if self.dry_run:
            return False, "dry run"
        return True, ""

    async def log(self, level: str, event: str, message: str,
                  context: dict[str, Any] | None = None) -> None:
        await self.db.log_event(level, "scheduler", event, message,
                                context or {})

    # ---- jobs ---------------------------------------------------------

    async def morning_reset(self) -> None:
        """New trading day: fresh tier, fresh session state.

        A process left running overnight otherwise carried yesterday's
        cutoff_reached and Tier 3 into today's open — the ladder never
        reset because nothing called start_session after startup.
        """
        session_id = f"sess_{to_et(utc_now()):%Y%m%d}"
        if self.summary.session_id == session_id:
            return                          # same day; nothing to reset
        self.tiers.start_session()
        self.summary = SessionSummary(session_id=session_id,
                                      started_at=utc_now())
        self.cutoff_reached = False
        self.email_retry_at = None
        self.email_retry_attempted = False
        await self.budget.load()            # refresh daily spend windows
        await self.log("INFO", "MORNING_RESET",
                       f"session {session_id} started at tier "
                       f"{self.tiers.tier}")

    async def refresh_discovery(self) -> None:
        await self.morning_reset()
        # F20: keep the broker calendar current across a long-lived
        # process. A failure degrades to whatever was loaded at startup
        # (or the static 2026 sets), never aborts the morning.
        try:
            days, span = await self.orders.api.market_calendar()
            if days:
                count = set_market_calendar(days, span)
                await self.log("INFO", "CALENDAR_REFRESHED",
                               f"{count} sessions loaded "
                               f"({span[0]}..{span[1]})")
        except Exception as exc:  # noqa: BLE001 - calendar is best-effort
            await self.log("WARN", "CALENDAR_REFRESH_FAILED", str(exc)[:200])
        result = await self.screeners.probe_entitlements()
        await self.log("INFO", "DISCOVERY_REFRESH",
                       "screener entitlements probed", result)

    async def premarket_intel_sweep(self) -> None:
        """Pre-brief overnight collection (operator-approved 2026-12-21).

        The 08:45 brief reads intelligence_events, but events are only
        written during scans and scans only run market hours, so the
        brief's "overnight" section was really yesterday afternoon's
        tape - nothing enters the DB between the 15:20 scan and 09:40.
        One collect pass before the brief fills that gap: Alpaca news +
        the vendor lanes + the market-wide EDGAR 8-K feed, persisted
        exactly as a scan's intel phase would persist them. No scoring,
        no funnel, no injections - the 09:40 scan stays the first full
        look; the brief just stops being a session stale on news.
        """
        disc = self.config.get("discovery", {})
        if not bool(disc.get("premarket_sweep_enabled", True)):
            return
        if self.news is None:
            return
        now = utc_now()
        try:
            symbols = await self.scanner.discovery.refresh(now=now)
        except Exception as exc:  # noqa: BLE001 - market-wide still works
            await self.log("WARN", "PREMARKET_SWEEP_UNIVERSE_FAILED",
                           str(exc)[:160])
            symbols = []
        try:
            events = await self.news.collect(
                list(symbols),
                lookback_hours=int(disc.get("news_lookback_hours", 18)),
                now=now, include_offcore=True, market_wide=True)
            n_news = sum(len(v) for v in events.values())
            stats = {**self.news.stats.as_dict(),
                     "symbols_swept": len(symbols)}
        except Exception as exc:  # noqa: BLE001 - the brief survives
            await self.log("WARN", "PREMARKET_SWEEP_FAILED", str(exc)[:200])
            return
        n_sec = 0
        if self.sec is not None and disc.get("sec_global_injection_enabled",
                                             False):
            try:
                g_events, _ = await self.sec.collect_global(
                    list(symbols), price_returns={}, now=now)
                n_sec = sum(len(v) for v in g_events.values())
            except Exception as exc:  # noqa: BLE001
                await self.log("WARN", "PREMARKET_SWEEP_SEC_FAILED",
                               str(exc)[:160])
        await self.log(
            "INFO", "PREMARKET_SWEEP",
            f"{n_news} news event(s) + {n_sec} filing event(s) persisted "
            "ahead of the brief", {**stats, "sec_events": n_sec})
        await self._refresh_earnings_calendar(reason="premarket sweep")

    async def _refresh_earnings_calendar(self, *, reason: str,
                                         only_if_stale: bool = False) -> None:
        """2026-12-28: one calendar pull a day keeps councils supplied
        with CONFIRMED dated catalysts. Failures degrade the evidence
        (yesterday's dates still serve), never a scan."""
        if self.earnings is None:
            return
        try:
            if only_if_stale and not await self.earnings.is_stale(24.0):
                return
            rows = await self.earnings.refresh(now=utc_now())
            await self.log(
                "INFO", "EARNINGS_CALENDAR_COLLECTED",
                f"{rows} confirmed earnings date(s) in the "
                f"{self.earnings.days_ahead}-day window ({reason})")
        except Exception as exc:  # noqa: BLE001 - supply, not control
            await self.log("WARN", "EARNINGS_CALENDAR_FAILED",
                           f"{reason}: {exc}"[:200])

    async def _dated_events(self, symbol: str) -> list[dict[str, Any]]:
        """Scheduled-event facts for one candidate's evidence package."""
        if self.earnings is None:
            return []
        try:
            return await self.earnings.upcoming(symbol, now=utc_now())
        except Exception as exc:  # noqa: BLE001 - advisory section only
            await self.log("WARN", "EARNINGS_LOOKUP_FAILED",
                           f"{symbol}: {exc}"[:160])
            return []

    async def premarket_brief(self) -> None:
        """v2.5 §8: one session-context call. Context only, never scoring.

        Idempotent per session date (the strategist reuses a stored brief),
        so an intraday restart re-loads rather than re-spends.
        """
        if self.premarket is None:
            return
        await self.morning_reset()
        # 2026-12-21: fill intelligence_events with the actual overnight
        # before the brief reads them. Failures inside degrade the brief's
        # context, never block it.
        await self.premarket_intel_sweep()
        brief = None
        try:
            brief = await self.premarket.daily_brief(
                session_id=self.summary.session_id)
        except Exception as exc:  # noqa: BLE001 - normal scan continues
            await self.log("WARN", "PREMARKET_FAILED", str(exc)[:200])
        if brief is not None:
            self.session_briefing = brief.as_context()
            await self.log("INFO", "PREMARKET_BRIEF",
                           f"{brief.session_bias}, "
                           f"confidence {brief.confidence:.2f}")
        # 2026-12-21: the operator's morning email, built on the brief
        # (or without one when generation failed). Reporting-only; its
        # own run() never raises, but belt-and-braces here anyway.
        if self.morning_email is not None:
            produced = False
            try:
                produced = bool(await self.morning_email.run(brief))
            except Exception as exc:  # noqa: BLE001
                await self.log("WARN", "MORNING_EMAIL_FAILED",
                               str(exc)[:200])
            await self._after_morning_email(produced)

    async def _morning_email_sent_today(self) -> bool:
        start_et = to_et(utc_now()).replace(hour=0, minute=0, second=0,
                                            microsecond=0)
        row = await self.db.fetchone(
            "SELECT 1 AS present FROM system_events "
            "WHERE event_type = 'MORNING_EMAIL_SENT' AND occurred_at >= ? "
            "LIMIT 1", (start_et.astimezone(timezone.utc).isoformat(),))
        return row is not None

    async def _after_morning_email(self, produced: bool) -> None:
        """F28: schedule one bounded retry when the edition did not go out.

        Dec 30: a four-minute WiFi gap at 08:45 cost the whole day's
        email - a chain that ran-and-failed was never retried (the F25
        catch-up covers only one that never ran). The retry re-enters
        premarket_brief, which is idempotent per session date, so a
        half-failed chain heals instead of double-running. Delivery is
        judged by the MORNING_EMAIL_SENT event when SMTP is configured,
        because run() also returns True for a written-but-unsent copy.
        """
        if self.morning_email is None:
            return
        delivered = produced
        if self.morning_email.settings.has_smtp():
            delivered = await self._morning_email_sent_today()
        plan = plan_email_retry(
            delivered=delivered,
            attempted=self.email_retry_attempted,
            now_utc=utc_now(),
            retry_minutes=int(
                self.morning_email.cfg.get("retry_minutes", 15)))
        if plan.action == "schedule":
            self.email_retry_at = plan.retry_at
            self.email_retry_attempted = True
            await self.log("INFO", "MORNING_EMAIL_RETRY_SCHEDULED",
                           f"no edition went out; one re-attempt at "
                           f"{to_et(plan.retry_at):%H:%M} ET")
        elif plan.action == "exhausted":
            self.email_retry_at = None
            await self.log("WARN", "MORNING_EMAIL_RETRY_EXHAUSTED",
                           "the retry also produced no edition; done for "
                           "today (the 10:00 watchdog is the backstop)")
        elif plan.action == "too_late":
            self.email_retry_at = None
            await self.log("INFO", "MORNING_EMAIL_RETRY_SKIPPED",
                           "no edition went out, but the morning window "
                           "is over; not retrying this late")
        else:
            self.email_retry_at = None

    async def run_morning_email_retry(self) -> None:
        """F28: the pulse-fired re-attempt, bounded to one per day.

        Re-checks delivery first: an F25 wake catch-up may have re-run
        the chain meanwhile (a failed brief leaves no PREMARKET_BRIEF
        event, so _briefed_today says no) and already sent today's
        edition - re-entering then would send it twice.
        """
        self.email_retry_at = None
        if self.morning_email is None:
            return
        if (self.morning_email.settings.has_smtp()
                and await self._morning_email_sent_today()):
            await self.log("INFO", "MORNING_EMAIL_RETRY_SKIPPED",
                           "edition already delivered by another path")
            return
        await self.log("INFO", "MORNING_EMAIL_RETRY",
                       "re-running the morning chain (one bounded retry)")
        await self.premarket_brief()

    async def _councils_remaining_today(self) -> int:
        """Enforce the tier's max_councils_per_day, which nothing did.

        Counted from decisions created today (ET), so a restart cannot
        reset the cap.
        """
        cap = int(self.tiers.tier_config().get("max_councils_per_day", 12))
        day_start_et = to_et(utc_now()).replace(hour=0, minute=0, second=0,
                                                microsecond=0)
        # Calibration lifecycles are plumbing trades: no analysts, no PM,
        # no Red Team. They must not consume the LLM-spend budget this
        # cap exists to protect.
        row = await self.db.fetchone(
            "SELECT COUNT(*) AS n FROM decisions WHERE created_at >= ? "
            "AND COALESCE(candidate_track, '') != 'CALIBRATION'",
            (day_start_et.astimezone(timezone.utc).isoformat(
                timespec="microseconds"),))
        used = int((row or {}).get("n") or 0)
        return max(0, cap - used)

    async def _market_regime(self) -> dict[str, Any] | None:
        """Deterministic market trend, computed once per ET date.

        SPY's last COMPLETED daily close vs its 20-day SMA (completed =
        dated before today, so a partial same-day bar never flips the
        gate intraday). Unavailable data disables the gate for the day
        rather than guessing (effectiveness batch, 2026-12-11).
        """
        today = to_et(utc_now()).date().isoformat()
        if self._regime_date == today:
            return self._regime
        self._regime_date = today
        self._regime = None
        cfg = self.config.get("regime_gate", {})
        if not bool(cfg.get("enabled", False)):
            return None
        window = int(cfg.get("sma_days", 20))
        try:
            bars = await self.orders.api.get_stock_bars(
                ["SPY"], "1Day",
                utc_now() - timedelta(days=window * 3), utc_now())
            series = sorted((str(b.get("t", ""))[:10], float(b.get("c") or 0))
                            for b in bars.get("SPY", []) if b.get("c"))
            closes = [c for d, c in series if d < today]
            self._regime = sma_trend(closes, window=window)
            if self._regime is None:
                await self.log("WARN", "REGIME_UNAVAILABLE",
                               f"only {len(closes)} completed SPY closes; "
                               "counter-regime gate inert today")
            else:
                await self.log("INFO", "REGIME_COMPUTED",
                               f"SPY {self._regime['last_close']} vs "
                               f"SMA{window} {self._regime['sma']} -> "
                               f"{self._regime['trend']}", self._regime)
        except Exception as exc:  # noqa: BLE001 - gate degrades to inert
            await self.log("WARN", "REGIME_UNAVAILABLE",
                           f"SPY bars failed ({exc})"[:160])
        return self._regime

    async def _options_governor(self, nav: float) -> GovernorState:
        """The options sleeve's loss governor, assessed from its own
        closed trades since the configured anchor. Never raises: an
        unreadable ledger means NORMAL plus a warning, because a broken
        brake must not become a broken desk."""
        cfg = governor_cfg(self.risk_config)
        try:
            if not cfg.get("enabled", True):
                return GovernorState(reason="governor disabled")
            anchor = str(cfg.get("effective_from", "2026-12-12"))
            rows = await self.db.fetchall(
                "SELECT closed_at, realized_pnl FROM trade_journal "
                "WHERE closed_at IS NOT NULL AND closed_at >= ? "
                "ORDER BY closed_at ASC", (anchor,))
            halt_flag = bool(await self.db.get_state(
                "governor_halt_options", default=False))
            state = assess_governor(
                [(r["closed_at"], float(r["realized_pnl"] or 0))
                 for r in rows], nav, cfg, halt_flag)
            if state.tripped_halt and not halt_flag:
                await self.db.set_state("governor_halt_options", True)
                await self.log(
                    "WARN", "GOVERNOR_HALT",
                    f"options sleeve HALTED: {state.reason}; no new "
                    "entries until the operator clears it "
                    "(scripts/governor_clear.py)",
                    {"consecutive_losses": state.consecutive_losses,
                     "window_pnl": state.window_pnl})
            latch = f"{to_et(utc_now()).date()}:{state.level}"
            if state.level != "NORMAL" and latch not in self._gov_logged:
                self._gov_logged.add(latch)
                await self.log(
                    "WARN", f"GOVERNOR_{state.level}",
                    f"options loss governor {state.level}: {state.reason}",
                    {"consecutive_losses": state.consecutive_losses,
                     "window_pnl": state.window_pnl,
                     "window_drawdown_pct": state.window_drawdown_pct})
            return state
        except Exception as exc:  # noqa: BLE001
            await self.log("WARN", "GOVERNOR_FAILED", str(exc)[:200])
            return GovernorState(reason="assessment failed; NORMAL assumed")

    async def _allocate_council_seats(
            self, finalists: Sequence[CandidateFeatures],
            max_councils: int,
            market_trend: str | None = None) -> list[CandidateFeatures]:
        """Choose which finalists get council seats, not just the top N.

        Two live 09-02 findings: nine seats went to symbols that had
        already PM-abstained the same day on unchanged evidence, and in
        the 15:00Z scan every seat went to catalyst-less MOMENTUM
        candidates while the only EVENT candidate ranked 4th, unheard.
        Score order stays primary; this skips deterministic re-runs and
        guarantees the top EVENT finalist one seat when one exists.
        """
        if max_councils <= 0 or not finalists:
            return []
        cfg = self.config.get("council_seats", {})
        cooldown_h = float(cfg.get("abstain_cooldown_hours", 2.0))
        rescore = float(cfg.get("abstain_rescore_delta", 4.0))
        rejection_h = float(cfg.get("rejection_cooldown_hours", 4.0))
        reentry_h = float(cfg.get("reentry_cooldown_hours", 24.0))
        # Effectiveness batch (2026-12-11): three cheap gates ahead of the
        # LLM spend. EVENT-only (lifetime: MOMENTUM options -$5,851/96 vs
        # EVENT -$3,986/74 - the catalyst-free majority bleeds hardest;
        # skipped names still reach the stock sleeve), a score floor
        # (Dec 7-11: a 78 floor keeps ~5-6 councils/day of the ~20 run),
        # and no catalyst-free candidacy against the computed trend.
        require_event = bool(cfg.get("options_require_event_track", False))
        score_floor = float(cfg.get("min_council_score", 0.0))
        regime_cfg = self.config.get("regime_gate", {})
        regime_gated = bool(regime_cfg.get("counter_regime_requires_event",
                                           False))
        skipped_track = skipped_floor = skipped_regime = 0
        option_held = {p.symbol
                       for p in getattr(self.monitor, "tracked", []) or []}

        eligible: list[CandidateFeatures] = []
        for candidate in finalists:
            track = str(candidate.track)
            if require_event and track not in ("EVENT", "CALIBRATION"):
                skipped_track += 1
                continue
            if (score_floor > 0 and track != "CALIBRATION"
                    and candidate.final_opportunity_score < score_floor):
                skipped_floor += 1
                continue
            if (regime_gated and track not in ("EVENT", "CALIBRATION")
                    and market_trend in ("UP", "DOWN")):
                direction = str(candidate.direction)
                if ((market_trend == "UP" and direction == "BEARISH")
                        or (market_trend == "DOWN"
                            and direction == "BULLISH")):
                    skipped_regime += 1
                    continue
            # F5 (2026-12-11): a name with an OPEN options position does
            # not get another options council seat - the Constitution's
            # RISK_SYMBOL_STACKED would refuse it anyway; skipping here
            # saves the council spend (ARM, 12-11: re-counciled 2h after
            # entry with ARM still open; only budget arithmetic stopped a
            # second spread).
            if candidate.symbol in option_held:
                await self.log(
                    "INFO", "COUNCIL_SKIP_OPEN_POSITION",
                    f"{candidate.symbol}: options position already open; "
                    "seat passes on")
                continue
            # Options re-entry cooldown (2026-12-11): a symbol that CLOSED
            # an options trade recently is not re-counciled. Six same-name
            # re-entry attempts Dec 7-11 (CRWD 13 minutes after its own
            # stop; BMNR 4.5h after, passing PM AND Red Team with only an
            # unfilled walk in the way). The stock sleeve had this gate;
            # the options track did not.
            if reentry_h > 0:
                cutoff_c = (utc_now()
                            - timedelta(hours=reentry_h)).isoformat()
                closed = await self.db.fetchone(
                    "SELECT t.closed_at, t.exit_reason FROM trade_journal t "
                    "JOIN decisions d ON d.decision_id = t.decision_id "
                    "WHERE d.symbol = ? AND t.closed_at IS NOT NULL "
                    "AND t.closed_at >= ? "
                    "ORDER BY t.closed_at DESC LIMIT 1",
                    (candidate.symbol, cutoff_c))
                if closed is not None:
                    await self.log(
                        "INFO", "COUNCIL_SKIP_RECENT_EXIT",
                        f"{candidate.symbol}: closed "
                        f"{str(closed.get('exit_reason') or '?')} at "
                        f"{str(closed['closed_at'])[:16]}Z within "
                        f"{reentry_h:.0f}h; seat passes on")
                    continue
            # Hackathon review idea #2 (deterministic half): a thesis the
            # Risk Constitution refused or the Red Team vetoed does not
            # re-consume a council seat the same session. Only genuine
            # refusals count - infrastructure failures (model timeouts,
            # schema errors) and unfilled walks stay retryable.
            if rejection_h > 0:
                cutoff_r = (utc_now()
                            - timedelta(hours=rejection_h)).isoformat()
                refused = await self.db.fetchone(
                    "SELECT gate_id, occurred_at FROM gate_rejections "
                    "WHERE symbol = ? AND direction = ? AND occurred_at >= ? "
                    "AND (stage = 'RISK' OR gate_id = 'RED_TEAM_VETO') "
                    "ORDER BY occurred_at DESC LIMIT 1",
                    (candidate.symbol, str(candidate.direction), cutoff_r))
                if refused is not None:
                    await self.log(
                        "INFO", "COUNCIL_SKIP_RECENT_REJECTION",
                        f"{candidate.symbol}: {refused['gate_id']} at "
                        f"{str(refused['occurred_at'])[:16]}Z within "
                        f"{rejection_h:.0f}h; seat passes on")
                    continue
            recent = None
            if cooldown_h > 0:
                cutoff = (utc_now()
                          - timedelta(hours=cooldown_h)).isoformat()
                recent = await self.db.fetchone(
                    "SELECT p.created_at, s.final_opportunity_score AS score "
                    "FROM trade_proposals p "
                    "JOIN decisions d ON d.decision_id = p.decision_id "
                    "LEFT JOIN candidate_scores s "
                    "  ON s.candidate_id = d.candidate_id "
                    "WHERE d.symbol = ? AND p.trade = 0 "
                    "  AND p.created_at >= ? "
                    "ORDER BY p.created_at DESC LIMIT 1",
                    (candidate.symbol, cutoff))
            if recent is not None:
                then = recent.get("score")
                # 2026-12-18: the escape is DIRECTIONAL. abs() let natural
                # freshness decay re-earn a seat (RKLB 12-17: abstained at
                # 85.7, re-seated 35 minutes later at 80.2 because
                # |85.7-80.2| >= 4 - the same 8-K, aged, produced an
                # identical abstention for another $0.07). Only evidence
                # that got materially STRONGER re-earns the council.
                not_improved = (then is not None
                                and (candidate.final_opportunity_score
                                     - float(then)) < rescore)
                if not_improved:
                    await self.log(
                        "INFO", "COUNCIL_SKIP_RECENT_ABSTAIN",
                        f"{candidate.symbol}: abstained at "
                        f"{recent['created_at'][:16]}Z, score "
                        f"{candidate.final_opportunity_score:.1f} vs "
                        f"{float(then):.1f} then; evidence not materially "
                        "improved; seat passes on")
                    continue
            eligible.append(candidate)

        if skipped_track or skipped_floor or skipped_regime:
            await self.log(
                "INFO", "COUNCIL_SEAT_FILTERS",
                f"{skipped_track} non-EVENT, {skipped_floor} below the "
                f"{score_floor:.0f} score floor, {skipped_regime} "
                "counter-regime: filtered before any council spend "
                "(unseated finalists still reach the stock sleeve)",
                {"market_trend": market_trend})

        seats = list(eligible[:max_councils])
        if cfg.get("reserve_event_seat", True) and seats:
            if not any(str(c.track) == "EVENT" for c in seats):
                top_event = next((c for c in eligible
                                  if str(c.track) == "EVENT"), None)
                if top_event is not None:
                    await self.log(
                        "INFO", "COUNCIL_EVENT_SEAT_RESERVED",
                        f"{top_event.symbol} takes the last seat over "
                        f"{seats[-1].symbol}: a real catalyst outranks "
                        "a marginal momentum seat")
                    seats[-1] = top_event
        return seats

    async def full_scan(self) -> None:
        """One complete funnel pass, then councils on the survivors."""
        if self._scan_lock.locked():
            await self.log("WARN", "SCAN_SKIPPED",
                           "previous scan still running")
            return

        async with self._scan_lock:
            await self.morning_reset()

            # F20 (2026-12-11): fixed cron slots do not know about early
            # closes. A 13:30 scan on a 13:00-close day would funnel a
            # closed market; the cutoff latch below shifts with the close.
            now_et = to_et(utc_now())
            to_close = minutes_to_close(utc_now())
            if to_close is None or to_close <= 0:
                await self.log("WARN", "SCAN_SKIPPED_MARKET_CLOSED",
                               "scan slot falls outside the trading session "
                               f"(minutes_to_close={to_close})")
                return
            if not self.cutoff_reached:
                cutoff_cfg = (self.risk_config.get("hard", {})
                              .get("new_trade_cutoff_et", "15:35"))
                cutoff_t = effective_cutoff_time(now_et.date(),
                                                 parse_et_time(cutoff_cfg))
                if now_et.time() >= cutoff_t:
                    self.cutoff_reached = True
                    await self.log(
                        "INFO", "NEW_TRADE_CUTOFF",
                        f"effective cutoff {cutoff_t:%H:%M} ET reached "
                        "(early-close aware); no further entries",
                        {"trades_opened": self.summary.trades_opened})

            # 2026-12-28: a desk that started mid-day (or thawed) still
            # needs dated catalysts; the sweep only runs at 08:45.
            await self._refresh_earnings_calendar(
                reason="scan staleness check", only_if_stale=True)

            scan_id = make_scan_id()
            self.summary.scans += 1
            rejections = RejectionLog(
                self.db, self.tiers.config_version, self.tiers.tier,
                rejected_shadows=self.rejected_shadows)

            portfolio = await self._portfolio_state()
            if portfolio is None:
                await self.log("ERROR", "SCAN_ABORTED",
                               "could not read account state")
                return

            # F21 (2026-12-11): the funnel runs under a hard deadline. The
            # Dec 1-4 degraded-pool episode produced 266-336 MINUTE scans -
            # each request slow but alive, so no per-request timeout ever
            # tripped - which starved councils for four sessions. A slot
            # that cannot finish inside the budget is sacrificed loudly;
            # the next slot starts clean.
            scan_started = utc_now().timestamp()
            budget_s = float(self.config.get("schedule", {})
                             .get("scan_budget_seconds", 900))
            warn_s = float(self.config.get("schedule", {})
                           .get("scan_warn_seconds", 420))

            async def bounded(coro: Awaitable[Any], phase: str) -> Any:
                remaining = scan_started + budget_s - utc_now().timestamp()
                if remaining <= 0:
                    raise TimeoutError(phase)
                try:
                    return await asyncio.wait_for(coro, timeout=remaining)
                except asyncio.TimeoutError as exc:
                    raise TimeoutError(phase) from exc

            # Discovery runs here so news can be fetched for the dynamic
            # universe, not just Core. scanner.run() refreshes again, which
            # costs two screener requests and keeps the scanner's contract
            # unchanged.
            now = utc_now()
            try:
                symbols = await bounded(
                    self.scanner.discovery.refresh(now=now), "discovery")
                (intel, benchmark_return, _, raw_events,
                 sec_global) = await bounded(
                    self._gather_intelligence(symbols, now), "intelligence")
                news_inj, sec_inj = self._inject_offcore_news(
                    symbols, intel, raw_events, now, sec_symbols=sec_global)
                if news_inj or sec_inj:
                    await self.log("INFO", "NEWS_INJECTION",
                                   f"{news_inj} news + {sec_inj} sec-filing "
                                   "off-universe injection(s)",
                                   {"scan_id": scan_id, "news": news_inj,
                                    "sec": sec_inj})

                result = await bounded(self.scanner.run(
                    scan_id, tier=self.tiers.tier, intel_by_symbol=intel,
                    benchmark_return=benchmark_return, now=now), "funnel")
            except TimeoutError as exc:
                elapsed = utc_now().timestamp() - scan_started
                await self.log(
                    "ERROR", "SCAN_TIMEOUT",
                    f"scan exceeded its {budget_s:.0f}s budget in the "
                    f"{exc} phase after {elapsed:.0f}s; slot sacrificed",
                    {"scan_id": scan_id, "phase": str(exc),
                     "elapsed_seconds": round(elapsed, 1),
                     "budget_seconds": budget_s})
                return
            await self.scanner.persist(result)

            elapsed = utc_now().timestamp() - scan_started
            if elapsed > warn_s:
                await self.log(
                    "WARN", "SCAN_SLOW",
                    f"scan took {elapsed:.0f}s against a {warn_s:.0f}s "
                    "healthy bound; watch the next slots (F21 signature)",
                    {"scan_id": scan_id,
                     "elapsed_seconds": round(elapsed, 1)})
            await self.log("INFO", "SCAN_COMPLETE",
                           f"{len(result.final)} final candidates",
                           {"scan_id": scan_id,
                            "duration_seconds": round(elapsed, 1),
                            "discovery": len(result.discovery_symbols),
                            "stage0": len(result.stage0),
                            "prescored": len(result.prescored),
                            "final": len(result.final),
                            "event_track": sum(
                                1 for c in result.final
                                if str(c.track) == "EVENT"),
                            "benchmark_return": round(benchmark_return, 5),
                            "tier": self.tiers.tier})

            # Idea #5: refresh the ETF cohort's chain-implied priors (the
            # per-symbol freshness gate lives inside) and idea #2's outcome
            # feedback. Both are deterministic evidence; a failure costs
            # the section, never the scan.
            prior_map: dict[str, Any] = {}
            if self.priors is not None:
                try:
                    prior_map = await self.priors.compute_cohort(utc_now())
                except Exception as exc:  # noqa: BLE001
                    await self.log("WARN", "PRIORS_FAILED", str(exc)[:200])
            outcomes_block = None
            try:
                outcomes_block = await recent_outcomes(self.db)
            except Exception as exc:  # noqa: BLE001
                await self.log("WARN", "OUTCOMES_BLOCK_FAILED",
                               str(exc)[:200])

            # Effectiveness batch (2026-12-11): the desk's own lessons and
            # its agents' measured calibration ride into every council;
            # the computed trend gates counter-regime candidacies; the
            # loss governor brakes entries after streaks. All fenced -
            # a failure costs the section, never the scan.
            lessons_block = None
            try:
                lessons_block = await lessons_in_force(self.db)
            except Exception as exc:  # noqa: BLE001
                await self.log("WARN", "LESSONS_BLOCK_FAILED", str(exc)[:200])
            calibration_block = None
            try:
                calibration_block = await self.db.get_state(
                    CALIBRATION_STATE_KEY)
                if not isinstance(calibration_block, dict):
                    calibration_block = None
            except Exception as exc:  # noqa: BLE001
                await self.log("WARN", "CALIBRATION_BLOCK_FAILED",
                               str(exc)[:200])
            regime = await self._market_regime()
            market_trend = regime.get("trend") if regime else None
            governor = await self._options_governor(portfolio.equity)

            allowed, reason = self.can_open()
            per_scan = int(
                self.tiers.tier_config().get("max_councils_per_scan", 3))
            remaining_today = await self._councils_remaining_today()
            max_councils = min(per_scan, remaining_today)
            if remaining_today <= 0:
                await self.log("WARN", "COUNCIL_DAY_CAP",
                               "daily council cap reached; scan recorded, "
                               "no councils started")
            if governor.blocks_entries:
                # No options councils while halted: the Constitution would
                # reject every one, and a rejected council still costs the
                # full LLM spend. The stock sleeve runs its own governor.
                max_councils = 0

            councils_started = 0
            seats = await self._allocate_council_seats(
                result.final, max_councils, market_trend=market_trend)
            for candidate in seats:
                structures = result.structures_for(candidate.symbol)
                if not structures:
                    continue
                councils_started += 1

                self.summary.candidates_evaluated += 1
                # The PM's most common abstain reason was "no underlying
                # price level to anchor an invalidation on" - because the
                # evidence carried scores but never the price itself.
                spot = structures[0].underlying_price
                history = None
                try:
                    history = await symbol_session_history(
                        self.db, candidate.symbol)
                except Exception as exc:  # noqa: BLE001 - advisory section
                    await self.log("WARN", "SYMBOL_HISTORY_FAILED",
                                   f"{candidate.symbol}: {exc}"[:200])
                builder = EvidenceBuilder(
                    candidate=candidate,
                    intel_events=raw_events.get(candidate.symbol, []),
                    structures=structures,
                    portfolio_state=self._portfolio_summary(portfolio),
                    recent_outcomes=outcomes_block,
                    symbol_history=history,
                    market_prior=prior_map.get(candidate.symbol),
                    lessons_in_force=lessons_block,
                    analyst_calibration=calibration_block,
                    market_summary={
                        "tier": self.tiers.tier,
                        "underlying_price": spot,
                        "market_trend": market_trend,
                        "note": ("underlying_price is the live spot at "
                                 "scan time; structure breakevens and "
                                 "strikes below are real, current levels "
                                 "usable for invalidation rules. "
                                 "market_trend is SPY vs its 20-day SMA; "
                                 "a counter-trend proposal without a "
                                 "dated catalyst is refused at risk."),
                    },
                    scheduled_events=await self._dated_events(
                        candidate.symbol),
                    session_briefing=self.session_briefing)

                # Must match the ID the scanner wrote into candidate_scores,
                # or decisions.candidate_id violates its foreign key after
                # the council has already run.
                outcome = await self.orchestrator.evaluate_candidate(
                    candidate, result.candidate_ids[candidate.symbol],
                    structures, builder, portfolio, self.summary.session_id,
                    equity_confidence=DataConfidence.HIGH,
                    option_confidence=DataConfidence.HIGH,
                    rejections=rejections, execute=allowed,
                    risk_scale=governor.risk_scale,
                    market_trend=market_trend,
                    governor_halted=governor.blocks_entries)

                self.summary.councils_run += 1
                self.summary.outcomes.append(outcome)
                self.summary.cost_usd += outcome.cost_usd
                if outcome.traded:
                    self.summary.trades_opened += 1
                    allowed, reason = self.can_open()
                    # A fill invalidates the scan-start snapshot: later
                    # councils in the same scan must see the new position
                    # in every count and dollar cap (2026-11-03: three
                    # same-scan fills ran the book to 7 open against the
                    # max of 5). A failed re-read keeps the stale state -
                    # degrade, never abort the scan.
                    refreshed = await self._portfolio_state()
                    if refreshed is not None:
                        portfolio = refreshed

            # Stock sleeve (2026-10-30): finalists the options seats never
            # reached can still carry a thesis as LONG SHARES. Same
            # analysts, same Red Team, deterministic sizing off the PM's
            # own stop. Fenced: a sleeve failure never costs the scan.
            if (self.sleeves is not None
                    and getattr(self.sleeves, "enabled", False)
                    and getattr(self.sleeves.stock, "enabled", False)):
                try:
                    stock_opened = await self._express_stock_sleeve(
                        result, seats, raw_events, portfolio, prior_map,
                        outcomes_block, rejections, allowed,
                        market_trend=market_trend,
                        lessons_block=lessons_block,
                        calibration_block=calibration_block)
                    if stock_opened:
                        await self.log("INFO", "STOCK_SLEEVE_OPENED",
                                       f"{stock_opened} share position(s) "
                                       "opened", {"scan_id": scan_id})
                except Exception as exc:  # noqa: BLE001
                    await self.log("WARN", "STOCK_SLEEVE_FAILED",
                                   str(exc)[:200])

            written = await rejections.flush()
            # The snapshot was persisted before the councils ran; without
            # this update every funnel row claimed zero councils.
            await self.db.execute(
                "UPDATE funnel_snapshots SET councils_started=? "
                "WHERE scan_id=?", (councils_started, scan_id))
            await self.log("INFO", "SCAN_REJECTIONS",
                           f"{written} gate rejections recorded",
                           {"scan_id": scan_id,
                            "councils_started": councils_started})

    async def _express_stock_sleeve(self, result: Any,
                                    seats: Sequence[CandidateFeatures],
                                    raw_events: dict[str, list[Any]],
                                    portfolio: PortfolioState,
                                    prior_map: dict[str, Any],
                                    outcomes_block: dict[str, Any] | None,
                                    rejections: RejectionLog,
                                    allowed: bool,
                                    market_trend: str | None = None,
                                    lessons_block: dict[str, Any] | None = None,
                                    calibration_block: dict[str, Any] | None = None) -> int:
        """Offer unheard finalists to the stock sleeve's equity councils."""
        seated = {c.symbol for c in seats}
        option_held = {p.symbol for p in self.monitor.tracked}
        leftovers = [c for c in result.final
                     if c.symbol not in seated and c.symbol not in option_held]
        if not leftovers:
            return 0

        async def stock_builder(candidate: CandidateFeatures
                                ) -> EvidenceBuilder:
            structures = result.structures_for(candidate.symbol)
            spot = structures[0].underlying_price if structures else None
            if not spot:
                try:
                    snaps = await self.market.snapshots([candidate.symbol])
                    snap = snaps.get(candidate.symbol)
                    spot = (float(snap.signal_price() or snap.mid or 0.0)
                            if snap else None)
                except Exception:  # noqa: BLE001 - sleeve gate catches it
                    spot = None
            history = None
            try:
                history = await symbol_session_history(self.db,
                                                       candidate.symbol)
            except Exception:  # noqa: BLE001 - advisory section only
                history = None
            return EvidenceBuilder(
                candidate=candidate,
                intel_events=raw_events.get(candidate.symbol, []),
                structures=structures,
                portfolio_state=self._portfolio_summary(portfolio),
                market_summary={
                    "tier": self.tiers.tier,
                    "underlying_price": spot,
                    "market_trend": market_trend,
                    "note": ("underlying_price is the live spot; your "
                             "PRICE stop must sit 1.5-12% below it. "
                             "market_trend is SPY vs its 20-day SMA."),
                },
                scheduled_events=await self._dated_events(candidate.symbol),
                session_briefing=self.session_briefing,
                recent_outcomes=outcomes_block,
                symbol_history=history,
                market_prior=prior_map.get(candidate.symbol),
                lessons_in_force=lessons_block,
                analyst_calibration=calibration_block)

        # Sizing runs against WHOLE-account equity: the sleeve owns 30% of
        # the account, not 30% of the options desk's NAV.
        equity = self._account_equity or portfolio.equity
        return await self.sleeves.stock.consider(
            leftovers, result.candidate_ids, equity, stock_builder,
            self.summary.session_id, self.tiers.config_version,
            rejections=rejections, execute=allowed and not self.dry_run,
            market_trend=market_trend)

    def _inject_offcore_news(self, universe_symbols: Sequence[str],
                             intel: dict[str, IntelSummary],
                             raw_events: dict[str, list[Any]],
                             now: datetime,
                             sec_symbols: set[str] | frozenset[str]
                             = frozenset()) -> tuple[int, int]:
        """Spec §10.2: fresh material evidence may inject an off-universe
        symbol - news-tagged, or (F23b) a market-wide EDGAR filer, which
        carries DiscoverySource.SEC_EVENT so the track classifier and the
        discovery ledger both see the lane.

        The injection only enters the pool; every eligibility, data-density
        and quality gate still applies downstream. No headline can generate
        an order. Returns (news admissions, sec admissions).
        """
        if not self.config.get("discovery", {}).get(
                "event_injection_enabled", True):
            return 0, 0
        universe = {s.upper() for s in universe_symbols}
        news_injected = sec_injected = 0
        for symbol, summary in intel.items():
            sym = symbol.upper()
            if sym in universe or not summary.has_material_catalyst:
                continue
            events = raw_events.get(symbol, [])
            headline = ""
            if events:
                facts = getattr(events[0], "extracted_facts", None) or [""]
                headline = str(facts[0])[:80]
            if sym in sec_symbols:
                source = DiscoverySource.SEC_EVENT
                reason = (f"sec filing injection: {headline}"
                          if headline else "material sec filing")
            else:
                source = DiscoverySource.ALPACA_NEWS
                reason = (f"news injection: {headline}"
                          if headline else "material news")
            admitted = self.scanner.discovery.universe.inject(
                Injection(symbol=sym, source=source, reason=reason), now)
            if admitted:
                if source is DiscoverySource.SEC_EVENT:
                    sec_injected += 1
                else:
                    news_injected += 1
        return news_injected, sec_injected

    async def breadth_check(self) -> None:
        """Widen the search. Never touches quality thresholds."""
        transitions = [t for t in self.tiers.evaluate(utc_now())
                       if t.startswith("BREADTH")]
        if transitions:
            await self.tiers.persist_changes(self.db, transitions,
                                             self.risk_config)
            self.summary.tier_changes.extend(transitions)
            await self.log("INFO", "BREADTH_EXPANDED", ", ".join(transitions),
                           {"breadth_level": self.tiers.breadth_level})

    async def tier_check(self) -> None:
        """Relax quality gates, only after breadth has already expanded."""
        transitions = self.tiers.evaluate(utc_now())
        if transitions:
            await self.tiers.persist_changes(self.db, transitions,
                                             self.risk_config)
            self.summary.tier_changes.extend(transitions)
            await self.log("INFO", "TIER_CHANGED", ", ".join(transitions),
                           {"tier": self.tiers.tier,
                            "config_version": self.tiers.config_version})

    async def monitor_positions(self) -> None:
        decisions = await self.monitor.poll(execute=not self.dry_run)
        for decision_id, exit_decision in decisions:
            if exit_decision.should_exit:
                await self.log("INFO", "EXIT_DECISION",
                               f"{decision_id}: {exit_decision.reason}",
                               {"detail": exit_decision.detail,
                                "advisory": exit_decision.advisory})
        # Stock-sleeve positions ride the same cadence: stop (confirmed),
        # target, time stop. Fenced so a sleeve error never costs the
        # options monitor.
        if (self.sleeves is not None
                and getattr(self.sleeves, "enabled", False)
                and self.sleeves.stock.tracked):
            try:
                await self.sleeves.stock.poll(execute=not self.dry_run)
            except Exception as exc:  # noqa: BLE001
                await self.log("WARN", "STOCK_MONITOR_FAILED",
                               str(exc)[:200])

    async def etf_rebalance(self) -> None:
        """Daily ETF-sleeve band check. Trades only when a leg drifts.

        Runs against WHOLE-account equity (the sleeve owns 30% of the
        account), skips on halt and in dry runs, and logs the plan either
        way so a quiet day is still auditable.
        """
        if self.sleeves is None or not getattr(self.sleeves, "enabled",
                                               False):
            return
        if not self.sleeves.etf.enabled:
            return
        await self.morning_reset()
        if self.halted or self.dry_run:
            await self.log("INFO", "ETF_REBALANCE_SKIPPED",
                           "halted" if self.halted else "dry run")
            return
        account = await self.orders.api.get_account()
        equity = float(account.get("equity", 0) or 0)
        if equity <= 0:
            await self.log("ERROR", "ETF_REBALANCE_SKIPPED",
                           "could not read account equity")
            return
        summary = await self.sleeves.etf.rebalance(equity, execute=True)
        await self.log(
            "INFO", "ETF_REBALANCE",
            f"{len(summary.get('fills', []))} fill(s), "
            f"{len(summary.get('unfilled', []))} unfilled, "
            f"{summary.get('orders_planned', 0)} planned", summary)

    async def mark_shadows(self) -> None:
        """Mark every open shadow variant on one schedule.

        Same cycle, same method, every variant, or the attribution
        arithmetic compares things that were valued differently. Rejected
        shadows ride the same cycle for the same reason.
        """
        rows = await self.db.fetchall(
            "SELECT DISTINCT decision_id FROM shadow_trades "
            "WHERE status = 'OPEN'")
        now = utc_now()
        for row in rows:
            decision_id = row["decision_id"]
            await self.shadows.mark_all(decision_id, now)
            result = self.shadows.compute(decision_id, now)
            if result is not None:
                await self.shadows.persist(result)

        if self.rejected_shadows is not None:
            try:
                await self.rejected_shadows.mark_open(now)
            except Exception as exc:  # noqa: BLE001 - measurement only
                await self.log("WARN", "REJECTED_SHADOW_MARK_FAILED",
                               str(exc)[:200])

        # 2026-12-28: the abstention ledger rides the same cycle. Opening
        # is cheap SQL every pass; marking is daily-close data, so once an
        # hour is already generous.
        if self.abstention_shadows is not None:
            try:
                opened = await self.abstention_shadows.open_new(now)
                if opened:
                    await self.log(
                        "INFO", "ABSTENTION_SHADOW_OPENED",
                        f"{opened} abstained council(s) now shadow-tracked")
                stale = (self._abstention_marked_at is None
                         or (now - self._abstention_marked_at
                             ).total_seconds() >= 3600)
                if stale:
                    result = await self.abstention_shadows.mark_open(now)
                    self._abstention_marked_at = now
                    if result.get("closed"):
                        await self.log(
                            "INFO", "ABSTENTION_SHADOW_SUMMARY",
                            f"{result['closed']} shadow(s) reached day 10 "
                            "and closed this pass",
                            await self.abstention_shadows.summary())
            except Exception as exc:  # noqa: BLE001 - measurement only
                await self.log("WARN", "ABSTENTION_SHADOW_FAILED",
                               str(exc)[:200])

    async def enforce_cutoff(self) -> None:
        self.cutoff_reached = True
        await self.log("INFO", "NEW_TRADE_CUTOFF",
                       "no further entries this session",
                       {"trades_opened": self.summary.trades_opened})

    async def competition_flatten(self) -> None:
        """Realized P&L in the submission beats open marks.

        Fires only on the configured flatten date. A run started after
        the competition, or with --no-flatten, carries positions
        overnight under the normal exit rules.
        """
        flatten_at = competition_flatten_at(self.risk_config)
        if flatten_at is None or to_et(utc_now()).date() != flatten_at.date():
            return
        outcomes = await self.monitor.flatten_all(
            ExitReason.COMPETITION_FLATTEN)
        await self.log("WARN", "COMPETITION_FLATTEN",
                       f"closed {len(outcomes)} position(s)")

    async def post_close(self) -> None:
        performance = await self.journal.performance()
        report = self.summary.report()
        await self.log("INFO", "SESSION_REPORT",
                       f"{report['trades_opened']} trades, "
                       f"${report['cost_usd']:.4f} spend",
                       {"report": report, "performance": performance,
                        "budget": self.budget.summary()})

        # Sleeve bookkeeping: nightly per-symbol snapshots so the sleeve
        # P&L series exists for the reviews, plus the isolation numbers in
        # the log. Measurement only; fenced.
        if self.sleeves is not None and getattr(self.sleeves, "enabled",
                                                False):
            try:
                written = await self.sleeves.snapshot_all()
                acct = await self.sleeves.accounting()
                await self.log(
                    "INFO", "SLEEVE_SNAPSHOT",
                    f"{written} row(s); sleeve MV "
                    f"${acct.sleeve_market_value:,.0f}, invested "
                    f"${acct.net_invested:,.0f}, P&L "
                    f"${acct.sleeve_pnl_total:,.0f}",
                    {"open_stock_positions": len(self.sleeves.stock.tracked)})
            except Exception as exc:  # noqa: BLE001
                await self.log("WARN", "SLEEVE_SNAPSHOT_FAILED",
                               str(exc)[:200])

        # Rhetoric audits (idea #4, reporting-only): grade today's PM
        # citations and exit claims; findings land in rhetoric_audits.
        try:
            audit_summary = await rhetoric.run_nightly(self.db, self.config)
            if audit_summary.get("claims") or audit_summary.get("exits"):
                await self.log("INFO", "RHETORIC_AUDIT_DONE",
                               json.dumps(audit_summary, default=str)[:300])
        except Exception as exc:  # noqa: BLE001
            await self.log("WARN", "RHETORIC_AUDIT_FAILED", str(exc)[:200])

        # Idea #5 nightly discipline: Brier-score every prior whose expiry
        # passed, and on/after the cohort review date write the one-shot
        # ETF cohort review for the operator. Measurement only; fenced.
        if self.priors is not None:
            try:
                scored = await self.priors.score_due()
                if scored:
                    await self.log("INFO", "PRIORS_SCORED",
                                   f"{scored} chain prior(s) Brier-scored "
                                   "against realized closes")
                review_path = await self.priors.maybe_cohort_review()
                if review_path:
                    await self.log(
                        "WARN", "ETF_COHORT_REVIEW",
                        f"three-week ETF cohort review written to "
                        f"{review_path}; operator review requested")
            except Exception as exc:  # noqa: BLE001
                await self.log("WARN", "PRIORS_POST_CLOSE_FAILED",
                               str(exc)[:200])

        # Analyst calibration (effectiveness batch, 2026-12-11): score
        # every matured bull/bear/PM prediction against realized forward
        # closes, then publish the rolling record for tomorrow's councils.
        # Measurement only; fenced.
        cal_cfg = calibration_cfg(self.config)
        if bool(cal_cfg.get("enabled", True)):
            try:
                counts = await score_due(self.db, self.orders.api, cal_cfg)
                summary_block = await rolling_summary(self.db, cal_cfg)
                if summary_block is not None:
                    await self.db.set_state(CALIBRATION_STATE_KEY,
                                            summary_block)
                await self.log(
                    "INFO", "ANALYST_CALIBRATION",
                    f"{counts.get('scored', 0)} prediction(s) scored, "
                    f"{counts.get('pending', 0)} not yet matured",
                    {k: v for k, v in (summary_block or {}).items()
                     if k not in ("note",)})
            except Exception as exc:  # noqa: BLE001
                await self.log("WARN", "ANALYST_CALIBRATION_FAILED",
                               str(exc)[:200])

        # Benchmark line (effectiveness batch, 2026-12-11): the desk
        # states its own alpha each night instead of leaving the SPY
        # comparison to the weekly review. Baseline seeds once and holds.
        bench_cfg = self.config.get("benchmark", {})
        if bool(bench_cfg.get("enabled", False)):
            try:
                symbols = [str(s).upper()
                           for s in bench_cfg.get("symbols", ["SPY", "QQQ"])]
                equity = self._account_equity
                if equity <= 0:
                    account = await self.orders.api.get_account()
                    equity = float(account.get("equity", 0) or 0)
                bars = await self.orders.api.get_stock_bars(
                    symbols, "1Day", utc_now() - timedelta(days=12),
                    utc_now())
                latest = {s: float(rows[-1].get("c") or 0)
                          for s, rows in (bars or {}).items() if rows}
                baseline = await self.db.get_state("benchmark_baseline")
                if not isinstance(baseline, dict):
                    baseline = {"date": to_et(utc_now()).date().isoformat(),
                                "equity": round(equity, 2),
                                **{s: latest.get(s) for s in symbols}}
                    await self.db.set_state("benchmark_baseline", baseline)
                    await self.log("INFO", "BENCHMARK_BASELINE_SET",
                                   "benchmark baseline seeded", baseline)
                report = compute_benchmark(equity, baseline, latest)
                if report is not None:
                    await self.log("INFO", "BENCHMARK_REPORT",
                                   f"desk {report['desk_return_pct']:+.2f}% "
                                   "vs benchmarks since "
                                   f"{report.get('since')}", report)
            except Exception as exc:  # noqa: BLE001
                await self.log("WARN", "BENCHMARK_FAILED", str(exc)[:200])

        # v2.5 §21: lessons -> at most one challenger proposal -> shadow
        # evaluation -> deterministic performance -> promotion
        # recommendation. Non-load-bearing: every step is fenced inside
        # the service, and a total failure costs the evolution cycle, not
        # the session report above it.
        if self.evolution is not None:
            try:
                summary = await self.evolution.post_close_cycle()
                await self.log("INFO", "EVOLUTION_CYCLE", str(summary)[:300])
            except Exception as exc:  # noqa: BLE001
                await self.log("WARN", "EVOLUTION_CYCLE_FAILED",
                               str(exc)[:200])

    # ---- helpers ------------------------------------------------------

    async def _gather_intelligence(
        self, symbols: Sequence[str], now: datetime
    ) -> tuple[dict[str, IntelSummary], float, dict[str, float],
               dict[str, list[Any]], set[str]]:
        """Fetch news and price response for the discovery universe.

        Returns (intel by symbol, benchmark return, day returns, raw
        events, SEC-global injectable symbols).

        Every failure path returns empty rather than raising. A news outage
        degrades every candidate to the MOMENTUM track, which is a worse
        scan but still a scan; letting it abort would cost the whole cycle.
        """
        empty: dict[str, IntelSummary] = {}
        try:
            snapshots = await self.market.snapshots(list(symbols))
        except Exception as exc:  # noqa: BLE001
            await self.log("WARN", "INTEL_SNAPSHOTS_FAILED", str(exc)[:200])
            return empty, 0.0, {}, {}, set()

        returns: dict[str, float] = {}
        for symbol, snap in snapshots.items():
            prev_close = snap.prev_close
            price = snap.quote.signal_price() or snap.mid
            if prev_close and price and prev_close > 0:
                returns[symbol] = (price - prev_close) / prev_close

        benchmark = returns.get(
            self.universe_config.get("benchmarks", {}).get("broad", "SPY"), 0.0)

        if self.news is None:
            return empty, benchmark, returns, {}, set()

        disc_cfg = self.config.get("discovery", {})
        try:
            events = await self.news.collect(
                list(symbols),
                lookback_hours=int(disc_cfg.get("news_lookback_hours", 8)),
                price_returns=returns, now=now,
                include_offcore=bool(
                    disc_cfg.get("event_injection_enabled", True)),
                market_wide=bool(
                    disc_cfg.get("event_injection_enabled", True)))
        except Exception as exc:  # noqa: BLE001
            await self.log("WARN", "INTEL_COLLECT_FAILED", str(exc)[:200])
            return empty, benchmark, returns, {}, set()

        # SEC EDGAR rides the same sweep (§10.1). A collector failure costs
        # SEC coverage for one cycle, never the scan.
        if self.sec is not None:
            try:
                sec_events = await self.sec.collect(
                    list(symbols),
                    lookback_hours=int(self.config.get("sec", {}).get(
                        "lookback_hours", 24)),
                    price_returns=returns, now=now)
                for symbol, evs in sec_events.items():
                    events.setdefault(symbol, []).extend(evs)
                if self.sec.stats.events or self.sec.stats.errors:
                    await self.log("INFO", "SEC_COLLECTED",
                                   f"{self.sec.stats.events} filing events",
                                   self.sec.stats.as_dict())
            except Exception as exc:  # noqa: BLE001
                await self.log("WARN", "SEC_COLLECT_FAILED", str(exc)[:200])

        # F23b (2026-12-14): the market-wide EDGAR lane. First-party
        # catalyst supply for off-universe filers, immune to news-vendor
        # swaps. Failure costs the lane for one sweep, never the scan.
        sec_global: set[str] = set()
        if (self.sec is not None and disc_cfg.get(
                "sec_global_injection_enabled", False)):
            try:
                g_events, g_info = await self.sec.collect_global(
                    list(symbols), price_returns=returns, now=now)
                for symbol, evs in g_events.items():
                    events.setdefault(symbol, []).extend(evs)
                sec_global = set(g_info.get("injectable", set()))
                g_stats = g_info.get("stats", {})
                if g_events or g_stats.get("errors"):
                    await self.log(
                        "INFO", "SEC_GLOBAL_COLLECTED",
                        f"{g_stats.get('events_new', 0)} new filing "
                        f"event(s), {g_stats.get('events_reserved', 0)} "
                        f"re-served, {len(sec_global)} injectable",
                        g_stats)
            except Exception as exc:  # noqa: BLE001
                await self.log("WARN", "SEC_GLOBAL_FAILED", str(exc)[:200])

        intel = {symbol: summarize_intel(evs)
                 for symbol, evs in events.items() if evs}
        material = sum(1 for s in intel.values() if s.has_material_catalyst)
        await self.log(
            "INFO", "INTEL_COLLECTED",
            f"{self.news.stats.events} events, {material} material",
            {**self.news.stats.as_dict(), "benchmark_return": benchmark})
        # The scorer needs summaries; the evidence builder needs the raw
        # events. Returning only summaries left every Catalyst analyst
        # reporting an empty intelligence set.
        return intel, benchmark, returns, dict(events), sec_global

    async def _portfolio_state(self) -> PortfolioState | None:
        # MCP first when available, REST otherwise. ControlPlane records
        # which transport served the call, so the MCP share is measured.
        account: Any = None
        if self.control is not None:
            try:
                account = await self.control.get_account()
            except Exception:  # noqa: BLE001
                account = None
        # MCP may return a wrapped or non-dict payload. An unreadable
        # control-plane response must never abort the scan: fall through to
        # REST, which is the authoritative source anyway.
        if not isinstance(account, dict) or "equity" not in account:
            try:
                account = await self.orders.api.get_account()
            except Exception as exc:  # noqa: BLE001
                await self.log("ERROR", "ACCOUNT_READ_FAILED", str(exc)[:200])
                return None
        if not isinstance(account, dict):
            return None

        equity = float(account.get("equity", 0) or 0)
        if equity <= 0:
            return None
        day_start = float(account.get("last_equity", equity) or equity)

        # Sleeve isolation (2026-10-30): the Constitution sizes and halts
        # against the OPTIONS DESK'S capital, not the whole account. At
        # 60% beta exposure an ordinary red market day would otherwise
        # trip drawdown halts the options book did nothing to earn.
        #   options_nav = account_equity - (sleeve_mv - sleeve_invested)
        # With no sleeve activity the adjustment is exactly zero, and a
        # failed accounting read degrades to whole-account equity (the
        # pre-sleeve behavior) rather than aborting the scan. Same-day
        # REALIZED sleeve P&L is not in the intraday split; the error is
        # bounded by that day's sleeve sells and heals at the session
        # boundary (see sleeves/accounting.py).
        self._account_equity = equity
        self._sleeve_pnl_total = 0.0
        if self.sleeves is not None and getattr(self.sleeves, "enabled",
                                                False):
            try:
                acct = await self.sleeves.accounting()
                self._sleeve_pnl_total = acct.sleeve_pnl_total
                equity = equity - acct.sleeve_pnl_total
                day_start = day_start - (acct.sleeve_pnl_total
                                         - acct.intraday_pl)
            except Exception as exc:  # noqa: BLE001 - degrade, never abort
                await self.log("WARN", "SLEEVE_ACCOUNTING_FAILED",
                               str(exc)[:200])
        if equity <= 0 or day_start <= 0:
            return None

        peak = await self.db.get_state("peak_equity", default=equity)
        peak = max(float(peak or equity), equity)
        await self.db.set_state("peak_equity", peak)
        await self.db.set_state("day_start_equity", day_start)

        open_rows = await self.db.fetchall(
            "SELECT t.decision_id, t.qty, t.entry_debit, d.symbol "
            "FROM trade_journal t "
            "LEFT JOIN decisions d ON d.decision_id = t.decision_id "
            "WHERE t.status = 'OPEN'")
        open_risk = sum(float(r["entry_debit"] or 0) * 100
                        * int(r["qty"] or 0) for r in open_rows)

        # Per-sector open risk. Without it the 4% sector cap compared every
        # new trade against zero and concentration never accumulated.
        sector_map = self.risk_config.get("sectors", {})
        sector_risk: dict[str, float] = {}
        sector_counts: dict[str, int] = {}
        for r in open_rows:
            sector = sector_of(str(r.get("symbol") or ""), sector_map)
            dollars = float(r["entry_debit"] or 0) * 100 * int(r["qty"] or 0)
            sector_risk[sector] = sector_risk.get(sector, 0.0) + dollars
            sector_counts[sector] = sector_counts.get(sector, 0) + 1

        return PortfolioState(
            equity=equity, day_start_equity=day_start, peak_equity=peak,
            open_risk_dollars=open_risk,
            sector_risk_dollars=sector_risk,
            sector_position_counts=sector_counts,
            open_position_count=len(open_rows),
            open_decision_ids={r["decision_id"] for r in open_rows},
            open_symbols={str(r.get("symbol") or "") for r in open_rows
                          if r.get("symbol")})

    def _portfolio_summary(self, state: PortfolioState) -> dict[str, Any]:
        out = {
            "equity": round(state.equity, 2),
            "open_positions": state.open_position_count,
            "open_risk_pct": round(
                state.open_risk_dollars / state.equity * 100, 3),
            "daily_drawdown_pct": round(state.daily_drawdown_pct, 3),
        }
        if abs(self._account_equity - state.equity) > 0.01:
            out["equity_note"] = (
                "equity above is the OPTIONS DESK's own NAV; the account "
                "also runs ETF and stock sleeves whose P&L is excluded "
                "from it by design")
            out["account_equity"] = round(self._account_equity, 2)
            out["sleeve_pnl_total"] = round(self._sleeve_pnl_total, 2)
        return out


# ======================================================================

def build_scheduler(session: TradingSession,
                    config: SchedulerConfig) -> AsyncIOScheduler:
    """Wire the timetable. Every job is isolated and non-overlapping."""
    scheduler = AsyncIOScheduler(timezone=ET)

    def add(func: Callable[[], Awaitable[None]], trigger: Any,
            job_id: str) -> None:
        scheduler.add_job(
            _guarded(session, func, job_id), trigger, id=job_id,
            max_instances=1, misfire_grace_time=MISFIRE_GRACE,
            coalesce=True, replace_existing=True)

    def cron(hhmm: str) -> CronTrigger:
        moment = parse_et_time(hhmm)
        return CronTrigger(day_of_week="mon-fri", hour=moment.hour,
                           minute=moment.minute, timezone=ET)

    add(session.premarket_brief, cron(config.briefing_time),
        "premarket_brief")

    add(session.refresh_discovery, cron(config.discovery_refresh),
        "discovery_refresh")

    for index, hhmm in enumerate(config.scan_times):
        add(session.full_scan, cron(hhmm), f"scan_{index}")

    for index, hhmm in enumerate(config.breadth_checks):
        add(session.breadth_check, cron(hhmm), f"breadth_{index}")

    for index, hhmm in enumerate(config.tier_checks):
        add(session.tier_check, cron(hhmm), f"tier_{index}")

    add(session.monitor_positions,
        IntervalTrigger(seconds=config.monitor_seconds, timezone=ET),
        "position_monitor")

    add(session.mark_shadows,
        IntervalTrigger(seconds=config.event_loop_seconds, timezone=ET),
        "shadow_marks")

    add(session.enforce_cutoff, cron(config.new_trade_cutoff), "cutoff")
    if competition_flatten_at(getattr(session, "risk_config", None)) is not None:
        add(session.competition_flatten, cron(config.flatten_time), "flatten")
    add(session.post_close, cron(config.lessons_time), "post_close")

    sleeves = getattr(session, "sleeves", None)
    if sleeves is not None and getattr(sleeves, "enabled", False) \
            and sleeves.etf.enabled:
        etf_time = (session.config.get("sleeves", {}).get("etf", {})
                    .get("rebalance_time_et", "10:05"))
        add(session.etf_rebalance, cron(etf_time), "etf_rebalance")

    return scheduler


def _guarded(session: TradingSession, func: Callable[[], Awaitable[None]],
             job_id: str) -> Callable[[], Awaitable[None]]:
    """Wrap a job so a failure is recorded and the scheduler survives.

    An exception in the 11:30 scan must not cost the 13:30 scan or the
    position monitor running between them.
    """

    async def wrapper() -> None:
        # Intraday jobs do nothing on a holiday or a weekend. The
        # position monitor is exempt: it is the desk's liveness loop -
        # its per-poll heartbeat feeds the launcher's staleness guard
        # (F15) seven days a week - and the stale-quote gate (F16)
        # keeps closed-market evaluation inert.
        if job_id != "position_monitor" and not is_trading_day(et_now().date()):
            return
        try:
            await func()
        except Exception as exc:  # noqa: BLE001 - isolation is the point
            try:
                await session.log(
                    "ERROR", "JOB_FAILED",
                    f"{job_id}: {type(exc).__name__}: {exc}"[:400],
                    {"job_id": job_id})
            except Exception:  # noqa: BLE001
                pass
            print(f"[scheduler] {job_id} failed: "
                  f"{type(exc).__name__}: {exc}", flush=True)

    return wrapper
