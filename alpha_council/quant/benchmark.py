"""
Alpha Council - deterministic market regime + benchmark arithmetic
(effectiveness batch, 2026-12-11).

Two small pure pieces the desk was missing:

REGIME. The desk entered five bearish spreads into a rising tape on
Dec 7 and wore 83% of the Dec 1-11 drawdown after capturing 34% of the
Nov 20-Dec 1 rally. The premarket brief's regime label is LLM prose; the
gate needs arithmetic. Trend = SPY's last completed daily close vs its
20-day SMA. Nothing fancier: the gate exists to stop catalyst-free
counter-trend entries, not to time the market.

BENCHMARK. Every review computed desk-vs-SPY by hand. The desk holds the
bars API and its own equity; the nightly report should state the alpha
itself. Returns are simple percentage changes from a stored baseline
(system_state key `benchmark_baseline`, seeded at the restart-era anchor).

Place at: alpha_council/quant/benchmark.py
"""

from __future__ import annotations

from typing import Any, Sequence

TREND_UP = "UP"
TREND_DOWN = "DOWN"


def sma_trend(closes: Sequence[float], window: int = 20) -> dict[str, Any] | None:
    """Trend of the last completed close vs its own ``window``-day SMA.

    ``closes`` are completed daily closes, ascending; the caller excludes
    any partial same-day bar. None when history is too short to say.
    """
    xs = [float(c) for c in closes if c and c > 0]
    if len(xs) < window:
        return None
    tail = xs[-window:]
    sma = sum(tail) / window
    last = xs[-1]
    return {
        "trend": TREND_UP if last >= sma else TREND_DOWN,
        "last_close": round(last, 4),
        "sma": round(sma, 4),
        "window": window,
        "distance_pct": round((last - sma) / sma * 100.0, 3) if sma else 0.0,
    }


def counter_regime(direction: str, trend: str | None) -> bool:
    """True when the proposed direction fights the computed trend."""
    if trend == TREND_UP:
        return str(direction) == "BEARISH"
    if trend == TREND_DOWN:
        return str(direction) == "BULLISH"
    return False


def compute_benchmark(equity: float, baseline: dict[str, Any],
                      latest_closes: dict[str, float]) -> dict[str, Any] | None:
    """Desk return vs each benchmark since the stored baseline.

    ``baseline``: {"date": ..., "equity": ..., "<SYM>": close, ...}.
    ``latest_closes``: symbol -> latest completed daily close.
    """
    base_equity = float(baseline.get("equity") or 0)
    if base_equity <= 0 or equity <= 0:
        return None
    desk_pct = (equity - base_equity) / base_equity * 100.0
    out: dict[str, Any] = {
        "since": baseline.get("date"),
        "baseline_equity": round(base_equity, 2),
        "equity": round(equity, 2),
        "desk_return_pct": round(desk_pct, 3),
    }
    for symbol, close in sorted(latest_closes.items()):
        base = float(baseline.get(symbol) or 0)
        if base <= 0 or not close or close <= 0:
            continue
        bench_pct = (float(close) - base) / base * 100.0
        out[f"{symbol.lower()}_return_pct"] = round(bench_pct, 3)
        out[f"alpha_vs_{symbol.lower()}_pct"] = round(desk_pct - bench_pct, 3)
    return out
