"""
Alpha Council v2.5 - autonomous entry point.

Constructs every service in dependency order, restores state from the
database, and starts the scheduler.

Startup does four things that matter after a restart:

  PAPER-ONLY ASSERTION runs before anything else touches the network.
  POSITION MONITOR RESTORE rebuilds tracking from the database. A monitor
    that forgets its positions on restart is worse than no monitor: the
    position is live and nothing is watching it.
  BUDGET RELOAD recovers committed spend, so a restart cannot reset the
    $50 cap to zero.
  SCREENER PROBE establishes which optional discovery sources are usable
    this session. A 403 disables that source and nothing else.

Place at: scripts/run_alpha_council.py

Usage:
    # every stage runs, nothing is ever submitted
    uv run python scripts/run_alpha_council.py --dry-run

    # first supervised session, hard ceiling of one trade
    uv run python scripts/run_alpha_council.py --max-trades 1

    # run one scan immediately and exit, no scheduler
    uv run python scripts/run_alpha_council.py --scan-now --dry-run

    # fully autonomous
    uv run python scripts/run_alpha_council.py
"""

from __future__ import annotations

import argparse
import asyncio
import os
import signal
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from alpha_council.agents.alpha_evolution import AlphaEvolutionAgent  # noqa: E402
from alpha_council.agents.budget import BudgetManager, unpriced_models  # noqa: E402
from alpha_council.agents.council import Council  # noqa: E402
from alpha_council.agents.llm import AnthropicClient, OpenAIClient  # noqa: E402
from alpha_council.agents.premarket import PreMarketStrategist  # noqa: E402
from alpha_council.reporting.morning_email import (  # noqa: E402
    MorningEmailService,
)
from alpha_council.alpaca.market_data import MarketDataService  # noqa: E402
from alpha_council.alpaca.mcp_client import AlpacaMCPClient, ControlPlane  # noqa: E402
from alpha_council.alpaca.rest_client import AlpacaRestClient  # noqa: E402
from alpha_council.alpaca.screeners import AssetCatalog, ScreenerService  # noqa: E402
from alpha_council.db.config_store import ensure_config_version  # noqa: E402
from alpha_council.db.engine import Database  # noqa: E402
from alpha_council.evolution.champion import ChampionRegistry  # noqa: E402
from alpha_council.evolution.lessons import LessonGenerator  # noqa: E402
from alpha_council.evolution.payoffs import PayoffEngine  # noqa: E402
from alpha_council.evolution.scenarios import ScenarioGenerator  # noqa: E402
from alpha_council.evolution.service import EvolutionService  # noqa: E402
from alpha_council.evolution.shadow_runner import ShadowRunner  # noqa: E402
from alpha_council.execution.order_manager import OrderManager  # noqa: E402
from alpha_council.execution.position_monitor import PositionMonitor  # noqa: E402
from alpha_council.execution.presubmit import PreSubmitRefresher  # noqa: E402
from alpha_council.intelligence.earnings import EarningsCalendar  # noqa: E402
from alpha_council.intelligence.news import NewsIntelligence  # noqa: E402
from alpha_council.intelligence.sec import SECIntelligence  # noqa: E402
from alpha_council.intelligence.validation import (  # noqa: E402
    TickerNameValidator,
)
from alpha_council.intelligence.vendors import build_vendors  # noqa: E402
from alpha_council.journal.abstention_shadow import (  # noqa: E402
    AbstentionShadowBook,
)
from alpha_council.journal.marks import LiveMarkSource  # noqa: E402
from alpha_council.journal.shadow_book import (  # noqa: E402
    RejectedShadowBook,
    ShadowBook,
)
from alpha_council.journal.trade_journal import TradeJournal  # noqa: E402
from alpha_council.models.enums import MarkMethod  # noqa: E402
from alpha_council.options_engine.chain import ChainService  # noqa: E402
from alpha_council.orchestrator import Orchestrator, TierManager  # noqa: E402
from alpha_council.audit import rhetoric  # noqa: E402
from alpha_council.quant.discovery import DiscoveryService, UniverseManager  # noqa: E402
from alpha_council.quant.priors import PriorsService  # noqa: E402
from alpha_council.quant.scanner import FunnelScanner  # noqa: E402
from alpha_council.sleeves import SleeveManager  # noqa: E402
from alpha_council.risk.constitution import RiskConstitution, load_blackouts  # noqa: E402
from alpha_council.scheduler import (  # noqa: E402
    MISFIRE_GRACE,
    SchedulerConfig,
    TradingSession,
    build_scheduler,
)
from alpha_council.liveness import (  # noqa: E402
    PulseConfig,
    SchedulerPulse,
    make_missed_listener,
)
from apscheduler.events import EVENT_JOB_MISSED  # noqa: E402
from alpha_council.settings import get_settings, load_yaml  # noqa: E402
from alpha_council.utils.time import (  # noqa: E402
    et_now,
    is_trading_day,
    competition_flatten_at,
    sessions_remaining,
    utc_now,
)


def say(msg: str = "") -> None:
    print(msg, flush=True)


def rule(title: str) -> None:
    say("")
    say("=" * 74)
    say(title)
    say("=" * 74)


STARTUP_WATCHDOG_MINUTES = 10.0


def arm_startup_watchdog(minutes: float = STARTUP_WATCHDOG_MINUTES,
                         _exit=os._exit) -> threading.Timer:
    """F14 (2026-11-21): a launch that never reaches SESSION_STARTED is a
    zombie - alive enough to satisfy the launcher's duplicate guard, dead
    enough to do nothing, invisible until an operator looks (11-17: four
    days). A daemon-thread timer cannot be blocked by a wedged event loop;
    it hard-exits so the next scheduled launch finds a dead process and
    starts fresh. Cancelled the moment SESSION_STARTED is logged.
    """
    def _fire() -> None:
        print(f"STARTUP_TIMEOUT: SESSION_STARTED not reached within "
              f"{minutes:.0f} minutes; exiting so the launcher can retry",
              file=sys.stderr, flush=True)
        _exit(1)

    timer = threading.Timer(minutes * 60.0, _fire)
    timer.daemon = True
    timer.start()
    return timer


async def run(args: argparse.Namespace) -> int:
    settings = get_settings()
    settings.assert_paper_only()          # before anything touches the network
    watchdog = arm_startup_watchdog()

    scoring = load_yaml("scoring")
    risk_cfg = load_yaml("risk_constitution")
    if args.no_flatten:
        # Runtime override only: the committed Risk Constitution keeps its
        # competition anchor; this process never force-closes at 15:45.
        risk_cfg.setdefault("hard", {})["competition_flatten_at"] = None
    universe_cfg = load_yaml("universe")
    calendar = load_yaml("event_calendar")
    config_version = scoring.get("config_version", settings.config_version)

    rule("ALPHA COUNCIL - AUTONOMOUS SESSION")
    say(f"  started      : {et_now():%Y-%m-%d %H:%M:%S} ET")
    say(f"  trading day  : {is_trading_day(et_now().date())}")
    say(f"  sessions left: {sessions_remaining()}")
    say(f"  config       : {config_version}")
    say(f"  mode         : {'DRY RUN — nothing will be submitted' if args.dry_run else 'LIVE PAPER TRADING'}")
    if args.max_trades is not None:
        say(f"  trade ceiling: {args.max_trades}")
    flatten_at = competition_flatten_at(risk_cfg)
    say("  flatten      : "
        + ("disabled - positions carry overnight" if flatten_at is None
           else f"{flatten_at:%Y-%m-%d %H:%M} ET (only on that date)"))

    if not (settings.has_openai() and settings.has_anthropic()):
        say("  Missing an API key. The council cannot run.")
        return 1

    async with Database(settings.database_path) as db, \
            AlpacaRestClient(settings, scoring) as api:

        # Idempotent schema application at every boot (effectiveness batch,
        # 2026-12-11): the DDL is all IF NOT EXISTS, so a pre-existing
        # database gains any newly shipped table (analyst_prediction_scores
        # was the first to need it) and an up-to-date one is untouched.
        # Nothing else in startup created core tables on an existing DB.
        await db.apply_schema()

        await ensure_config_version(db, config_version, scoring, risk_cfg,
                                    tier=1, note="autonomous session")

        identity = await api.assert_account_identity(
            settings.alpaca_expected_account_last4)

        # ---- data plane ---------------------------------------------
        rule("1. SERVICES")
        print(f"  account identity : {identity}")

        # F20 (2026-12-11): broker exchange calendar - early closes and
        # holidays beyond the hardcoded 2026 sets. Session logic (is_rth,
        # cutoffs, close-confirmed rules, TIME clocks) consults it. A
        # failed fetch degrades to the static sets, loudly.
        from datetime import time as _time

        from alpha_council.utils.time import set_market_calendar
        try:
            cal_days, cal_span = await api.market_calendar()
            cal_count = set_market_calendar(cal_days, cal_span)
            upcoming_early = sorted(
                d for d, (_o, c) in cal_days.items()
                if c != _time(16, 0) and d >= et_now().date())
            say(f"  market calendar  : {cal_count} sessions "
                f"({cal_span[0]}..{cal_span[1]}); next early close: "
                f"{upcoming_early[0] if upcoming_early else 'none in range'}")
            await db.log_event(
                "INFO", "run_alpha_council", "CALENDAR_LOADED",
                f"{cal_count} sessions {cal_span[0]}..{cal_span[1]}",
                {"early_closes": [str(d) for d in upcoming_early]})
        except Exception as exc:  # noqa: BLE001 - degrade to static sets
            say(f"  market calendar  : UNAVAILABLE ({str(exc)[:80]}); "
                "static 2026 sets in effect")
            await db.log_event("WARN", "run_alpha_council",
                               "CALENDAR_FALLBACK", str(exc)[:200])
        market = MarketDataService(api, db)
        catalog = AssetCatalog(api)
        screeners = ScreenerService(api, db)

        mcp = AlpacaMCPClient(settings, db)
        mcp_ok = await mcp.connect()
        control = ControlPlane(mcp, api, db)
        if mcp_ok:
            say(f"  MCP control plane: connected, "
                f"{len(mcp.resolved)}/{len(mcp.tools)} tools resolved")
        else:
            say(f"  MCP control plane: UNAVAILABLE - {mcp.start_error}")
            say("  WARNING: running on REST only. The hackathon requires "
                "Alpaca's MCP server or CLI.")

        loaded = await catalog.load()
        say(f"  asset catalog    : {loaded:,} assets, "
            f"{catalog.options_enabled_count:,} optionable")
        if catalog.options_detection_failed:
            say("  NOTE: options eligibility field not recognized; "
                "deferring to the contracts endpoint")

        core = [s for s in universe_cfg.get("core_symbols", [])
                if s not in {e["symbol"] for e in
                             universe_cfg.get("exclusions", [])}]
        disc_cfg = scoring.get("discovery", {})
        universe = UniverseManager(
            core, cap=int(disc_cfg.get("max_dynamic_symbols", 250)),
            ttl_minutes=int(disc_cfg.get("dynamic_ttl_minutes", 90)),
            exclusions={e["symbol"] for e in universe_cfg.get("exclusions", [])},
            name_lookup=lambda s: (catalog.get(s).name if catalog.get(s) else ""))
        discovery = DiscoveryService(market, catalog, screeners, universe,
                                     db, scoring)
        options_cfg = scoring.get("options", {})
        chains = ChainService(api, market,
                              int(options_cfg.get("chain_cache_seconds", 60)))
        scanner = FunnelScanner(discovery, chains, db, scoring)
        say(f"  core universe    : {len(core)} symbols")

        # Market-implied priors (hackathon review idea #5): chain-implied
        # expected move + P(up) for the ETF cohort, Brier-scored nightly.
        # ensure_schema() upgrades a pre-existing database in place.
        priors = PriorsService(api, market, db, scoring)
        await priors.ensure_schema()
        if priors.enabled and priors.cohort:
            say(f"  chain priors     : {len(priors.cohort)} ETF cohort "
                f"({', '.join(priors.cohort)}), horizon "
                f"{priors.horizon_days}d, review {priors.review_date}")
        else:
            say("  chain priors     : disabled")

        # ---- agents --------------------------------------------------
        budget = BudgetManager(db, scoring)
        await budget.load()
        missing_prices = unpriced_models(scoring)
        if missing_prices:
            say("  WARNING: models with NO price entry (billed at the "
                "worst-case rate until fixed):")
            for entry in missing_prices:
                say(f"    - {entry}")
        openai_client = OpenAIClient(
            db, budget, scoring, settings.openai_api_key.get_secret_value())
        anthropic_client = AnthropicClient(
            db, budget, scoring,
            settings.anthropic_api_key.get_secret_value())
        # The ScenarioGenerator was built and tested but never passed here,
        # so the autonomous council ran without scenario payoff tables and
        # the PM abstained every time on "no defensible invalidation
        # level" - the exact objection scenarios exist to answer. Found
        # live 2026-09-02 after three identical abstains in one scan.
        scenario_generator = ScenarioGenerator(
            openai_client, PayoffEngine(db), db, scoring)
        council = Council(openai_client, anthropic_client, scoring,
                          scenarios=scenario_generator)
        say(f"  budget           : {budget.summary()}")
        say("  scenario gen     : wired (payoff tables reach PM and Red Team)")

        # ---- risk, execution, journal ---------------------------------
        constitution = RiskConstitution(risk_cfg, scoring,
                                        load_blackouts(calendar))
        blackouts = len(load_blackouts(calendar))
        say(f"  blackout windows : {blackouts}")
        if blackouts == 0:
            say("  WARNING: no blackout windows configured. Verify earnings "
                "dates in config/event_calendar.yaml.")

        orders = OrderManager(api, db)
        journal = TradeJournal(db)
        marks = LiveMarkSource(
            api, market,
            fresh_quote_seconds=float(options_cfg.get("fresh_quote_seconds", 60)),
            max_quote_lag_seconds=float(
                options_cfg.get("max_quote_lag_seconds", 1200)),
            max_underlying_drift_pct=float(
                options_cfg.get("max_underlying_drift_pct", 0.010)))
        shadows = ShadowBook(db, marks, MarkMethod.ADJUSTED_MID)
        rejected_shadows = RejectedShadowBook(db, marks,
                                              MarkMethod.ADJUSTED_MID)

        # 2026-12-28 batch (operator-approved): dated catalysts in, every
        # abstention measured. Both are supply/measurement - no gate, no
        # floor, no sizing changes anywhere in this batch.
        earnings = None
        if settings.has_finnhub() and bool(
                scoring.get("earnings_calendar", {}).get("enabled", True)):
            earnings = EarningsCalendar(
                settings.finnhub_api_key.get_secret_value(), db, scoring)
            say("  earnings calendar: Finnhub lane active - councils now "
                "see CONFIRMED dated catalysts")
        abstention_shadows = None
        if bool(scoring.get("abstention_shadow", {}).get("enabled", True)):
            async def _daily_closes(symbols, start, end):
                return await api.get_stock_bars(symbols, "1Day", start, end)
            abstention_shadows = AbstentionShadowBook(
                db, _daily_closes, scoring.get("abstention_shadow", {}))
            say("  abstention shadows: every PM abstention is now marked "
                "at day 5 and day 10")
        # The monitor gets the mark source (closes priced off CURRENT
        # quotes, advisory triggers live) and the shadow book (variants
        # freeze at the actual exit when the real position closes).
        monitor = PositionMonitor(db, market, orders, journal, scoring,
                                  risk_cfg, marks=marks, shadows=shadows)

        # F23a (2026-12-14): vendor stories must reference the company
        # they are tagged with, or the tag never becomes an event.
        validator = None
        if scoring.get("discovery", {}).get("ticker_validation_enabled",
                                            True):
            validator = TickerNameValidator(db, settings.sec_user_agent)
            say("  ticker validation: enabled (vendor story must reference "
                "the tagged company)")
        # C (2026-12-18): independent news vendors into the same pipeline.
        # A provider without a key in .env is reported once and skipped;
        # the desk runs unchanged until the key appears.
        vendors, vendors_missing = build_vendors(settings, scoring)
        if vendors or vendors_missing:
            active = ", ".join(v.source_id for v in vendors) or "none"
            parked = (f" (no key: {', '.join(vendors_missing)})"
                      if vendors_missing else "")
            say(f"  vendor news      : {active}{parked}")
            await db.log_event(
                "INFO", "news", "VENDOR_NEWS_STATUS",
                f"{len(vendors)} vendor(s) active: {active}{parked}",
                {"active": [v.source_id for v in vendors],
                 "missing_key": vendors_missing})
        news = NewsIntelligence(api, db, scoring, validator=validator,
                                vendors=vendors)
        sec_cfg = scoring.get("sec", {})
        sec = None
        if sec_cfg.get("enabled", True):
            sec = SECIntelligence(
                db, scoring, settings.sec_user_agent,
                max_symbols_per_cycle=int(
                    sec_cfg.get("max_symbols_per_cycle", 40)),
                cooldown_seconds=float(sec_cfg.get("cooldown_seconds", 600)))
            sec_global_on = scoring.get("discovery", {}).get(
                "sec_global_injection_enabled", False)
            say("  sec collector    : enabled (EDGAR active-universe polling"
                + (", global filing discovery ON" if sec_global_on else "")
                + ")")

        # Capital sleeves (2026-10-30): 30% ETF beta, 30% council-driven
        # stock sleeve, options desk unchanged against its own NAV.
        sleeves = SleeveManager(orders, market, db, scoring,
                                council=council, journal=journal,
                                risk_cfg=risk_cfg)
        await sleeves.ensure_schema()
        await rhetoric.ensure_schema(db)
        if sleeves.enabled:
            stock_open = await sleeves.restore()
            say(f"  sleeves          : ETF "
                f"{'on' if sleeves.etf.enabled else 'off'} "
                f"({sleeves.etf.target_pct:.0f}% across "
                f"{len(sleeves.etf.symbols)} ETFs), STOCK "
                f"{'on' if sleeves.stock.enabled else 'off'} "
                f"({sleeves.stock.target_pct:.0f}%, "
                f"{stock_open} open position(s) restored)")
            acct = await sleeves.accounting()
            say(f"  sleeve NAV       : MV ${acct.sleeve_market_value:,.2f}, "
                f"invested ${acct.net_invested:,.2f}, "
                f"P&L ${acct.sleeve_pnl_total:,.2f} "
                "(options desk sizes against account equity minus this P&L)")
        else:
            say("  sleeves          : disabled")

        presubmit = PreSubmitRefresher(api, market, scoring)
        tiers = TierManager(scoring, config_version)
        tiers.start_session()
        orchestrator = Orchestrator(db, council, constitution, orders,
                                    journal, shadows, monitor, tiers,
                                    scoring, universe_cfg,
                                    presubmit=presubmit)

        # ---- alpha evolution (v2.5: advisory + shadow only) -----------
        evo_cfg = scoring.get("alpha_evolution", {})
        registry = ChampionRegistry(db, evo_cfg)
        champion_id = await registry.ensure_champion(config_version, scoring)
        say(f"  champion         : {champion_id}")

        premarket = PreMarketStrategist(
            openai_client, db, market, scoring,
            blackouts=load_blackouts(calendar), champion_id=champion_id)

        # Morning email (2026-12-21): the brief, translated for the
        # operator's inbox. SMTP creds live in .env; without them the
        # HTML copy still lands in reports\morning.
        morning_email = None
        if scoring.get("morning_email", {}).get("enabled", True):
            morning_email = MorningEmailService(
                openai_client, db, market, api, scoring, settings)
            smtp_state = ("SMTP configured" if settings.has_smtp()
                          else "no SMTP creds - local HTML copy only")
            say(f"  morning email    : enabled ({smtp_state})")
            await db.log_event(
                "INFO", "reporting", "MORNING_EMAIL_STATUS",
                f"enabled; {smtp_state}; fires with the 08:45 brief")

        evolution = None
        if evo_cfg.get("enabled", True):
            evolution = EvolutionService(
                db, registry,
                lessons=LessonGenerator(openai_client, db, scoring),
                agent=AlphaEvolutionAgent(openai_client, db, registry,
                                          scoring),
                shadow=ShadowRunner(db), config=scoring)
            challenger = await registry.active_challenger()
            say(f"  evolution        : enabled; challenger "
                f"{'active: ' + challenger['strategy_id'] if challenger else 'none'}")

        # ---- restore --------------------------------------------------
        rule("2. RESTORE")
        restored = await monitor.restore()
        say(f"  positions tracked: {restored}")
        if restored:
            for position in monitor.tracked:
                say(f"    {position.symbol} x{position.qty} @ "
                    f"{position.entry_debit:.2f}, {position.dte(utc_now())} DTE")

        shadow_variants = await shadows.restore()
        say(f"  shadow variants  : {shadow_variants} restored")

        performance = await journal.performance()
        say(f"  closed trades    : {performance['closed_trades']}")
        say(f"  realized P&L     : ${performance['total_pnl']:,.2f}")

        # ---- session --------------------------------------------------
        session = TradingSession(
            db=db, scanner=scanner, orchestrator=orchestrator, tiers=tiers,
            monitor=monitor, shadows=shadows, journal=journal, orders=orders,
            market=market, screeners=screeners, budget=budget,
            control=control,
            config=scoring, risk_config=risk_cfg,
            universe_config=universe_cfg, news=news, sec=sec,
            rejected_shadows=rejected_shadows,
            earnings=earnings, abstention_shadows=abstention_shadows,
            evolution=evolution, premarket=premarket, priors=priors,
            sleeves=sleeves, morning_email=morning_email,
            max_trades=args.max_trades, dry_run=args.dry_run)

        # F25: if the launcher replaced a wedged desk, surface its note
        # in the DB where reviews will see it, not just in task output.
        crumb = Path("data/guard_replaced.txt")
        if crumb.exists():
            try:
                note = crumb.read_text(encoding="utf-8").strip()
                await db.log_event(
                    "WARN", "run_alpha_council", "GUARD_REPLACED",
                    f"launcher replaced a wedged desk: {note}"[:400], None)
                crumb.unlink()
            except OSError:
                pass

        await db.log_event(
            "INFO", "run_alpha_council", "SESSION_STARTED",
            f"dry_run={args.dry_run} max_trades={args.max_trades}",
            {"config_version": config_version, "tier": tiers.tier,
             "restored_positions": restored})
        watchdog.cancel()

        # ---- one-shot mode --------------------------------------------
        if args.scan_now:
            rule("3. SINGLE SCAN")
            await session.refresh_discovery()
            await session.full_scan()
            rule("RESULT")
            for line, value in session.summary.report().items():
                say(f"  {line:<22}: {value}")
            # The MCP stdio subprocess keeps the event loop alive; without
            # this the process hangs after the scan completes.
            say(f"  mcp transport         : {control.summary()}")
            await mcp.close()
            if sec is not None:
                await sec.close()
            return 0

        # ---- scheduled mode -------------------------------------------
        rule("3. SCHEDULER")
        sched_cfg = SchedulerConfig.from_config(scoring, risk_cfg)
        scheduler = build_scheduler(session, sched_cfg)
        scheduler.start()

        for job in sorted(scheduler.get_jobs(), key=lambda j: j.id):
            say(f"  {job.id:<22} next {job.next_run_time}")

        # F25: the pulse - a beacon the launcher guard can trust, thaw
        # detection for Modern Standby freezes, and catch-up of the jobs
        # the misfire policy skips at wake. JOB_MISSED goes to the DB so
        # the next silent week needs no stderr autopsy.
        pulse: SchedulerPulse | None = None
        pulse_task: asyncio.Task[None] | None = None
        pulse_cfg = PulseConfig.from_config(scoring)
        if pulse_cfg.enabled:
            pulse = SchedulerPulse(session, db, sched_cfg, pulse_cfg)
            pulse_task = asyncio.create_task(pulse.run(),
                                             name="scheduler_pulse")
            scheduler.add_listener(
                make_missed_listener(db, asyncio.get_running_loop(),
                                     MISFIRE_GRACE),
                EVENT_JOB_MISSED)
        pulse_status = (
            f"beacon {pulse_cfg.beacon_path} every "
            f"{pulse_cfg.tick_seconds}s; thaw catch-up armed "
            f"(gap > {pulse_cfg.wake_gap_seconds}s)"
            if pulse_cfg.enabled else "disabled")
        say(f"  pulse: {pulse_status}")
        await db.log_event("INFO", "run_alpha_council",
                           "SCHEDULER_PULSE_STATUS", pulse_status, None)

        say("")
        say("  Running. Ctrl-C to stop.")
        say("  Dashboard: uv run streamlit run dashboard/app.py")

        stop = asyncio.Event()

        def request_stop(*_: object) -> None:
            say("")
            say("  Shutdown requested...")
            stop.set()

        try:
            asyncio.get_running_loop().add_signal_handler(
                signal.SIGINT, request_stop)
        except NotImplementedError:
            # Windows: fall back to KeyboardInterrupt below.
            pass

        try:
            await stop.wait()
        except (KeyboardInterrupt, asyncio.CancelledError):
            pass
        finally:
            rule("SHUTDOWN")
            scheduler.shutdown(wait=False)
            if pulse is not None:
                pulse.stop()
            if pulse_task is not None:
                pulse_task.cancel()

            # Never leave a working order behind on shutdown.
            try:
                working = await orders.working_orders()
                if working:
                    say(f"  cancelling {len(working)} working order(s)")
                    for order in working:
                        await orders.cancel(order.get("id", ""))
            except Exception as exc:  # noqa: BLE001
                say(f"  could not cancel working orders: {exc}")

            report = session.summary.report()
            for line, value in report.items():
                say(f"  {line:<22}: {value}")
            say(f"  budget               : {budget.summary()}")
            say(f"  mcp transport        : {control.summary()}")
            await mcp.close()
            if sec is not None:
                await sec.close()

            await db.log_event("INFO", "run_alpha_council", "SESSION_ENDED",
                               "clean shutdown", {"report": report})
            if monitor.tracked:
                say("")
                say(f"  {len(monitor.tracked)} position(s) remain OPEN. "
                    "Restart to resume monitoring, or close manually.")

    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true",
                    help="run every stage but never submit an order")
    ap.add_argument("--max-trades", type=int, default=None,
                    help="hard ceiling on entries this session")
    ap.add_argument("--scan-now", action="store_true",
                    help="run one scan immediately and exit")
    ap.add_argument("--no-flatten", action="store_true",
                    help="never force-close at the competition flatten time; "
                         "positions carry overnight under the normal exit rules")
    try:
        return asyncio.run(run(ap.parse_args()))
    except KeyboardInterrupt:
        say("")
        say("Interrupted.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
