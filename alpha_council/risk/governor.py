"""
Alpha Council - the sleeve loss governor (effectiveness batch, 2026-12-11).

A trading sleeve must react to its own realized outcomes. The week of
Dec 7-11 closed fifteen consecutive losing options trades (-$2,202) while
every per-trade gate functioned exactly as designed, because no gate
anywhere looked at OUTCOMES: the sixteenth trade was evaluated with the
same full size and the same thresholds as the first.

The governor is deterministic arithmetic over the sleeve's own closed
trades since a configured anchor date:

  NORMAL  - no brake.
  HALF    - consecutive losses >= consecutive_loss_half, OR the sleeve's
            realized P&L over the last drawdown_window_sessions trading
            dates is a loss >= drawdown_half_pct of sleeve NAV. New
            entries size at half the requested risk.
  HALTED  - consecutive losses >= consecutive_loss_halt, or the operator
            halt flag is set. No new entries until the operator clears
            the flag (scripts/governor_clear.py). Exits are NEVER gated
            by the governor; it binds entries only.

The anchor matters: the Dec-11 full-review fixes changed the
trade-generating process itself, so losses booked under the old process
do not arm the brake against the new one. Each era starts clean at
`governor.effective_from`.

Place at: alpha_council/risk/governor.py
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Sequence

from alpha_council.utils.time import to_et

LEVEL_NORMAL = "NORMAL"
LEVEL_HALF = "HALF"
LEVEL_HALTED = "HALTED"

HALF_RISK_SCALE = 0.5


def governor_cfg(risk_cfg: dict[str, Any]) -> dict[str, Any]:
    """The governor block with defaults; `enabled: false` disarms it."""
    cfg = dict(risk_cfg.get("governor", {}) or {})
    cfg.setdefault("enabled", True)
    cfg.setdefault("effective_from", "2026-12-12")
    cfg.setdefault("consecutive_loss_half", 5)
    cfg.setdefault("consecutive_loss_halt", 8)
    cfg.setdefault("drawdown_window_sessions", 5)
    cfg.setdefault("drawdown_half_pct", 2.0)
    return cfg


@dataclass(slots=True)
class GovernorState:
    level: str = LEVEL_NORMAL
    consecutive_losses: int = 0
    window_pnl: float = 0.0
    window_drawdown_pct: float = 0.0
    reason: str = ""
    tripped_halt: bool = False       # streak crossed the halt bar THIS assess

    @property
    def risk_scale(self) -> float:
        return HALF_RISK_SCALE if self.level == LEVEL_HALF else 1.0

    @property
    def blocks_entries(self) -> bool:
        return self.level == LEVEL_HALTED


def _et_date(stamp: str) -> str:
    try:
        return to_et(datetime.fromisoformat(stamp)).date().isoformat()
    except (ValueError, TypeError):
        return str(stamp)[:10]


def assess_governor(closed: Sequence[tuple[str, float]], nav: float,
                    cfg: dict[str, Any],
                    halt_flag: bool = False) -> GovernorState:
    """Pure assessment. ``closed`` is (closed_at_iso, realized_pnl) for the
    sleeve's trades closed on/after the anchor, any order; ``nav`` is the
    sleeve's capital base for the drawdown percentage; ``halt_flag`` is the
    persisted operator-clearable halt."""
    if not cfg.get("enabled", True):
        return GovernorState(reason="governor disabled")

    rows = sorted(closed, key=lambda r: r[0])
    streak = 0
    for _, pnl in reversed(rows):
        if pnl is not None and pnl < 0:
            streak += 1
        else:
            break

    window_n = int(cfg.get("drawdown_window_sessions", 5))
    dates: list[str] = []
    for stamp, _ in reversed(rows):
        d = _et_date(stamp)
        if d not in dates:
            dates.append(d)
        if len(dates) >= window_n:
            break
    window_dates = set(dates)
    window_pnl = sum(pnl for stamp, pnl in rows
                     if pnl is not None and _et_date(stamp) in window_dates)
    drawdown_pct = (max(0.0, -window_pnl) / nav * 100.0) if nav > 0 else 0.0

    halt_n = int(cfg.get("consecutive_loss_halt", 8))
    half_n = int(cfg.get("consecutive_loss_half", 5))
    half_dd = float(cfg.get("drawdown_half_pct", 2.0))

    if halt_flag:
        return GovernorState(
            level=LEVEL_HALTED, consecutive_losses=streak,
            window_pnl=round(window_pnl, 2),
            window_drawdown_pct=round(drawdown_pct, 3),
            reason="operator-clearable halt flag is set")
    if streak >= halt_n:
        return GovernorState(
            level=LEVEL_HALTED, consecutive_losses=streak,
            window_pnl=round(window_pnl, 2),
            window_drawdown_pct=round(drawdown_pct, 3),
            reason=f"{streak} consecutive losses >= halt bar {halt_n}",
            tripped_halt=True)
    if streak >= half_n or drawdown_pct >= half_dd:
        why = (f"{streak} consecutive losses >= {half_n}"
               if streak >= half_n else
               f"rolling {window_n}-session drawdown {drawdown_pct:.2f}% "
               f">= {half_dd:.2f}% of sleeve NAV")
        return GovernorState(
            level=LEVEL_HALF, consecutive_losses=streak,
            window_pnl=round(window_pnl, 2),
            window_drawdown_pct=round(drawdown_pct, 3), reason=why)
    return GovernorState(
        level=LEVEL_NORMAL, consecutive_losses=streak,
        window_pnl=round(window_pnl, 2),
        window_drawdown_pct=round(drawdown_pct, 3))
