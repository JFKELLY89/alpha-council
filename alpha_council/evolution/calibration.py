"""
Alpha Council - per-analyst directional calibration
(effectiveness batch, 2026-12-11).

The desk persisted 900+ runs each of the bull, bear, and PM agents and
never once measured whether their stated convictions carry information.
The only Brier numbers in the system scored the ETF cohort's
chain-implied priors (~0.25, a coin flip). An autonomous desk should
weight its advisors by measured skill, not seniority.

Every scored prediction is one row in analyst_prediction_scores:

  bull  : score 0-100 is bullish conviction  -> p_up = score/100
  bear  : score 0-100 is bearish conviction  -> p_up = 1 - score/100
  pm    : confidence on its traded direction -> p_up = conf (BULLISH)
                                                      1 - conf (BEARISH)

The outcome is the symbol's realized ``horizon_trading_days``-day forward
close-to-close return, from the desk's own daily bars - NOT trade P&L, so
councils that ended in abstentions and vetoes still teach. Brier
(p_up - outcome)^2 as usual: 0.25 is a coin flip, lower is skill.

The rolling summary is injected into PM and Red Team evidence packages as
``analyst_calibration`` (measurement first, deterministic re-weighting
only if the record ever justifies it) and reported nightly.

Place at: alpha_council/evolution/calibration.py
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

from alpha_council.db.engine import Database
from alpha_council.utils.time import iso_utc, to_et, utc_now

SCORED_AGENTS = ("bull", "bear", "portfolio_manager")
STATE_KEY = "analyst_calibration"


def calibration_cfg(scoring: dict[str, Any]) -> dict[str, Any]:
    cfg = dict(scoring.get("analyst_calibration", {}) or {})
    cfg.setdefault("enabled", True)
    cfg.setdefault("horizon_trading_days", 5)
    cfg.setdefault("rolling_window_scores", 60)
    cfg.setdefault("min_scores_to_report", 10)
    cfg.setdefault("max_symbols_per_night", 40)
    cfg.setdefault("max_rows_per_night", 400)
    return cfg


def p_up_from_output(agent_name: str, output: dict[str, Any]) -> float | None:
    """The prediction implied by one persisted agent output, or None."""
    try:
        if agent_name == "bull":
            score = float(output.get("score"))
            return max(0.0, min(1.0, score / 100.0))
        if agent_name == "bear":
            score = float(output.get("score"))
            return max(0.0, min(1.0, 1.0 - score / 100.0))
        if agent_name == "portfolio_manager":
            if not output.get("trade"):
                return None            # an abstention predicts nothing
            conf = float(output.get("confidence"))
            direction = str(output.get("direction") or "")
            if direction == "BULLISH":
                return max(0.0, min(1.0, conf))
            if direction == "BEARISH":
                return max(0.0, min(1.0, 1.0 - conf))
            return None
    except (TypeError, ValueError):
        return None
    return None


def brier(p_up: float, outcome_up: bool) -> float:
    return round((p_up - (1.0 if outcome_up else 0.0)) ** 2, 6)


async def score_due(db: Database, api: Any,
                    cfg: dict[str, Any]) -> dict[str, int]:
    """Score every matured, unscored bull/bear/PM run against realized
    forward closes. Bar-count decides maturity; the wall-clock prefilter
    only bounds the query."""
    horizon = int(cfg.get("horizon_trading_days", 5))
    row_cap = int(cfg.get("max_rows_per_night", 400))
    sym_cap = int(cfg.get("max_symbols_per_night", 40))
    prefilter = (utc_now() - timedelta(days=horizon + 2)).isoformat()

    rows = await db.fetchall(
        "SELECT a.run_id, a.decision_id, a.agent_name, a.started_at, "
        "a.output_json, d.symbol "
        "FROM agent_runs a JOIN decisions d ON d.decision_id = a.decision_id "
        "WHERE a.agent_name IN ('bull','bear','portfolio_manager') "
        "AND a.status = 'OK' AND a.output_json IS NOT NULL "
        "AND a.started_at <= ? "
        "AND a.run_id NOT IN (SELECT run_id FROM analyst_prediction_scores) "
        "ORDER BY a.started_at ASC LIMIT ?", (prefilter, row_cap))
    if not rows:
        return {"scored": 0, "pending": 0}

    symbols: list[str] = []
    for r in rows:
        s = str(r["symbol"] or "").upper()
        if s and s not in symbols:
            symbols.append(s)
        if len(symbols) >= sym_cap:
            break
    allowed = set(symbols)

    earliest = datetime.fromisoformat(rows[0]["started_at"])
    bars_by_symbol = await api.get_stock_bars(
        sorted(allowed), "1Day",
        earliest - timedelta(days=10), utc_now())
    closes: dict[str, list[tuple[str, float]]] = {}
    for symbol, bars in (bars_by_symbol or {}).items():
        series = [(str(b.get("t", ""))[:10], float(b.get("c") or 0))
                  for b in bars or [] if b.get("c")]
        closes[symbol.upper()] = sorted(series)

    scored = pending = 0
    now_iso = iso_utc(utc_now())
    for r in rows:
        symbol = str(r["symbol"] or "").upper()
        if symbol not in allowed:
            continue
        series = closes.get(symbol) or []
        try:
            output = json.loads(r["output_json"])
        except (TypeError, ValueError):
            continue
        p_up = p_up_from_output(str(r["agent_name"]), output)
        if p_up is None:
            continue
        base_date = to_et(
            datetime.fromisoformat(r["started_at"])).date().isoformat()
        idx = next((i for i, (d, _) in enumerate(series) if d >= base_date),
                   None)
        if idx is None or idx + horizon >= len(series):
            pending += 1               # not enough forward bars yet
            continue
        base_close = series[idx][1]
        realized_close = series[idx + horizon][1]
        if base_close <= 0:
            continue
        realized_return = (realized_close - base_close) / base_close
        outcome_up = realized_close > base_close
        await db.execute(
            "INSERT OR IGNORE INTO analyst_prediction_scores(run_id, "
            "decision_id, agent_name, symbol, predicted_at, horizon_days, "
            "p_up, base_close, realized_close, realized_return, outcome_up, "
            "brier, scored_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (r["run_id"], r["decision_id"], r["agent_name"], symbol,
             r["started_at"], horizon, round(p_up, 4), base_close,
             realized_close, round(realized_return, 6),
             1 if outcome_up else 0, brier(p_up, outcome_up), now_iso))
        scored += 1
    return {"scored": scored, "pending": pending}


async def rolling_summary(db: Database,
                          cfg: dict[str, Any]) -> dict[str, Any] | None:
    """The per-agent rolling record, shaped for an evidence package."""
    window = int(cfg.get("rolling_window_scores", 60))
    min_n = int(cfg.get("min_scores_to_report", 10))
    horizon = int(cfg.get("horizon_trading_days", 5))
    out: dict[str, Any] = {
        "note": (f"Rolling directional calibration of this desk's own "
                 f"agents, Brier-scored against realized {horizon}-trading-"
                 "day forward returns on the symbols they assessed. 0.25 is "
                 "a coin flip; lower is demonstrated skill. Weigh each "
                 "assessment by its author's measured record - an agent at "
                 "or above coin-flip has earned no deference."),
        "horizon_trading_days": horizon,
    }
    any_reported = False
    for agent in SCORED_AGENTS:
        rows = await db.fetchall(
            "SELECT p_up, outcome_up, brier FROM analyst_prediction_scores "
            "WHERE agent_name=? ORDER BY scored_at DESC, rowid DESC LIMIT ?",
            (agent, window))
        if len(rows) < min_n:
            continue
        n = len(rows)
        mean_brier = sum(float(r["brier"]) for r in rows) / n
        hits = sum(1 for r in rows
                   if (float(r["p_up"]) >= 0.5) == bool(r["outcome_up"]))
        out[agent] = {"n": n, "brier": round(mean_brier, 4),
                      "hit_rate": round(hits / n, 3)}
        any_reported = True
    return out if any_reported else None
