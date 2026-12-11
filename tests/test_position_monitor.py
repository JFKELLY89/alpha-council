"""
Alpha Council v2.5 - exit rule tests.

The property that matters most: a position stays manageable when the
options feed is unusable and when both LLM providers are down. Every
primary trigger is computable from the underlying alone.

Place at: tests/test_position_monitor.py

Run:
    uv run pytest tests/test_position_monitor.py -v
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from alpha_council.execution.position_monitor import (
    ExitDecision,
    MonitoredPosition,
    check_invalidation,
    evaluate_exit,
    monitor_gap_warning,
)
from alpha_council.models.enums import (
    DataConfidence,
    Direction,
    ExitReason,
    StrategyType,
)
from alpha_council.models.trading import InvalidationRule, OptionLeg, OptionStructure
from alpha_council.utils.time import ET

# Tuesday 2026-09-01, 11:00 ET - mid-session, well before the flatten
NOW = datetime(2026, 9, 1, 11, 0, tzinfo=ET)
EXP = date(2026, 9, 18)

RISK_CFG = {
    "exits": {
        "primary": {
            "underlying_target_at_short_strike": True,
            "honor_pm_invalidation_rules": True,
            "time_stop_dte": 2,
        },
        "secondary": {
            "profit_target_pct_of_max": 0.55,
            "premium_stop_pct_of_entry": 0.45,
            "require_data_confidence": ["HIGH", "MEDIUM"],
        },
        "never_require_llm_to_exit": True,
    }
}


def test_monitor_gap_warns_after_a_blind_window():
    # 2026-11-04: a battery sleep hid 132 minutes from the poll loop.
    note = monitor_gap_warning(NOW - timedelta(minutes=132), NOW, 10.0)
    assert note is not None
    assert "132" in note


def test_monitor_gap_quiet_on_cadence_first_poll_and_disable():
    assert monitor_gap_warning(NOW - timedelta(minutes=2), NOW, 10.0) is None
    assert monitor_gap_warning(None, NOW, 10.0) is None
    assert monitor_gap_warning(NOW - timedelta(minutes=60), NOW, 0.0) is None


def _leg(strike: float, delta: float, option_type: str = "CALL",
         side: str = "BUY") -> OptionLeg:
    letter = "C" if option_type == "CALL" else "P"
    return OptionLeg(
        symbol=f"NVDA260918{letter}{int(strike * 1000):08d}",
        underlying="NVDA", expiration=EXP, option_type=option_type,
        strike=strike, side=side,
        position_intent="buy_to_open" if side == "BUY" else "sell_to_open",
        bid=5.00, ask=5.20, raw_mid=5.10, adjusted_mid=5.10,
        quote_lag_seconds=4.0, delta=delta, open_interest=3000, volume=250)


def _structure(bullish: bool = True, expiration: date = EXP,
               dte: int = 17) -> OptionStructure:
    limit, width = 5.20, 10.0
    if bullish:
        legs = [_leg(200.0, 0.60), _leg(210.0, 0.33, side="SELL")]
        strategy = StrategyType.BULL_CALL_DEBIT
        breakeven = 200.0 + limit
    else:
        legs = [_leg(210.0, -0.60, "PUT"),
                _leg(200.0, -0.33, "PUT", side="SELL")]
        strategy = StrategyType.BEAR_PUT_DEBIT
        breakeven = 210.0 - limit

    return OptionStructure(
        structure_id="st_1", symbol="NVDA", strategy=strategy, rank=1,
        expiration=expiration, dte=dte, legs=legs, width=width,
        net_delta=0.27, raw_mid_debit=5.10, adjusted_mid_debit=5.10,
        natural_debit=5.60, staleness_buffer=0.0, initial_limit_debit=limit,
        cost_to_width_ratio=limit / width, max_loss_per_spread=limit * 100,
        max_profit_per_spread=(width - limit) * 100,
        reward_risk_ratio=(width - limit) / limit, breakeven=breakeven,
        max_quote_lag_seconds=4.0, liquidity_score=82.0,
        delta_fit_score=100.0, dte_fit_score=80.0,
        cost_efficiency_score=48.0, structure_score=78.0)


def _position(bullish: bool = True, expiration: date = EXP,
              rules: list[InvalidationRule] | None = None,
              opened_at: datetime = NOW - timedelta(days=2)
              ) -> MonitoredPosition:
    return MonitoredPosition(
        decision_id="d1", symbol="NVDA",
        structure=_structure(bullish, expiration), qty=2, entry_debit=5.20,
        opened_at=opened_at, invalidation=rules or [])


def _evaluate(position: MonitoredPosition, underlying: float, **kw
              ) -> ExitDecision:
    return evaluate_exit(position, underlying, kw.pop("now", NOW), RISK_CFG,
                         **kw)


# ======================================================================
# no exit
# ======================================================================

def test_healthy_position_stays_open():
    decision = _evaluate(_position(), underlying=204.0)
    assert not decision.should_exit
    assert decision.reason is None


def test_all_primary_triggers_are_evaluated():
    decision = _evaluate(_position(), underlying=204.0)
    for trigger in ("COMPETITION_FLATTEN", "TIME_STOP", "UNDERLYING_TARGET",
                    "UNDERLYING_INVALIDATION"):
        assert trigger in decision.triggers_evaluated


# ======================================================================
# the position is never stranded
# ======================================================================

def test_exits_work_with_no_option_data_at_all():
    """The whole reason exits are underlying-driven.

    Option feed blocked, no mark available, and the position still exits
    correctly on its underlying target.
    """
    decision = _evaluate(_position(), underlying=211.0, spread_mark=None,
                         option_confidence=DataConfidence.BLOCKED)
    assert decision.should_exit
    assert decision.reason is ExitReason.UNDERLYING_TARGET
    assert not decision.advisory


def test_blocked_option_data_does_not_block_the_time_stop():
    decision = _evaluate(_position(expiration=NOW.date() + timedelta(days=1)),
                         underlying=204.0,
                         option_confidence=DataConfidence.BLOCKED)
    assert decision.should_exit
    assert decision.reason is ExitReason.TIME_STOP


def test_unusable_option_data_reports_itself():
    decision = _evaluate(_position(), underlying=204.0, spread_mark=None)
    assert not decision.should_exit
    assert "option data unusable" in decision.detail


# ======================================================================
# underlying target
# ======================================================================

def test_bullish_exits_at_the_short_strike():
    assert not _evaluate(_position(), underlying=209.99).should_exit
    hit = _evaluate(_position(), underlying=210.00)
    assert hit.should_exit and hit.reason is ExitReason.UNDERLYING_TARGET


def test_bearish_inverts_the_target():
    bear = _position(bullish=False)
    assert not _evaluate(bear, underlying=200.01).should_exit
    hit = _evaluate(bear, underlying=200.00)
    assert hit.should_exit and hit.reason is ExitReason.UNDERLYING_TARGET


def test_bearish_does_not_exit_on_an_adverse_rally():
    """A rally against a bear put is a loss, not a profit target."""
    decision = _evaluate(_position(bullish=False), underlying=225.0)
    assert not (decision.should_exit
                and decision.reason is ExitReason.UNDERLYING_TARGET)


# ======================================================================
# time stop
# ======================================================================

def test_time_stop_fires_at_two_dte():
    at_two = _position(expiration=NOW.date() + timedelta(days=2))
    at_three = _position(expiration=NOW.date() + timedelta(days=3))
    assert _evaluate(at_two, underlying=204.0).reason is ExitReason.TIME_STOP
    assert not _evaluate(at_three, underlying=204.0).should_exit


def test_time_stop_outranks_the_advisory_profit_target():
    """Expiration risk is not negotiable against an unrealized gain."""
    position = _position(expiration=NOW.date() + timedelta(days=1))
    decision = _evaluate(position, underlying=204.0, spread_mark=8.00,
                         option_confidence=DataConfidence.HIGH)
    assert decision.reason is ExitReason.TIME_STOP


# ======================================================================
# competition flatten
# ======================================================================

def test_flatten_outranks_everything():
    after = datetime(2026, 9, 3, 15, 46, tzinfo=ET)
    decision = _evaluate(_position(), underlying=204.0, now=after)
    assert decision.should_exit
    assert decision.reason is ExitReason.COMPETITION_FLATTEN


def test_before_flatten_normal_rules_apply():
    before = datetime(2026, 9, 3, 15, 44, tzinfo=ET)
    assert not _evaluate(_position(), underlying=204.0,
                         now=before).should_exit


def test_flatten_is_inert_after_the_competition():
    # The anchor is 2026-09-03 15:45 ET. A bare ">=" would stay true on
    # every later day and close each new position within one poll.
    later = datetime(2026, 9, 4, 11, 0, tzinfo=ET)
    decision = _evaluate(_position(opened_at=later - timedelta(hours=1)),
                         underlying=204.0, now=later)
    assert not decision.should_exit
    assert "COMPETITION_FLATTEN" in decision.triggers_evaluated


def test_flatten_disabled_by_config():
    cfg = {**RISK_CFG, "hard": {"competition_flatten_at": None}}
    after = datetime(2026, 9, 3, 15, 46, tzinfo=ET)
    assert not evaluate_exit(_position(), 204.0, after, cfg).should_exit


def test_flatten_anchor_comes_from_config():
    cfg = {**RISK_CFG,
           "hard": {"competition_flatten_at": "2026-09-10T15:45:00-04:00"}}
    position = _position(expiration=date(2026, 10, 16))
    on_the_day = datetime(2026, 9, 10, 15, 46, tzinfo=ET)
    assert (evaluate_exit(position, 204.0, on_the_day, cfg).reason
            is ExitReason.COMPETITION_FLATTEN)
    old_anchor = datetime(2026, 9, 3, 15, 46, tzinfo=ET)
    assert not evaluate_exit(position, 204.0, old_anchor, cfg).should_exit


# ======================================================================
# PM invalidation
# ======================================================================

def test_price_invalidation_fires():
    rules = [InvalidationRule(rule_type="PRICE",
                              description="below prior support",
                              threshold=198.0, comparator="LT")]
    fired = _evaluate(_position(rules=rules), underlying=197.5)
    assert fired.should_exit
    assert fired.reason is ExitReason.UNDERLYING_INVALIDATION
    assert not _evaluate(_position(rules=rules), underlying=198.5).should_exit


def test_vwap_rule_compares_the_underlying_to_the_vwap():
    rules = [InvalidationRule(rule_type="VWAP", description="lost vwap",
                              threshold=203.0, comparator="LT")]
    # underlying above the live VWAP: no breach, whatever the PM's snapshot
    assert check_invalidation(rules, 204.0, 202.0, NOW, NOW) is None
    # underlying below the live VWAP: breach (no window written -> now)
    assert check_invalidation(rules, 201.0, 202.0, NOW, NOW) is not None
    # no session VWAP: the PM's reference level stands in
    assert check_invalidation(rules, 204.0, None, NOW, NOW) is None
    assert check_invalidation(rules, 202.0, None, NOW, NOW) is not None


def test_vwap_rule_hardens_to_the_recorded_threshold_overnight():
    """INTC 2026-11-03: the day-2 session VWAP printed 61.76 while the
    PM's recorded invalidation level was 63.75, and the live-VWAP
    reference exited a working position $1.85 below the PM's level."""
    rules = [InvalidationRule(rule_type="VWAP", description="reclaims vwap",
                              threshold=63.75, comparator="GT")]
    opened = NOW - timedelta(days=1)
    # above the day-2 live VWAP but below the recorded level: no breach
    assert check_invalidation(rules, 61.90, 61.76, opened, NOW) is None
    # above the recorded level on a later session: breach
    assert check_invalidation(rules, 63.80, 61.76, opened, NOW) is not None
    # during the entry session the live VWAP still governs
    assert check_invalidation(rules, 61.90, 61.76, NOW, NOW) is not None


DRAM_RULE = InvalidationRule(
    rule_type="VWAP", comparator="LT", threshold=57.7984,
    description="Exit if DRAM remains below the 57.7984 VWAP reference "
                "for 30 consecutive minutes after entry.")


def test_dram_regression_vwap_drift_is_not_a_breach():
    """2026-09-04: closed 19s after entry because the session VWAP
    (57.7983) was compared with the PM's snapshot (57.7984)."""
    position = _position(rules=[DRAM_RULE], opened_at=NOW)
    decision = evaluate_exit(position, 57.80, NOW + timedelta(seconds=19),
                             RISK_CFG, vwap=57.7983)
    assert not decision.should_exit
    assert position.breach_since == {}


def test_vwap_breach_must_persist_for_the_written_window():
    rules = [DRAM_RULE]
    state: dict[int, datetime] = {}
    t = lambda **kw: NOW + timedelta(**kw)  # noqa: E731
    # first breach 19 seconds after entry: armed, not fired
    assert check_invalidation(rules, 57.79, 57.80, NOW, t(seconds=19),
                              state) is None
    assert 0 in state
    # twenty minutes below: still inside the 30-minute window
    assert check_invalidation(rules, 57.70, 57.80, NOW, t(minutes=20),
                              state) is None
    # one poll back above VWAP resets the clock
    assert check_invalidation(rules, 57.85, 57.80, NOW, t(minutes=25),
                              state) is None
    assert 0 not in state
    # below again for a continuous 30 minutes: fires, and says how long
    assert check_invalidation(rules, 57.70, 57.80, NOW, t(minutes=26),
                              state) is None
    fired = check_invalidation(rules, 57.70, 57.80, NOW, t(minutes=56),
                               state)
    assert fired is not None and "held 30m" in fired


def test_vwap_rule_without_written_window_uses_config_default():
    rules = [InvalidationRule(rule_type="VWAP", description="lost vwap",
                              threshold=203.0, comparator="LT")]
    position = _position(rules=rules)
    primary = {**RISK_CFG["exits"]["primary"],
               "vwap_invalidation_confirm_minutes": 10}
    cfg = {**RISK_CFG, "exits": {**RISK_CFG["exits"], "primary": primary}}
    assert not evaluate_exit(position, 201.0, NOW, cfg,
                             vwap=202.0).should_exit
    later = evaluate_exit(position, 201.0, NOW + timedelta(minutes=10), cfg,
                          vwap=202.0)
    assert later.should_exit
    assert later.reason is ExitReason.UNDERLYING_INVALIDATION


def test_price_rule_honors_a_written_window_only():
    immediate = [InvalidationRule(rule_type="PRICE", description="below support",
                                  threshold=198.0, comparator="LT")]
    assert check_invalidation(immediate, 197.5, None, NOW, NOW) is not None
    windowed = [InvalidationRule(rule_type="PRICE", threshold=198.0,
                                 comparator="LT",
                                 description="below support for 15 min")]
    state: dict[int, datetime] = {}
    assert check_invalidation(windowed, 197.5, None, NOW, NOW, state) is None
    assert check_invalidation(windowed, 197.5, None, NOW,
                              NOW + timedelta(minutes=15), state) is not None


def test_time_invalidation_measures_elapsed_trading_days():
    """F19 (2026-12-11): TIME rules count TRADING days, not wall-clock.

    NOW is Tuesday. Four wall days back lands on Friday: only ~2 trading
    sessions have elapsed, so a 3-day rule must NOT fire (the old
    wall-clock measure fired it). Six wall days back (Wednesday) is ~4
    sessions: it fires.
    """
    rules = [InvalidationRule(rule_type="TIME",
                              description="thesis needs 3 days",
                              threshold=3.0, comparator="GTE")]
    assert check_invalidation(rules, 204.0, None, NOW - timedelta(days=4),
                              NOW) is None
    assert check_invalidation(rules, 204.0, None, NOW - timedelta(days=6),
                              NOW) is not None
    assert check_invalidation(rules, 204.0, None, NOW - timedelta(days=1),
                              NOW) is None


def test_unobservable_rule_types_are_skipped_not_guessed():
    """CATALYST and COMPOSITE need evidence the monitor does not carry."""
    for rule_type in ("CATALYST", "COMPOSITE"):
        rules = [InvalidationRule(rule_type=rule_type, description="x",
                                  threshold=1.0, comparator="LT")]
        assert check_invalidation(rules, 204.0, 204.0, NOW, NOW) is None


def test_rule_without_a_threshold_is_skipped():
    rules = [InvalidationRule(rule_type="PRICE", description="vague")]
    assert check_invalidation(rules, 204.0, None, NOW, NOW) is None


def test_first_firing_rule_wins():
    rules = [
        InvalidationRule(rule_type="PRICE", description="first",
                         threshold=198.0, comparator="LT"),
        InvalidationRule(rule_type="PRICE", description="second",
                         threshold=199.0, comparator="LT"),
    ]
    assert "first" in check_invalidation(rules, 197.0, None, NOW, NOW)


# ======================================================================
# advisory triggers
# ======================================================================

def test_profit_target_needs_good_data():
    position = _position()
    # 55% of $480 max profit = $264/spread -> mark of 7.84
    high = _evaluate(position, underlying=205.0, spread_mark=7.90,
                     option_confidence=DataConfidence.HIGH)
    assert high.should_exit
    assert high.reason is ExitReason.PROFIT_TARGET
    assert high.advisory

    degraded = _evaluate(position, underlying=205.0, spread_mark=7.90,
                         option_confidence=DataConfidence.DEGRADED)
    assert not degraded.should_exit


def test_profit_target_not_reached():
    decision = _evaluate(_position(), underlying=205.0, spread_mark=6.50,
                         option_confidence=DataConfidence.HIGH)
    assert not decision.should_exit


def test_premium_stop_fires_on_a_collapsing_spread():
    # 45% of the 5.20 entry = 2.34
    decision = _evaluate(_position(), underlying=201.0, spread_mark=2.30,
                         option_confidence=DataConfidence.HIGH)
    assert decision.should_exit
    assert decision.reason is ExitReason.PREMIUM_STOP
    assert decision.advisory


def test_premium_stop_not_reached():
    decision = _evaluate(_position(), underlying=203.0, spread_mark=3.00,
                         option_confidence=DataConfidence.HIGH)
    assert not decision.should_exit


def test_medium_confidence_permits_advisory_triggers():
    decision = _evaluate(_position(), underlying=205.0, spread_mark=7.90,
                         option_confidence=DataConfidence.MEDIUM)
    assert decision.should_exit


# ======================================================================
# position helpers
# ======================================================================

def test_unrealized_pnl_arithmetic():
    position = _position()
    assert position.unrealized(6.40) == pytest.approx(240.0)   # 1.20*100*2
    assert position.unrealized(4.20) == pytest.approx(-200.0)


def test_dte_counts_down():
    position = _position(expiration=NOW.date() + timedelta(days=7))
    assert position.dte(NOW) == 7
    assert position.dte(NOW + timedelta(days=5)) == 2


def test_direction_follows_the_strategy():
    assert _position().direction is Direction.BULLISH
    assert _position(bullish=False).direction is Direction.BEARISH
