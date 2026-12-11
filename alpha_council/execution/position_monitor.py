"""
Alpha Council v2.5 - position monitoring and exits.

The governing constraint: exits are driven by the UNDERLYING, which is
real-time on IEX, never by option marks, which come from a delayed and
derived Indicative feed.

That is not a stylistic preference. If option data goes stale or blocked
mid-session, a system whose stops depend on option prices has no way to
exit. Every primary trigger here is computable from the underlying alone,
so positions remain manageable when the options feed degrades and when both
LLM providers are down.

Option-based triggers exist but are ADVISORY: they only fire when data
quality is HIGH or MEDIUM, and they can never be the sole reason a
position stays open.

Place at: alpha_council/execution/position_monitor.py
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Sequence

from alpha_council.alpaca.market_data import MarketDataService
from alpha_council.db.engine import Database
from alpha_council.execution.order_manager import ExecutionOutcome, OrderManager
from alpha_council.journal.trade_journal import TradeJournal
from alpha_council.models.enums import (
    CandidateTrack,
    DataConfidence,
    Direction,
    ExitReason,
    MarkMethod,
    StrategyType,
)
from alpha_council.models.trading import InvalidationRule, OptionStructure
from alpha_council.utils.time import (
    competition_flatten_at,
    is_flatten_due,
    is_rth,
    iso_utc,
    minutes_since_open,
    minutes_to_close,
    to_et,
    trading_days_elapsed,
    utc_now,
)

ADVISORY_CONFIDENCES = {DataConfidence.HIGH, DataConfidence.MEDIUM}

# F18 (2026-12-11): exits that harvest or wind down a position have hours
# of runway and retry every poll; only thesis-failure exits should pay the
# urgent walk's full concession to the raw bid/ask cross. CAT (12-11): a
# target exit at 09:46 conceded 22% in 76 seconds at the widest spreads of
# the day and turned the desk's first target hit into a -$130 loser.
PATIENT_EXIT_REASONS = {ExitReason.UNDERLYING_TARGET, ExitReason.PROFIT_TARGET,
                        ExitReason.TIME_STOP}


@dataclass(slots=True)
class MonitoredPosition:
    decision_id: str
    symbol: str
    structure: OptionStructure
    qty: int
    entry_debit: float
    opened_at: datetime
    invalidation: list[InvalidationRule] = field(default_factory=list)
    horizon_days: int = 5
    track: CandidateTrack = CandidateTrack.MOMENTUM
    # First-breach time per invalidation rule index, carried between polls
    # so a rule with a confirmation window ("for 30 consecutive minutes")
    # fires only after a continuous breach, never on one tick.
    breach_since: dict[int, datetime] = field(default_factory=dict)

    @property
    def direction(self) -> Direction:
        return self.structure.strategy.direction

    @property
    def short_strike(self) -> float:
        return self.structure.short_leg.strike

    @property
    def max_profit(self) -> float:
        return self.structure.max_profit_per_spread

    def dte(self, now: datetime) -> int:
        return (self.structure.expiration - to_et(now).date()).days

    def unrealized(self, mark: float) -> float:
        return round((mark - self.entry_debit) * 100.0 * self.qty, 2)


@dataclass(slots=True)
class ExitDecision:
    should_exit: bool
    reason: ExitReason | None = None
    detail: str = ""
    advisory: bool = False
    triggers_evaluated: list[str] = field(default_factory=list)

    @property
    def gate_id(self) -> str:
        return f"EXIT_{self.reason}" if self.reason else "EXIT_NONE"


def evaluate_exit(position: MonitoredPosition, underlying: float,
                  now: datetime, config: dict[str, Any],
                  spread_mark: float | None = None,
                  option_confidence: DataConfidence = DataConfidence.BLOCKED,
                  vwap: float | None = None) -> ExitDecision:
    """Pure exit evaluation. No I/O, no LLM, fully testable.

    Primary triggers use the underlying only. Secondary triggers use the
    option mark and are skipped entirely unless data quality permits.
    """
    exits = config.get("exits", {})
    primary = exits.get("primary", {})
    secondary = exits.get("secondary", {})
    evaluated: list[str] = []

    # --- competition flatten: unconditional, but only on its date ----
    # The anchor comes from hard.competition_flatten_at (null disables
    # it). A bare ">=" against a past anchor would close every position
    # opened after the competition within one poll.
    if is_flatten_due(now, competition_flatten_at(config)):
        return ExitDecision(True, ExitReason.COMPETITION_FLATTEN,
                            "competition flatten time reached",
                            triggers_evaluated=["COMPETITION_FLATTEN"])
    evaluated.append("COMPETITION_FLATTEN")

    # --- time stop --------------------------------------------------
    time_stop_dte = int(primary.get("time_stop_dte", 2))
    dte = position.dte(now)
    evaluated.append("TIME_STOP")
    if dte <= time_stop_dte:
        return ExitDecision(True, ExitReason.TIME_STOP,
                            f"{dte} DTE at or below the {time_stop_dte} floor",
                            triggers_evaluated=evaluated)

    # --- underlying target -------------------------------------------
    evaluated.append("UNDERLYING_TARGET")
    if primary.get("underlying_target_at_short_strike", True):
        if position.direction is Direction.BULLISH:
            hit = underlying >= position.short_strike
        else:
            hit = underlying <= position.short_strike
        if hit:
            return ExitDecision(
                True, ExitReason.UNDERLYING_TARGET,
                f"underlying {underlying:.2f} reached the short strike "
                f"{position.short_strike:.2f}",
                triggers_evaluated=evaluated)

    # --- PM invalidation ---------------------------------------------
    evaluated.append("UNDERLYING_INVALIDATION")
    if primary.get("honor_pm_invalidation_rules", True):
        fired = check_invalidation(
            position.invalidation, underlying, vwap, position.opened_at, now,
            breach_since=position.breach_since,
            default_confirm_minutes=float(
                primary.get("vwap_invalidation_confirm_minutes", 30)),
            close_window_minutes=float(
                primary.get("close_confirm_window_minutes", 15)))
        if fired is not None:
            return ExitDecision(True, ExitReason.UNDERLYING_INVALIDATION,
                                fired, triggers_evaluated=evaluated)

    # --- advisory option-based triggers -------------------------------
    required = {DataConfidence(c) for c in
                secondary.get("require_data_confidence", ["HIGH", "MEDIUM"])}
    if spread_mark is None or option_confidence not in (required
                                                        or ADVISORY_CONFIDENCES):
        # Option data is unusable. The position stays managed by the
        # underlying triggers above; it is never stranded.
        return ExitDecision(False, detail="option data unusable for advisory "
                                          "triggers", triggers_evaluated=evaluated)

    evaluated.append("PROFIT_TARGET")
    target_pct = float(secondary.get("profit_target_pct_of_max", 0.55))
    profit_per_spread = (spread_mark - position.entry_debit) * 100.0
    if position.max_profit > 0 and profit_per_spread >= target_pct * position.max_profit:
        return ExitDecision(
            True, ExitReason.PROFIT_TARGET,
            f"${profit_per_spread:.2f}/spread is {target_pct:.0%} of the "
            f"${position.max_profit:.2f} maximum",
            advisory=True, triggers_evaluated=evaluated)

    evaluated.append("PREMIUM_STOP")
    stop_pct = float(secondary.get("premium_stop_pct_of_entry", 0.45))
    if spread_mark <= stop_pct * position.entry_debit:
        return ExitDecision(
            True, ExitReason.PREMIUM_STOP,
            f"mark {spread_mark:.2f} at or below {stop_pct:.0%} of the "
            f"{position.entry_debit:.2f} entry debit",
            advisory=True, triggers_evaluated=evaluated)

    return ExitDecision(False, triggers_evaluated=evaluated)


def check_invalidation(rules: Sequence[InvalidationRule], underlying: float,
                       vwap: float | None, opened_at: datetime,
                       now: datetime,
                       breach_since: dict[int, datetime] | None = None,
                       default_confirm_minutes: float = 0.0,
                       close_window_minutes: float = 15.0) -> str | None:
    """Evaluate PM invalidation rules against the underlying.

    Rules referencing anything the system cannot observe in real time are
    skipped rather than guessed at. The PM prompt forbids option-price
    rules for exactly this reason.

    A VWAP rule compares the UNDERLYING to the session VWAP, falling back
    to the PM's reference level when no session VWAP is available. (It
    used to compare the session VWAP to the PM's snapshot of it, which
    fired the moment the two drifted a tick apart - DRAM, 2026-09-04,
    closed 19 seconds after entry.) The live VWAP governs only during the
    ENTRY session: each later session recomputes VWAP from fresh bars,
    which can sit dollars from the level the PM was watching (INTC,
    2026-11-03: exited against a 61.76 day-2 VWAP while the recorded
    invalidation level was 63.75), so overnight the rule hardens into a
    PRICE rule at the recorded threshold. A breach must hold for a
    confirmation window before it fires: the minutes the PM wrote into
    the rule ("for 30 consecutive minutes"), else
    ``default_confirm_minutes`` for VWAP rules and immediately for PRICE
    and TIME rules. ``breach_since`` carries first-breach times between
    polls; a poll without a breach resets the rule's clock.
    """
    state = breach_since if breach_since is not None else {}
    for index, rule in enumerate(rules):
        if rule.threshold is None or rule.comparator is None:
            continue

        close_gated = False
        if rule.rule_type == "PRICE":
            observed, reference = underlying, rule.threshold
            # F12 (2026-12-11): honor the PM's own wording. Before this,
            # every PRICE rule fired on first touch - 12 of 12 lifetime
            # exits on "closes below X" rules fired intraday, ~-$1,334
            # attributable. Precedence: an explicit written hold ("for 30
            # minutes") > an intraday-bar close ("two 15-minute closes" ->
            # hold one bar) > session-close wording ("closes below",
            # "daily close" -> can only fire in the last minutes of the
            # session, when price ~= close) > bare level (fires on touch).
            explicit = _confirm_minutes(rule.description, -1.0)
            bar = _bar_close_minutes(rule.description)
            if explicit >= 0:
                confirm = explicit
            elif bar is not None:
                confirm = bar
            elif _is_close_worded(rule.description):
                confirm, close_gated = 0.0, True
            else:
                confirm = 0.0
        elif rule.rule_type == "VWAP":
            observed = underlying
            same_session = to_et(now).date() == to_et(opened_at).date()
            reference = (vwap if vwap is not None and same_session
                         else rule.threshold)
            confirm = _confirm_minutes(rule.description,
                                       default_confirm_minutes)
        elif rule.rule_type == "TIME":
            # F19 (2026-12-11): elapsed TRADING days, not wall-clock days.
            # "Exit after three trading days" on a Friday open used to
            # fire Monday morning because the weekend counted as 2.0.
            observed = trading_days_elapsed(opened_at, now)
            reference = rule.threshold
            confirm = 0.0
        else:
            # CATALYST and COMPOSITE rules need evidence the monitor does
            # not carry. They are handled by the council, not here.
            continue

        if not _comparator_fires(observed, rule.comparator, reference):
            state.pop(index, None)          # a breach must be continuous
            continue
        since = state.setdefault(index, now)
        held_minutes = (now - since).total_seconds() / 60.0
        if held_minutes < confirm:
            continue                        # breached, not yet confirmed
        if close_gated:
            to_close = minutes_to_close(now)
            if to_close is None or to_close > close_window_minutes:
                continue                    # breached, but not near a close
        return (f"{rule.rule_type} invalidation: {observed:.2f} "
                f"{rule.comparator} {reference:.2f} held {held_minutes:.0f}m"
                f"{' (close-confirmed)' if close_gated else ''} "
                f"({rule.description[:60]})")
    return None


def _confirm_minutes(description: str, default: float) -> float:
    """Minutes a breach must persist before the rule fires.

    Honors the PM's own wording ("for 30 consecutive minutes", "for 15
    min") when present; otherwise ``default``.
    """
    match = re.search(r"\bfor\s+(\d+)\s*(?:consecutive\s+)?min",
                      description or "", re.IGNORECASE)
    return float(match.group(1)) if match else default


_BAR_CLOSE = re.compile(
    r"\b(\d{1,3})\s*[-\s]?\s*min(?:ute)?s?\b[^.;]{0,30}?\bclos",
    re.IGNORECASE)

_CLOSE_WORDED = re.compile(
    r"(?:\bdaily\s+close\b|\bclosing\s+price\b|\bat\s+the\s+close\b"
    r"|\bon\s+a\s+clos|\bclosing\s+basis\b|\bend[-\s]of[-\s]day\b"
    r"|\bcloses?\s+(?:the\s+)?(?:day|session)\b"
    r"|\bclos(?:e|es|ed|ing)\s+(?:back\s+)?(?:at\s+or\s+)?"
    r"(?:below|above|under|over|beneath|through)\b)",
    re.IGNORECASE)


def _bar_close_minutes(description: str) -> float | None:
    """Bar size when the rule is worded against intraday-bar closes.

    "two consecutive 15-minute closes at or above X" cannot be verified
    bar-by-bar from a quote poll, but requiring the breach to HOLD one
    bar's width is the faithful mechanical floor: a one-tick wick no
    longer counts as a close.
    """
    match = _BAR_CLOSE.search(description or "")
    return float(match.group(1)) if match else None


def _is_close_worded(description: str) -> bool:
    """True when the PM wrote the rule against the SESSION close.

    "closes below", "daily close above", "on a closing basis" - wording
    the old evaluator ignored, firing on first touch instead (F12).
    Proximity wording ("close to the level") does not match: the close
    verb must come with a direction.
    """
    return bool(_CLOSE_WORDED.search(description or ""))


def _comparator_fires(observed: float, comparator: str,
                      threshold: float) -> bool:
    return {
        "LT": observed < threshold,
        "LTE": observed <= threshold,
        "GT": observed > threshold,
        "GTE": observed >= threshold,
    }.get(comparator, False)


def monitor_gap_warning(last_poll_at: datetime | None, now: datetime,
                        warn_minutes: float) -> str | None:
    """A poll loop that was silent for a long stretch must say so.

    The 2-minute cadence only holds while the process runs and the host
    is awake; a machine suspend (2026-11-04: battery sleep, 03:51-06:01
    ET) stops it with no error anywhere. The gap itself is the only
    observable fact, so it is measured and reported when polling resumes.
    """
    if last_poll_at is None or warn_minutes <= 0:
        return None
    gap = (now - last_poll_at).total_seconds() / 60.0
    if gap < warn_minutes:
        return None
    return (f"no poll for {gap:.0f} minutes (host suspend or upstream "
            f"stall): positions were unmonitored; exits re-evaluate now")


class PositionMonitor:
    """Polls open positions and exits them on deterministic rules."""

    def __init__(self, db: Database, market: MarketDataService,
                 orders: OrderManager, journal: TradeJournal,
                 config: dict[str, Any], risk_config: dict[str, Any],
                 marks: Any = None, shadows: Any = None):
        self.db = db
        self.market = market
        self.orders = orders
        self.journal = journal
        self.config = config
        self.risk_config = risk_config
        # Optional collaborators. marks supplies CURRENT spread values so
        # closes are priced off live quotes and advisory triggers can fire;
        # shadows lets a real close freeze the counterfactual variants at
        # the same moment, so attribution stops drifting after exit.
        self.marks = marks
        self.shadows = shadows
        self._positions: dict[str, MonitoredPosition] = {}
        # Decisions whose exit is waiting for the options market to open,
        # so the wait is logged once instead of every 2-minute poll.
        self._exit_awaiting_rth: set[str] = set()
        # Patient exits deferred past the opening auction (F18), logged
        # once per episode like the RTH wait above.
        self._exit_deferred_open: set[str] = set()
        # Wall clock of the previous poll, for gap detection on resume.
        self._last_poll_at: datetime | None = None
        # Positions whose stale-quote skip was already logged this
        # episode, so a long feed stall warns once per position.
        self._stale_quote_logged: set[str] = set()

    def track(self, position: MonitoredPosition) -> None:
        self._positions[position.decision_id] = position

    def untrack(self, decision_id: str) -> None:
        self._positions.pop(decision_id, None)

    @property
    def tracked(self) -> list[MonitoredPosition]:
        return list(self._positions.values())

    async def restore(self) -> int:
        """Rebuild tracking from the database after a restart.

        A monitor that forgets its positions on restart is worse than no
        monitor: the position is live and nothing is watching it.

        The join goes through risk_evaluations.structure_id: a decision
        stores up to FIVE structures, and joining on decision_id alone
        restored an arbitrary one — wrong strikes for the underlying-target
        exit. The risk row records which structure was actually approved.
        """
        rows = await self.db.fetchall(
            "SELECT t.decision_id, t.qty, t.entry_debit, t.opened_at, "
            "t.invalidation_json, t.candidate_track, "
            "s.raw_json AS structure_json "
            "FROM trade_journal t "
            "JOIN risk_evaluations r ON r.decision_id = t.decision_id "
            "JOIN option_structures s ON s.structure_id = r.structure_id "
            "WHERE t.status='OPEN'")
        matched = {r["decision_id"] for r in rows}
        # Defensive fallback for rows with no risk evaluation (should not
        # happen for an OPEN trade, but a live position must never be
        # silently unwatched because a join came up empty).
        orphans = await self.db.fetchall(
            "SELECT t.decision_id, t.qty, t.entry_debit, t.opened_at, "
            "t.invalidation_json, t.candidate_track, "
            "s.raw_json AS structure_json "
            "FROM trade_journal t "
            "LEFT JOIN option_structures s ON s.decision_id = t.decision_id "
            "WHERE t.status='OPEN'")
        rows = list(rows) + [r for r in orphans
                             if r["decision_id"] not in matched]

        restored = 0
        for row in rows:
            if not row.get("structure_json"):
                continue
            try:
                structure = OptionStructure.model_validate_json(
                    row["structure_json"])
                rules = [InvalidationRule.model_validate(r)
                         for r in json.loads(row["invalidation_json"] or "[]")]
            except Exception:  # noqa: BLE001 - one bad row must not stop restore
                await self.db.log_event(
                    "ERROR", "position_monitor", "RESTORE_FAILED",
                    f"could not rebuild {row['decision_id']}",
                    decision_id=row["decision_id"])
                continue

            from alpha_council.utils.time import parse_alpaca_ts

            try:
                track = CandidateTrack(row.get("candidate_track")
                                       or "MOMENTUM")
            except ValueError:
                track = CandidateTrack.MOMENTUM
            self.track(MonitoredPosition(
                decision_id=row["decision_id"], symbol=structure.symbol,
                structure=structure, qty=int(row["qty"] or 0),
                entry_debit=float(row["entry_debit"] or 0.0),
                opened_at=parse_alpaca_ts(row["opened_at"]) or utc_now(),
                invalidation=rules, track=track))
            restored += 1
        return restored

    # ---- the poll ---------------------------------------------------

    async def poll(self, now: datetime | None = None,
                   execute: bool = True) -> list[tuple[str, ExitDecision]]:
        """One monitoring cycle. Returns every exit decision made."""
        now = now or utc_now()
        last_poll = self._last_poll_at
        self._last_poll_at = now
        # The launcher's liveness guard (F15) reads DB-file freshness, so
        # every poll must leave a mark even with an empty book.
        try:
            await self.db.set_state("monitor_heartbeat", now)
        except Exception:  # noqa: BLE001 - liveness must never stop polling
            pass
        decisions: list[tuple[str, ExitDecision]] = []
        if not self._positions:
            return decisions

        primary_cfg = self.risk_config.get("exits", {}).get("primary", {})
        gap_note = monitor_gap_warning(
            last_poll, now,
            float(self.risk_config.get("exits", {})
                  .get("monitor_gap_warn_minutes", 10.0)))
        if gap_note:
            await self.db.log_event("WARN", "position_monitor",
                                    "MONITOR_GAP", gap_note)

        symbols = sorted({p.symbol for p in self._positions.values()})
        snapshots = await self.market.snapshots(symbols)

        for position in list(self._positions.values()):
            snap = snapshots.get(position.symbol)
            underlying = snap.signal_price(
                self.config.get("equity", {}).get(
                    "prefer_last_trade_above_spread_pct", 0.010)
            ) if snap else None

            if underlying is None:
                # No usable underlying quote. Nothing can be evaluated
                # safely, so nothing is done. Logged, never guessed.
                await self.db.log_event(
                    "WARN", "position_monitor", "NO_UNDERLYING_QUOTE",
                    f"cannot evaluate exits for {position.symbol}",
                    decision_id=position.decision_id)
                continue

            confidence = self._equity_confidence(snap.quote_age)
            if confidence is DataConfidence.BLOCKED:
                # F16 (2026-11-21): a quote beyond the BLOCKED age bound is
                # not evidence. Post-resume snapshots served prices the
                # day's bars never printed, and six exits fired on them
                # over 11-06..17. Nothing is evaluated on stale data; the
                # position stays managed on the next fresh tick.
                if position.decision_id not in self._stale_quote_logged:
                    self._stale_quote_logged.add(position.decision_id)
                    age = ("?" if snap.quote_age is None
                           else f"{snap.quote_age:.0f}")
                    await self.db.log_event(
                        "WARN", "position_monitor", "UNDERLYING_QUOTE_STALE",
                        f"{position.symbol}: quote age {age}s exceeds the "
                        "evaluation bound; exits not evaluated this poll",
                        decision_id=position.decision_id)
                continue
            self._stale_quote_logged.discard(position.decision_id)
            vwap = await self._session_vwap(position.symbol)

            # Advisory option triggers (§18 secondary). The mark source
            # enforces its own lag and drift bounds, so a mark it returns
            # is at worst MEDIUM; no mark means the triggers stay off and
            # the underlying rules carry the position, as designed.
            spread_mark: float | None = None
            option_confidence = DataConfidence.BLOCKED
            if self.marks is not None:
                try:
                    spread_mark = await self.marks.spread_mark(
                        position.structure, MarkMethod.ADJUSTED_MID)
                except Exception:  # noqa: BLE001 - advisory only
                    spread_mark = None
                if spread_mark is not None:
                    option_confidence = DataConfidence.MEDIUM

            decision = evaluate_exit(
                position, underlying, now, self.risk_config,
                spread_mark=spread_mark,
                option_confidence=option_confidence,
                vwap=vwap)

            decisions.append((position.decision_id, decision))
            await self._record_snapshot(position, underlying, decision, now,
                                        equity_confidence=confidence)

            if decision.should_exit and execute:
                # Options trade 09:30-16:00 ET only. An exit signal on the
                # underlying can arrive outside that window (live 09-17:
                # VWAP invalidation at 16:36 ET), and submitting closes
                # into a closed options market left a resting straggler
                # plus 131 x 403 retries overnight. Keep evaluating; act
                # the moment a fill is possible. If the condition heals
                # before the open, not exiting is the rule working.
                if not is_rth(now):
                    if position.decision_id not in self._exit_awaiting_rth:
                        self._exit_awaiting_rth.add(position.decision_id)
                        await self.db.log_event(
                            "INFO", "position_monitor",
                            "EXIT_AWAITING_OPEN",
                            f"{position.symbol}: {decision.reason} fired "
                            "outside options RTH; will act at the open if "
                            "it still holds",
                            {"reason": str(decision.reason)},
                            decision_id=position.decision_id)
                    continue
                self._exit_awaiting_rth.discard(position.decision_id)
                # F18 (2026-12-11): a PATIENT exit does not trade into the
                # opening auction, where option spreads are at their daily
                # widest. CAT's 09:46 target exit crossed a morning spread
                # and gave back ~$210 vs the prior close's marks. The
                # trigger keeps re-evaluating; if it still holds minutes
                # later, the exit runs against tradeable quotes.
                avoid = float(primary_cfg.get("avoid_open_minutes", 10))
                since_open = minutes_since_open(now)
                if (decision.reason in PATIENT_EXIT_REASONS
                        and since_open is not None
                        and 0 <= since_open < avoid):
                    if position.decision_id not in self._exit_deferred_open:
                        self._exit_deferred_open.add(position.decision_id)
                        await self.db.log_event(
                            "INFO", "position_monitor",
                            "EXIT_DEFERRED_OPEN_AUCTION",
                            f"{position.symbol}: {decision.reason} holds but "
                            f"only {since_open:.0f}m since the open; walking "
                            f"after minute {avoid:.0f} when spreads tighten",
                            {"reason": str(decision.reason)},
                            decision_id=position.decision_id)
                    continue
                self._exit_deferred_open.discard(position.decision_id)
                await self.close(position, decision, now)
        return decisions

    async def _session_vwap(self, symbol: str) -> float | None:
        """Session VWAP from stored RTH bars, for VWAP invalidation rules.

        Bars refresh on the scan cadence, so this can lag by minutes; a
        slightly stale VWAP still beats silently skipping every VWAP rule
        the PM wrote, which is what passing None did.
        """
        try:
            bars = await self.market.load_bars(symbol, limit=100)
        except Exception:  # noqa: BLE001 - advisory input only
            return None
        if not bars:
            return None
        from alpha_council.quant.indicators import session_vwap, split_session

        session_bars, _ = split_session(bars)
        # Only trust a VWAP computed from the CURRENT session's bars.
        if not session_bars or to_et(session_bars[-1].timestamp).date() \
                != to_et(utc_now()).date():
            return None
        return session_vwap(session_bars)

    def _equity_confidence(self, age: float | None) -> DataConfidence:
        cfg = self.config.get("equity", {})
        if age is None or age > 120:
            return DataConfidence.BLOCKED
        if age <= float(cfg.get("pre_submit_max_lag_seconds", 5)):
            return DataConfidence.HIGH
        if age <= float(cfg.get("scan_max_lag_seconds", 30)):
            return DataConfidence.MEDIUM
        return DataConfidence.DEGRADED

    async def _record_snapshot(self, position: MonitoredPosition,
                               underlying: float, decision: ExitDecision,
                               now: datetime,
                               equity_confidence: DataConfidence
                               = DataConfidence.HIGH) -> None:
        from alpha_council.utils.ids import new_uuid

        await self.db.execute(
            "INSERT INTO position_snapshots(snapshot_id, captured_at, symbol, "
            "qty, market_value, cost_basis, unrealized_pl, unrealized_plpc, "
            "raw_json) VALUES(?,?,?,?,?,?,?,?,?)",
            (new_uuid(), iso_utc(now), position.symbol, position.qty, None,
             position.entry_debit * 100 * position.qty, None, None,
             json.dumps({"underlying": underlying,
                         "equity_confidence": str(equity_confidence),
                         "dte": position.dte(now),
                         "exit_reason": str(decision.reason)
                         if decision.reason else None,
                         "triggers": decision.triggers_evaluated})))

    async def close(self, position: MonitoredPosition,
                    decision: ExitDecision,
                    now: datetime | None = None) -> ExecutionOutcome:
        """Submit a closing order and journal the result.

        Closing a debit vertical is a net CREDIT. The walk demands a credit
        near the current adjusted mid and concedes toward the conservative
        exit — priced off CURRENT marks when the mark source can supply
        them, entry-time quotes only as a fallback.
        """
        now = now or utc_now()
        await self.db.log_event(
            "INFO", "position_monitor", "EXIT_TRIGGERED",
            f"{position.symbol}: {decision.reason} - {decision.detail}",
            {"reason": str(decision.reason), "advisory": decision.advisory},
            decision_id=position.decision_id)

        # A straggler close order from a previous walk holds the legs and
        # 403s every new submission (live 09-17). Sweep before walking;
        # a straggler that FILLED is this exit, already done.
        swept_credit = await self.orders.sweep_working_closes(
            position.decision_id)
        if swept_credit is not None:
            await self.journal.close_trade(
                position.decision_id, exit_credit=swept_credit,
                reason=decision.reason or ExitReason.MANUAL, closed_at=now)
            self.untrack(position.decision_id)
            if self.shadows is not None:
                try:
                    await self.shadows.close_decision(
                        position.decision_id, swept_credit, now)
                except Exception as exc:  # noqa: BLE001
                    await self.db.log_event(
                        "ERROR", "position_monitor", "SHADOW_CLOSE_FAILED",
                        f"{position.decision_id}: {exc}"[:300],
                        decision_id=position.decision_id)
            return ExecutionOutcome(
                decision_id=position.decision_id, filled=True,
                qty=position.qty, fill_debit=swept_credit, filled_at=now,
                final_status="filled")

        close_mid: float | None = None
        close_conservative: float | None = None
        if self.marks is not None:
            try:
                close_mid = await self.marks.spread_mark(
                    position.structure, MarkMethod.ADJUSTED_MID)
                close_conservative = await self.marks.spread_mark(
                    position.structure, MarkMethod.CONSERVATIVE)
            except Exception:  # noqa: BLE001 - fall back to entry quotes
                pass

        # F18 (2026-12-11): a patient exit (target/profit/time) concedes to
        # a FLOOR tied to the current mid, not to the raw bid/ask cross,
        # and waits longer per rung. Unfilled is acceptable: the trigger
        # re-fires next poll against fresh marks. Thesis-failure exits
        # (invalidation, premium stop) keep the urgent walk unchanged.
        patient = decision.reason in PATIENT_EXIT_REASONS
        primary_cfg = self.risk_config.get("exits", {}).get("primary", {})
        floor_pct = (float(primary_cfg.get("patient_floor_pct_of_mid", 0.85))
                     if patient else None)
        step_wait = (float(primary_cfg.get("patient_step_wait_seconds", 60))
                     if patient else None)

        # The REAL decision id, not a synthetic "{id}_x": orders.decision_id
        # is a foreign key into decisions, and the suffix made every close
        # order's audit row fail it (caught live 2026-09-02 on the first
        # journaled lifecycle). orders.intent='CLOSE' already tells the two
        # sides apart, and client order ids are random-suffixed per call.
        outcome = await self.orders.execute_with_walk(
            position.structure, position.decision_id, position.qty,
            max_allowed_debit=position.structure.natural_debit, closing=True,
            close_adjusted_mid=close_mid,
            close_conservative=close_conservative,
            close_floor_pct_of_mid=floor_pct,
            step_wait_seconds=step_wait)

        await self.orders.record_calibration(
            outcome, position.structure,
            track=position.track, direction=position.direction,
            underlying_at_submit=position.structure.underlying_price or 0.01,
            closing=True, close_adjusted_mid=close_mid,
            close_conservative=close_conservative,
            decision_id=position.decision_id)

        if outcome.filled and outcome.fill_debit is not None:
            await self.journal.close_trade(
                position.decision_id, exit_credit=outcome.fill_debit,
                reason=decision.reason or ExitReason.MANUAL, closed_at=now)
            self.untrack(position.decision_id)
            if self.shadows is not None:
                # Freeze the counterfactual variants at the same moment,
                # with the EXECUTED variant at the actual exit credit.
                try:
                    await self.shadows.close_decision(
                        position.decision_id, outcome.fill_debit, now)
                except Exception as exc:  # noqa: BLE001
                    await self.db.log_event(
                        "ERROR", "position_monitor", "SHADOW_CLOSE_FAILED",
                        f"{position.decision_id}: {exc}"[:300],
                        decision_id=position.decision_id)
        else:
            # An unfilled exit is a live risk, not a closed book. The
            # position stays tracked and will be retried next poll.
            await self.db.log_event(
                "ERROR", "position_monitor", "EXIT_NOT_FILLED",
                f"{position.symbol} exit did not fill; still open",
                {"final_status": outcome.final_status},
                decision_id=position.decision_id)
        return outcome

    async def flatten_all(self, reason: ExitReason = ExitReason.COMPETITION_FLATTEN,
                          now: datetime | None = None) -> list[ExecutionOutcome]:
        """Close everything. Used at the competition flatten and on HALT."""
        now = now or utc_now()
        outcomes = []
        for position in list(self._positions.values()):
            decision = ExitDecision(True, reason, "flatten requested")
            outcomes.append(await self.close(position, decision, now))
        return outcomes
