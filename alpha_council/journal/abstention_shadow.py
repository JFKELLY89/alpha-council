"""What the PM's abstentions would have done. Measurement only.

Operator-approved 2026-12-28. By late December the desk's defining
behavior was the abstention: nine seats, nine abstentions on Dec 21
alone, 300+ since the restart. Either excellent risk control or a
miscalibrated bar - and nothing measured which. The options side has
had this instrument since Dec 11 (RejectedShadowBook marks structures
that gates blocked); the equity councils, where every vendor-era
abstention actually happened, had nothing.

This book opens a shadow for every decision whose LATEST proposal
revision abstained (trade=0), anchored at the candidate's own
decision-time price (key_metrics_json.last_price - written by the
scanner, not fetched after the fact), and marks it against official
daily closes: the close of the 5th and 10th trading day after the
decision. Bars ARE the trading-day calendar - the Nth bar after entry
is the Nth trading day - so no separate holiday math can drift.

Interpretation contract: the desk is long-only, so return_*_pct is the
simple long return of the underlying. Positive means the abstention
cost that much; negative means the PM's caution saved it. The nightly
reviews aggregate; this module never touches trading.
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Awaitable, Callable

from alpha_council.utils.time import to_et, utc_now

BarsFetch = Callable[..., Awaitable[dict[str, list[dict[str, Any]]]]]

MARK_DAYS = (5, 10)          # trading days; 10 closes the shadow
MAX_OPEN_BATCH = 200         # safety valve for a pathological backfill


def iso(dt: datetime) -> str:
    return dt.isoformat()


class AbstentionShadowBook:
    """Opens and marks equity shadows for abstained councils."""

    def __init__(self, db: Any, bars_fetch: BarsFetch,
                 config: dict[str, Any] | None = None):
        self.db = db
        self.bars = bars_fetch
        cfg = config or {}
        self.backfill_since = str(cfg.get("backfill_since", "2026-12-18"))

    # ---- opening ---------------------------------------------------------

    async def open_new(self, now: datetime | None = None) -> int:
        """One shadow per abstained decision not yet shadowed."""
        now = now or utc_now()
        rows = await self.db.fetchall(
            "SELECT p.proposal_id, p.decision_id, p.symbol, p.direction, "
            "p.confidence, p.abstain_reason, p.created_at, "
            "d.candidate_track, s.final_opportunity_score AS score, "
            "s.key_metrics_json "
            "FROM trade_proposals p "
            "JOIN decisions d ON d.decision_id = p.decision_id "
            "LEFT JOIN candidate_scores s ON s.candidate_id = d.candidate_id "
            "WHERE p.trade = 0 AND p.created_at >= ? "
            "AND p.revision = (SELECT MAX(p2.revision) "
            "                  FROM trade_proposals p2 "
            "                  WHERE p2.decision_id = p.decision_id) "
            "AND NOT EXISTS (SELECT 1 FROM abstention_shadows a "
            "                WHERE a.decision_id = p.decision_id) "
            "ORDER BY p.created_at LIMIT ?",
            (self.backfill_since, MAX_OPEN_BATCH))

        opened = 0
        for row in rows:
            try:
                metrics = json.loads(row.get("key_metrics_json") or "{}")
            except (ValueError, TypeError):
                metrics = {}
            ref = metrics.get("last_price")
            if not isinstance(ref, (int, float)) or ref <= 0:
                # No decision-time anchor -> no honest shadow. Skip loudly
                # once rather than invent a reference price later.
                await self.db.log_event(
                    "INFO", "abstention_shadow", "ABSTENTION_SHADOW_SKIPPED",
                    f"{row['symbol']}: no decision-time last_price in "
                    "key_metrics; shadow not opened",
                    None, row["decision_id"])
                continue
            shadow_id = f"ash_{str(row['proposal_id'])[-12:]}"
            await self.db.execute(
                "INSERT OR IGNORE INTO abstention_shadows(shadow_id, "
                "proposal_id, decision_id, symbol, candidate_track, "
                "direction, score, confidence, abstain_reason, "
                "entry_timestamp, ref_price, status, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,'OPEN',?)",
                (shadow_id, row["proposal_id"], row["decision_id"],
                 row["symbol"], row.get("candidate_track"),
                 row.get("direction"), row.get("score"),
                 row.get("confidence"),
                 str(row.get("abstain_reason") or "")[:400],
                 row["created_at"], float(ref), iso(now)))
            opened += 1
        return opened

    # ---- marking ---------------------------------------------------------

    async def mark_open(self, now: datetime | None = None) -> dict[str, int]:
        """Mark every OPEN shadow off daily closes; close at day 10."""
        now = now or utc_now()
        open_rows = await self.db.fetchall(
            "SELECT * FROM abstention_shadows WHERE status='OPEN'")
        if not open_rows:
            return {"marked": 0, "closed": 0}

        symbols = sorted({r["symbol"] for r in open_rows})
        earliest = min(datetime.fromisoformat(r["entry_timestamp"])
                       for r in open_rows)
        bars = await self.bars(symbols, earliest, now)

        marked = closed = 0
        for row in open_rows:
            entry_date = to_et(
                datetime.fromisoformat(row["entry_timestamp"])).date()
            closes: list[tuple[str, float]] = []
            for bar in bars.get(row["symbol"], []):
                raw_t, raw_c = bar.get("t"), bar.get("c")
                if raw_t is None or raw_c is None:
                    continue
                bar_date = to_et(datetime.fromisoformat(
                    str(raw_t).replace("Z", "+00:00"))).date()
                if bar_date > entry_date:
                    closes.append((bar_date.isoformat(), float(raw_c)))
            if not closes:
                continue
            closes.sort()

            ref = float(row["ref_price"])
            updates: dict[str, Any] = {
                "last_price": closes[-1][1],
                "last_marked_at": iso(now),
            }
            if len(closes) >= 5 and row.get("price_5d") is None:
                price = closes[4][1]
                updates["price_5d"] = price
                updates["return_5d_pct"] = round((price / ref - 1) * 100, 3)
            if len(closes) >= 10:
                price = closes[9][1]
                updates["price_10d"] = price
                updates["return_10d_pct"] = round((price / ref - 1) * 100, 3)
                updates["status"] = "CLOSED"

            sets = ", ".join(f"{k}=?" for k in updates)
            await self.db.execute(
                f"UPDATE abstention_shadows SET {sets} WHERE shadow_id=?",
                (*updates.values(), row["shadow_id"]))
            marked += 1
            if updates.get("status") == "CLOSED":
                closed += 1
                ret = updates["return_10d_pct"]
                verb = "cost" if ret > 0 else "saved"
                await self.db.log_event(
                    "INFO", "abstention_shadow", "ABSTENTION_SHADOW_CLOSED",
                    f"{row['symbol']} abstained at {ref:.2f} "
                    f"({str(row['entry_timestamp'])[:10]}): 10-day return "
                    f"{ret:+.2f}% - the abstention {verb} that move",
                    {"return_5d_pct": row.get("return_5d_pct")
                     if row.get("return_5d_pct") is not None
                     else updates.get("return_5d_pct"),
                     "return_10d_pct": ret, "score": row.get("score")},
                    row["decision_id"])
        return {"marked": marked, "closed": closed}

    # ---- reporting -------------------------------------------------------

    async def summary(self) -> dict[str, Any]:
        """Aggregates for reviews: was the discipline wisdom or paralysis?"""
        row = await self.db.fetchone(
            "SELECT COUNT(*) AS n, "
            "SUM(CASE WHEN status='CLOSED' THEN 1 ELSE 0 END) AS closed, "
            "AVG(return_5d_pct) AS avg_5d, AVG(return_10d_pct) AS avg_10d, "
            "SUM(CASE WHEN return_10d_pct > 0 THEN 1 ELSE 0 END) AS up_10d "
            "FROM abstention_shadows")
        return dict(row or {})
