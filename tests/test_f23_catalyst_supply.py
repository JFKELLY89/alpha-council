"""
Alpha Council - F23 catalyst-supply remediations (2026-12-14).

F23a: ticker <-> company-name validation. Alpaca's swapped news provider
tags wrong companies ("Marks Electrical" story tagged MRK); the guard
rejects a (symbol, story) pair whose text never references the company.

F23b: SEC EDGAR global discovery. The provider swap killed the only
catalyst-first discovery lane; the market-wide current-filings feed now
injects off-universe filers with material 8-Ks, re-serving each filing
from a ledger while it stays fresh.

Run:
    uv run pytest tests/test_f23_catalyst_supply.py -v
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import pytest_asyncio

from alpha_council.db.engine import Database
from alpha_council.intelligence.news import NewsIntelligence
from alpha_council.intelligence.sec import (
    GLOBAL_LEDGER_KEY,
    SECIntelligence,
    parse_getcurrent_atom,
)
from alpha_council.intelligence.validation import (
    TickerNameValidator,
    name_phrase,
)
from alpha_council.models.enums import DiscoverySource
from alpha_council.quant.discovery import Injection
from alpha_council.scheduler import TradingSession
from alpha_council.utils.time import iso_utc

NOW = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)

SCORING = {
    "rate_limits": {"sec_requests_per_second": 100},
    "catalyst_weights": {"materiality": 0.30, "freshness": 0.20,
                         "source_reliability": 0.20,
                         "market_confirmation": 0.15, "surprise": 0.15},
    "source_base_reliability": {"government": 100, "issuer_ir": 100,
                                "major_wire": 85, "specialist": 70},
    "sec": {"global_forms": ["8-K"], "global_feed_count": 100,
            "global_max_ciks_per_sweep": 15, "global_min_materiality": 60,
            "global_lookback_hours": 24},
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
# F23a - name phrase derivation
# ======================================================================

def test_name_phrase_strips_corporate_suffixes():
    assert name_phrase("MERCK & CO. INC.") == "merck"
    assert name_phrase("Apple Inc.") == "apple"
    assert name_phrase("NVIDIA CORP") == "nvidia"
    assert name_phrase("3M COMPANY") == "3m"


def test_name_phrase_extends_generic_leads():
    assert name_phrase("AMERICAN AIRLINES GROUP INC") == "american airlines"
    assert name_phrase("GENERAL MOTORS CO") == "general motors"


def test_name_phrase_empty_when_nothing_distinctive():
    assert name_phrase("") is None
    assert name_phrase("THE TRUST FUND INC") is None


# ======================================================================
# F23a - validation verdicts
# ======================================================================

def test_rejects_the_marks_electrical_class():
    """The live F23 exhibit: a UK retailer story tagged MRK (Merck)."""
    v = make_validator({"MRK": "MERCK & CO. INC."})
    verdict = v.validate(
        "MRK", "Competition and Markets Authority Fines Marks Electrical "
               "for Online Sales Practices")
    assert verdict == "mismatch"


def test_accepts_company_name_reference():
    v = make_validator({"MRK": "MERCK & CO. INC."})
    assert v.validate("MRK", "Merck's keytruda sales beat estimates") == \
        "name"


def test_accepts_explicit_ticker_references():
    v = make_validator({"MRK": "MERCK & CO. INC."})
    assert v.validate("MRK", "Pharma movers: $MRK slides 3%") == "ticker"
    assert v.validate("MRK", "Shares of the drugmaker (NYSE: MRK) fell") == \
        "ticker"
    assert v.validate("MRK", "The drugmaker (MRK) raised guidance") == \
        "ticker"


def test_bare_ticker_needs_four_letters_and_no_english_word():
    v = make_validator({"NVDA": "NVIDIA CORP", "GOLD": "Barrick Gold Corp",
                        "MRK": "MERCK & CO. INC."})
    # 4+ letter bare uppercase ticker counts.
    assert v.validate("NVDA", "Analysts see NVDA upside into Q4") == "ticker"
    # A 3-letter bare mention does not (too collision-prone).
    assert v.validate("MRK", "Watchlist today includes MRK and others") == \
        "mismatch"
    # A common English word never counts bare, even at 4 letters.
    assert v.validate("GOLD", "GOLD prices surge on safe-haven demand") == \
        "mismatch"
    # ...but the company name still does.
    assert v.validate("GOLD", "Barrick reports record production") == "name"


def test_generic_lead_requires_the_bigram():
    v = make_validator({"AAL": "AMERICAN AIRLINES GROUP INC"})
    assert v.validate("AAL", "American Airlines cuts Q1 guidance") == "name"
    # An American Express story must not satisfy an AAL tag.
    assert v.validate("AAL", "American Express raises card fees") == \
        "mismatch"


def test_unknown_symbols_fail_open():
    v = make_validator({"AAPL": "Apple Inc."})
    assert v.validate("ZZZT", "Some microcap story with no references") == \
        "unknown"


def test_possessive_apostrophe_still_matches():
    """Live false rejection on day one: "McDonald's" vs the registered
    MCDONALDS CORP."""
    v = make_validator({"MCD": "MCDONALDS CORP"})
    assert v.validate(
        "MCD", "Wells Fargo Adjusts Price Target on McDonald's") == "name"


def test_initialism_tickers_match_bare():
    """Live false rejection on day one: "GE Aerospace..." under the
    registered title GENERAL ELECTRIC CO. The press writes the
    initialism; the registered title lags renames."""
    v = make_validator({"GE": "GENERAL ELECTRIC CO",
                        "AMD": "ADVANCED MICRO DEVICES INC",
                        "AAL": "AMERICAN AIRLINES GROUP INC"})
    assert v.validate(
        "GE", "GE Aerospace Engine Fix Fails Validation for 777X") == \
        "ticker"
    assert v.validate("AMD", "AMD beats on data-center revenue") == "ticker"
    # AAL is not the initialism of American Airlines Group ("aag"), so a
    # bare AAL-free Anglo American story still fails.
    assert v.validate(
        "AAL", "Potential Partial Sale of Anglo American's Brazilian "
               "Nickel Assets") == "mismatch"


# ======================================================================
# F23a - wiring inside NewsIntelligence.collect
# ======================================================================

class StubNewsApi:
    def __init__(self, raw):
        self._raw = raw

    async def get_news(self, symbols, start, end, limit=50):
        return list(self._raw)


def _story(sid, headline, symbols, minutes_ago=20):
    ts = (NOW - timedelta(minutes=minutes_ago)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    return {"id": sid, "headline": headline, "summary": "",
            "source": "fiscal.ai", "created_at": ts, "updated_at": ts,
            "url": f"https://example.com/{sid}", "symbols": symbols}


@pytest.mark.asyncio
async def test_collect_drops_misattributed_tags_and_keeps_valid(db):
    raw = [
        _story(1, "Competition and Markets Authority Fines Marks "
                  "Electrical", ["MRK"]),
        _story(2, "Apple announces record iPhone quarter earnings beat",
               ["AAPL"]),
    ]
    validator = make_validator({"MRK": "MERCK & CO. INC.",
                                "AAPL": "Apple Inc."})
    news = NewsIntelligence(StubNewsApi(raw), db, SCORING,
                            validator=validator)
    events = await news.collect(["MRK", "AAPL"], lookback_hours=18,
                                price_returns={}, now=NOW,
                                include_offcore=True, market_wide=False)
    assert "AAPL" in events
    assert "MRK" not in events
    assert news.stats.validation_rejected == 1
    assert news.stats.rejected_examples and \
        news.stats.rejected_examples[0].startswith("MRK:")

    row = await db.fetchone(
        "SELECT COUNT(*) AS n FROM intelligence_events WHERE symbol='MRK'")
    assert row["n"] == 0


@pytest.mark.asyncio
async def test_collect_without_validator_is_unchanged(db):
    raw = [_story(1, "Competition and Markets Authority Fines Marks "
                     "Electrical", ["MRK"])]
    news = NewsIntelligence(StubNewsApi(raw), db, SCORING)
    events = await news.collect(["MRK"], lookback_hours=18, now=NOW,
                                include_offcore=True, market_wide=False)
    assert "MRK" in events          # guard off = old behavior


# ======================================================================
# F23b - atom feed parsing
# ======================================================================

ATOM = """<?xml version="1.0" encoding="ISO-8859-1" ?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Latest Filings</title>
  <entry>
    <title>8-K - NVIDIA CORP (0001045810) (Filer)</title>
    <link rel="alternate" href="https://www.sec.gov/Archives/edgar/data/1045810/000104581026000123-index.htm"/>
    <updated>2026-12-14T09:35:00-05:00</updated>
    <id>urn:tag:sec.gov,2008:accession-number=0001045810-26-000123</id>
  </entry>
  <entry>
    <title>8-K - PRIVATE FILER LLC (0009999999) (Filer)</title>
    <updated>2026-12-14T09:30:00-05:00</updated>
    <id>urn:tag:sec.gov,2008:accession-number=0009999999-26-000001</id>
  </entry>
</feed>
"""

EMPTY_ATOM = """<?xml version="1.0" encoding="ISO-8859-1" ?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>Latest</title></feed>
"""


def test_parse_getcurrent_atom():
    entries = parse_getcurrent_atom(ATOM)
    assert len(entries) == 2
    assert entries[0]["form"] == "8-K"
    assert entries[0]["cik"] == 1045810
    assert entries[0]["accession"] == "0001045810-26-000123"
    assert entries[0]["updated"] is not None


def test_parse_getcurrent_atom_tolerates_junk():
    assert parse_getcurrent_atom("not xml at all") == []
    assert parse_getcurrent_atom(EMPTY_ATOM) == []


# ======================================================================
# F23b - the global discovery lane
# ======================================================================

def _submissions(items: str, accession: str, minutes_ago: int = 30) -> dict:
    accepted = (NOW - timedelta(minutes=minutes_ago)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z")
    return {"filings": {"recent": {
        "form": ["8-K"],
        "accessionNumber": [accession],
        "acceptanceDateTime": [accepted],
        "items": [items],
        "primaryDocument": ["doc1.htm"],
    }}}


class StubGlobalSEC(SECIntelligence):
    def __init__(self, db, json_payloads, atom_text):
        super().__init__(db, SCORING, "Test test@example.com",
                         cooldown_seconds=0.0)
        self._json_payloads = json_payloads
        self._atom_text = atom_text

    async def _get_json(self, url):
        for key, payload in self._json_payloads.items():
            if key in url:
                return payload
        raise RuntimeError(f"no stub for {url}")

    async def _get_text(self, url):
        assert "getcurrent" in url
        return self._atom_text


@pytest.mark.asyncio
async def test_collect_global_discovers_persists_and_reserves(db):
    payloads = {
        "company_tickers": {"0": {"ticker": "NVDA", "cik_str": 1045810}},
        "submissions/CIK0001045810":
            _submissions("2.02,9.01", "0001045810-26-000123"),
    }
    sec = StubGlobalSEC(db, payloads, ATOM)

    events, info = await sec.collect_global(["SPY"], now=NOW)
    assert set(events) == {"NVDA"}
    assert info["injectable"] == {"NVDA"}
    stats = info["stats"]
    assert stats["events_new"] == 1
    assert stats["events_reserved"] == 0
    assert stats["new_ciks_polled"] == 1
    assert stats["unmapped_ciks"] == 1          # the private filer
    event = events["NVDA"][0]
    assert event.event_type == "sec_8-k"
    assert event.materiality_score >= 88        # results 8-K, top of band

    row = await db.fetchone(
        "SELECT COUNT(*) AS n FROM intelligence_events WHERE symbol='NVDA'")
    assert row["n"] == 1
    ledger = await db.get_state(GLOBAL_LEDGER_KEY)
    assert "0001045810-26-000123" in ledger

    # Second sweep: the accession is ledgered -> no re-poll, the filing
    # re-serves as fresh evidence, nothing duplicates in the database.
    events2, info2 = await sec.collect_global(["SPY"], now=NOW)
    assert set(events2) == {"NVDA"}
    assert info2["stats"]["events_new"] == 0
    assert info2["stats"]["events_reserved"] == 1
    assert info2["stats"]["new_ciks_polled"] == 0
    assert info2["injectable"] == {"NVDA"}
    row = await db.fetchone(
        "SELECT COUNT(*) AS n FROM intelligence_events WHERE symbol='NVDA'")
    assert row["n"] == 1


@pytest.mark.asyncio
async def test_collect_global_skips_universe_symbols(db):
    payloads = {
        "company_tickers": {"0": {"ticker": "NVDA", "cik_str": 1045810}},
    }
    sec = StubGlobalSEC(db, payloads, ATOM)
    events, info = await sec.collect_global(["NVDA"], now=NOW)
    assert events == {}
    assert info["stats"]["new_ciks_polled"] == 0


@pytest.mark.asyncio
async def test_collect_global_fluff_filings_do_not_inject(db):
    """A Reg-FD 8-K (item 7.01) is evidence, never an injection."""
    payloads = {
        "company_tickers": {"0": {"ticker": "NVDA", "cik_str": 1045810}},
        "submissions/CIK0001045810":
            _submissions("7.01", "0001045810-26-000123"),
    }
    sec = StubGlobalSEC(db, payloads, ATOM)
    events, info = await sec.collect_global(["SPY"], now=NOW)
    assert set(events) == {"NVDA"}              # still evidence
    assert info["injectable"] == set()          # but below the bar
    ledger = await db.get_state(GLOBAL_LEDGER_KEY)
    assert ledger == {}                         # and never re-served


@pytest.mark.asyncio
async def test_ledger_ages_out_of_injectability_then_out_entirely(db):
    sec = StubGlobalSEC(db, {
        "company_tickers": {"0": {"ticker": "NVDA", "cik_str": 1045810}},
    }, EMPTY_ATOM)
    # A 10-hour-old results filing: still in the 24h window (re-served)
    # but stale by freshness, so it must not inject.
    await db.set_state(GLOBAL_LEDGER_KEY, {"0001045810-26-000123": {
        "symbol": "NVDA", "item_id": "itm_x", "event_type": "sec_8-k",
        "title": "NVDA filed 8-K (items 2.02)", "url": None,
        "published_at": iso_utc(NOW - timedelta(hours=10)),
        "materiality": 95.0}})
    events, info = await sec.collect_global(["SPY"], now=NOW)
    assert info["stats"]["events_reserved"] == 1
    assert info["injectable"] == set()

    # 30 hours old: pruned from the ledger entirely.
    await db.set_state(GLOBAL_LEDGER_KEY, {"0001045810-26-000123": {
        "symbol": "NVDA", "item_id": "itm_x", "event_type": "sec_8-k",
        "title": "NVDA filed 8-K (items 2.02)", "url": None,
        "published_at": iso_utc(NOW - timedelta(hours=30)),
        "materiality": 95.0}})
    events, info = await sec.collect_global(["SPY"], now=NOW)
    assert events == {}
    assert (await db.get_state(GLOBAL_LEDGER_KEY)) == {}


# ======================================================================
# F23b - injection routing carries the SEC source
# ======================================================================

class _CaptureUniverse:
    def __init__(self):
        self.injections: list[Injection] = []

    def inject(self, injection, now=None):
        self.injections.append(injection)
        return True


def _fake_session(universe: _CaptureUniverse) -> SimpleNamespace:
    return SimpleNamespace(
        config={"discovery": {"event_injection_enabled": True}},
        scanner=SimpleNamespace(discovery=SimpleNamespace(universe=universe)))


def _material_summary() -> SimpleNamespace:
    return SimpleNamespace(has_material_catalyst=True)


def _event(fact: str) -> SimpleNamespace:
    return SimpleNamespace(extracted_facts=[fact])


def test_inject_routes_sec_discoveries_to_sec_event_source():
    capture = _CaptureUniverse()
    fake = _fake_session(capture)
    news_n, sec_n = TradingSession._inject_offcore_news(
        fake, ["SPY"], {"NVDA": _material_summary()},
        {"NVDA": [_event("NVDA filed 8-K (items 2.02)")]},
        NOW, sec_symbols={"NVDA"})
    assert (news_n, sec_n) == (0, 1)
    assert capture.injections[0].source is DiscoverySource.SEC_EVENT
    assert "sec filing injection" in capture.injections[0].reason


def test_inject_defaults_to_news_source():
    capture = _CaptureUniverse()
    fake = _fake_session(capture)
    news_n, sec_n = TradingSession._inject_offcore_news(
        fake, ["SPY"], {"ACME": _material_summary()},
        {"ACME": [_event("Acme wins major contract")]}, NOW)
    assert (news_n, sec_n) == (1, 0)
    assert capture.injections[0].source is DiscoverySource.ALPACA_NEWS
