"""
Alpha Council - C + riders (2026-12-18, operator-approved).

C: independent news vendors (Finnhub, Polygon) feeding the same
   normalize -> cluster -> validate -> score pipeline as Alpaca news.
F23-w1: the validation guard matches any distinctive title token (with
   brand-prefix tolerance and a press-abbreviation tier), closing the
   week-one false-rejection class (Disney+, UnitedHealthcare, Citi)
   without reopening the wrong-company class it exists to kill.
F24: the exit auditor's UNDERLYING_TARGET comparator is direction-
   aware - bars entirely beyond the strike are the target met
   decisively, not missed (the IBIT false alarm).
Seat cooldown: the abstain-rescore escape is directional - only
   evidence that got materially STRONGER re-earns a council seat
   (RKLB 12-17: freshness decay re-earned a seat via abs()).

Run:
    uv run pytest tests/test_c_vendor_news_and_riders.py -v
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio

from alpha_council.audit.rhetoric import audit_closed_trade
from alpha_council.db.engine import Database
from alpha_council.intelligence.news import NewsIntelligence
from alpha_council.intelligence.validation import (
    TickerNameValidator,
    distinctive_tokens,
)
from alpha_council.intelligence.vendors import (
    FinnhubNewsClient,
    PolygonNewsClient,
    VendorNewsClient,
    VendorNewsError,
    build_vendors,
)
from alpha_council.scheduler import TradingSession
from alpha_council.sleeves.stock_sleeve import StockSleeve
from alpha_council.utils.ids import new_uuid
from alpha_council.utils.time import iso_utc, utc_now

NOW = datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc)

SCORING = {
    "catalyst_weights": {"materiality": 0.30, "freshness": 0.20,
                         "source_reliability": 0.20,
                         "market_confirmation": 0.15, "surprise": 0.15},
    "source_base_reliability": {"government": 100, "issuer_ir": 100,
                                "major_wire": 85, "specialist": 70},
}


@pytest_asyncio.fixture
async def db(tmp_path):
    database = Database(tmp_path / "test.db")
    await database.connect()
    await database.apply_schema()
    yield database
    await database.close()


def make_validator(names: dict[str, str]) -> TickerNameValidator:
    v = TickerNameValidator(None, "Test test@example.com")
    v._adopt(names, iso_utc(NOW))
    return v


# ======================================================================
# F23-w1 - any-distinctive-token validation
# ======================================================================

def test_distinctive_tokens_drop_generic_words():
    assert distinctive_tokens("WALT DISNEY CO") == ["walt", "disney"]
    assert distinctive_tokens("AMC ENTERTAINMENT HOLDINGS INC") == []
    assert distinctive_tokens("UNITEDHEALTH GROUP INC") == ["unitedhealth"]
    assert distinctive_tokens("AMERICAN AIRLINES GROUP INC") == []


def test_secondary_token_matches_disney_plus():
    v = make_validator({"DIS": "WALT DISNEY CO"})
    assert v.validate(
        "DIS", "Disney+ raises subscription prices across all tiers") == \
        "name"
    assert v.validate("DIS", "A story about theme parks generally") == \
        "mismatch"


def test_brand_prefix_matches_unitedhealthcare():
    v = make_validator({"UNH": "UNITEDHEALTH GROUP INC"})
    assert v.validate(
        "UNH", "UnitedHealthcare CEO sentencing: Mangione case verdict") == \
        "name"
    # "united" alone must never satisfy UNITEDHEALTH.
    assert v.validate(
        "UNH", "United Airlines adds new transatlantic routes") == "mismatch"


def test_abbreviation_matches_citi():
    v = make_validator({"C": "CITIGROUP INC"})
    assert v.validate(
        "C", "Citi appoints new head of markets division") == "name"
    assert v.validate("C", "A generic banking roundup story") == "mismatch"


def test_wrong_company_classes_still_rejected():
    v = make_validator({
        "MRK": "MERCK & CO. INC.",
        "SPCX": "SPAC AND NEW ISSUE ETF",
        "CVX": "CHEVRON CORP",
        "AMC": "AMC ENTERTAINMENT HOLDINGS INC",
        "T": "AT&T INC",
    })
    assert v.validate(
        "MRK", "Competition and Markets Authority Fines Marks Electrical"
    ) == "mismatch"
    assert v.validate(
        "SPCX", "SpaceX launches Starship on sixth test flight") == "mismatch"
    assert v.validate(
        "CVX", "Carvolix announces Series B funding round") == "mismatch"
    assert v.validate(
        "AMC", "Amica S.A. Partners with TerraPay on entertainment "
               "payments") == "mismatch"
    assert v.validate(
        "T", "TELUS expands fiber footprint in Quebec") == "mismatch"


def test_phrase_tier_regressions_hold():
    v = make_validator({"AAPL": "Apple Inc.",
                        "AAL": "AMERICAN AIRLINES GROUP INC"})
    assert v.validate("AAPL", "Apple announces record quarter") == "name"
    assert v.validate(
        "AAL", "American Express raises card fees") == "mismatch"
    assert v.validate(
        "AAL", "American Airlines expands Dallas hub") == "name"


# ======================================================================
# C - vendor adapters (no network: shaping, auth death, transport mocks)
# ======================================================================

def test_finnhub_normalize_shapes_alpaca_raw():
    c = FinnhubNewsClient("k")
    row = {"id": 7, "headline": "Acme wins major contract",
           "summary": "Acme Corp announced...", "source": "Reuters",
           "datetime": int(NOW.timestamp()), "url": "https://x/1",
           "related": "ACME"}
    item = c._normalize(row, default_symbol="ACME")
    assert item["id"] == "fh_7"
    assert item["headline"] == "Acme wins major contract"
    assert item["symbols"] == ["ACME"]
    assert item["source"] == "Reuters"
    assert item["created_at"].startswith("2026-12-18T15:00:00")
    assert c._normalize({"headline": ""}, default_symbol="X") is None


@pytest.mark.asyncio
async def test_polygon_fetch_parses_and_caps_tickers():
    rows = {"results": [{
        "id": "abc", "title": "Mega roundup: 12 stocks to watch",
        "description": "...", "published_utc": "2026-12-18T14:00:00Z",
        "article_url": "https://x/2",
        "publisher": {"name": "Zacks"},
        "tickers": [f"S{i}" for i in range(12)],
    }]}

    def handler(request: httpx.Request) -> httpx.Response:
        # Polygon rebranded to Massive; the adapter must call the host
        # new keys are issued against.
        assert request.url.host == "api.massive.com"
        assert request.headers["Authorization"] == "Bearer pk"
        assert request.url.params["limit"] == "100"
        return httpx.Response(200, json=rows)

    c = PolygonNewsClient("pk", {"limit": 100, "max_symbols_per_item": 8})
    c._client = lambda headers: httpx.AsyncClient(  # type: ignore
        transport=httpx.MockTransport(handler), headers=headers)
    raw = await c.fetch(["AAPL"], NOW - timedelta(hours=18), NOW, True)
    assert len(raw) == 1
    assert raw[0]["symbols"] == [f"S{i}" for i in range(8)]
    assert raw[0]["source"] == "Zacks"


@pytest.mark.asyncio
async def test_finnhub_fetch_caps_and_paces_symbols():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-Finnhub-Token"] == "fk"
        if request.url.path.endswith("/company-news"):
            calls.append(request.url.params["symbol"])
            return httpx.Response(200, json=[
                {"id": 1, "headline": f"News about "
                 f"{request.url.params['symbol']}",
                 "datetime": int(NOW.timestamp()), "source": "MarketWatch"}])
        calls.append("GENERAL")
        return httpx.Response(200, json=[])

    c = FinnhubNewsClient("fk", {"max_symbol_calls": 2, "pace_seconds": 0,
                                 "general_sweep": True})
    c._client = lambda headers: httpx.AsyncClient(  # type: ignore
        transport=httpx.MockTransport(handler), headers=headers)
    raw = await c.fetch(["AAA", "BBB", "CCC"],
                        NOW - timedelta(hours=18), NOW, True)
    assert calls == ["AAA", "BBB", "GENERAL"]     # capped at 2 + sweep
    assert [r["symbols"] for r in raw] == [["AAA"], ["BBB"]]


@pytest.mark.asyncio
async def test_auth_failure_kills_adapter_for_session():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "invalid key"})

    c = FinnhubNewsClient("bad", {"max_symbol_calls": 1, "pace_seconds": 0})
    c._client = lambda headers: httpx.AsyncClient(  # type: ignore
        transport=httpx.MockTransport(handler), headers=headers)
    with pytest.raises(VendorNewsError, match="authentication failed"):
        await c.fetch(["AAA"], NOW - timedelta(hours=1), NOW, False)
    assert c.dead
    # Dead adapter refuses quietly: no second exception, no call.
    assert await c.fetch(["AAA"], NOW - timedelta(hours=1), NOW, False) == []


def test_build_vendors_skips_missing_keys():
    class Secret:
        def __init__(self, v): self._v = v
        def get_secret_value(self): return self._v

    settings = SimpleNamespace(finnhub_api_key=Secret("fk"),
                               polygon_api_key=Secret(""))
    scoring = {"vendor_news": {"enabled": True,
                               "providers": ["finnhub", "polygon"],
                               "finnhub": {"max_symbol_calls": 5}}}
    active, missing = build_vendors(settings, scoring)
    assert [v.source_id for v in active] == ["finnhub_news"]
    assert missing == ["polygon"]
    assert active[0].config["max_symbol_calls"] == 5

    active, missing = build_vendors(
        settings, {"vendor_news": {"enabled": False}})
    assert (active, missing) == ([], [])


# ======================================================================
# C - collect() integration: merge, corroboration, resilience, guard
# ======================================================================

class StubNewsApi:
    def __init__(self, raw, fail=False):
        self._raw = raw
        self._fail = fail

    async def get_news(self, symbols, start, end, limit=50):
        if self._fail:
            from alpha_council.alpaca.rest_client import AlpacaError
            raise AlpacaError(503, "https://data.alpaca.markets/news",
                              "service unavailable")
        return list(self._raw)


class StubVendor(VendorNewsClient):
    source_id = "stub_news"
    display_name = "Stub News"
    domain = "stub.example"

    def __init__(self, raw, fail=False):
        super().__init__("key", {})
        self._raw = raw
        self._fail = fail

    async def _fetch(self, symbols, since, now, market_wide):
        if self._fail:
            raise httpx.ConnectError("boom")
        return list(self._raw)


def _story(sid, headline, symbols, minutes_ago=20, source="fiscal.ai"):
    ts = (NOW - timedelta(minutes=minutes_ago)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    return {"id": sid, "headline": headline, "summary": "",
            "source": source, "created_at": ts, "updated_at": ts,
            "url": f"https://example.com/{sid}", "symbols": symbols}


@pytest.mark.asyncio
async def test_vendor_items_merge_and_corroborate(db):
    alpaca = [_story(1, "Apple announces record iPhone quarter", ["AAPL"])]
    vendor = StubVendor([_story("v1", "Apple announces record iPhone "
                                "quarter", ["AAPL"], minutes_ago=15,
                                source="Reuters")])
    news = NewsIntelligence(StubNewsApi(alpaca), db, SCORING,
                            vendors=[vendor])
    events = await news.collect(["AAPL"], lookback_hours=18, now=NOW,
                                include_offcore=True, market_wide=False)
    assert len(events["AAPL"]) == 1
    event = events["AAPL"][0]
    # Two sources, one story: a real multi-source cluster at last.
    assert event.corroboration_score >= 70.0
    assert news.stats.by_source == {"alpaca_news": 1, "stub_news": 1}
    assert news.stats.duplicates == 1 and news.stats.clusters == 1
    rows = await db.fetchall(
        "SELECT DISTINCT source_id FROM intelligence_items")
    assert {r["source_id"] for r in rows} == {"alpaca_news", "stub_news"}


@pytest.mark.asyncio
async def test_union_tagging_spawns_events_for_vendor_tags(db):
    # The earliest copy carries the thinnest tags (fiscal.ai style); the
    # vendor copy adds MSFT. Union tagging hears both.
    alpaca = [_story(1, "Apple and Microsoft sign AI partnership",
                     ["AAPL"], minutes_ago=30)]
    vendor = StubVendor([_story("v1", "Apple and Microsoft sign AI "
                                "partnership", ["AAPL", "MSFT"],
                                minutes_ago=10, source="Benzinga")])
    news = NewsIntelligence(StubNewsApi(alpaca), db, SCORING,
                            vendors=[vendor])
    events = await news.collect(["AAPL", "MSFT"], lookback_hours=18,
                                now=NOW, include_offcore=True,
                                market_wide=False)
    assert set(events) == {"AAPL", "MSFT"}


@pytest.mark.asyncio
async def test_alpaca_outage_no_longer_empties_the_sweep(db):
    vendor = StubVendor([_story("v1", "Acme wins major defense contract",
                                ["ACME"], source="Reuters")])
    news = NewsIntelligence(StubNewsApi([], fail=True), db, SCORING,
                            vendors=[vendor])
    events = await news.collect(["ACME"], lookback_hours=18, now=NOW,
                                include_offcore=True, market_wide=False)
    assert "ACME" in events
    row = await db.fetchone(
        "SELECT COUNT(*) AS n FROM system_events "
        "WHERE event_type='NEWS_FETCH_FAILED'")
    assert row["n"] == 1


@pytest.mark.asyncio
async def test_vendor_failure_costs_one_lane_not_the_scan(db):
    alpaca = [_story(1, "Apple announces record quarter", ["AAPL"])]
    news = NewsIntelligence(StubNewsApi(alpaca), db, SCORING,
                            vendors=[StubVendor([], fail=True)])
    events = await news.collect(["AAPL"], lookback_hours=18, now=NOW,
                                include_offcore=True, market_wide=False)
    assert "AAPL" in events
    assert news.stats.vendor_errors
    row = await db.fetchone(
        "SELECT COUNT(*) AS n FROM system_events "
        "WHERE event_type='VENDOR_NEWS_FAILED'")
    assert row["n"] == 1


@pytest.mark.asyncio
async def test_validation_guard_vets_vendor_items(db):
    vendor = StubVendor([_story("v1", "Competition authority fines Marks "
                                "Electrical", ["MRK"], source="Reuters")])
    validator = make_validator({"MRK": "MERCK & CO. INC."})
    news = NewsIntelligence(StubNewsApi([]), db, SCORING,
                            validator=validator, vendors=[vendor])
    events = await news.collect(["MRK"], lookback_hours=18, now=NOW,
                                include_offcore=True, market_wide=False)
    assert "MRK" not in events
    assert news.stats.validation_rejected == 1


# ======================================================================
# F24 - direction-aware UNDERLYING_TARGET grading
# ======================================================================

class RouteDb:
    """Routes rhetoric queries by SQL substring; no schema wrestling."""

    def __init__(self, bars=None, structure=None, proposal=None):
        self.bars = bars or []
        self.structure = structure
        self.proposal = proposal

    async def fetchall(self, sql, params=()):
        if "market_bars" in sql:
            return list(self.bars)
        return []

    async def fetchone(self, sql, params=()):
        if "option_structures" in sql:
            return self.structure
        if "trade_proposals" in sql:
            return self.proposal
        return None


def _bars(low, high):
    ts = iso_utc(NOW - timedelta(minutes=30))
    return [{"ts": ts, "high": high, "low": low, "close": (low + high) / 2}]


def _trade(reason="UNDERLYING_TARGET"):
    # 14:52 UTC = 09:52 ET, inside regular hours.
    return {"decision_id": "dec_x", "symbol": "IBIT",
            "closed_at": "2026-12-16T14:52:00+00:00",
            "exit_reason": reason, "invalidation_json": "[]",
            "entry_debit": 1.33, "exit_credit": 2.03}


def _target_finding(findings):
    return next(f for f in findings
                if f.subject == "exit_level:UNDERLYING_TARGET")


@pytest.mark.asyncio
async def test_bear_put_below_strike_is_consistent():
    # The IBIT false alarm: bars entirely below the short strike graded
    # INCONSISTENT by the touch comparator. Direction-aware: CONSISTENT.
    db = RouteDb(bars=_bars(24.41, 24.67),
                 structure={"short_strike": 25.0, "long_strike": 26.0},
                 proposal={"direction": "BEARISH"})
    f = _target_finding(await audit_closed_trade(db, _trade(), 0.0075))
    assert f.grade == "CONSISTENT"
    assert "bearish target" in f.detail


@pytest.mark.asyncio
async def test_bear_put_above_strike_is_inconsistent():
    db = RouteDb(bars=_bars(26.10, 26.80),
                 structure={"short_strike": 25.0, "long_strike": 26.0},
                 proposal={"direction": "BEARISH"})
    f = _target_finding(await audit_closed_trade(db, _trade(), 0.0075))
    assert f.grade == "INCONSISTENT"


@pytest.mark.asyncio
async def test_bull_call_above_strike_is_consistent():
    db = RouteDb(bars=_bars(531.0, 534.2),
                 structure={"short_strike": 530.0, "long_strike": 520.0},
                 proposal={"direction": "BULLISH"})
    f = _target_finding(await audit_closed_trade(db, _trade(), 0.0075))
    assert f.grade == "CONSISTENT"
    assert "bullish target" in f.detail


@pytest.mark.asyncio
async def test_direction_falls_back_to_spread_geometry():
    # No proposal row: a debit put spread (long above short) is bearish.
    db = RouteDb(bars=_bars(24.41, 24.67),
                 structure={"short_strike": 25.0, "long_strike": 26.0},
                 proposal=None)
    f = _target_finding(await audit_closed_trade(db, _trade(), 0.0075))
    assert f.grade == "CONSISTENT"
    assert f.context["direction"] == "BEARISH"


@pytest.mark.asyncio
async def test_unknown_direction_keeps_touch_comparator():
    db = RouteDb(bars=_bars(24.80, 25.10),
                 structure={"short_strike": 25.0, "long_strike": 0},
                 proposal=None)
    f = _target_finding(await audit_closed_trade(db, _trade(), 0.0075))
    assert f.grade == "CONSISTENT"
    assert "direction unknown" in f.detail


# ======================================================================
# Seat cooldown - the directional rescore escape
# ======================================================================

class SeatDb:
    """fetchone router for _allocate_council_seats' three lookups."""

    def __init__(self, abstained=None):
        self._abstained = abstained

    async def fetchone(self, sql, params=()):
        if "trade_journal" in sql or "gate_rejections" in sql:
            return None
        if "trade_proposals" in sql:
            return self._abstained
        return None


def _fake_session(abstained=None, config=None):
    logged = []

    async def log(level, event_type, message, context=None):
        logged.append((event_type, message))

    fake = SimpleNamespace(
        config=config or {
            "council_seats": {"abstain_cooldown_hours": 2.0,
                              "abstain_rescore_delta": 4.0,
                              "rejection_cooldown_hours": 4.0,
                              "reentry_cooldown_hours": 24.0,
                              "options_require_event_track": True,
                              "min_council_score": 78.0,
                              "reserve_event_seat": True},
            "regime_gate": {"counter_regime_requires_event": True}},
        db=SeatDb(abstained),
        monitor=SimpleNamespace(tracked=[]),
        log=log)
    fake._logged = logged
    return fake


def _candidate(symbol="RKLB", score=80.2, track="EVENT",
               direction="BULLISH"):
    return SimpleNamespace(symbol=symbol, track=track, direction=direction,
                           final_opportunity_score=score)


@pytest.mark.asyncio
async def test_score_decay_no_longer_reearns_a_seat():
    # RKLB 12-17: abstained at 85.7, re-seated 35 minutes later at 80.2
    # because |85.7-80.2| >= 4. The decayed re-offer must be skipped.
    fake = _fake_session(abstained={
        "created_at": iso_utc(utc_now() - timedelta(minutes=35)),
        "score": 85.7})
    seats = await TradingSession._allocate_council_seats(
        fake, [_candidate(score=80.2)], max_councils=3)
    assert seats == []
    assert any(e == "COUNCIL_SKIP_RECENT_ABSTAIN" and "not materially "
               "improved" in m for e, m in fake._logged)


@pytest.mark.asyncio
async def test_materially_improved_score_reearns_the_seat():
    fake = _fake_session(abstained={
        "created_at": iso_utc(utc_now() - timedelta(minutes=35)),
        "score": 85.7})
    seats = await TradingSession._allocate_council_seats(
        fake, [_candidate(score=90.0)], max_councils=3)
    assert [s.symbol for s in seats] == ["RKLB"]


@pytest.mark.asyncio
async def test_sub_delta_improvement_still_skipped():
    fake = _fake_session(abstained={
        "created_at": iso_utc(utc_now() - timedelta(minutes=35)),
        "score": 85.7})
    seats = await TradingSession._allocate_council_seats(
        fake, [_candidate(score=88.5)], max_councils=3)
    assert seats == []


# ======================================================================
# Premarket sweep (2026-12-21) - the brief sees the actual overnight
# ======================================================================

class SweepNews:
    def __init__(self, fail=False):
        self.fail = fail
        self.calls: list[list[str]] = []
        self.stats = SimpleNamespace(as_dict=lambda: {"events": 2})

    async def collect(self, symbols, lookback_hours=18, now=None,
                      include_offcore=True, market_wide=False, **kw):
        if self.fail:
            raise RuntimeError("vendor exploded")
        self.calls.append(list(symbols))
        return {"ACME": [1, 2]}


class SweepSec:
    def __init__(self):
        self.called = 0

    async def collect_global(self, symbols, price_returns=None, now=None):
        self.called += 1
        return {"NEWCO": [1]}, {"injectable": set()}


def _sweep_session(news=None, sec=None, refresh_fail=False,
                   sweep_enabled=True, brief=None):
    order: list[str] = []
    logged: list[tuple[str, str]] = []

    async def log(level, event_type, message, context=None):
        logged.append((event_type, message))

    async def morning_reset():
        order.append("reset")

    async def refresh(now=None):
        if refresh_fail:
            raise RuntimeError("screeners down")
        order.append("refresh")
        return ["AAPL", "NVDA"]

    class Premarket:
        async def daily_brief(self, session_id=""):
            order.append("daily_brief")
            return brief

    fake = SimpleNamespace(
        config={"discovery": {"premarket_sweep_enabled": sweep_enabled,
                              "news_lookback_hours": 18,
                              "sec_global_injection_enabled": sec is not None}},
        news=news, sec=sec,
        scanner=SimpleNamespace(discovery=SimpleNamespace(refresh=refresh)),
        premarket=Premarket(),
        summary=SimpleNamespace(session_id="sess_test"),
        session_briefing=None, morning_email=None, earnings=None,
        morning_reset=morning_reset, log=log)
    fake.premarket_intel_sweep = (
        lambda: TradingSession.premarket_intel_sweep(fake))
    # 2026-12-28: the sweep now also refreshes the earnings calendar;
    # with earnings=None the real helper is a no-op, as in a keyless desk.
    fake._refresh_earnings_calendar = (
        lambda **kw: TradingSession._refresh_earnings_calendar(fake, **kw))
    fake._order = order
    fake._logged = logged
    if news is not None:
        real_collect = news.collect

        async def tracked_collect(*a, **kw):
            order.append("sweep_collect")
            return await real_collect(*a, **kw)
        news.collect = tracked_collect
    return fake


@pytest.mark.asyncio
async def test_sweep_runs_before_the_brief_composes():
    news = SweepNews()
    fake = _sweep_session(news=news)
    await TradingSession.premarket_brief(fake)
    assert "sweep_collect" in fake._order and "daily_brief" in fake._order
    assert (fake._order.index("sweep_collect")
            < fake._order.index("daily_brief"))
    assert any(e == "PREMARKET_SWEEP" and "2 news event(s)" in m
               for e, m in fake._logged)


@pytest.mark.asyncio
async def test_sweep_failure_never_blocks_the_brief():
    fake = _sweep_session(news=SweepNews(fail=True))
    await TradingSession.premarket_brief(fake)
    assert any(e == "PREMARKET_SWEEP_FAILED" for e, _ in fake._logged)
    assert "daily_brief" in fake._order


@pytest.mark.asyncio
async def test_sweep_disabled_by_config_skips_collect():
    news = SweepNews()
    fake = _sweep_session(news=news, sweep_enabled=False)
    await TradingSession.premarket_brief(fake)
    assert "sweep_collect" not in fake._order
    assert "daily_brief" in fake._order


@pytest.mark.asyncio
async def test_sweep_universe_failure_falls_back_to_market_wide():
    news = SweepNews()
    fake = _sweep_session(news=news, refresh_fail=True)
    await TradingSession.premarket_brief(fake)
    assert news.calls == [[]]       # swept market-wide with no symbols
    assert any(e == "PREMARKET_SWEEP_UNIVERSE_FAILED"
               for e, _ in fake._logged)
    assert any(e == "PREMARKET_SWEEP" for e, _ in fake._logged)


@pytest.mark.asyncio
async def test_sweep_includes_edgar_global_lane():
    news, sec = SweepNews(), SweepSec()
    fake = _sweep_session(news=news, sec=sec)
    await TradingSession.premarket_brief(fake)
    assert sec.called == 1
    assert any(e == "PREMARKET_SWEEP" and "1 filing event(s)" in m
               for e, m in fake._logged)


@pytest.mark.asyncio
async def test_stock_sleeve_cooldown_is_directional_too():
    class SleeveDb:
        def __init__(self, score):
            self._score = score

        async def fetchone(self, sql, params=()):
            return {"score": self._score}

    fake = SimpleNamespace(
        config={"council_seats": {"abstain_cooldown_hours": 2.0,
                                  "abstain_rescore_delta": 4.0}},
        db=SleeveDb(85.7))
    decayed = await StockSleeve._abstained_recently(
        fake, _candidate(score=80.2))
    improved = await StockSleeve._abstained_recently(
        fake, _candidate(score=90.0))
    assert decayed is True
    assert improved is False
