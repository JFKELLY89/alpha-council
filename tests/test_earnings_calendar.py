"""The earnings calendar lane: fetch, store, serve dated catalysts.

Shape pinned against the live endpoint (probed 2026-12-28: 140 rows for
a two-week window, hour in {bmo, amc, dmh, ''}, estimates nullable).
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
import pytest_asyncio

from alpha_council.db.engine import Database
from alpha_council.intelligence.earnings import EarningsCalendar

SCHEMA = Path("alpha_council/db/schema.sql")

# A Monday morning, ET 05:30 (10:30Z).
NOW = datetime(2026, 12, 28, 10, 30, tzinfo=timezone.utc)

ROWS = {
    "earningsCalendar": [
        {"symbol": "STZ", "date": "2027-01-06", "hour": "amc",
         "epsEstimate": 3.37, "revenueEstimate": 2800000000,
         "quarter": 3, "year": 2026},
        {"symbol": "DAL", "date": "2027-01-08", "hour": "bmo",
         "epsEstimate": 1.88, "revenueEstimate": 15100000000,
         "quarter": 4, "year": 2026},
        {"symbol": "ATTT", "date": "2027-01-11", "hour": "",
         "epsEstimate": None, "revenueEstimate": None,
         "quarter": 2, "year": 2027},
        {"symbol": "", "date": "2027-01-11", "hour": "amc",
         "epsEstimate": 1.0, "revenueEstimate": 1, "quarter": 1,
         "year": 2027},  # unusable: no symbol
    ]
}


@pytest_asyncio.fixture
async def db(tmp_path):
    database = Database(tmp_path / "test.db")
    await database.connect()
    await database.apply_schema(SCHEMA)
    yield database
    await database.close()


def calendar(db: Database, rows=ROWS, seen: list | None = None
             ) -> EarningsCalendar:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "finnhub.io"
        assert request.headers["X-Finnhub-Token"] == "fk"
        if seen is not None:
            seen.append(dict(request.url.params))
        return httpx.Response(200, json=rows)

    cal = EarningsCalendar("fk", db, {"earnings_calendar": {
        "days_ahead": 14, "evidence_days": 14}})
    cal._client = lambda: httpx.AsyncClient(  # type: ignore[method-assign]
        transport=httpx.MockTransport(handler))
    return cal


@pytest.mark.asyncio
async def test_refresh_upserts_and_windows(db):
    seen: list = []
    cal = calendar(db, seen=seen)
    stored = await cal.refresh(now=NOW)
    assert stored == 3  # the blank-symbol row never lands
    assert seen[0]["from"] == "2026-12-28"
    assert seen[0]["to"] == "2027-01-11"

    # Re-fetch with a revised estimate: updated in place, not duplicated.
    revised = {"earningsCalendar": [dict(ROWS["earningsCalendar"][0],
                                         epsEstimate=3.50)]}
    await calendar(db, rows=revised).refresh(now=NOW)
    rows = await db.fetchall(
        "SELECT * FROM earnings_calendar WHERE symbol='STZ'")
    assert len(rows) == 1
    assert rows[0]["eps_estimate"] == 3.50


@pytest.mark.asyncio
async def test_stale_then_fresh(db):
    cal = calendar(db)
    assert await cal.is_stale(24.0, now=NOW)  # empty table
    await cal.refresh(now=NOW)
    assert not await cal.is_stale(24.0, now=NOW)
    later = NOW.replace(day=30)
    assert await cal.is_stale(24.0, now=later)


@pytest.mark.asyncio
async def test_upcoming_serves_dated_catalyst_facts(db):
    cal = calendar(db)
    await cal.refresh(now=NOW)

    facts = await cal.upcoming("STZ", now=NOW)
    assert len(facts) == 1
    fact = facts[0]
    assert fact["kind"] == "EARNINGS"
    assert fact["date"] == "2027-01-06"
    assert fact["when"] == "after the close"
    assert fact["calendar_days_away"] == 9
    assert "CONFIRMED dated catalyst" in fact["note"]
    assert fact["eps_estimate"] == 3.37

    # Unconfirmed hour and null estimates degrade, never break.
    attt = (await cal.upcoming("ATTT", now=NOW))[0]
    assert attt["when"] == "time unconfirmed"
    assert "eps_estimate" not in attt

    # No report in window -> empty list, not an invented event.
    assert await cal.upcoming("NVDA", now=NOW) == []


@pytest.mark.asyncio
async def test_housekeeping_drops_stale_past_dates(db):
    cal = calendar(db)
    await db.execute(
        "INSERT INTO earnings_calendar(symbol, event_date, hour, "
        "fetched_at) VALUES('OLD','2026-11-01','amc',?)",
        (NOW.isoformat(),))
    await cal.refresh(now=NOW)
    assert await db.fetchone(
        "SELECT 1 AS x FROM earnings_calendar WHERE symbol='OLD'") is None
