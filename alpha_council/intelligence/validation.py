"""
Alpha Council - F23a: ticker <-> company-name validation for vendor news.

The Dec-14 F23 investigation found Alpaca's swapped news provider
(single-symbol fiscal.ai items) tagging stories with wrong-company
tickers: "Competition and Markets Authority Fines Marks Electrical" (a
UK appliance retailer) arrived tagged MRK, and every downstream consumer
trusted the tag - the event scorer, the EVENT track, the PM's evidence
block. This module is the guard.

A tagged (symbol, story) pair is accepted when the story text actually
references the company, in any of five ways:

  1. The company's distinctive name appears. Names come from the SEC
     company-tickers map with corporate suffixes stripped
     ("MERCK & CO. INC." -> "merck"); a generic leading word requires
     the second word too ("AMERICAN AIRLINES GROUP" -> "american
     airlines", so an American Express story cannot satisfy AAL).
  2. F23-w1 (2026-12-18): ANY distinctive token of the registered
     title, not only the leading phrase. Week-one kills showed the
     phrase anchor losing real stories: "Disney+" stories cannot
     contain "walt" (the WALT DISNEY CO anchor), and brand extensions
     defeat strict word boundaries ("UnitedHealthcare" never matches
     \bunitedhealth\b). Tokens of 8+ letters therefore also match as
     prefixes, and a standalone story word that is itself a prefix of
     a long distinctive token ("Citi" for CITIGROUP) counts. Generic
     tokens (entertainment, financial, motors...) never match alone.
  3. A cashtag appears: $MRK.
  4. An exchange-qualified tag appears: "NYSE: MRK", "(NASDAQ: MRK)".
  5. A parenthesized tag "(MRK)" appears, or - for tickers of 4+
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

# F23-w1: tokens that appear inside registered titles but are far too
# generic to identify a company on their own ("AMC ENTERTAINMENT" must
# not match every story containing "entertainment"). They still count
# as part of a multi-word phrase; they never match as a lone token.
_GENERIC_TOKENS = frozenset("""
    entertainment financial financials bancorp bancshares airlines
    airline airways motors motor automotive systems technologies
    technology industries industrial communications pharmaceutical
    pharmaceuticals therapeutics sciences science energy resources
    properties partners enterprises solutions services brands foods
    media networks network software semiconductor semiconductors
    materials platforms dynamics electric electronics acquisition
    acquisitions issue issues growth value income digital health
    healthcare medical capital markets exchange banks banking
    """.split())

# F23-w1: standalone story words barred from the abbreviation tier (a
# story word that is a prefix of a distinctive token). "united" must
# never satisfy UNITEDHEALTH via a United Airlines story.
_ABBREV_STOP = _GENERIC_LEAD | _GENERIC_TOKENS | frozenset("""
    tech auto bank data info food farm care life land world water
    power united inter micro super trans metro smart alpha beta delta
    group gold home star news best cash fast real play love nice open
    save talk team true turn well work year fund core gain good grow
    high hold huge main move next only over plan plus rise safe same
    sell ship shop stay sure time want will with free ever loan ride
    road rock site step wrap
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


def distinctive_tokens(title: str) -> list[str]:
    """F23-w1: every token of the registered title that can identify the
    company ON ITS OWN. "WALT DISNEY CO" -> ["walt", "disney"], so a
    "Disney+ raises prices" story matches without the word "walt".
    Generic words (leads like "american", fillers like "entertainment",
    ordinary English like "gold" - BARRICK GOLD must not match every
    bullion story) and anything under 4 characters never qualify alone."""
    return [t for t in _significant_tokens(title)
            if len(t) >= 4
            and t not in _GENERIC_LEAD
            and t not in _GENERIC_TOKENS
            and t.upper() not in _COMMON_WORDS]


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

    def _derived(self, symbol: str, title: str
                 ) -> tuple[re.Pattern[str] | None, str | None,
                            re.Pattern[str] | None, tuple[str, ...]]:
        """(phrase regex, initialism, token regex, abbreviation tokens)
        for a symbol, cached.

        The token regex (F23-w1) matches ANY distinctive title token as
        a word; tokens of 8+ letters also match as prefixes, because
        brand extensions defeat a strict right boundary (the registered
        UNITEDHEALTH never \b-matches a "UnitedHealthcare" story).
        Abbreviation tokens are the 7+-letter distinctive tokens that a
        standalone story word may shorten ("Citi" for CITIGROUP).
        """
        if symbol in self._rx:
            return self._rx[symbol]
        phrase = name_phrase(title)
        rx = None
        if phrase:
            parts = [re.escape(p) for p in phrase.split()]
            rx = re.compile(r"\b" + r"\W+".join(parts) + r"\b")
        tokens = distinctive_tokens(title)
        token_rx = None
        if tokens:
            alts = [re.escape(t) + (r"\w*" if len(t) >= 8 else r"\b")
                    for t in tokens]
            token_rx = re.compile(r"\b(?:" + "|".join(alts) + ")")
        abbrev = tuple(t for t in tokens if len(t) >= 7)
        derived = (rx, initialism(title), token_rx, abbrev)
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
        rx, initials, token_rx, abbrev = (
            self._derived(sym, title) if title else (None, None, None, ()))
        if rx is not None or token_rx is not None:
            lowered = text.lower()
            # Possessives defeat a plain word-boundary match ("McDonald's"
            # vs the registered MCDONALDS CORP), so try both variants.
            stripped = lowered.replace("'", "").replace("’", "")
            if rx is not None and (rx.search(lowered) or rx.search(stripped)):
                return "name"
            # F23-w1: any distinctive token of the registered title.
            if token_rx is not None and (token_rx.search(lowered)
                                         or token_rx.search(stripped)):
                return "name"
            # F23-w1: press abbreviation - a standalone story word that
            # is a prefix (4+ chars, not itself a common word) of a long
            # distinctive token: "Citi" satisfies CITIGROUP. The reverse
            # direction is deliberately absent, so "SpaceX" still cannot
            # satisfy a title token "spac".
            if abbrev:
                words = set(re.findall(r"[a-z0-9]+", stripped))
                for token in abbrev:
                    if any(len(w) >= 4 and w not in _ABBREV_STOP
                           and len(w) < len(token) and token.startswith(w)
                           for w in words):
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

        if rx is None and token_rx is None:
            return "unknown"
        return "mismatch"
