"""
Alpha Council - tests for the effectiveness batch (2026-12-11, operator-
approved implementation of all eleven recommendations).

Covers: the loss governor (streaks, drawdown window, halt flag, anchor
wiring), the EVENT-only / score-floor / counter-regime seat gates, the
new Risk Constitution checks (RISK_NO_CATALYST, RISK_COUNTER_REGIME,
RISK_SECTOR_CROWDED, RISK_BREAKEVEN_GEOMETRY, RISK_SLEEVE_HALTED,
RISK_GOVERNOR_HALVED), per-analyst calibration arithmetic, lessons-in-
force assembly, challenger retirement, the benchmark line, the stock
sleeve's trading-day time stop, and that the live YAMLs actually wire
all of it.

Run:
    uv run pytest tests/test_effectiveness_dec12.py -v
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest
import pytest_asyncio

from alpha_council.agents.evidence import EvidenceBuilder
from alpha_council.db.engine import Database
from alpha_council.evolution.calibration import brier, p_up_from_output
from alpha_council.evolution.champion import ChampionRegistry
from alpha_council.evolution.lessons import lessons_in_force
from alpha_council.evolution.promotion import keep_champion_streak
from alpha_council.models.candidate import CandidateFeatures
from alpha_council.models.enums import (
    CandidateTrack,
    DataConfidence,
    Direction,
    DiscoverySource,
    RiskDecision,
    StrategyType,
    Verdict,
)
from alpha_council.models.trading import InvalidationRule, OptionLeg, OptionStructure
from alpha_council.quant.benchmark import compute_benchmark, counter_regime, sma_trend
from alpha_council.risk.constitution import (
    PortfolioState,
    RiskConstitution,
    TradeRequest,
)
from alpha_council.risk.governor import assess_governor, governor_cfg
from alpha_council.scheduler import TradingSession
from alpha_council.sleeves.stock_sleeve import StockPosition, evaluate_stock_exit

NOW = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)   # Mon 10:00 ET
EXP = date(2026, 12, 31)


# ======================================================================
# fixtures and helpers
# ======================================================================

@pytest_asyncio.fixture
async def db(tmp_path):
    database = Database(tmp_path / "test.db")
    await database.connect()
    await database.apply_schema()
    yield database
    await database.close()


def _gov_cfg(**kw):
    base = {"enabled": True, "effective_from": "2026-12-12",
            "consecutive_loss_half": 5, "consecutive_loss_halt": 8,
            "drawdown_window_sessions": 5, "drawdown_half_pct": 2.0}
    return {**base, **kw}


def _closes(pnls, start="2026-12-14"):
    """One close per trading day starting at `start`, 15:00 ET-ish."""
    day = date.fromisoformat(start)
    out = []
    for pnl in pnls:
        while day.weekday() >= 5:
            day += timedelta(days=1)
        out.append((f"{day.isoformat()}T20:00:00+00:00", pnl))
        day += timedelta(days=1)
    return out


def _leg(strike: float, delta: float, bid: float, ask: float,
         side: str = "BUY", oi: int = 5000) -> OptionLeg:
    mid = (bid + ask) / 2
    return OptionLeg(
        symbol=f"SPY261231C{int(strike * 1000):08d}", underlying="SPY",
        expiration=EXP, option_type="CALL", strike=strike, side=side,
        position_intent="buy_to_open" if side == "BUY" else "sell_to_open",
        bid=bid, ask=ask, raw_mid=mid, adjusted_mid=mid,
        quote_lag_seconds=3.0, delta=delta, open_interest=oi, volume=400,
    )


def _structure(limit: float = 5.20, width: float = 10.0, dte: int = 17,
               spot: float | None = 750.0, **kw) -> OptionStructure:
    long_leg = _leg(750.0, 0.60, 23.30, 23.70)
    short_leg = _leg(750.0 + width, 0.33, 18.20, 18.60, side="SELL")
    base = dict(
        structure_id="st_1", symbol="SPY",
        strategy=StrategyType.BULL_CALL_DEBIT, rank=1, expiration=EXP,
        dte=dte, legs=[long_leg, short_leg], width=width, net_delta=0.27,
        raw_mid_debit=limit - 0.10, adjusted_mid_debit=limit - 0.10,
        natural_debit=limit + 0.30, staleness_buffer=0.0,
        initial_limit_debit=limit, cost_to_width_ratio=limit / width,
        max_loss_per_spread=limit * 100,
        max_profit_per_spread=(width - limit) * 100,
        reward_risk_ratio=(width - limit) / limit,
        breakeven=750.0 + limit, max_quote_lag_seconds=3.0,
        underlying_price=spot,
        liquidity_score=85.0, delta_fit_score=100.0, dte_fit_score=80.0,
        cost_efficiency_score=48.0, structure_score=78.0,
    )
    return OptionStructure(**{**base, **kw})


RISK_CFG = {
    "paper_only": True,
    "hard": {
        "max_risk_per_trade_pct": 2.0,
        "max_total_open_option_risk_pct": 10.0,
        "max_sector_open_risk_pct": 4.0,
        "max_concurrent_positions": 5,
        "max_daily_drawdown_pct": 5.0,
        "max_competition_peak_drawdown_pct": 12.0,
        "min_dte": 3, "no_0dte": True,
        "new_trade_cutoff_et": "15:35",
        "min_stop_distance_pct": 1.5,
        "max_breakeven_to_stop_ratio": 2.0,
        "max_positions_per_sector": 2,
        "allow_same_symbol_stacking": False,
    },
    "quality": {"target_risk_per_trade_pct": 1.25},
}

SCORING_CFG = {
    "tiers": {1: {"pm_confidence_floor": 0.60, "final_score_floor": 62.0,
                  "max_cost_to_width": 0.60}},
    "liquidity_floor": {"min_open_interest": 75, "min_volume": 5,
                        "max_leg_spread_pct": 0.22},
    "council_seats": {},
    "regime_gate": {},
}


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


def _rc(scoring=None, risk=None) -> RiskConstitution:
    return RiskConstitution(risk or RISK_CFG, scoring or SCORING_CFG)


def _ids(ev) -> set[str]:
    return {v.rule_id for v in ev.violations}


def _cand(symbol: str, track=CandidateTrack.MOMENTUM, score: float = 80.0,
          direction=Direction.BULLISH) -> CandidateFeatures:
    extra = {}
    if track is CandidateTrack.EVENT:
        extra = dict(catalyst_score=70.0, corroboration_score=70.0,
                     novelty_score=70.0)
    return CandidateFeatures(
        symbol=symbol, as_of=NOW, direction=direction,
        combined_direction=(0.45 if direction is Direction.BULLISH
                            else -0.45),
        track=track,
        discovery_source=DiscoverySource.CORE, momentum_score=78.0,
        relative_volume_score=72.0, trend_regime_score=75.0,
        relative_strength_score=68.0, options_opportunity_score=78.0,
        options_liquidity_score=82.0, data_confidence_factor=1.0,
        regime_factor=1.0, event_risk_factor=1.0, pre_score=74.0,
        raw_opportunity_score=score, final_opportunity_score=score,
        **extra)


def _session(db, cfg: dict, risk_cfg: dict | None = None) -> TradingSession:
    return TradingSession(
        db=db, scanner=None, orchestrator=None, tiers=None, monitor=None,
        shadows=None, journal=None, orders=None, market=None, screeners=None,
        budget=None, config=cfg, risk_config=risk_cfg or {},
        universe_config={})


# ======================================================================
# 1. the loss governor
# ======================================================================

class TestGovernor:
    def test_below_half_bar_is_normal(self):
        state = assess_governor(_closes([-50] * 4), 30_000, _gov_cfg())
        assert state.level == "NORMAL"
        assert state.consecutive_losses == 4
        assert state.risk_scale == 1.0

    def test_streak_halves(self):
        state = assess_governor(_closes([-50] * 5), 30_000, _gov_cfg())
        assert state.level == "HALF"
        assert state.risk_scale == 0.5
        assert not state.blocks_entries

    def test_streak_halts_and_trips(self):
        state = assess_governor(_closes([-50] * 8), 30_000, _gov_cfg())
        assert state.level == "HALTED"
        assert state.blocks_entries and state.tripped_halt

    def test_win_resets_streak(self):
        state = assess_governor(_closes([-50] * 7 + [120, -30]), 30_000,
                                _gov_cfg())
        assert state.consecutive_losses == 1
        assert state.level == "NORMAL"

    def test_rolling_drawdown_halves(self):
        # -700 over 3 sessions on a 30k sleeve = 2.33% >= 2.0% -> HALF,
        # with the streak still under the streak bar.
        state = assess_governor(_closes([-300, 100, -300, -400]), 30_000,
                                _gov_cfg())
        assert state.level == "HALF"
        assert "drawdown" in state.reason

    def test_drawdown_window_forgets_old_losses(self):
        # The -900 sits 6 distinct trade dates back: outside a 5-session
        # window, so only the recent small losses count.
        pnls = [-900, 10, 10, 10, 10, -10, -20]
        state = assess_governor(_closes(pnls), 30_000, _gov_cfg())
        assert state.level == "NORMAL"
        assert state.window_pnl == 0.0   # 10+10+10-10-20

    def test_halt_flag_overrides_everything(self):
        state = assess_governor([], 30_000, _gov_cfg(), halt_flag=True)
        assert state.level == "HALTED"
        assert not state.tripped_halt    # flag was already set

    def test_disabled_governor_is_inert(self):
        state = assess_governor(_closes([-50] * 20), 30_000,
                                _gov_cfg(enabled=False))
        assert state.level == "NORMAL"

    def test_cfg_reader_defaults(self):
        cfg = governor_cfg({})
        assert cfg["consecutive_loss_halt"] == 8
        assert cfg["effective_from"] == "2026-12-12"

    @pytest.mark.asyncio
    async def test_options_governor_reads_journal_and_persists_halt(self, db):
        session = _session(db, {}, {"governor": _gov_cfg()})
        day = date(2026, 12, 14)
        for i in range(8):
            while day.weekday() >= 5:
                day += timedelta(days=1)
            await db.execute(
                "INSERT INTO decisions(decision_id, config_version, symbol, "
                "state, created_at, updated_at) VALUES(?,?,?,?,?,?)",
                (f"dec_g{i}", "v-test", "TSLA", "CLOSED",
                 f"{day}T15:00:00+00:00", f"{day}T15:00:00+00:00"))
            await db.execute(
                "INSERT INTO trade_journal(trade_id, decision_id, opened_at, "
                "closed_at, status, qty, entry_debit, realized_pnl, thesis) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (f"tr_g{i}", f"dec_g{i}", f"{day}T15:00:00+00:00",
                 f"{day}T20:00:00+00:00", "CLOSED", 1, 2.0, -50.0, "t"))
            day += timedelta(days=1)
        state = await session._options_governor(30_000.0)
        assert state.level == "HALTED" and state.tripped_halt
        assert await db.get_state("governor_halt_options") is True
        # Second assessment sees the flag, does not re-trip.
        state2 = await session._options_governor(30_000.0)
        assert state2.level == "HALTED" and not state2.tripped_halt

    @pytest.mark.asyncio
    async def test_options_governor_respects_anchor(self, db):
        session = _session(db, {}, {"governor": _gov_cfg()})
        # Eight losses BEFORE the anchor: a pre-fix era must not halt the
        # fixed process.
        for i in range(8):
            await db.execute(
                "INSERT INTO decisions(decision_id, config_version, symbol, "
                "state, created_at, updated_at) VALUES(?,?,?,?,?,?)",
                (f"dec_o{i}", "v-test", "META", "CLOSED",
                 "2026-12-01T15:00:00+00:00", "2026-12-01T15:00:00+00:00"))
            await db.execute(
                "INSERT INTO trade_journal(trade_id, decision_id, opened_at, "
                "closed_at, status, qty, entry_debit, realized_pnl, thesis) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (f"tr_o{i}", f"dec_o{i}", "2026-12-01T15:00:00+00:00",
                 f"2026-12-0{(i % 4) + 1}T20:00:00+00:00", "CLOSED", 1, 2.0,
                 -50.0, "t"))
        state = await session._options_governor(30_000.0)
        assert state.level == "NORMAL"
        assert state.consecutive_losses == 0


# ======================================================================
# 2. regime + benchmark arithmetic
# ======================================================================

class TestRegimeAndBenchmark:
    def test_sma_trend_directions(self):
        assert sma_trend([100] * 19 + [110], window=20)["trend"] == "UP"
        assert sma_trend([110] * 19 + [90], window=20)["trend"] == "DOWN"
        assert sma_trend([100] * 10, window=20) is None

    def test_counter_regime_mapping(self):
        assert counter_regime("BEARISH", "UP")
        assert counter_regime("BULLISH", "DOWN")
        assert not counter_regime("BULLISH", "UP")
        assert not counter_regime("BEARISH", None)

    def test_compute_benchmark_restart_era_numbers(self):
        baseline = {"date": "2026-11-20", "equity": 90412.46,
                    "SPY": 690.68, "QQQ": 609.75}
        report = compute_benchmark(89035.62, baseline,
                                   {"SPY": 705.35, "QQQ": 640.19})
        assert report["desk_return_pct"] == pytest.approx(-1.523, abs=0.01)
        assert report["spy_return_pct"] == pytest.approx(2.124, abs=0.01)
        assert report["alpha_vs_spy_pct"] == pytest.approx(-3.647, abs=0.02)
        assert report["alpha_vs_qqq_pct"] == pytest.approx(-6.516, abs=0.02)

    def test_compute_benchmark_handles_bad_baseline(self):
        assert compute_benchmark(100.0, {"equity": 0}, {"SPY": 700}) is None


# ======================================================================
# 3. analyst calibration arithmetic
# ======================================================================

class TestCalibration:
    def test_p_up_mappings(self):
        assert p_up_from_output("bull", {"score": 68.0}) == pytest.approx(0.68)
        assert p_up_from_output("bear", {"score": 72.0}) == pytest.approx(0.28)
        assert p_up_from_output(
            "portfolio_manager",
            {"trade": True, "direction": "BULLISH", "confidence": 0.7},
        ) == pytest.approx(0.7)
        assert p_up_from_output(
            "portfolio_manager",
            {"trade": True, "direction": "BEARISH", "confidence": 0.7},
        ) == pytest.approx(0.3)
        assert p_up_from_output(
            "portfolio_manager",
            {"trade": False, "direction": "NEUTRAL", "confidence": 0.8},
        ) is None
        assert p_up_from_output("bull", {}) is None

    def test_brier_arithmetic(self):
        assert brier(0.68, True) == pytest.approx(0.1024)
        assert brier(0.68, False) == pytest.approx(0.4624)
        assert brier(0.5, True) == pytest.approx(0.25)


# ======================================================================
# 4. the new Risk Constitution gates
# ======================================================================

class TestConstitutionGates:
    def test_momentum_options_need_a_catalyst(self):
        scoring = {**SCORING_CFG,
                   "council_seats": {"options_require_event_track": True}}
        ev = _rc(scoring).evaluate(
            _request(candidate_track="MOMENTUM"), _portfolio(), now=NOW)
        assert "RISK_NO_CATALYST" in _ids(ev)
        assert ev.decision is RiskDecision.REJECT

        ev = _rc(scoring).evaluate(
            _request(candidate_track="EVENT"), _portfolio(), now=NOW)
        assert "RISK_NO_CATALYST" not in _ids(ev)

        ev = _rc(scoring).evaluate(
            _request(candidate_track="CALIBRATION",
                     is_calibration_trade=True), _portfolio(), now=NOW)
        assert "RISK_NO_CATALYST" not in _ids(ev)

    def test_counter_regime_blocks_without_catalyst(self):
        # The gate reads request.direction and the computed trend; the
        # structure is irrelevant to it, so the default one serves.
        scoring = {**SCORING_CFG,
                   "regime_gate": {"counter_regime_requires_event": True}}
        ev = _rc(scoring).evaluate(
            _request(direction=Direction.BEARISH,
                     candidate_track="MOMENTUM", market_trend="UP"),
            _portfolio(), now=NOW)
        assert "RISK_COUNTER_REGIME" in _ids(ev)

        # EVENT track carries a catalyst: exempt.
        ev = _rc(scoring).evaluate(
            _request(direction=Direction.BEARISH,
                     candidate_track="EVENT", market_trend="UP"),
            _portfolio(), now=NOW)
        assert "RISK_COUNTER_REGIME" not in _ids(ev)

        # Aligned direction: fine. Unknown trend: gate inert.
        ev = _rc(scoring).evaluate(
            _request(candidate_track="MOMENTUM", market_trend="UP"),
            _portfolio(), now=NOW)
        assert "RISK_COUNTER_REGIME" not in _ids(ev)
        ev = _rc(scoring).evaluate(
            _request(direction=Direction.BEARISH,
                     candidate_track="MOMENTUM", market_trend=None),
            _portfolio(), now=NOW)
        assert "RISK_COUNTER_REGIME" not in _ids(ev)

    def test_governor_halt_blocks(self):
        ev = _rc().evaluate(_request(governor_halted=True), _portfolio(),
                            now=NOW)
        assert "RISK_SLEEVE_HALTED" in _ids(ev)
        assert ev.decision is RiskDecision.REJECT

    def test_governor_half_scales_sizing(self):
        full = _rc().evaluate(_request(desired_risk_pct=2.0), _portfolio(),
                              now=NOW)
        halved = _rc().evaluate(
            _request(desired_risk_pct=2.0, risk_scale=0.5), _portfolio(),
            now=NOW)
        assert full.approved_qty == 3          # 2000 / 520
        assert halved.approved_qty == 1        # 1000 / 520
        assert "RISK_GOVERNOR_HALVED" in _ids(halved)
        assert halved.decision in (RiskDecision.APPROVE, RiskDecision.RESIZE)

    def test_sector_count_cap(self):
        crowded = _portfolio(sector_position_counts={"CRYPTO": 2})
        ev = _rc().evaluate(_request(sector="CRYPTO"), crowded, now=NOW)
        assert "RISK_SECTOR_CROWDED" in _ids(ev)

        one_open = _portfolio(sector_position_counts={"CRYPTO": 1})
        ev = _rc().evaluate(_request(sector="CRYPTO"), one_open, now=NOW)
        assert "RISK_SECTOR_CROWDED" not in _ids(ev)

    def test_breakeven_geometry_gate(self):
        # Deep OTM: spot 720, breakeven 755.20 needs +4.89%; the binding
        # stop at 705 exits at -2.08%. 2.35x > 2.0x cap -> reject.
        rules = [InvalidationRule(rule_type="PRICE",
                                  description="exit below 705",
                                  threshold=705.0, comparator="LT")]
        ev = _rc().evaluate(
            _request(structure=_structure(spot=720.0),
                     invalidation_rules=rules), _portfolio(), now=NOW)
        assert "RISK_BREAKEVEN_GEOMETRY" in _ids(ev)

        # Near the money the same stop passes: breakeven 0.69% away.
        rules = [InvalidationRule(rule_type="PRICE",
                                  description="exit below 735",
                                  threshold=735.0, comparator="LT")]
        ev = _rc().evaluate(
            _request(structure=_structure(spot=750.0),
                     invalidation_rules=rules), _portfolio(), now=NOW)
        assert "RISK_BREAKEVEN_GEOMETRY" not in _ids(ev)

        # No stop rules -> geometry gate stays silent (other gates own it).
        ev = _rc().evaluate(
            _request(structure=_structure(spot=720.0)), _portfolio(),
            now=NOW)
        assert "RISK_BREAKEVEN_GEOMETRY" not in _ids(ev)

    def test_stop_floor_is_now_1_5(self):
        rules = [InvalidationRule(rule_type="PRICE",
                                  description="exit below 741",
                                  threshold=741.0, comparator="LT")]
        ev = _rc().evaluate(
            _request(structure=_structure(spot=750.0),
                     invalidation_rules=rules), _portfolio(), now=NOW)
        # 1.2% cushion: legal under the old 1.0 floor, rejected at 1.5.
        assert "RISK_STOP_TOO_TIGHT" in _ids(ev)


# ======================================================================
# 5. seat allocation gates (options) and the stock sleeve mirror
# ======================================================================

class TestSeatGates:
    @pytest.mark.asyncio
    async def test_event_only_and_score_floor(self, db):
        session = _session(db, {"council_seats": {
            "options_require_event_track": True,
            "min_council_score": 78.0,
            "abstain_cooldown_hours": 0.0, "rejection_cooldown_hours": 0.0,
            "reentry_cooldown_hours": 0.0, "reserve_event_seat": False}})
        seats = await session._allocate_council_seats(
            [_cand("AAA", CandidateTrack.EVENT, score=80.0),
             _cand("BBB", CandidateTrack.MOMENTUM, score=92.0),
             _cand("CCC", CandidateTrack.EVENT, score=70.0)],
            max_councils=3)
        assert [c.symbol for c in seats] == ["AAA"]

    @pytest.mark.asyncio
    async def test_counter_regime_seat_skip(self, db):
        session = _session(db, {"council_seats": {
            "abstain_cooldown_hours": 0.0, "rejection_cooldown_hours": 0.0,
            "reentry_cooldown_hours": 0.0, "reserve_event_seat": False},
            "regime_gate": {"counter_regime_requires_event": True}})
        seats = await session._allocate_council_seats(
            [_cand("BEAR1", CandidateTrack.MOMENTUM, score=85.0,
                   direction=Direction.BEARISH),
             _cand("BULL1", CandidateTrack.MOMENTUM, score=85.0),
             _cand("BEAR2", CandidateTrack.EVENT, score=85.0,
                   direction=Direction.BEARISH)],
            max_councils=3, market_trend="UP")
        # Catalyst-free bear filtered; aligned bull and EVENT bear seated.
        assert [c.symbol for c in seats] == ["BULL1", "BEAR2"]

    @pytest.mark.asyncio
    async def test_no_gates_means_no_filtering(self, db):
        session = _session(db, {"council_seats": {
            "abstain_cooldown_hours": 0.0, "rejection_cooldown_hours": 0.0,
            "reentry_cooldown_hours": 0.0, "reserve_event_seat": False}})
        seats = await session._allocate_council_seats(
            [_cand("AAA", CandidateTrack.MOMENTUM, score=65.0)],
            max_councils=3)
        assert [c.symbol for c in seats] == ["AAA"]


# ======================================================================
# 6. evidence plumbing
# ======================================================================

class TestEvidencePlumbing:
    def test_lessons_and_calibration_reach_deciders_only(self):
        builder = EvidenceBuilder(
            candidate=_cand("NVDA"),
            lessons_in_force={"lessons": [{"type": "SELECTION"}]},
            analyst_calibration={"bull": {"n": 20, "brier": 0.31}})
        pm = builder.build("PM").sections
        assert "lessons_in_force" in pm and "analyst_calibration" in pm
        rt = builder.build("RED_TEAM").sections
        assert "lessons_in_force" in rt and "analyst_calibration" in rt
        bull = builder.build("BULL").sections
        assert "lessons_in_force" not in bull
        assert "analyst_calibration" not in bull

    @pytest.mark.asyncio
    async def test_lessons_in_force_dedup_and_filters(self, db):
        async def add(lid, kind, created, change=1, conf="MEDIUM"):
            await db.execute(
                "INSERT INTO strategy_lessons(lesson_id, lesson_type, "
                "created_at, observation, explanation_hypothesis, "
                "sample_size, confidence, proposed_test, recommends_change) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (lid, kind, created, f"obs {lid}", "hypothesis", 10, conf,
                 "test", change))

        now = datetime.now(timezone.utc)
        await add("l1", "SELECTION", (now - timedelta(days=2)).isoformat())
        await add("l2", "SELECTION", (now - timedelta(days=1)).isoformat())
        await add("l3", "GATE", (now - timedelta(days=1)).isoformat(),
                  change=0)                     # not change-recommending
        await add("l4", "EXECUTION", (now - timedelta(days=30)).isoformat())
        await add("l5", "INTELLIGENCE", (now - timedelta(days=1)).isoformat(),
                  conf="LOW")                   # below the confidence bar

        block = await lessons_in_force(db)
        assert block is not None
        kinds = [item["type"] for item in block["lessons"]]
        assert kinds == ["SELECTION"]           # newest per type, filtered
        assert block["lessons"][0]["observation"] == "obs l2"

    @pytest.mark.asyncio
    async def test_lessons_in_force_empty_is_none(self, db):
        assert await lessons_in_force(db) is None


# ======================================================================
# 7. challenger retirement
# ======================================================================

class TestChallengerRetirement:
    @pytest.mark.asyncio
    async def test_streak_counts_and_retirement(self, db):
        registry = ChampionRegistry(db, {})
        await db.execute(
            "INSERT INTO strategy_versions(strategy_id, status, created_at, "
            "config_version, config_json, hypothesis, operator_approved) "
            "VALUES('ch_1','CHALLENGER','2026-12-01T00:00:00+00:00','v','{}',"
            "'h',0)")

        async def rec(i, recommendation, strength="MEDIUM"):
            await db.execute(
                "INSERT INTO promotion_recommendations(recommendation_id, "
                "champion_id, challenger_id, generated_at, recommendation, "
                "evidence_strength, reasons_json, failed_rules_json, "
                "operator_approval_required) VALUES(?,?,?,?,?,?,?,?,1)",
                (f"prm_{i}", "champ", "ch_1",
                 f"2026-12-{i:02d}T21:00:00+00:00", recommendation, strength,
                 "[]", "[]"))

        await rec(5, "CONTINUE_SHADOW")
        for i in range(6, 11):
            await rec(i, "KEEP_CHAMPION")
        await rec(11, "KEEP_CHAMPION", strength="INSUFFICIENT")  # skipped

        streak = await keep_champion_streak(db, "ch_1")
        assert streak == 5

        assert await registry.retire_challenger("ch_1", "5 keeps") is True
        row = await db.fetchone(
            "SELECT status, retired_at FROM strategy_versions "
            "WHERE strategy_id='ch_1'")
        assert row["status"] == "RETIRED" and row["retired_at"]
        # Idempotent: a second retirement finds no active challenger.
        assert await registry.retire_challenger("ch_1", "again") is False


# ======================================================================
# 8. the stock sleeve counts trading days now
# ======================================================================

class TestStockSleeveTradingDays:
    def _pos(self, horizon=2):
        return StockPosition(
            trade_id="t1", decision_id="d1", symbol="MARA", qty=100,
            entry_price=10.0, stop_price=9.0, target_price=20.0,
            horizon_days=horizon,
            opened_at=datetime(2026, 12, 11, 15, 0, tzinfo=timezone.utc))

    def test_weekend_does_not_age_the_position(self):
        # Fri 10:00 ET -> Mon 10:00 ET is ~1.07 trading days, not 3 wall
        # days: a 2-day horizon (x1.5 = 3.0) must hold.
        reason, _ = evaluate_stock_exit(
            self._pos(), 10.5, datetime(2026, 12, 14, 15, 0,
                                        tzinfo=timezone.utc),
            stop_confirm_minutes=10.0, horizon_multiple=1.5)
        assert reason is None

    def test_time_stop_fires_after_enough_sessions(self):
        # Fri + Mon + Tue + Wed to the close is ~3.86 trading days >= 3.0.
        reason, detail = evaluate_stock_exit(
            self._pos(), 10.5, datetime(2026, 12, 16, 21, 0,
                                        tzinfo=timezone.utc),
            stop_confirm_minutes=10.0, horizon_multiple=1.5)
        assert reason == "TIME_STOP"
        assert "trading day" in detail


# ======================================================================
# 9. the live YAMLs wire the whole batch
# ======================================================================

class TestLiveConfigs:
    def test_live_configs_arm_every_gate(self):
        from alpha_council.settings import load_yaml

        s = load_yaml("scoring")
        r = load_yaml("risk_constitution")

        seats = s["council_seats"]
        assert seats["options_require_event_track"] is True
        assert seats["min_council_score"] == 78.0
        assert s["regime_gate"]["enabled"] is True
        assert s["analyst_calibration"]["enabled"] is True
        assert s["benchmark"]["enabled"] is True
        assert s["sleeves"]["stock"]["min_stop_distance_pct"] == 1.5
        assert all(s["tiers"][t]["max_councils_per_day"] == 12
                   for t in (1, 2, 3))
        assert s["alpha_evolution"][
            "challenger_retirement_consecutive_keeps"] == 5
        immutable = s["alpha_evolution"]["immutable_paths"]
        assert "governor." in immutable and "regime_gate." in immutable

        hard = r["hard"]
        assert hard["min_stop_distance_pct"] == 1.5
        assert hard["max_breakeven_to_stop_ratio"] == 2.0
        assert hard["max_positions_per_sector"] == 2
        gov = r["governor"]
        assert gov["enabled"] is True
        assert gov["effective_from"] == "2026-12-12"
        assert gov["consecutive_loss_half"] == 5
        assert gov["consecutive_loss_halt"] == 8
        sectors = r["sectors"]
        assert "COIN" in sectors["CRYPTO"] and "HOOD" in sectors["CRYPTO"]
        assert "COIN" not in sectors["FINANCIAL"]
        assert "CRWV" in sectors["AI_INFRA"]
        ids = [c["id"] for c in r["check_order"]]
        for rule in ("RISK_SECTOR_CROWDED", "RISK_BREAKEVEN_GEOMETRY",
                     "RISK_NO_CATALYST", "RISK_COUNTER_REGIME",
                     "RISK_SLEEVE_HALTED", "RISK_GOVERNOR_HALVED"):
            assert rule in ids
