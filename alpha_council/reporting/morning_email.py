"""
Alpha Council - the operator's morning email (approved 2026-12-21).

Turns the 08:45 premarket brief into a plain-English email: market pulse,
"your account" personalization, the main macro event, household-name
movers, what happens later today, and one jargon-buster. Design rules,
from the operator's spec:

  EVERY NUMBER IS COMPUTED IN CODE. The one LLM call writes prose only
  (vibe, main event, spotlight lines, mix check) from facts handed to
  it, under the brief's own "use only the facts below" discipline. A
  model failure degrades to deterministic fallback prose - the email
  always goes out.

  PERCENTAGES, NOT POINTS. Calm, educational tone. "Premarket", never
  "futures" (the desk has no futures feed; SPY/QQQ/DIA/IWM premarket
  moves are the honest layperson proxy). The paper-account footer is
  non-negotiable.

  DELIVERY IS (a) + (c): SMTP when credentials exist in .env (Gmail app
  password pattern), and ALWAYS a local HTML copy under reports/morning/
  plus an optional Windows toast. Reporting failures log WARN and never
  touch the trading path.

Place at: alpha_council/reporting/morning_email.py
"""

from __future__ import annotations

import asyncio
import html as html_mod
import json
import os
import re
import smtplib
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Sequence

from pydantic import Field

from alpha_council.agents.evidence import EvidencePackage, estimate_tokens
from alpha_council.models.base import StrictModel
from alpha_council.utils.time import (
    is_trading_day,
    iso_utc,
    session_close_time,
    to_et,
    utc_now,
)

BENCHMARK_LABELS = [("SPY", "S&P 500"), ("QQQ", "Nasdaq"),
                    ("DIA", "Dow"), ("IWM", "Small caps")]

# One term a day, rotated deterministically - no LLM freelancing
# definitions. Keep each under ~35 words, no condescension.
JARGON = [
    ("Premarket", "Stocks trade lightly between 4 AM and 9:30 AM ET. "
     "Prices there hint at the open but move on thin volume - which is "
     "why this email quotes percentages, not scary point drops."),
    ("Basis points", "Finance's way of saying hundredths of a percent: "
     "25 basis points = 0.25%. Used so '4.50% to 4.25%' doesn't get "
     "misheard as 'rates fell 4 percent'."),
    ("Market cap", "A company's sticker price: share price times shares "
     "outstanding. 'Large cap' just means a big company."),
    ("ETF", "A basket of many stocks or bonds that trades like a single "
     "stock. Your VOO holds ~500 companies in one ticker."),
    ("Ex-dividend date", "Own the stock before this date and you get the "
     "next dividend; buy on or after it and you don't."),
    ("Guidance", "A company's own forecast for its next quarter or year. "
     "Markets often react more to guidance than to the results "
     "themselves - the past is already priced in."),
    ("Yield", "The income an investment pays as a percent of its price. "
     "Bond yields rising means bond PRICES fell - they see-saw."),
    ("The Fed", "The US central bank. It sets the base interest rate "
     "that ripples into mortgages, savings accounts, and how much "
     "investors will pay for stocks."),
    ("Volatility", "How much prices swing day to day. High volatility "
     "means bigger moves both ways - not necessarily losses."),
    ("Rally / selloff", "A sustained rise or drop. Neither is a "
     "prediction: markets routinely rally inside downturns and dip "
     "inside booms."),
    ("Diversification", "Owning different things that don't all move "
     "together - like your gold (GLD) and bonds (TLT) next to stock "
     "funds - so one bad day doesn't hit everything at once."),
    ("Earnings season", "The few weeks each quarter when most companies "
     "report results. Expect bigger single-stock moves and more "
     "headlines; it passes."),
    ("Risk-on / risk-off", "Shorthand for the market's mood: 'risk-on' "
     "days favor stocks and growth; 'risk-off' days favor bonds, gold, "
     "and cash. The mood can flip within a day."),
    ("Spread (options)", "Buying one option and selling another against "
     "it, which caps both the possible gain and the possible loss - "
     "the only options structure this desk trades."),
    ("Paper trading", "Trading with simulated money against real market "
     "prices. All the decisions, none of the dollars - it's how this "
     "desk proves itself before any real capital is at stake."),
]


class SpotlightItem(StrictModel):
    name: str = Field(min_length=1, max_length=60)
    line: str = Field(min_length=10, max_length=300)


class MorningEmailProse(StrictModel):
    """The ONLY LLM-written parts. Everything numeric is computed."""

    vibe: str = Field(min_length=20, max_length=400)
    main_event_title: str = Field(min_length=5, max_length=120)
    main_event_body: str = Field(min_length=30, max_length=800)
    spotlight: list[SpotlightItem] = Field(default_factory=list,
                                           max_length=4)
    mix_check: str = Field(min_length=10, max_length=400)


@dataclass(slots=True)
class EmailFacts:
    """Deterministic inputs - computed here, never by the model."""

    session_date: str = ""
    benchmarks: list[dict[str, Any]] = field(default_factory=list)
    equity: float = 0.0
    est_open_change: float | None = None
    est_open_pct: float | None = None
    options_note: str | None = None
    movers: list[dict[str, Any]] = field(default_factory=list)
    holdings: list[str] = field(default_factory=list)
    holdings_news: list[dict[str, Any]] = field(default_factory=list)
    drift_nudge: str | None = None
    earnings_ahead: list[dict[str, Any]] = field(default_factory=list)
    earnings_note: str | None = None
    dividends: list[str] = field(default_factory=list)
    later_today: list[str] = field(default_factory=list)
    jargon: tuple[str, str] = ("", "")
    bias: str = "NEUTRAL"
    regime_summary: str = ""
    themes: list[str] = field(default_factory=list)


def occ_underlying(symbol: str) -> str:
    """OCC option symbol -> underlying: 'IBIT261231P00025000' -> IBIT."""
    m = re.match(r"^([A-Z]+)\d{6}[CP]\d{8}$", (symbol or "").strip())
    return m.group(1) if m else (symbol or "").strip()


def pick_jargon(ordinal: int) -> tuple[str, str]:
    return JARGON[ordinal % len(JARGON)]


def fmt_pct(value: float | None, signed: bool = True) -> str:
    if value is None:
        return "n/a"
    sign = "+" if signed and value >= 0 else ""
    return f"{sign}{value:.1f}%"


def fmt_usd(value: float | None) -> str:
    if value is None:
        return "n/a"
    sign = "-" if value < 0 else "+"
    return f"{sign}${abs(value):,.0f}"


class MorningEmailService:
    """Composes, writes, and sends the morning email."""

    def __init__(self, client: Any, db: Any, market: Any, api: Any,
                 config: dict[str, Any], settings: Any,
                 reports_dir: Path | None = None):
        self.client = client
        self.db = db
        self.market = market
        self.api = api
        self.config = config
        self.settings = settings
        self.reports_dir = reports_dir or (
            Path(__file__).resolve().parent.parent.parent
            / "reports" / "morning")
        self._prompt: str | None = None

    def prompt(self) -> str:
        if self._prompt is None:
            from alpha_council.settings import load_prompt
            self._prompt = load_prompt("morning_email_system")
        return self._prompt

    @property
    def cfg(self) -> dict[str, Any]:
        return self.config.get("morning_email", {})

    # ---- orchestration -------------------------------------------------

    async def run(self, brief: Any = None) -> bool:
        """Gather -> prose -> render -> write -> send -> toast.

        Returns True when an email body was produced (sent or written).
        Never raises: every failure is a WARN and the trading day
        proceeds untouched.
        """
        if not bool(self.cfg.get("enabled", True)):
            return False
        try:
            facts = await self.gather(brief)
        except Exception as exc:  # noqa: BLE001 - reporting never raises
            await self.db.log_event("WARN", "reporting",
                                    "MORNING_EMAIL_FAILED",
                                    f"gather: {exc}"[:300])
            return False

        prose = await self._prose(facts)
        subject = self._subject(facts)
        html = self.render_html(facts, prose)
        text = self.render_text(facts, prose)

        path = None
        try:
            path = self.write_copy(facts.session_date, html)
        except Exception as exc:  # noqa: BLE001
            await self.db.log_event("WARN", "reporting",
                                    "MORNING_EMAIL_FAILED",
                                    f"write: {exc}"[:200])

        sent = False
        if self.settings.has_smtp():
            try:
                await asyncio.to_thread(self._send_smtp, subject, text, html)
                sent = True
                await self.db.log_event(
                    "INFO", "reporting", "MORNING_EMAIL_SENT",
                    f"sent to 1 recipient; copy at {path}",
                    {"subject": subject})
            except Exception as exc:  # noqa: BLE001
                await self.db.log_event(
                    "WARN", "reporting", "MORNING_EMAIL_FAILED",
                    f"smtp: {exc}"[:300])
        if not sent and path is not None:
            await self.db.log_event(
                "INFO", "reporting", "MORNING_EMAIL_WRITTEN",
                f"no SMTP configured or send failed; copy at {path}",
                {"subject": subject})
        if bool(self.cfg.get("toast_enabled", True)) and path is not None:
            self._toast(subject, str(path))
        return path is not None or sent

    # ---- deterministic gathering ---------------------------------------

    async def gather(self, brief: Any = None) -> EmailFacts:
        now = utc_now()
        facts = EmailFacts(session_date=str(to_et(now).date()))
        facts.jargon = pick_jargon(to_et(now).date().toordinal())
        if brief is not None:
            facts.bias = str(getattr(brief, "session_bias", "NEUTRAL"))
            facts.regime_summary = str(
                getattr(brief, "regime_summary", "") or "")
            facts.themes = list(getattr(brief, "important_themes", []) or [])
            facts.later_today.extend(
                str(w) for w in (getattr(brief, "risk_windows", []) or [])[:4])

        account = await self.api.get_account()
        facts.equity = float(account.get("last_equity")
                             or account.get("equity") or 0)

        positions = await self.api.list_positions()

        equity_pos = [p for p in positions
                      if p.get("asset_class") != "us_option"]
        option_pos = [p for p in positions
                      if p.get("asset_class") == "us_option"]

        held = sorted({str(p.get("symbol", "")).upper() for p in equity_pos}
                      | {occ_underlying(str(p.get("symbol", "")))
                         for p in option_pos})
        facts.holdings = held

        # One snapshot sweep covers benchmarks + held names.
        want = list(dict.fromkeys(
            [s for s, _ in BENCHMARK_LABELS] + held))
        snaps = await self.market.snapshots(want)

        def pct_move(sym: str) -> float | None:
            snap = snaps.get(sym)
            if snap is None:
                return None
            price = snap.signal_price() or snap.mid
            prev = snap.prev_close
            if not price or not prev or prev <= 0:
                return None
            return (price - prev) / prev * 100.0

        for sym, label in BENCHMARK_LABELS:
            facts.benchmarks.append(
                {"symbol": sym, "label": label, "pct": pct_move(sym)})

        # Estimated open impact: equity legs move with their premarket
        # price; option spreads are approximated from the underlying's
        # move times the structure's recorded net delta.
        est = 0.0
        have_any = False
        for p in equity_pos:
            sym = str(p.get("symbol", "")).upper()
            qty = float(p.get("qty", 0) or 0)
            prev = float(p.get("lastday_price", 0) or 0)
            move = pct_move(sym)
            if move is None or prev <= 0:
                continue
            est += qty * prev * move / 100.0
            have_any = True

        if option_pos:
            opt_est, labeled = await self._options_estimate(
                option_pos, pct_move)
            if labeled:
                est += opt_est
                have_any = True
            facts.options_note = (
                "Options positions reprice at the open; their impact "
                "here is estimated from the underlying's move.")

        if have_any and facts.equity > 0:
            facts.est_open_change = est
            facts.est_open_pct = est / facts.equity * 100.0

        # Movers among holdings, with a one-line reason when the desk
        # has a validated catalyst event for the name.
        threshold = float(self.cfg.get("mover_threshold_pct", 2.0))
        since = iso_utc(now - timedelta(hours=18))
        for sym in held:
            move = pct_move(sym)
            if move is None or abs(move) < threshold:
                continue
            reason = await self._top_headline(sym, since)
            facts.movers.append(
                {"symbol": sym, "pct": move, "reason": reason})
        facts.movers.sort(key=lambda m: -abs(m["pct"]))
        facts.movers = facts.movers[:3]

        # Holdings in the news (validated events only - the F23a guard
        # already ran upstream of this table).
        max_headlines = int(self.cfg.get("max_headlines", 4))
        if held:
            marks = ",".join("?" for _ in held)
            rows = await self.db.fetchall(
                f"SELECT symbol, event_type, direction, "
                f"ROUND(catalyst_score,1) AS catalyst, "
                f"extracted_facts_json FROM intelligence_events "
                f"WHERE created_at >= ? AND symbol IN ({marks}) "
                f"ORDER BY catalyst_score DESC LIMIT {max_headlines}",
                (since, *held))
            for row in rows:
                try:
                    fact = (json.loads(
                        row.get("extracted_facts_json") or "[]") or [""])[0]
                except (ValueError, TypeError):
                    fact = ""
                facts.holdings_news.append(
                    {"symbol": row["symbol"], "headline": str(fact)[:160],
                     "direction": str(row.get("direction", "")),
                     "catalyst": row.get("catalyst")})

        # Sleeve drift vs configured targets.
        facts.drift_nudge = self._drift(equity_pos, facts.equity)

        # 2026-12-28 riders: the earnings countdown and dividend alerts
        # deferred from v1. Each block guards itself - a missing table or
        # a vendor hiccup degrades one section, never the email.
        try:
            await self._earnings_ahead(facts, held)
        except Exception as exc:  # noqa: BLE001
            await self.db.log_event("INFO", "reporting",
                                    "MORNING_EMAIL_SECTION_SKIPPED",
                                    f"earnings: {exc}"[:160])
        try:
            await self._dividends(facts, held, now)
        except Exception as exc:  # noqa: BLE001
            await self.db.log_event("INFO", "reporting",
                                    "MORNING_EMAIL_SECTION_SKIPPED",
                                    f"dividends: {exc}"[:160])

        # Market hours quirks: early closes today and in the next days.
        facts.later_today.extend(self._calendar_notes(now))
        return facts

    async def _earnings_ahead(self, facts: EmailFacts,
                              held: Sequence[str]) -> None:
        """Holdings reporting within 7 days + a market-wide temperature."""
        today = to_et(utc_now()).date()
        week = (today + timedelta(days=7)).isoformat()
        if held:
            marks = ",".join("?" for _ in held)
            rows = await self.db.fetchall(
                f"SELECT symbol, event_date, hour FROM earnings_calendar "
                f"WHERE symbol IN ({marks}) AND event_date >= ? "
                f"AND event_date <= ? ORDER BY event_date",
                (*held, today.isoformat(), week))
            from alpha_council.intelligence.earnings import HOUR_LABELS
            for r in rows:
                d = datetime.strptime(r["event_date"], "%Y-%m-%d").date()
                facts.earnings_ahead.append({
                    "symbol": r["symbol"],
                    "date": f"{d:%A %b} {d.day}",
                    "when": HOUR_LABELS.get(str(r.get("hour") or ""),
                                            "time unconfirmed")})
        counts = await self.db.fetchone(
            "SELECT SUM(CASE WHEN event_date = ? THEN 1 ELSE 0 END) AS today,"
            " COUNT(*) AS week FROM earnings_calendar "
            "WHERE event_date >= ? AND event_date <= ?",
            (today.isoformat(), today.isoformat(), week))
        week_n = int((counts or {}).get("week") or 0)
        if week_n:
            today_n = int((counts or {}).get("today") or 0)
            facts.earnings_note = (
                f"Across the market, {today_n} compan"
                f"{'y reports' if today_n == 1 else 'ies report'} today and "
                f"{week_n} within the week - earnings season is the next "
                "stretch where real news arrives on a schedule.")

    async def _dividends(self, facts: EmailFacts, held: Sequence[str],
                         now: Any) -> None:
        """Ex-dates within 7 days for held symbols (Alpaca announcements)."""
        if not held or not hasattr(self.api, "get_corporate_announcements"):
            return
        today = to_et(now).date()
        rows = await self.api.get_corporate_announcements(
            "dividend", today.isoformat(),
            (today + timedelta(days=7)).isoformat())
        held_set = {h.upper() for h in held}
        for r in rows or []:
            sym = str(r.get("initiating_symbol") or "").upper()
            ex = str(r.get("ex_date") or "")
            if sym not in held_set or len(ex) != 10:
                continue
            d = datetime.strptime(ex, "%Y-%m-%d").date()
            if not (today <= d <= today + timedelta(days=7)):
                continue
            cash = r.get("cash")
            amount = (f" (${float(cash):.2f}/share)"
                      if cash not in (None, "", "0") else "")
            when = "today" if d == today else f"{d:%A}"
            facts.dividends.append(
                f"{sym} goes ex-dividend {when}{amount} - expect the share "
                "price to open lower by roughly that amount; the cash "
                "arrives later as a payment.")
        facts.dividends = facts.dividends[:3]

    async def _options_estimate(self, option_pos: Sequence[dict[str, Any]],
                                pct_move: Any) -> tuple[float, bool]:
        """Delta-approximate the open impact of option positions.

        Uses the newest recorded structure's net_delta per underlying;
        anything unmatchable contributes nothing rather than a guess.
        """
        est, any_ok = 0.0, False
        seen: set[str] = set()
        for p in option_pos:
            underlying = occ_underlying(str(p.get("symbol", "")))
            if underlying in seen:
                continue   # one estimate per spread, not per leg
            seen.add(underlying)
            row = await self.db.fetchone(
                "SELECT o.net_delta, o.underlying_price, t.qty "
                "FROM trade_journal t "
                "JOIN decisions d ON d.decision_id = t.decision_id "
                "JOIN risk_evaluations r ON r.decision_id = t.decision_id "
                "JOIN option_structures o ON o.structure_id = r.structure_id "
                "WHERE t.status='OPEN' AND d.symbol = ? "
                "ORDER BY t.opened_at DESC LIMIT 1", (underlying,))
            if not row:
                continue
            move = pct_move(underlying)
            prev = float(row.get("underlying_price") or 0)
            delta = float(row.get("net_delta") or 0)
            qty = float(row.get("qty") or 0)
            if move is None or prev <= 0 or not delta or not qty:
                continue
            est += prev * (move / 100.0) * delta * 100.0 * qty
            any_ok = True
        return est, any_ok

    async def _top_headline(self, symbol: str, since: str) -> str | None:
        row = await self.db.fetchone(
            "SELECT extracted_facts_json FROM intelligence_events "
            "WHERE symbol = ? AND created_at >= ? "
            "ORDER BY catalyst_score DESC LIMIT 1", (symbol, since))
        if not row:
            return None
        try:
            facts = json.loads(row.get("extracted_facts_json") or "[]")
            return str(facts[0])[:140] if facts else None
        except (ValueError, TypeError):
            return None

    def _drift(self, equity_pos: Sequence[dict[str, Any]],
               equity: float) -> str | None:
        if equity <= 0:
            return None
        sleeves = self.config.get("sleeves", {})
        etf_cfg = sleeves.get("etf", {})
        target = float(etf_cfg.get("target_pct_of_equity", 0) or 0)
        legs = {str(s).upper() for s in (etf_cfg.get("weights") or {})}
        if not target or not legs:
            return None
        actual = sum(float(p.get("market_value", 0) or 0)
                     for p in equity_pos
                     if str(p.get("symbol", "")).upper() in legs)
        actual_pct = actual / equity * 100.0
        gap = actual_pct - target
        nudge_at = float(self.cfg.get("drift_nudge_pct", 5.0))
        if abs(gap) < nudge_at:
            return None
        direction = "above" if gap > 0 else "below"
        return (f"Your ETF sleeve sits at {actual_pct:.0f}% of the account "
                f"vs its {target:.0f}% target ({abs(gap):.0f} points "
                f"{direction}) - the 10:05 rebalancer will trim toward "
                "target if the gap persists.")

    def _calendar_notes(self, now: Any) -> list[str]:
        notes: list[str] = []
        today = to_et(now).date()
        for offset in range(0, 5):
            d = today + timedelta(days=offset)
            if not is_trading_day(d):
                continue
            close = session_close_time(d)
            if close.hour < 16:
                when = "today" if offset == 0 else f"{d:%A}"
                hour12 = close.hour % 12 or 12
                notes.append(f"Markets close early {when} "
                             f"({hour12}:{close.minute:02d} PM ET)")
        return notes[:2]

    # ---- prose (the one LLM call) ---------------------------------------

    async def _prose(self, facts: EmailFacts) -> MorningEmailProse:
        fallback = self._fallback_prose(facts)
        if self.client is None:
            return fallback
        try:
            since = iso_utc(utc_now() - timedelta(hours=18))
            top_events = await self.db.fetchall(
                "SELECT symbol, event_type, direction, "
                "ROUND(catalyst_score,1) AS catalyst, "
                "extracted_facts_json FROM intelligence_events "
                "WHERE created_at >= ? ORDER BY catalyst_score DESC "
                "LIMIT 12", (since,))
            for row in top_events:
                try:
                    row["facts"] = json.loads(
                        row.pop("extracted_facts_json") or "[]")[:1]
                except (ValueError, TypeError):
                    row["facts"] = []
            package = EvidencePackage(
                symbol="SESSION", as_of=utc_now(), role="PM",
                sections={
                    "instruction": (
                        "Write the prose sections of a calm, plain-English "
                        "morning email for a non-professional investor. Use "
                        "ONLY the facts below; never invent numbers, always "
                        "percentages over points, no urgency, no advice."),
                    "session_bias": facts.bias,
                    "regime_summary": facts.regime_summary,
                    "themes": facts.themes,
                    "benchmarks_pct": {
                        b["label"]: b["pct"] for b in facts.benchmarks},
                    "overnight_events_top": top_events,
                    "reader_holdings": facts.holdings,
                    "holdings_news": facts.holdings_news,
                })
            package.token_estimate = estimate_tokens(package.to_json())
            result = await self.client.call(
                "morning_email", self.prompt(), package, MorningEmailProse,
                session_id="morning_email", estimated_cost=0.04)
            if result.ok and isinstance(result.parsed, MorningEmailProse):
                return result.parsed
            await self.db.log_event(
                "INFO", "reporting", "MORNING_EMAIL_LLM_FALLBACK",
                (result.error or "no parse")[:200])
        except Exception as exc:  # noqa: BLE001
            await self.db.log_event(
                "INFO", "reporting", "MORNING_EMAIL_LLM_FALLBACK",
                str(exc)[:200])
        return fallback

    def _fallback_prose(self, facts: EmailFacts) -> MorningEmailProse:
        spy = next((b["pct"] for b in facts.benchmarks
                    if b["symbol"] == "SPY"), None)
        tone = ("pointing higher" if (spy or 0) > 0.05 else
                "pointing lower" if (spy or 0) < -0.05 else
                "roughly flat")
        vibe = (f"US stocks are {tone} in premarket trading. "
                f"The desk reads the session as {facts.bias.replace('_', '-').title()}.")
        body = facts.regime_summary or (
            "No single dominant story this morning; moves so far look "
            "like ordinary day-to-day drift rather than news you need "
            "to act on.")
        return MorningEmailProse(
            vibe=vibe,
            main_event_title="This morning in one paragraph",
            main_event_body=body[:790],
            spotlight=[],
            mix_check=("Your holdings are broad index and asset-class "
                       "funds, so days like this mostly move them "
                       "together with the overall market."))

    # ---- rendering -------------------------------------------------------

    def _subject(self, facts: EmailFacts) -> str:
        d = to_et(utc_now())
        if facts.est_open_pct is None:
            tail = "your account's open preview inside"
        else:
            tail = (f"your account looks "
                    f"{'up' if facts.est_open_pct >= 0 else 'down'} "
                    f"{fmt_pct(facts.est_open_pct)}")
        return f"Morning brief, {d:%a %b} {d.day}: {tail}"

    def render_text(self, facts: EmailFacts,
                    prose: MorningEmailProse) -> str:
        lines = [f"MORNING BRIEF - {facts.session_date}", ""]
        pulse = " | ".join(
            f"{b['label']} {fmt_pct(b['pct'])}" for b in facts.benchmarks)
        lines += [f"MARKET PULSE (premarket): {pulse}", prose.vibe, ""]
        lines.append(f"YOUR ACCOUNT (paper): ${facts.equity:,.0f}")
        if facts.est_open_change is not None:
            lines.append(
                f"Expected at the open: {fmt_usd(facts.est_open_change)} "
                f"({fmt_pct(facts.est_open_pct)})")
        for m in facts.movers:
            reason = m.get("reason") or "no specific news - moving with the market"
            lines.append(f"  {m['symbol']} {fmt_pct(m['pct'])}: {reason}")
        if facts.options_note:
            lines.append(f"  Note: {facts.options_note}")
        for d in facts.dividends:
            lines.append(f"  Dividend: {d}")
        lines.append("")
        if facts.earnings_ahead or facts.earnings_note:
            lines.append("EARNINGS AHEAD:")
            for e in facts.earnings_ahead:
                lines.append(f"  {e['symbol']} reports {e['date']} "
                             f"({e['when']})")
            if not facts.earnings_ahead:
                lines.append("  None of your holdings report this week.")
            if facts.earnings_note:
                lines.append(f"  {facts.earnings_note}")
            lines.append("")
        if facts.holdings_news:
            lines.append("YOUR HOLDINGS IN THE NEWS:")
            lines += [f"  {n['symbol']}: {n['headline']}"
                      for n in facts.holdings_news]
        else:
            lines.append("YOUR HOLDINGS IN THE NEWS: all quiet across "
                         "your holdings today.")
        lines.append(f"MIX CHECK: {prose.mix_check}")
        if facts.drift_nudge:
            lines.append(f"DRIFT: {facts.drift_nudge}")
        lines += ["", f"THE MAIN EVENT: {prose.main_event_title}",
                  prose.main_event_body]
        if prose.spotlight:
            lines += ["", "COMPANIES IN THE SPOTLIGHT:"]
            lines += [f"  {s.name}: {s.line}" for s in prose.spotlight]
        if facts.later_today:
            lines += ["", "LATER TODAY / THIS WEEK:"]
            lines += [f"  - {w}" for w in facts.later_today]
        term, definition = facts.jargon
        lines += ["", f"JARGON BUSTER - {term}: {definition}", "",
                  "Automated from Alpha Council's 8:45 premarket brief. "
                  "Paper-trading account. Educational context, not "
                  "investment advice."]
        return "\n".join(lines)

    def render_html(self, facts: EmailFacts,
                    prose: MorningEmailProse) -> str:
        esc = html_mod.escape

        def pct_span(value: float | None) -> str:
            if value is None:
                return "<span style='color:#888'>n/a</span>"
            color = "#1a7f37" if value >= 0 else "#b42318"
            return (f"<span style='color:{color};font-weight:600'>"
                    f"{fmt_pct(value)}</span>")

        pulse_cells = "".join(
            f"<td style='padding:6px 10px;text-align:center'>"
            f"<div style='font-size:12px;color:#555'>{esc(b['label'])}</div>"
            f"<div style='font-size:16px'>{pct_span(b['pct'])}</div></td>"
            for b in facts.benchmarks)

        account_rows = ""
        if facts.est_open_change is not None:
            account_rows += (
                f"<p style='margin:6px 0'><b>Expected at the open:</b> "
                f"{fmt_usd(facts.est_open_change)} "
                f"({fmt_pct(facts.est_open_pct)}) on "
                f"${facts.equity:,.0f}.</p>")
        for m in facts.movers:
            reason = esc(m.get("reason")
                         or "no specific news - moving with the market")
            account_rows += (
                f"<p style='margin:4px 0'><b>{esc(m['symbol'])}</b> "
                f"{pct_span(m['pct'])} - {reason}</p>")
        if facts.options_note:
            account_rows += (f"<p style='margin:4px 0;color:#555;"
                             f"font-size:13px'>{esc(facts.options_note)}</p>")
        for d in facts.dividends:
            account_rows += (f"<p style='margin:4px 0'><b>Dividend:</b> "
                             f"{esc(d)}</p>")

        earnings_html = ""
        if facts.earnings_ahead or facts.earnings_note:
            for e in facts.earnings_ahead:
                earnings_html += (
                    f"<p style='margin:4px 0'><b>{esc(e['symbol'])}</b> "
                    f"reports {esc(e['date'])} ({esc(e['when'])})</p>")
            if not facts.earnings_ahead:
                earnings_html += ("<p style='margin:4px 0'>None of your "
                                  "holdings report this week.</p>")
            if facts.earnings_note:
                earnings_html += (f"<p style='margin:4px 0;color:#555;"
                                  f"font-size:13px'>"
                                  f"{esc(facts.earnings_note)}</p>")

        if facts.holdings_news:
            news_html = "".join(
                f"<p style='margin:4px 0'><b>{esc(n['symbol'])}</b>: "
                f"{esc(n['headline'])}</p>" for n in facts.holdings_news)
        else:
            news_html = ("<p style='margin:4px 0'>All quiet across your "
                         "holdings today - no company-specific headlines "
                         "on anything you own.</p>")

        drift_html = (f"<p style='margin:6px 0'>{esc(facts.drift_nudge)}</p>"
                      if facts.drift_nudge else "")
        spotlight_html = "".join(
            f"<p style='margin:4px 0'><b>{esc(s.name)}</b> - "
            f"{esc(s.line)}</p>" for s in prose.spotlight)
        later_html = "".join(
            f"<li style='margin:2px 0'>{esc(w)}</li>"
            for w in facts.later_today)
        term, definition = facts.jargon

        def section(title: str, body: str) -> str:
            if not body:
                return ""
            return (f"<h2 style='font-size:15px;margin:18px 0 6px'>"
                    f"{esc(title)}</h2>{body}")

        return f"""<!DOCTYPE html>
<html><body style="margin:0;padding:0;background:#f6f6f4">
<div style="max-width:560px;margin:0 auto;padding:20px 16px;
     font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;
     color:#1a1a1a;font-size:14px;line-height:1.5">
  <p style="font-size:12px;color:#777;margin:0 0 4px">
    Alpha Council morning brief - {esc(facts.session_date)} - 8:45 AM ET</p>
  <table role="presentation" style="width:100%;background:#fff;
      border:1px solid #e3e3e0;border-radius:8px"><tr>{pulse_cells}</tr></table>
  <p style="margin:10px 0 0">{esc(prose.vibe)}</p>
  {section("Your account (paper)", account_rows or
           "<p style='margin:4px 0'>No open positions to preview.</p>")}
  {section("Earnings ahead", earnings_html)}
  {section("Your holdings in the news", news_html)}
  {section("Mix check",
           f"<p style='margin:4px 0'>{esc(prose.mix_check)}</p>" + drift_html)}
  {section("The main event: " + prose.main_event_title,
           f"<p style='margin:4px 0'>{esc(prose.main_event_body)}</p>")}
  {section("Companies in the spotlight", spotlight_html)}
  {section("Later today / this week",
           f"<ul style='margin:4px 0;padding-left:18px'>{later_html}</ul>"
           if later_html else "")}
  <div style="margin-top:18px;padding:10px 12px;background:#fff;
       border:1px solid #e3e3e0;border-radius:8px">
    <b>Jargon buster - {esc(term)}:</b> {esc(definition)}</div>
  <p style="font-size:11px;color:#999;margin-top:16px">
    Automated from Alpha Council's 8:45 premarket brief. Paper-trading
    account. Educational context, not investment advice.</p>
</div></body></html>"""

    # ---- delivery --------------------------------------------------------

    def write_copy(self, session_date: str, html: str) -> Path:
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        path = self.reports_dir / f"MORNING_BRIEF_{session_date}.html"
        path.write_text(html, encoding="utf-8")
        return path

    def _send_smtp(self, subject: str, text: str, html: str) -> None:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = self.settings.smtp_user
        msg["To"] = self.settings.morning_email_to
        msg.set_content(text)
        msg.add_alternative(html, subtype="html")
        host = self.settings.smtp_host
        port = int(self.settings.smtp_port)
        with smtplib.SMTP(host, port, timeout=30) as server:
            server.starttls()
            server.login(self.settings.smtp_user,
                         self.settings.smtp_password.get_secret_value())
            server.send_message(msg)

    def _toast(self, subject: str, path: str) -> None:
        """Best-effort Windows toast. Never allowed to matter."""
        script = (
            "[Windows.UI.Notifications.ToastNotificationManager, "
            "Windows.UI.Notifications, ContentType = WindowsRuntime] "
            "| Out-Null; "
            "$t=[Windows.UI.Notifications.ToastTemplateType]::ToastText02; "
            "$x=[Windows.UI.Notifications.ToastNotificationManager]::"
            "GetTemplateContent($t); "
            "$s=$x.GetElementsByTagName('text'); "
            "$s.Item(0).AppendChild($x.CreateTextNode('Alpha Council')) "
            "| Out-Null; "
            "$s.Item(1).AppendChild($x.CreateTextNode($env:AC_TOAST_MSG)) "
            "| Out-Null; "
            "$n=[Windows.UI.Notifications.ToastNotification]::new($x); "
            "[Windows.UI.Notifications.ToastNotificationManager]::"
            "CreateToastNotifier('Alpha Council').Show($n)")
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 script],
                env={**os.environ, "AC_TOAST_MSG": subject[:140]},
                capture_output=True, timeout=20, check=False)
        except Exception:  # noqa: BLE001 - cosmetic only
            pass
