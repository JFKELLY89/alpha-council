"""
Alpha Council - F23a: ticker <-> company-name validation for vendor news.

The Dec-14 F23 investigation found Alpaca's swapped news provider
(single-symbol fiscal.ai items) tagging stories with wrong-company
tickers: "Competition and Markets Authority Fines Marks Electrical" (a
UK appliance retailer) arrived tagged MRK, and every downstream consumer
trusted the tag - the event scorer, the EVENT track, the PM's evidence
block. This module is the guard.

A tagged (symbol, story) pair is accepted when the story text actually
references the company, in any of four ways:

  1. The company's distinctive name appears. Names come from the SEC
     company-tickers map with corporate suffixes stripped
     ("MERCK & CO. INC." -> "merck"); a generic leading word requires
     the second word too ("AMERICAN AIRLINES GROUP" -> "american
     airlines", so an American Express story cannot satisfy AAL).
  2. A cashtag appears: $MRK.
  3. An exchange-qualified tag appears: "NYSE: MRK", "(NASDAQ: MRK)".
  4. A parenthesized tag "(MRK)" appears, or - for tickers of 4+
     letters that are not common English words - the bare uppercase
     ticker as a standalone word.

Pairs with no reference are rejected before an IntelligenceEvent is
born, so a wrong tag can never become catalyst evidence. Symbols the
map cannot resolve FAIL OPEN (allowed, counted in stats): the guard
exists to kill provably wrong tags, never to starve the feed a second
time. SEC EDGAR events are not routed through here - they are keyed by
CIK at the primary source and cannot carry this defect.

Place at: alpha_council/intelligence/validation.py
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

import httpx

from alpha_council.utils.time import iso_utc, utc_now

TICKER_MAP_URL = "https://www.sec.gov/files/company_tickers.json"
CACHE_KEY = "ticker_name_map"
CACHE_TTL_SECONDS = 24 * 3600

# Corporate furniture that carries no identity. Stripped anywhere in the
# registered title before the distinctive phrase is chosen.
_SUFFIXES = frozenset("""
    inc incorporated corp corporation co company companies holdings holding
    group ltd limited plc lp llp llc pllc sa nv se ag ab oyj asa spa adr ads
    the trust etf fund shares share common stock ordinary units unit
    depositary class a b c cl new reg s
    """.split())

# Leading words too generic to identify a company on their own; the
# match phrase extends to the second word when one of these leads.
_GENERIC_LEAD = frozenset("""
    first general american national united international global advanced
    standard digital pacific atlantic northern southern western eastern
    capital royal grand allied century consolidated
    """.split())

# Tickers of 4+ letters that are also ordinary headline words; the bare
# word match (tier 4) is disabled for these. Cashtags, exchange tags and
# parenthesized tags still match them.
_COMMON_WORDS = frozenset("""
    GOLD NEWS BEST CASH FAST REAL PLAY LIFE LOVE NICE OPEN SAVE TALK TEAM
    TECH TRUE TURN WELL WORK YEAR FUND CORE GAIN GOOD GROW HIGH HOLD HOME
    HUGE MAIN MOVE NEXT ONLY OVER PLAN PLUS RISE SAFE SAME SELL SHIP SHOP
    STAY SURE THAN THAT THEM THEN THEY THIS TIME WANT WHEN WILL WITH FREE
    EVER LOAN RIDE ROAD ROCK SITE STAR STEP WRAP
    """.split())

_EXCHANGES = r"(?:NYSE|NASDAQ|AMEX|ARCA|NYSEARCA|NYSEMKT|CBOE|BATS|OTC|OTCQB|OTCQX|TSX|TSXV|LSE)"


def _significant_tokens(title: str) -> list[str]:
    tokens = re.findall(r"[a-z0-9]+", (title or "").lower())
    return [t for t in tokens if t not in _SUFFIXES]


def name_phrase(title: str) -> str | None:
    """The shortest phrase that identifies the registered company.

    "MERCK & CO. INC."          -> "merck"
    "AMERICAN AIRLINES GROUP"   -> "american airlines"
    "3M COMPANY"                -> "3m"
    Returns None when nothing distinctive survives suffix stripping.
    """
    sig = _significant_tokens(title)
    if not sig:
        return None
    if len(sig) >= 2 and (sig[0] in _GENERIC_LEAD or len(sig[0]) <= 2):
        return f"{sig[0]} {sig[1]}"
    return sig[0]


def initialism(title: str) -> str | None:
    """First letters of the significant tokens: "GENERAL ELECTRIC CO" ->
    "ge", "ADVANCED MICRO DEVICES" -> "amd". Lets a bare uppercase ticker
    count for companies the press knows BY the initialism, whatever the
    registered title says (verified live: "GE Aerospace..." stories under
    the registered title GENERAL ELECTRIC CO)."""
    sig = _significant_tokens(title)
    if len(sig) < 2:
        return None
    return "".join(t[0] for t in sig)


class TickerNameValidator:
    """Validates that a story's text references the company it is tagged
    with. Loads ticker -> registered-title from the SEC company-tickers
    map, cached in system_state for 24 hours; a fetch failure falls back
    to the stale cache and, with no cache at all, the guard fails open.
    """

    def __init__(self, db: Any, user_agent: str):
        self.db = db
        self.user_agent = user_agent
        self._names: dict[str, str] = {}
        self._rx: dict[str, re.Pattern[str] | None] = {}
        self._fetched_at: datetime | None = None
        self.degraded: str | None = None

    # ---- map loading --------------------------------------------------

    def _fresh(self, now: datetime) -> bool:
        return (self._fetched_at is not None
                and (now - self._fetched_at).total_seconds()
                < CACHE_TTL_SECONDS)

    async def ensure_loaded(self, now: datetime | None = None) -> int:
        """Load or refresh the name map. Never raises."""
        now = now or utc_now()
        if self._names and self._fresh(now):
            return len(self._names)

        cached = None
        if self.db is not None:
            try:
                cached = await self.db.get_state(CACHE_KEY)
            except Exception:  # noqa: BLE001 - cache is an optimization
                cached = None
        if cached and not self._names:
            self._adopt(cached.get("names", {}), cached.get("fetched_at"))
            if self._names and self._fresh(now):
                return len(self._names)

        try:
            async with httpx.AsyncClient(
                    timeout=httpx.Timeout(30.0, connect=10.0),
                    headers={"User-Agent": self.user_agent,
                             "Accept-Encoding": "gzip, deflate"},
                    follow_redirects=True) as client:
                r = await client.get(TICKER_MAP_URL)
                r.raise_for_status()
                payload = r.json()
        except Exception as exc:  # noqa: BLE001 - stale map beats no map
            self.degraded = f"ticker map fetch failed: {exc}"[:200]
            if self.db is not None:
                try:
                    await self.db.log_event(
                        "WARN", "news", "TICKER_MAP_FAILED", self.degraded)
                except Exception:  # noqa: BLE001
                    pass
            return len(self._names)

        rows = payload.values() if isinstance(payload, dict) else payload
        names: dict[str, str] = {}
        for row in rows:
            ticker = str(row.get("ticker", "")).upper().strip()
            title = str(row.get("title", "")).strip()
            if ticker and title and ticker not in names:
                names[ticker] = title
        if names:
            self._adopt(names, iso_utc(now))
            if self.db is not None:
                try:
                    await self.db.set_state(CACHE_KEY, {
                        "fetched_at": iso_utc(now), "names": names})
                except Exception:  # noqa: BLE001
                    pass
            self.degraded = None
        return len(self._names)

    def _adopt(self, names: dict[str, str], fetched_at: str | None) -> None:
        if not names:
            return
        self._names = {str(k).upper(): str(v) for k, v in names.items()}
        self._rx.clear()
        try:
            self._fetched_at = datetime.fromisoformat(fetched_at or "")
        except (ValueError, TypeError):
            self._fetched_at = None

    # ---- validation ---------------------------------------------------

    def _derived(self, symbol: str,
                 title: str) -> tuple[re.Pattern[str] | None, str | None]:
        """(name regex, initialism) for a symbol, cached."""
        if symbol in self._rx:
            return self._rx[symbol]
        phrase = name_phrase(title)
        rx = None
        if phrase:
            parts = [re.escape(p) for p in phrase.split()]
            rx = re.compile(r"\b" + r"\W+".join(parts) + r"\b")
        derived = (rx, initialism(title))
        self._rx[symbol] = derived
        return derived

    def validate(self, symbol: str, text: str) -> str:
        """One of: "name", "ticker" (valid), "unknown" (fail open),
        "mismatch" (reject). Pure and synchronous - call ensure_loaded
        once per sweep first."""
        sym = (symbol or "").upper().strip()
        if not sym or not text:
            return "unknown"

        title = self._names.get(sym)
        rx, initials = self._derived(sym, title) if title else (None, None)
        if rx is not None:
            lowered = text.lower()
            # Possessives defeat a plain word-boundary match ("McDonald's"
            # vs the registered MCDONALDS CORP), so try both variants.
            stripped = lowered.replace("'", "").replace("’", "")
            if rx.search(lowered) or rx.search(stripped):
                return "name"

        esc = re.escape(sym)
        if re.search(rf"\${esc}\b", text):
            return "ticker"
        if re.search(rf"\b{_EXCHANGES}\s*:\s*{esc}\b", text, re.I):
            return "ticker"
        if re.search(rf"\(\s*{esc}\s*\)", text):
            return "ticker"
        if (len(sym) >= 4 and sym not in _COMMON_WORDS
                and re.search(rf"\b{esc}\b", text)):
            return "ticker"
        # A bare short ticker counts when it IS the company's initialism
        # (GE, AMD, IBM, UPS): the press writes the initialism, not the
        # registered title.
        if (initials is not None and len(sym) >= 2
                and sym.lower() == initials
                and re.search(rf"\b{esc}\b", text)):
            return "ticker"

        if rx is None:
            return "unknown"
        return "mismatch"
