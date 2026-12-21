"""
Alpha Council - C (2026-12-18): independent news vendors.

F23's lesson was structural: the desk's only news-speed catalyst source
was one vendor relationship it did not control, and a silent provider
swap (Benzinga-style -> fiscal.ai) starved the EVENT track for a month.
The week-one C/D review moved the binding constraint from supply to
catalyst QUALITY - the PM kept abstaining for want of dated, verified,
DIRECTIONAL catalysts, which SEC filings often lack and news wires
carry. This module adds vendor adapters that feed the same normalize ->
cluster -> validate -> score pipeline as Alpaca news, which buys three
things at once:

  1. News-speed catalysts (analyst moves, M&A chatter, FDA headlines)
     from a feed Alpaca cannot swap out from under us.
  2. Real corroboration: clustering is title-fuzzy ACROSS sources, so
     a story carried by Alpaca's provider and a vendor finally forms a
     multi-source cluster (structurally impossible single-source).
  3. A template: adding the next vendor is one subclass, not a build.

Both built-in vendors have free tiers. Keys live in .env and are read
through Settings; a vendor without a key is skipped at startup with one
log line, never nine warnings a day. The F23a ticker<->name validation
guard applies to every vendor item downstream, so a vendor's wrong tag
dies exactly like fiscal.ai's do.

  FINNHUB  (FINNHUB_API_KEY)  ~60 req/min free. Per-symbol company
           news, capped and paced, plus one market-wide general sweep.
  POLYGON  (POLYGON_API_KEY)  now branded Massive (massive.com); Stocks
           Basic is $0, 5 req/min, news endpoint included, updated
           hourly. One global pull per sweep; items arrive with curated
           multi-ticker tags.

Adapters emit Alpaca-news-shaped raw dicts (headline/summary/source/
created_at/url/symbols) so NewsIntelligence.normalize() needs no vendor
awareness beyond a source_id.

Place at: alpha_council/intelligence/vendors.py
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Sequence

import httpx

FINNHUB_BASE = "https://finnhub.io/api/v1"
# Polygon.io rebranded to Massive (verified 2026-12-21: polygon.io
# redirects to massive.com; docs give api.massive.com with the same
# /v2/reference/news shape). Keys issued today are documented against
# the new host only. Provider name and env var stay "polygon" - the
# operator-facing paper trail (week review §4, C doc) uses that name.
POLYGON_BASE = "https://api.massive.com"


class VendorNewsError(RuntimeError):
    """One vendor's sweep failed. Costs that vendor one sweep, never the
    scan and never the other sources."""


def _rfc3339(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class VendorNewsClient:
    """Base adapter. Subclasses implement _fetch and set identity."""

    source_id = "vendor_news"
    display_name = "Vendor News"
    domain = ""

    def __init__(self, api_key: str, config: dict[str, Any] | None = None):
        self._key = api_key
        self.config = config or {}
        # Set after an authentication failure: a bad key will not heal
        # mid-session, so the adapter refuses further calls and the
        # collector logs the death once instead of warning every sweep.
        self.dead: str | None = None

    def registry_row(self) -> tuple[str, str, str]:
        return (self.source_id, self.display_name, self.domain)

    async def fetch(self, symbols: Sequence[str], since: datetime,
                    now: datetime, market_wide: bool) -> list[dict[str, Any]]:
        if self.dead:
            return []
        try:
            return await self._fetch(symbols, since, now, market_wide)
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            if code in (401, 403):
                self.dead = f"HTTP {code}: key rejected"
                raise VendorNewsError(
                    f"{self.source_id}: authentication failed "
                    f"(HTTP {code}); adapter disabled for this session"
                ) from exc
            raise VendorNewsError(
                f"{self.source_id}: HTTP {code} from "
                f"{exc.request.url.host}") from exc
        except httpx.HTTPError as exc:
            raise VendorNewsError(
                f"{self.source_id}: {type(exc).__name__}: "
                f"{str(exc)[:160]}") from exc

    async def _fetch(self, symbols: Sequence[str], since: datetime,
                     now: datetime, market_wide: bool
                     ) -> list[dict[str, Any]]:
        raise NotImplementedError

    def _client(self, headers: dict[str, str]) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=httpx.Timeout(20.0, connect=10.0),
            headers={"Accept-Encoding": "gzip, deflate", **headers},
            follow_redirects=True)


class FinnhubNewsClient(VendorNewsClient):
    """Finnhub company news, per symbol, plus one general-news sweep.

    The free tier allows ~60 calls/minute, so the per-symbol pattern is
    paced (default 1.05s) and capped (default 30 symbols per sweep,
    requested order). The requested symbol is authoritative for company
    news - the endpoint is keyed by it - which sidesteps the tag-trust
    problem entirely for the per-symbol lane.
    """

    source_id = "finnhub_news"
    display_name = "Finnhub News"
    domain = "finnhub.io"

    async def _fetch(self, symbols: Sequence[str], since: datetime,
                     now: datetime, market_wide: bool
                     ) -> list[dict[str, Any]]:
        cap = int(self.config.get("max_symbol_calls", 30))
        pace = float(self.config.get("pace_seconds", 1.05))
        sweep = bool(self.config.get("general_sweep", True)) and market_wide
        frm = since.astimezone(timezone.utc).date().isoformat()
        to = now.astimezone(timezone.utc).date().isoformat()

        raw: list[dict[str, Any]] = []
        async with self._client({"X-Finnhub-Token": self._key}) as client:
            for index, symbol in enumerate(
                    [s.upper() for s in symbols][:cap]):
                if index:
                    await asyncio.sleep(pace)
                r = await client.get(f"{FINNHUB_BASE}/company-news",
                                     params={"symbol": symbol, "from": frm,
                                             "to": to})
                r.raise_for_status()
                for row in (r.json() or []):
                    item = self._normalize(row, default_symbol=symbol)
                    if item:
                        raw.append(item)
            if sweep:
                if symbols:
                    await asyncio.sleep(pace)
                r = await client.get(f"{FINNHUB_BASE}/news",
                                     params={"category": "general"})
                r.raise_for_status()
                for row in (r.json() or []):
                    item = self._normalize(row, default_symbol=None)
                    if item:
                        raw.append(item)
        return raw

    def _normalize(self, row: dict[str, Any],
                   default_symbol: str | None) -> dict[str, Any] | None:
        headline = str(row.get("headline") or "").strip()
        if not headline:
            return None
        ts = row.get("datetime")
        created = (_rfc3339(datetime.fromtimestamp(float(ts), tz=timezone.utc))
                   if ts else None)
        related = str(row.get("related") or "").strip().upper()
        symbols = [s for s in ([default_symbol] if default_symbol
                               else related.split(",")) if s]
        return {
            "id": f"fh_{row.get('id')}" if row.get("id") else None,
            "headline": headline,
            "summary": str(row.get("summary") or "")[:1000],
            "source": str(row.get("source") or "finnhub"),
            "created_at": created,
            "updated_at": None,
            "url": row.get("url"),
            "symbols": symbols,
            "content": "",
        }


class PolygonNewsClient(VendorNewsClient):
    """Polygon reference news: one global pull per sweep.

    The free tier allows ~5 calls/minute, which rules out per-symbol
    fetching and makes the single sorted global pull the right shape: a
    sweep is one call whatever the universe size. Items carry curated
    multi-ticker tags - the multi-symbol tagging the fiscal.ai swap
    removed - capped per item so market-roundup listicles cannot spray
    one low-value story across a dozen symbols.
    """

    source_id = "polygon_news"
    display_name = "Polygon News"
    domain = "polygon.io"

    async def _fetch(self, symbols: Sequence[str], since: datetime,
                     now: datetime, market_wide: bool
                     ) -> list[dict[str, Any]]:
        limit = int(self.config.get("limit", 100))
        max_syms = int(self.config.get("max_symbols_per_item", 8))
        async with self._client(
                {"Authorization": f"Bearer {self._key}"}) as client:
            r = await client.get(
                f"{POLYGON_BASE}/v2/reference/news",
                params={"limit": limit, "order": "desc",
                        "sort": "published_utc",
                        "published_utc.gte": _rfc3339(since)})
            r.raise_for_status()
            results = (r.json() or {}).get("results") or []

        raw: list[dict[str, Any]] = []
        for row in results:
            headline = str(row.get("title") or "").strip()
            if not headline:
                continue
            publisher = row.get("publisher") or {}
            tickers = [str(t).upper() for t in (row.get("tickers") or [])]
            raw.append({
                "id": f"pg_{row.get('id')}" if row.get("id") else None,
                "headline": headline,
                "summary": str(row.get("description") or "")[:1000],
                "source": str(publisher.get("name") or "polygon"),
                "created_at": row.get("published_utc"),
                "updated_at": None,
                "url": row.get("article_url"),
                "symbols": tickers[:max_syms],
                "content": "",
            })
        return raw


def build_vendors(settings: Any, scoring: dict[str, Any]
                  ) -> tuple[list[VendorNewsClient], list[str]]:
    """(active adapters, providers skipped for want of a key).

    Pure construction - no I/O - so startup can report the lane's state
    in one line and tests can assert on it.
    """
    cfg = scoring.get("vendor_news", {})
    if not cfg.get("enabled", True):
        return [], []
    active: list[VendorNewsClient] = []
    missing: list[str] = []
    for name in cfg.get("providers", ["finnhub", "polygon"]):
        name = str(name).strip().lower()
        if name == "finnhub":
            key = settings.finnhub_api_key.get_secret_value()
            if key:
                active.append(FinnhubNewsClient(
                    key, {**cfg, **cfg.get("finnhub", {})}))
            else:
                missing.append(name)
        elif name == "polygon":
            key = settings.polygon_api_key.get_secret_value()
            if key:
                active.append(PolygonNewsClient(
                    key, {**cfg, **cfg.get("polygon", {})}))
            else:
                missing.append(name)
    return active, missing
