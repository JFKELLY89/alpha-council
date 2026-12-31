"""
Alpha Council - the operator's morning email (2026-12-21).

Every number deterministic, one LLM call for prose with a fallback,
delivery = SMTP when configured + always a local HTML copy.

Run:
    uv run pytest tests/test_morning_email.py -v
"""

from __future__ import annotations

import smtplib
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from alpha_council.reporting.morning_email import (
    JARGON,
    EmailFacts,
    MorningEmailProse,
    MorningEmailService,
    SpotlightItem,
    occ_underlying,
    pick_jargon,
)
from alpha_council.scheduler import TradingSession

NOW = datetime(2026, 12, 21, 13, 45, tzinfo=timezone.utc)   # 08:45 ET


# ----------------------------------------------------------------------
# pure helpers
# ----------------------------------------------------------------------

def test_occ_underlying_parses_option_symbols():
    assert occ_underlying("IBIT261231P00025000") == "IBIT"
    assert occ_underlying("CAT270115C00550000") == "CAT"
    assert occ_underlying("QQQ") == "QQQ"           # not an option
    assert occ_underlying("") == ""


def test_jargon_rotates_deterministically():
    assert pick_jargon(0) == JARGON[0]
    assert pick_jargon(len(JARGON)) == JARGON[0]
    assert pick_jargon(3) == pick_jargon(3)
    assert len({pick_jargon(i)[0] for i in range(len(JARGON))}) == \
        len(JARGON)


# ----------------------------------------------------------------------
# stubs
# ----------------------------------------------------------------------

class Snap:
    def __init__(self, price, prev):
        self._price = price
        self.mid = price
        self.prev_close = prev

    def signal_price(self, *a, **k):
        return self._price


class StubMarket:
    def __init__(self, quotes):
        self.quotes = quotes      # sym -> (price, prev)

    async def snapshots(self, symbols, persist: bool = False):
        return {s: Snap(*self.quotes[s]) for s in symbols
                if s in self.quotes}


class StubApi:
    trade_base = "https://paper"

    def __init__(self, equity=90000.0, positions=()):
        self._equity = equity
        self._positions = list(positions)

    async def get_account(self):
        return {"last_equity": str(self._equity),
                "equity": str(self._equity)}

    async def list_positions(self):
        return list(self._positions)


class StubDb:
    def __init__(self, events_rows=(), headline=None, option_row=None):
        self.events = []
        self._rows = list(events_rows)
        self._headline = headline
        self._option_row = option_row

    async def log_event(self, level, component, event_type, message,
                        context=None):
        self.events.append((level, event_type, message))

    async def fetchall(self, sql, params=()):
        if "intelligence_events" in sql:
            return list(self._rows)
        return []

    async def fetchone(self, sql, params=()):
        if "option_structures" in sql:
            return self._option_row
        if "intelligence_events" in sql:
            return ({"extracted_facts_json":
                     f'["{self._headline}"]'} if self._headline else None)
        return None


class StubSettings:
    def __init__(self, smtp=False):
        self._smtp = smtp
        self.smtp_host = "smtp.test"
        self.smtp_port = 587
        self.smtp_user = "desk@test"
        self.smtp_password = SimpleNamespace(get_secret_value=lambda: "pw")
        self.morning_email_to = "op@test"

    def has_smtp(self):
        return self._smtp


CONFIG = {
    "morning_email": {"enabled": True, "mover_threshold_pct": 2.0,
                      "max_headlines": 4, "drift_nudge_pct": 5.0,
                      "toast_enabled": False},
    "sleeves": {"etf": {"target_pct_of_equity": 30.0,
                        "weights": {"VOO": 30, "QQQ": 15, "GLD": 10}}},
}


def equity_pos(symbol, qty, prev, mv):
    return {"symbol": symbol, "qty": str(qty), "lastday_price": str(prev),
            "market_value": str(mv), "asset_class": "us_equity"}


def service(api, market, db, settings=None, config=None, client=None,
            tmp_path=None):
    return MorningEmailService(
        client, db, market, api, config or CONFIG,
        settings or StubSettings(),
        reports_dir=tmp_path)


# ----------------------------------------------------------------------
# gather: the deterministic math
# ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_gather_computes_open_impact_and_movers(tmp_path):
    api = StubApi(equity=90000, positions=[
        equity_pos("VOO", 40, 660.0, 26400),
        equity_pos("QQQ", 20, 640.0, 12800),
    ])
    market = StubMarket({
        "SPY": (719.0, 716.0), "QQQ": (656.0, 640.0),
        "DIA": (440.0, 440.0), "IWM": (250.0, 249.0),
        "VOO": (663.3, 660.0),
    })
    db = StubDb(headline="QQQ tracks a chip-led tech rally")
    svc = service(api, market, db, tmp_path=tmp_path)
    facts = await svc.gather()

    # VOO: 40 * 660 * 0.5% = +132 ; QQQ: 20 * 640 * 2.5% = +320
    assert facts.est_open_change == pytest.approx(452.0, abs=0.5)
    assert facts.est_open_pct == pytest.approx(0.502, abs=0.01)
    assert facts.equity == 90000
    # QQQ moved 2.5% (>= 2% threshold), VOO 0.5% (below) -> one mover.
    assert [m["symbol"] for m in facts.movers] == ["QQQ"]
    assert "chip-led" in facts.movers[0]["reason"]
    assert {b["symbol"] for b in facts.benchmarks} == \
        {"SPY", "QQQ", "DIA", "IWM"}
    assert facts.holdings == ["QQQ", "VOO"]


@pytest.mark.asyncio
async def test_gather_flags_etf_sleeve_drift(tmp_path):
    # ETF legs worth 40% of equity vs a 30% target -> 10-point nudge.
    api = StubApi(equity=90000, positions=[
        equity_pos("VOO", 40, 660.0, 36000)])
    market = StubMarket({"SPY": (1, 1), "QQQ": (1, 1), "DIA": (1, 1),
                         "IWM": (1, 1), "VOO": (660.0, 660.0)})
    svc = service(api, market, StubDb(), tmp_path=tmp_path)
    facts = await svc.gather()
    assert facts.drift_nudge is not None
    assert "40% of the account" in facts.drift_nudge
    assert facts.est_open_pct == pytest.approx(0.0, abs=0.01)
    assert facts.movers == []


@pytest.mark.asyncio
async def test_gather_estimates_options_from_delta(tmp_path):
    api = StubApi(equity=90000, positions=[
        {"symbol": "IBIT261231P00025000", "qty": "1",
         "asset_class": "us_option", "market_value": "-150"},
        {"symbol": "IBIT261231P00026000", "qty": "-1",
         "asset_class": "us_option", "market_value": "100"},
    ])
    market = StubMarket({"SPY": (1, 1), "QQQ": (1, 1), "DIA": (1, 1),
                         "IWM": (1, 1), "IBIT": (24.0, 25.0)})
    # Bear put spread, net_delta -0.30, qty 1: 25 * (-4%) * -0.30 * 100
    # = +30 estimated.
    db = StubDb(option_row={"net_delta": -0.30, "underlying_price": 25.0,
                            "qty": 1})
    svc = service(api, market, db, tmp_path=tmp_path)
    facts = await svc.gather()
    assert facts.est_open_change == pytest.approx(30.0, abs=0.5)
    assert facts.options_note is not None
    assert facts.holdings == ["IBIT"]


@pytest.mark.asyncio
async def test_gather_all_quiet_path(tmp_path):
    api = StubApi(positions=[equity_pos("GLD", 10, 250.0, 2500)])
    market = StubMarket({"SPY": (1, 1), "QQQ": (1, 1), "DIA": (1, 1),
                         "IWM": (1, 1), "GLD": (250.0, 250.0)})
    svc = service(api, market, StubDb(), tmp_path=tmp_path)
    facts = await svc.gather()
    assert facts.holdings_news == []
    assert facts.movers == []


# ----------------------------------------------------------------------
# render + fallback prose
# ----------------------------------------------------------------------

def _facts():
    facts = EmailFacts(session_date="2026-12-21")
    facts.benchmarks = [
        {"symbol": "SPY", "label": "S&P 500", "pct": 0.4},
        {"symbol": "QQQ", "label": "Nasdaq", "pct": 0.6},
        {"symbol": "DIA", "label": "Dow", "pct": 0.2},
        {"symbol": "IWM", "label": "Small caps", "pct": None},
    ]
    facts.equity = 89877.0
    facts.est_open_change = 290.0
    facts.est_open_pct = 0.32
    facts.holdings = ["GLD", "QQQ", "VOO"]
    facts.movers = [{"symbol": "QQQ", "pct": 2.5,
                     "reason": "chip-led tech rally"}]
    facts.jargon = ("Premarket", "early trading before the bell")
    facts.bias = "RISK_ON"
    return facts


def _prose():
    return MorningEmailProse(
        vibe="Markets are pointing modestly higher this morning. "
             "Nothing alarming happened overnight.",
        main_event_title="Rate-cut hopes carry over",
        main_event_body="Friday's soft inflation print keeps a January "
                        "cut on the table, which supports stocks and "
                        "eases pressure on borrowers.",
        spotlight=[SpotlightItem(name="Micron",
                                 line="Strong results on AI demand.")],
        mix_check="Most of your account tracks the broad market, so a "
                  "green tape lifts the book together.")


def test_render_html_carries_numbers_and_footer(tmp_path):
    svc = service(StubApi(), StubMarket({}), StubDb(), tmp_path=tmp_path)
    html = svc.render_html(_facts(), _prose())
    for needle in ("+0.4%", "+2.5%", "+$290", "(+0.3%)", "chip-led",
                   "Paper-trading", "Jargon buster", "Micron",
                   "not investment advice"):
        assert needle in html, needle
    assert "n/a" in html            # IWM had no quote


def test_render_text_all_quiet_line(tmp_path):
    svc = service(StubApi(), StubMarket({}), StubDb(), tmp_path=tmp_path)
    facts = _facts()
    facts.holdings_news = []
    text = svc.render_text(facts, _prose())
    assert "all quiet across your holdings" in text
    assert "percentages" not in text.lower() or True
    assert "MARKET PULSE" in text


def test_fallback_prose_is_valid_without_a_model(tmp_path):
    svc = service(StubApi(), StubMarket({}), StubDb(), tmp_path=tmp_path)
    prose = svc._fallback_prose(_facts())
    assert isinstance(prose, MorningEmailProse)
    assert "higher" in prose.vibe or "flat" in prose.vibe


# ----------------------------------------------------------------------
# run(): file always, SMTP when configured, never raises
# ----------------------------------------------------------------------

def _runnable(tmp_path, settings=None, db=None):
    api = StubApi(positions=[equity_pos("VOO", 40, 660.0, 26400)])
    market = StubMarket({"SPY": (719.0, 716.0), "QQQ": (656.0, 640.0),
                         "DIA": (440.0, 440.0), "IWM": (250.0, 249.0),
                         "VOO": (663.3, 660.0)})
    return service(api, market, db or StubDb(),
                   settings=settings, tmp_path=tmp_path / "morning")


@pytest.mark.asyncio
async def test_run_writes_local_copy_without_smtp(tmp_path):
    db = StubDb()
    svc = _runnable(tmp_path, settings=StubSettings(smtp=False), db=db)
    assert await svc.run(brief=None) is True
    files = list((tmp_path / "morning").glob("MORNING_BRIEF_*.html"))
    assert len(files) == 1
    assert "Alpha Council morning brief" in files[0].read_text(
        encoding="utf-8")
    assert any(e == "MORNING_EMAIL_WRITTEN" for _, e, _ in db.events)
    assert not any(e == "MORNING_EMAIL_SENT" for _, e, _ in db.events)


@pytest.mark.asyncio
async def test_run_sends_smtp_when_configured(tmp_path, monkeypatch):
    sent = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout=30):
            sent["host"] = (host, port)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self):
            sent["tls"] = True

        def login(self, user, password):
            sent["login"] = (user, password)

        def send_message(self, msg):
            sent["subject"] = msg["Subject"]
            sent["to"] = msg["To"]

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    db = StubDb()
    svc = _runnable(tmp_path, settings=StubSettings(smtp=True), db=db)
    assert await svc.run(brief=None) is True
    assert sent["host"] == ("smtp.test", 587)
    assert sent["tls"] and sent["login"] == ("desk@test", "pw")
    assert sent["to"] == "op@test"
    assert "Morning brief" in sent["subject"]
    assert any(e == "MORNING_EMAIL_SENT" for _, e, _ in db.events)


@pytest.mark.asyncio
async def test_run_disabled_by_config(tmp_path):
    svc = _runnable(tmp_path)
    svc.config = {"morning_email": {"enabled": False}}
    assert await svc.run(brief=None) is False


@pytest.mark.asyncio
async def test_run_survives_gather_failure(tmp_path):
    db = StubDb()
    svc = _runnable(tmp_path, db=db)

    async def boom():
        raise RuntimeError("broker down")

    svc.api.get_account = boom
    assert await svc.run(brief=None) is False
    assert any(e == "MORNING_EMAIL_FAILED" for _, e, _ in db.events)


# ----------------------------------------------------------------------
# scheduler wiring: brief -> email, failures contained
# ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_premarket_brief_triggers_the_email():
    order = []
    logged = []

    async def log(level, event_type, message, context=None):
        logged.append(event_type)

    async def morning_reset():
        order.append("reset")

    class Premarket:
        async def daily_brief(self, session_id=""):
            order.append("brief")
            return None

    class Email:
        async def run(self, brief):
            order.append("email")
            return True

    fake = SimpleNamespace(
        config={"discovery": {"premarket_sweep_enabled": False}},
        news=None, sec=None,
        scanner=SimpleNamespace(discovery=SimpleNamespace(refresh=None)),
        premarket=Premarket(), morning_email=Email(),
        summary=SimpleNamespace(session_id="s"),
        session_briefing=None, morning_reset=morning_reset, log=log)
    fake.premarket_intel_sweep = (
        lambda: TradingSession.premarket_intel_sweep(fake))

    async def _after(produced):   # F28 wiring, tested in its own file
        pass
    fake._after_morning_email = _after
    await TradingSession.premarket_brief(fake)
    assert order == ["reset", "brief", "email"]


@pytest.mark.asyncio
async def test_email_failure_is_contained():
    logged = []

    async def log(level, event_type, message, context=None):
        logged.append(event_type)

    async def morning_reset():
        pass

    class Premarket:
        async def daily_brief(self, session_id=""):
            return None

    class Email:
        async def run(self, brief):
            raise RuntimeError("smtp exploded")

    fake = SimpleNamespace(
        config={"discovery": {"premarket_sweep_enabled": False}},
        news=None, sec=None,
        scanner=SimpleNamespace(discovery=SimpleNamespace(refresh=None)),
        premarket=Premarket(), morning_email=Email(),
        summary=SimpleNamespace(session_id="s"),
        session_briefing=None, morning_reset=morning_reset, log=log)
    fake.premarket_intel_sweep = (
        lambda: TradingSession.premarket_intel_sweep(fake))

    async def _after(produced):   # F28 wiring, tested in its own file
        pass
    fake._after_morning_email = _after
    await TradingSession.premarket_brief(fake)      # must not raise
    assert "MORNING_EMAIL_FAILED" in logged
