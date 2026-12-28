"""Finnhub earnings calendar: the desk's first source of DATED catalysts.

Operator-approved 2026-12-28. The PM's dominant abstain reason through
December was "no confirmed dated catalyst" - and it was structurally
right: news is undated by nature, filings are backward-looking, and the
evidence packages' scheduled_events section had been hardcoded empty
since the desk was built. This module is the missing supply.

One GET /calendar/earnings per day (the premarket sweep), upserted into
the earnings_calendar table; councils then receive, per candidate, the
confirmed report date, session (before/after the bell), and consensus
estimates - the exact shape of catalyst the PM kept asking for. The
morning email reads the same table.

Free-tier facts (probed live 2026-12-28): the window query returns the
whole market's confirmed reporters (140 rows for Dec 28-Jan 11), with
symbol/date/hour/epsEstimate/revenueEstimate/quarter/year. No pacing
concern: this is one call per day, not per symbol.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import httpx

from alpha_council.utils.time import to_et, utc_now

FINNHUB_BASE = "https://finnhub.io/api/v1"

HOUR_LABELS = {
    "bmo": "before the open",
    "amc": "after the close",
    "dmh": "during market hours",
}


class EarningsCalendar:
    """Fetches, stores, and serves confirmed earnings dates."""

    def __init__(self, api_key: str, db: Any,
                 config: dict[str, Any] | None = None):
        self._key = api_key
        self.db = db
        cfg = (config or {}).get("earnings_calendar", {})
        self.days_ahead = int(cfg.get("days_ahead", 14))
        self.evidence_days = int(cfg.get("evidence_days", 14))
        self.timeout = float(cfg.get("timeout_seconds", 30.0))

    def _client(self) -> httpx.AsyncClient:
        """Seam for tests (MockTransport), mirroring the vendor clients."""
        return httpx.AsyncClient(timeout=self.timeout)

    # ---- ingestion -----------------------------------------------------

    async def refresh(self, now: datetime | None = None) -> int:
        """One calendar pull; upsert by (symbol, event_date)."""
        now = now or utc_now()
        today = to_et(now).date()
        frm = today.isoformat()
        to = (today + timedelta(days=self.days_ahead)).isoformat()

        async with self._client() as client:
            r = await client.get(
                f"{FINNHUB_BASE}/calendar/earnings",
                params={"from": frm, "to": to},
                headers={"X-Finnhub-Token": self._key})
            r.raise_for_status()
            rows = (r.json() or {}).get("earningsCalendar") or []

        fetched_at = now.isoformat()
        stored = 0
        for row in rows:
            symbol = str(row.get("symbol") or "").strip().upper()
            date = str(row.get("date") or "").strip()
            if not symbol or len(date) != 10:
                continue
            await self.db.execute(
                "INSERT INTO earnings_calendar(symbol, event_date, hour, "
                "quarter, year, eps_estimate, revenue_estimate, fetched_at) "
                "VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(symbol, event_date) DO UPDATE SET "
                "hour=excluded.hour, quarter=excluded.quarter, "
                "year=excluded.year, eps_estimate=excluded.eps_estimate, "
                "revenue_estimate=excluded.revenue_estimate, "
                "fetched_at=excluded.fetched_at",
                (symbol, date, str(row.get("hour") or ""),
                 row.get("quarter"), row.get("year"),
                 row.get("epsEstimate"), row.get("revenueEstimate"),
                 fetched_at))
            stored += 1

        # Housekeeping: a report more than a week past is no longer a
        # catalyst for anything this table serves.
        await self.db.execute(
            "DELETE FROM earnings_calendar WHERE event_date < ?",
            ((today - timedelta(days=7)).isoformat(),))
        return stored

    async def is_stale(self, max_age_hours: float = 24.0,
                       now: datetime | None = None) -> bool:
        """True when the newest fetch is older than the bar (or absent)."""
        now = now or utc_now()
        row = await self.db.fetchone(
            "SELECT MAX(fetched_at) AS newest FROM earnings_calendar")
        newest = (row or {}).get("newest")
        if not newest:
            return True
        try:
            age = (now - datetime.fromisoformat(newest)).total_seconds()
        except ValueError:
            return True
        return age > max_age_hours * 3600.0

    # ---- serving -------------------------------------------------------

    async def upcoming(self, symbol: str, now: datetime | None = None,
                       days: int | None = None) -> list[dict[str, Any]]:
        """Dated-catalyst facts for one symbol, next N calendar days."""
        now = now or utc_now()
        today = to_et(now).date()
        horizon = today + timedelta(days=days or self.evidence_days)
        rows = await self.db.fetchall(
            "SELECT * FROM earnings_calendar WHERE symbol = ? "
            "AND event_date >= ? AND event_date <= ? ORDER BY event_date",
            (symbol.upper(), today.isoformat(), horizon.isoformat()))
        return [self._fact(row, today) for row in rows]

    @staticmethod
    def _fact(row: dict[str, Any], today: Any) -> dict[str, Any]:
        event_date = datetime.strptime(row["event_date"], "%Y-%m-%d").date()
        fact: dict[str, Any] = {
            "kind": "EARNINGS",
            "symbol": row["symbol"],
            "date": row["event_date"],
            "when": HOUR_LABELS.get(str(row.get("hour") or ""),
                                    "time unconfirmed"),
            "calendar_days_away": (event_date - today).days,
            "note": ("CONFIRMED dated catalyst: scheduled earnings report "
                     "from the vendor earnings calendar."),
        }
        if row.get("eps_estimate") is not None:
            fact["eps_estimate"] = row["eps_estimate"]
        if row.get("revenue_estimate"):
            fact["revenue_estimate"] = row["revenue_estimate"]
        return fact
