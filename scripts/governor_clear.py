"""
Clear a loss-governor halt (operator action, effectiveness batch 2026-12-11).

The governor halts a sleeve's NEW ENTRIES after consecutive_loss_halt
losses; clearing the halt is deliberately a human-at-a-keyboard step, the
same posture as challenger promotion. Run with the desk stopped or
running (one tiny write; WAL handles it):

    uv run python scripts/governor_clear.py options
    uv run python scripts/governor_clear.py stock
    uv run python scripts/governor_clear.py --status

The streak itself is not reset - only a WIN resets the streak - but the
desk resumes entries at HALF size until one prints (streak >= half bar).
"""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

DB = Path(__file__).resolve().parents[1] / "data" / "alpha_council.db"
KEYS = {"options": "governor_halt_options", "stock": "governor_halt_stock"}


def main() -> int:
    args = [a.lower() for a in sys.argv[1:]]
    con = sqlite3.connect(DB)
    con.execute("PRAGMA busy_timeout=5000")
    try:
        if not args or "--status" in args:
            for name, key in KEYS.items():
                row = con.execute(
                    "SELECT value_json, updated_at FROM system_state "
                    "WHERE key=?", (key,)).fetchone()
                flag = json.loads(row[0]) if row else False
                print(f"{name:8s} halt={flag}"
                      + (f"  (since {row[1][:19]})" if row and flag else ""))
            return 0
        sleeve = args[0]
        if sleeve not in KEYS:
            print(f"unknown sleeve {sleeve!r}; use: options | stock")
            return 2
        now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        con.execute(
            "INSERT INTO system_state(key, value_json, updated_at) "
            "VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET "
            "value_json=excluded.value_json, updated_at=excluded.updated_at",
            (KEYS[sleeve], json.dumps(False), now))
        con.execute(
            "INSERT INTO system_events(event_id, occurred_at, level, "
            "component, event_type, message, context_json) "
            "VALUES(?,?,?,?,?,?,?)",
            (f"evt_governor_clear_{now[:19].replace(':', '')}", now, "WARN",
             "governor", "GOVERNOR_CLEARED",
             f"{sleeve} sleeve halt cleared by the operator", "{}"))
        con.commit()
        print(f"{sleeve} governor halt cleared; entries resume next scan "
              "(at HALF size while the loss streak stands)")
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    raise SystemExit(main())
