"""The abstention shadow book: what the PM's discipline would have done.

Anchoring rule under test: the reference price is the candidate's OWN
decision-time last_price (written by the scanner into key_metrics_json),
never a price fetched after the fact - and the trading-day clock is the
bar series itself (the Nth daily bar after the decision date IS the Nth
trading day, holidays included for free).
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import pytest_asyncio

from alpha_council.db.engine import Database
from alpha_council.journal.abstention_shadow import AbstentionShadowBook

SCHEMA = Path("alpha_council/db/schema.sql")

# Decision moment: Mon 2026-12-21 14:05 ET (19:05Z) - RIVN's real slot.
ENTRY = datetime(2026, 12, 21, 19, 5, tzinfo=timezone.utc)
TS = ENTRY.isoformat()


@pytest_asyncio.fixture
async def db(tmp_path):
    database = Database(tmp_path / "test.db")
    await database.connect()
    await database.apply_schema(SCHEMA)
    yield database
    await database.close()


async def seed_abstention(db: Database, n: str, symbol: str = "RIVN",
                          last_price: float | None = 13.71,
                          created_at: str = TS,
                          revisions: tuple[tuple[int, int], ...] = ((0, 0)),
                          ) -> str:
    """scan -> candidate (with key_metrics) -> decision -> proposal(s).

    revisions: (revision, trade) pairs; ((0,0),) is a plain abstention.
    """
    scan, cand, dec = f"s_{n}", f"c_{n}", f"d_{n}"
    await db.execute(
        "INSERT OR IGNORE INTO scan_runs(scan_id, mode, started_at, "
        "universe_size, candidate_count, status) VALUES(?,'FULL',?,1,1,'OK')",
        (scan, created_at))
    metrics = {} if last_price is None else {"last_price": last_price}
    await db.execute(
        "INSERT INTO candidate_scores(candidate_id, scan_id, symbol, "
        "direction, as_of, momentum_score, relative_volume_score, "
        "trend_regime_score, relative_strength_score, "
        "data_confidence_factor, regime_factor, event_risk_factor, "
        "pre_score, final_opportunity_score, key_metrics_json, created_at) "
        "VALUES(?,?,?,'BULLISH',?,70,70,70,70,1,1,1,70,79.3,?,?)",
        (cand, scan, symbol, created_at, json.dumps(metrics), created_at))
    await db.execute(
        "INSERT INTO decisions(decision_id, candidate_id, config_version, "
        "symbol, state, candidate_track, created_at, updated_at) "
        "VALUES(?,?,'v2.5',?,'ABSTAINED','MOMENTUM',?,?)",
        (dec, cand, symbol, created_at, created_at))
    for revision, trade in (revisions if isinstance(revisions[0], tuple)
                            else (revisions,)):
        await db.execute(
            "INSERT INTO trade_proposals(proposal_id, decision_id, "
            "revision, symbol, trade, direction, confidence, "
            "expected_horizon_days, desired_portfolio_risk_pct, thesis, "
            "catalyst_summary, abstain_reason, created_at) "
            "VALUES(?,?,?,?,?,'NEUTRAL',0.84,5,0.0,'t','c',?,?)",
            (f"p_{n}_r{revision}", dec, revision, symbol, trade,
             "no confirmed dated catalyst" if trade == 0 else None,
             created_at))
    return dec


def bars_for(symbol: str, start_close: float, step: float,
             n_days: int = 12) -> dict:
    """Daily bars for consecutive weekdays after the entry date."""
    out = []
    day = datetime(2026, 12, 22, 5, 0, tzinfo=timezone.utc)  # Tue 12-22
    close = start_close
    while len(out) < n_days:
        if day.astimezone(timezone.utc).weekday() < 5:  # crude weekday gen
            out.append({"t": day.isoformat().replace("+00:00", "Z"),
                        "c": round(close, 2)})
            close += step
        day += timedelta(days=1)
    return {symbol: out}


class StubBars:
    def __init__(self, payload: dict):
        self.payload = payload
        self.calls = 0

    async def __call__(self, symbols, start, end):
        self.calls += 1
        return {s: self.payload.get(s, []) for s in symbols}


@pytest.mark.asyncio
async def test_opens_once_per_abstained_decision(db):
    await seed_abstention(db, "1")
    book = AbstentionShadowBook(db, StubBars({}),
                                {"backfill_since": "2026-12-18"})
    assert await book.open_new() == 1
    assert await book.open_new() == 0  # idempotent
    row = await db.fetchone("SELECT * FROM abstention_shadows")
    assert row["symbol"] == "RIVN"
    assert row["ref_price"] == 13.71
    assert row["status"] == "OPEN"
    assert row["abstain_reason"] == "no confirmed dated catalyst"


@pytest.mark.asyncio
async def test_latest_revision_rules(db):
    # r0 abstained but r1 traded: the decision was NOT an abstention.
    await seed_abstention(db, "2", revisions=((0, 0), (1, 1)))
    # r0 proposed but r1 abstained: it was.
    await seed_abstention(db, "3", symbol="COIN",
                          revisions=((0, 1), (1, 0)))
    book = AbstentionShadowBook(db, StubBars({}),
                                {"backfill_since": "2026-12-18"})
    assert await book.open_new() == 1
    row = await db.fetchone("SELECT symbol FROM abstention_shadows")
    assert row["symbol"] == "COIN"


@pytest.mark.asyncio
async def test_backfill_cutoff_and_missing_price(db):
    old = datetime(2026, 12, 10, 19, 0, tzinfo=timezone.utc).isoformat()
    await seed_abstention(db, "4", created_at=old)          # pre-cutoff
    await seed_abstention(db, "5", symbol="LAES",
                          last_price=None)                   # no anchor
    book = AbstentionShadowBook(db, StubBars({}),
                                {"backfill_since": "2026-12-18"})
    assert await book.open_new() == 0
    skip = await db.fetchone(
        "SELECT message FROM system_events "
        "WHERE event_type='ABSTENTION_SHADOW_SKIPPED'")
    assert skip is not None and "LAES" in skip["message"]


@pytest.mark.asyncio
async def test_marks_day5_then_closes_day10(db):
    await seed_abstention(db, "6")
    stub = StubBars(bars_for("RIVN", 14.00, 0.10))
    book = AbstentionShadowBook(db, stub, {"backfill_since": "2026-12-18"})
    await book.open_new()

    result = await book.mark_open(now=datetime(2027, 1, 12, 21, 0,
                                               tzinfo=timezone.utc))
    assert result == {"marked": 1, "closed": 1}
    row = await db.fetchone("SELECT * FROM abstention_shadows")
    # 5th bar after entry: 14.00 + 4*0.10 = 14.40; 10th: 14.90.
    assert row["price_5d"] == 14.40
    assert row["price_10d"] == 14.90
    assert row["status"] == "CLOSED"
    assert row["return_5d_pct"] == pytest.approx(
        (14.40 / 13.71 - 1) * 100, abs=0.01)
    assert row["return_10d_pct"] == pytest.approx(
        (14.90 / 13.71 - 1) * 100, abs=0.01)
    closed = await db.fetchone(
        "SELECT message FROM system_events "
        "WHERE event_type='ABSTENTION_SHADOW_CLOSED'")
    assert closed is not None and "cost" in closed["message"]

    # A closed shadow is finished business.
    again = await book.mark_open(now=datetime(2027, 1, 13, 21, 0,
                                              tzinfo=timezone.utc))
    assert again == {"marked": 0, "closed": 0}


@pytest.mark.asyncio
async def test_partial_history_stays_open(db):
    await seed_abstention(db, "7")
    stub = StubBars(bars_for("RIVN", 14.00, -0.20, n_days=6))
    book = AbstentionShadowBook(db, stub, {"backfill_since": "2026-12-18"})
    await book.open_new()
    result = await book.mark_open(now=datetime(2026, 12, 30, 21, 0,
                                               tzinfo=timezone.utc))
    assert result == {"marked": 1, "closed": 0}
    row = await db.fetchone("SELECT * FROM abstention_shadows")
    assert row["status"] == "OPEN"
    assert row["price_5d"] == 13.20          # 14.00 - 4*0.20
    assert row["return_5d_pct"] < 0          # the abstention SAVED money
    assert row["price_10d"] is None
    assert row["last_price"] == 13.00


@pytest.mark.asyncio
async def test_summary_aggregates(db):
    await seed_abstention(db, "8")
    stub = StubBars(bars_for("RIVN", 14.00, 0.10))
    book = AbstentionShadowBook(db, stub, {"backfill_since": "2026-12-18"})
    await book.open_new()
    await book.mark_open(now=datetime(2027, 1, 12, 21, 0,
                                      tzinfo=timezone.utc))
    s = await book.summary()
    assert s["n"] == 1 and s["closed"] == 1 and s["up_10d"] == 1
