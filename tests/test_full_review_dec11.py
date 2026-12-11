"""
Alpha Council - tests for the 2026-12-11 full-review fixes.

One test class per finding, each anchored to the live exhibit that proved
the defect:

  F12  close-worded PRICE rules fired on touch (12-of-12 lifetime)
  F19  TIME rules counted wall-clock days (weekend = 2.0 trading days)
  F18  exit walk conceded to the raw cross at the open (CAT 12-11, -$210)
  F22  entry walk ignored the PM's written price cap (CAT 12-10, 10.18
       fill through a "9.92 or better" instruction)
  F10  stops inside the noise band / born breached (AAL, MSTR)
  F5   same-underlying stacking reached risk with only budget arithmetic
       in the way (ARM 12-11)
  F20  early-close awareness (cutoffs, calendar registry)
  F21  scan budget configuration surface

Place at: tests/test_full_review_dec11.py

Run:
    uv run pytest tests/test_full_review_dec11.py -v
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

import pytest

from alpha_council.execution.order_manager import close_walk_prices, walk_prices
from alpha_council.execution.position_monitor import (
    PATIENT_EXIT_REASONS,
    check_invalidation,
    _bar_close_minutes,
    _is_close_worded,
)
from alpha_council.models.enums import (
    DataConfidence,
    Direction,
    ExitReason,
    RiskDecision,
    StrategyType,
    Verdict,
)
from alpha_council.models.trading import (
    InvalidationRule,
    OptionLeg,
    OptionStructure,
    PortfolioProposal,
)
from alpha_council.risk.constitution import (
    PortfolioState,
    RiskConstitution,
    TradeRequest,
)
from alpha_council.utils.time import (
    ET,
    clear_market_calendar,
    effective_cutoff_time,
    is_trading_day,
    session_close_time,
    set_market_calendar,
    trading_days_elapsed,
)

EXP = date(2026, 12, 18)
# Friday 2026-12-11, a normal trading day in the static sets.
FRI = datetime(2026, 12, 11, 10, 0, tzinfo=ET)


def _rule(rule_type: str, description: str, threshold: float,
          comparator: str) -> InvalidationRule:
    return InvalidationRule(rule_type=rule_type, description=description,
                            threshold=threshold, comparator=comparator)


def _fire(rules, underlying, now, opened_at=None, state=None, window=15.0):
    return check_invalidation(
        rules, underlying, None, opened_at or FRI, now,
        breach_since=state if state is not None else {},
        default_confirm_minutes=30.0, close_window_minutes=window)


# ======================================================================
# F12 - close-worded PRICE rules
# ======================================================================

class TestF12CloseWordedRules:
    def test_close_worded_rule_does_not_fire_midday(self):
        # ARM's live rule, verbatim wording shape (12-11).
        rules = [_rule("PRICE", "Exit if ARM closes below its supplied "
                                "EMA9 level of 155.2506", 155.2506, "LT")]
        midday = datetime(2026, 12, 14, 11, 0, tzinfo=ET)
        assert _fire(rules, 150.00, midday) is None

    def test_close_worded_rule_fires_in_the_close_window(self):
        rules = [_rule("PRICE", "Exit if ARM closes below its supplied "
                                "EMA9 level of 155.2506", 155.2506, "LT")]
        late = datetime(2026, 12, 14, 15, 50, tzinfo=ET)
        fired = _fire(rules, 150.00, late)
        assert fired is not None and "close-confirmed" in fired

    def test_close_window_respects_early_close(self):
        # Dec 24 2026 closes 13:00: the window opens 12:45, not 15:45.
        rules = [_rule("PRICE", "daily close below 100", 100.0, "LT")]
        dec24_midday = datetime(2026, 12, 24, 12, 50, tzinfo=ET)
        assert _fire(rules, 95.0, dec24_midday) is not None
        dec24_morning = datetime(2026, 12, 24, 11, 0, tzinfo=ET)
        assert _fire(rules, 95.0, dec24_morning) is None

    def test_touch_worded_rule_still_fires_immediately(self):
        rules = [_rule("PRICE", "Exit if the stock breaks below 300.00",
                       300.0, "LT")]
        midday = datetime(2026, 12, 14, 11, 0, tzinfo=ET)
        assert _fire(rules, 295.0, midday) is not None

    def test_bar_close_wording_requires_one_bar_hold(self):
        rules = [_rule("PRICE", "two consecutive 15-minute closes at or "
                                "above 5.1093", 5.1093, "GTE")]
        state: dict[int, datetime] = {}
        t0 = datetime(2026, 12, 14, 11, 0, tzinfo=ET)
        assert _fire(rules, 5.20, t0, state=state) is None          # armed
        t1 = t0 + timedelta(minutes=10)
        assert _fire(rules, 5.20, t1, state=state) is None          # held 10m
        t2 = t0 + timedelta(minutes=16)
        assert _fire(rules, 5.20, t2, state=state) is not None      # > one bar

    def test_written_hold_window_still_wins(self):
        rules = [_rule("PRICE", "below 50 for 30 consecutive minutes",
                       50.0, "LT")]
        state: dict[int, datetime] = {}
        t0 = datetime(2026, 12, 14, 11, 0, tzinfo=ET)
        assert _fire(rules, 49.0, t0, state=state) is None
        t1 = t0 + timedelta(minutes=31)
        assert _fire(rules, 49.0, t1, state=state) is not None

    def test_wording_detectors(self):
        assert _is_close_worded("closes below the EMA9")
        assert _is_close_worded("a daily close above 412")
        assert _is_close_worded("ends the day on a closing basis under X")
        assert not _is_close_worded("breaks below 300")
        assert not _is_close_worded("trades close to the strike")
        assert _bar_close_minutes("two consecutive 15-minute closes") == 15.0
        assert _bar_close_minutes("a 30 min bar close beneath") == 30.0
        assert _bar_close_minutes("closes below the EMA9") is None


# ======================================================================
# F19 - TIME rules in trading days
# ======================================================================

class TestF19TradingDayClocks:
    def test_weekend_does_not_count(self):
        opened = datetime(2026, 12, 11, 9, 46, tzinfo=ET)   # Friday morning
        monday = datetime(2026, 12, 14, 9, 46, tzinfo=ET)
        # Wall clock says 3.0 days; trading clock says ~1 session.
        assert trading_days_elapsed(opened, monday) < 1.2

    def test_three_trading_days_rule_fires_thursday_not_monday(self):
        rules = [_rule("TIME", "Exit after three trading days if bearish "
                               "continuation has not developed", 3.0, "GTE")]
        opened = datetime(2026, 12, 11, 9, 46, tzinfo=ET)
        monday = datetime(2026, 12, 14, 10, 0, tzinfo=ET)
        assert _fire(rules, 100.0, monday, opened_at=opened) is None
        thursday = datetime(2026, 12, 17, 15, 0, tzinfo=ET)
        assert _fire(rules, 100.0, thursday, opened_at=opened) is not None

    def test_fractions_accumulate_within_a_session(self):
        opened = datetime(2026, 12, 14, 9, 30, tzinfo=ET)
        mid = datetime(2026, 12, 14, 12, 45, tzinfo=ET)     # half the session
        assert 0.45 <= trading_days_elapsed(opened, mid) <= 0.55

    def test_zero_for_reversed_or_equal_instants(self):
        t = datetime(2026, 12, 14, 10, 0, tzinfo=ET)
        assert trading_days_elapsed(t, t) == 0.0
        assert trading_days_elapsed(t, t - timedelta(hours=2)) == 0.0


# ======================================================================
# F18 - patient exit walks
# ======================================================================

class TestF18PatientCloseWalk:
    def test_patient_floor_binds_above_the_cross(self):
        # CAT 12-11: mid 10.54, conservative cross 8.21. The urgent walk
        # concedes to 8.21; a patient walk floors at 0.85 * 10.54 = 8.96.
        urgent = close_walk_prices(10.54, 8.21, 0.0)
        patient = close_walk_prices(10.54, 8.21, 0.0, floor_pct_of_mid=0.85)
        assert min(urgent) == pytest.approx(8.21, abs=0.01)
        assert min(patient) == pytest.approx(8.96, abs=0.01)
        assert patient == sorted(patient, reverse=True)

    def test_patient_floor_never_lowers_the_floor(self):
        # When the cross is already tighter than the pct floor, keep it.
        prices = close_walk_prices(10.0, 9.6, 0.0, floor_pct_of_mid=0.85)
        assert min(prices) >= 9.6 - 1e-9

    def test_default_behavior_unchanged_without_pct(self):
        assert (close_walk_prices(3.0, 2.0, 0.05)
                == close_walk_prices(3.0, 2.0, 0.05, floor_pct_of_mid=None))

    def test_patient_reasons_are_the_harvest_exits(self):
        assert ExitReason.UNDERLYING_TARGET in PATIENT_EXIT_REASONS
        assert ExitReason.PROFIT_TARGET in PATIENT_EXIT_REASONS
        assert ExitReason.TIME_STOP in PATIENT_EXIT_REASONS
        assert ExitReason.UNDERLYING_INVALIDATION not in PATIENT_EXIT_REASONS
        assert ExitReason.PREMIUM_STOP not in PATIENT_EXIT_REASONS
        assert ExitReason.COMPETITION_FLATTEN not in PATIENT_EXIT_REASONS


# ======================================================================
# F22 - the PM's entry cap
# ======================================================================

class TestF22EntryCap:
    def test_proposal_accepts_a_structured_cap(self):
        proposal = PortfolioProposal(
            decision_id="dec_x", revision=0, symbol="CAT", trade=True,
            direction=Direction.BEARISH, confidence=0.7,
            expected_horizon_days=5, desired_portfolio_risk_pct=1.0,
            max_entry_debit=9.92, thesis="t", catalyst_summary="c",
            key_supporting_evidence=[], key_contrary_evidence=[],
            invalidation=[_rule("PRICE", "daily close above 560", 560.0,
                                "GTE")])
        assert proposal.max_entry_debit == 9.92
        # Round-trips through JSON (restore path).
        again = PortfolioProposal.model_validate_json(
            proposal.model_dump_json())
        assert again.max_entry_debit == 9.92

    def test_cap_defaults_to_none_for_old_payloads(self):
        proposal = PortfolioProposal(
            decision_id="dec_y", revision=0, symbol="CAT", trade=False,
            direction=Direction.NEUTRAL, confidence=0.2,
            expected_horizon_days=5, desired_portfolio_risk_pct=0.0,
            thesis="t", catalyst_summary="c", key_supporting_evidence=[],
            key_contrary_evidence=[], invalidation=[],
            abstain_reason="no edge")
        assert proposal.max_entry_debit is None

    def test_cap_below_every_rung_collapses_the_ladder(self):
        # CAT's shape: mid 9.46, natural 10.78, risk ceiling 10.54. The
        # PM wrote 9.92; the ladder must never exceed it.
        prices = walk_prices(adjusted_mid=9.46, natural=10.78, buffer=0.0,
                             max_allowed=9.92)
        assert prices and max(prices) <= 9.92 + 1e-9

    def test_cap_above_natural_changes_nothing(self):
        assert (walk_prices(9.46, 10.78, 0.0, max_allowed=99.0)
                == walk_prices(9.46, 10.78, 0.0, max_allowed=10.78))


# ======================================================================
# F10 / F5 - stop geometry and stacking (Risk Constitution)
# ======================================================================

RISK_CFG = {
    "paper_only": True,
    "hard": {
        "max_risk_per_trade_pct": 2.0,
        "max_total_open_option_risk_pct": 10.0,
        "max_sector_open_risk_pct": 4.0,
        "max_concurrent_positions": 5,
        "max_daily_drawdown_pct": 5.0,
        "max_competition_peak_drawdown_pct": 12.0,
        "min_dte": 3,
        "no_0dte": True,
        "new_trade_cutoff_et": "15:20",
        "min_stop_distance_pct": 1.0,
        "allow_same_symbol_stacking": False,
    },
    "quality": {"target_risk_per_trade_pct": 1.25},
}

SCORING_CFG = {
    "tiers": {1: {"pm_confidence_floor": 0.60, "final_score_floor": 68.0,
                  "max_cost_to_width": 0.55}},
    "liquidity_floor": {"min_open_interest": 75, "min_volume": 5,
                        "max_leg_spread_pct": 0.22},
}

NOW = datetime(2026, 12, 11, 10, 30, tzinfo=ET)


def _leg(strike: float, delta: float, bid: float, ask: float,
         side: str = "BUY", oi: int = 5000) -> OptionLeg:
    mid = (bid + ask) / 2
    return OptionLeg(
        symbol=f"SPY261218C{int(strike * 1000):08d}", underlying="SPY",
        expiration=EXP, option_type="CALL", strike=strike, side=side,
        position_intent="buy_to_open" if side == "BUY" else "sell_to_open",
        bid=bid, ask=ask, raw_mid=mid, adjusted_mid=mid,
        quote_lag_seconds=3.0, delta=delta, open_interest=oi, volume=400,
    )


def _structure(limit: float = 5.20, width: float = 10.0,
               dte: int = 18, **kw) -> OptionStructure:
    long_leg = _leg(750.0, 0.60, 23.30, 23.70)
    short_leg = _leg(750.0 + width, 0.33, 18.20, 18.60, side="SELL")
    base = dict(
        structure_id="st_1", symbol="SPY",
        strategy=StrategyType.BULL_CALL_DEBIT, rank=1, expiration=EXP,
        dte=dte, legs=[long_leg, short_leg], width=width, net_delta=0.27,
        raw_mid_debit=limit - 0.10, adjusted_mid_debit=limit - 0.10,
        natural_debit=limit + 0.30,
        staleness_buffer=0.0, initial_limit_debit=limit,
        cost_to_width_ratio=limit / width,
        max_loss_per_spread=limit * 100,
        max_profit_per_spread=(width - limit) * 100,
        reward_risk_ratio=(width - limit) / limit,
        breakeven=750.0 + limit, max_quote_lag_seconds=3.0,
        underlying_price=755.0,
        liquidity_score=85.0, delta_fit_score=100.0, dte_fit_score=80.0,
        cost_efficiency_score=48.0, structure_score=78.0,
    )
    return OptionStructure(**{**base, **kw})


def _request(**kw) -> TradeRequest:
    base = dict(
        decision_id="dec_1", symbol="SPY", sector="INDEX",
        direction=Direction.BULLISH, structure=_structure(),
        desired_risk_pct=1.25, pm_confidence=0.72,
        red_team_verdict=Verdict.PASS, red_team_max_risk_pct=1.5,
        equity_data_confidence=DataConfidence.HIGH,
        option_data_confidence=DataConfidence.HIGH,
        final_opportunity_score=74.0, market_open=True,
    )
    return TradeRequest(**{**base, **kw})


def _portfolio(**kw) -> PortfolioState:
    base = dict(equity=100_000.0, day_start_equity=100_000.0,
                peak_equity=100_000.0)
    return PortfolioState(**{**base, **kw})


def _rc() -> RiskConstitution:
    return RiskConstitution(RISK_CFG, SCORING_CFG)


def _ids(ev) -> set[str]:
    return {v.rule_id for v in ev.violations}


class TestF10StopGeometry:
    def test_adequate_stop_passes(self):
        # Spot 755, stop at 740 (~2% away): clean.
        request = _request(invalidation_rules=[
            _rule("PRICE", "breaks below 740", 740.0, "LT")])
        ev = _rc().evaluate(request, _portfolio(), now=NOW)
        assert ev.decision is RiskDecision.APPROVE

    def test_tight_stop_is_rejected(self):
        # Spot 755, stop at 753 (0.26% away): AAL's shape.
        request = _request(invalidation_rules=[
            _rule("PRICE", "breaks below 753", 753.0, "LT")])
        ev = _rc().evaluate(request, _portfolio(), now=NOW)
        assert ev.decision is RiskDecision.REJECT
        assert "RISK_STOP_TOO_TIGHT" in _ids(ev)

    def test_born_breached_stop_is_rejected(self):
        # MSTR's shape: the rule is already true at approval time.
        request = _request(invalidation_rules=[
            _rule("PRICE", "exit if it trades above 750", 750.0, "GTE")])
        ev = _rc().evaluate(request, _portfolio(), now=NOW)
        assert ev.decision is RiskDecision.REJECT
        assert "RISK_STOP_BORN_BREACHED" in _ids(ev)

    def test_vwap_rules_are_tested_time_rules_are_not(self):
        request = _request(invalidation_rules=[
            _rule("VWAP", "below VWAP 754.5", 754.5, "LT"),
            _rule("TIME", "exit after five trading days", 5.0, "GTE")])
        ev = _rc().evaluate(request, _portfolio(), now=NOW)
        assert "RISK_STOP_TOO_TIGHT" in _ids(ev)        # VWAP 0.07% away
        # TIME threshold 5.0 never hits the geometry gates.
        assert all("TIME" not in v.message for v in ev.violations
                   if v.rule_id.startswith("RISK_STOP"))

    def test_no_spot_reference_skips_the_gate(self):
        request = _request(
            structure=_structure(underlying_price=None),
            invalidation_rules=[
                _rule("PRICE", "breaks below 754.9", 754.9, "LT")])
        ev = _rc().evaluate(request, _portfolio(), now=NOW)
        assert not any(r.startswith("RISK_STOP") for r in _ids(ev))


class TestF5SymbolStacking:
    def test_open_symbol_is_rejected(self):
        ev = _rc().evaluate(_request(), _portfolio(open_symbols={"SPY"}),
                            now=NOW)
        assert ev.decision is RiskDecision.REJECT
        assert "RISK_SYMBOL_STACKED" in _ids(ev)

    def test_other_symbols_do_not_block(self):
        ev = _rc().evaluate(_request(), _portfolio(open_symbols={"CAT"}),
                            now=NOW)
        assert "RISK_SYMBOL_STACKED" not in _ids(ev)

    def test_operator_can_allow_stacking(self):
        cfg = {**RISK_CFG,
               "hard": {**RISK_CFG["hard"],
                        "allow_same_symbol_stacking": True}}
        rc = RiskConstitution(cfg, SCORING_CFG)
        ev = rc.evaluate(_request(), _portfolio(open_symbols={"SPY"}),
                         now=NOW)
        assert "RISK_SYMBOL_STACKED" not in _ids(ev)


# ======================================================================
# F20 - early closes and the calendar registry
# ======================================================================

class TestF20Calendar:
    def teardown_method(self):
        clear_market_calendar()

    def test_effective_cutoff_normal_day(self):
        assert (effective_cutoff_time(date(2026, 12, 11), time(15, 35))
                == time(15, 35))

    def test_effective_cutoff_early_close(self):
        # Dec 24 closes 13:00: a 15:35 cutoff keeps its 25-minute margin.
        assert (effective_cutoff_time(date(2026, 12, 24), time(15, 35))
                == time(12, 35))

    def test_cutoff_gate_uses_the_effective_time(self):
        dec24 = datetime(2026, 12, 24, 13, 5, tzinfo=ET)
        ev = _rc().evaluate(_request(), _portfolio(), now=dec24)
        assert "RISK_AFTER_CUTOFF" in _ids(ev)

    def test_registry_overrides_inside_its_span(self):
        # A 2027 span: Friday 2027-01-01 is a holiday per the registry.
        set_market_calendar(
            {date(2027, 1, 4): (time(9, 30), time(16, 0)),
             date(2027, 1, 5): (time(9, 30), time(13, 0))},
            span=(date(2027, 1, 1), date(2027, 1, 5)))
        assert not is_trading_day(date(2027, 1, 1))
        assert is_trading_day(date(2027, 1, 4))
        assert session_close_time(date(2027, 1, 5)) == time(13, 0)
        # Outside the span the static sets still govern.
        assert is_trading_day(date(2026, 12, 11))
        assert not is_trading_day(date(2026, 12, 25))

    def test_clear_restores_static_behavior(self):
        set_market_calendar({}, span=(date(2027, 1, 1), date(2027, 1, 5)))
        assert not is_trading_day(date(2027, 1, 4))     # empty span = closed
        clear_market_calendar()
        assert is_trading_day(date(2027, 1, 4))          # static weekday


# ======================================================================
# F21 - scan budget configuration surface
# ======================================================================

class TestF21ScanBudget:
    def test_scheduler_config_reads_the_budget(self):
        from alpha_council.scheduler import SchedulerConfig
        cfg = SchedulerConfig.from_config(
            {"schedule": {"scan_budget_seconds": 600,
                          "scan_warn_seconds": 300}}, {})
        assert cfg.scan_budget_seconds == 600
        assert cfg.scan_warn_seconds == 300

    def test_scheduler_config_defaults(self):
        from alpha_council.scheduler import SchedulerConfig
        cfg = SchedulerConfig.from_config({}, {})
        assert cfg.scan_budget_seconds == 900
        assert cfg.scan_warn_seconds == 420
