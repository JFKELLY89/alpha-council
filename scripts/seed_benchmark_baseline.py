"""
Seed the nightly benchmark baseline (one-time, effectiveness batch
2026-12-11).

The nightly BENCHMARK_REPORT measures the desk against SPY/QQQ from a
stored baseline. Without seeding, the first nightly run would baseline at
whatever that evening's equity happened to be; the honest anchor is the
restart-era start the reviews already use: Fri 2026-11-20 close, the last
session before the Nov-21 restart.

    equity 90,412.46   SPY 690.68   QQQ 609.75

Run once with the desk stopped:  uv run python scripts/seed_benchmark_baseline.py
Idempotent: refuses to overwrite an existing baseline unless --force.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

DB = Path(__file__).resolve().parents[1] / "data" / "alpha_council.db"

BASELINE = {
    "date": "2026-11-20",
    "equity": 90412.46,
    "SPY": 690.68,
    "QQQ": 609.75,
    "note": "restart-era anchor: last close before the 2026-11-21 restart",
}


def main() -> int:
    con = sqlite3.connect(DB)
    con.execute("PRAGMA busy_timeout=5000")
    try:
        row = con.execute(
            "SELECT value_json FROM system_state WHERE key=?",
            ("benchmark_baseline",)).fetchone()
        if row and "--force" not in sys.argv:
            print("benchmark_baseline already set; use --force to replace:")
            print(" ", row[0])
            return 1
        now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        con.execute(
            "INSERT INTO system_state(key, value_json, updated_at) "
            "VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET "
            "value_json=excluded.value_json, updated_at=excluded.updated_at",
            ("benchmark_baseline", json.dumps(BASELINE), now))
        con.commit()
        print("benchmark_baseline seeded:", json.dumps(BASELINE))
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    raise SystemExit(main())
