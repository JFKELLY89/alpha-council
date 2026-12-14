# F23 — The Catalyst Matching Layer Isn't Broken; Its Feed Was Swapped Out Under It (2026-12-14)

**TL;DR: Alpaca changed its news feed provider — from Benzinga-style multi-symbol stories to single-symbol fiscal.ai items — at some point between Nov 13 and Nov 23, while the desk was down for the outage. The change silently killed the desk's only catalyst-first discovery lane (news injection: zero injections since Nov 13 20:22, after 1,272 injected symbols and 70 EVENT councils born from it), collapsed news volume ~5×, zeroed corroboration, and introduced wrong-company symbol tags (today's "MRK regulatory" catalyst is about Marks Electrical, a UK appliance retailer — not Merck). The desk's own code is intact and unchanged; every stage downstream of the feed works as designed. The EVENT-only options gate is now gated on a starved, partially mislabeled supply.**

Investigation conducted read-only. No code, config, or desk state was changed.

---

## 1. The question

Day 19 seated zero options councils: 16 of 19 finalists lacked EVENT track, 3 made EVENT but scored 66–71 against the 78 floor. Yet `intelligence_events` held 142 events passing all three EVENT floors (catalyst ≥55, materiality ≥50, freshness ≥25) across 78 symbols today. Why did 78 catalyst-bearing symbols produce 3 weak EVENT finalists?

## 2. What the trace ruled out

| Layer | Status |
|---|---|
| News/SEC collectors | **Healthy** — `INTEL_COLLECTED` 87–118 events + `SEC_COLLECTED` 1–24 filings every sweep, no failures |
| EVENT floors (55/50/25) | **Passing** — 142 qualifying events today (BMNR cat 82/mat 88/fresh 96, USAR 8-K cat 86, STLA guidance cat 83/mat 95, …) |
| Track assignment (`classify_track`) | **Working** — in-universe symbols with qualifying events do make EVENT track (MRVL, BMNR, AAPL today) |
| Seat gates / floor 78 | **Working as built** — the 3 EVENT finalists scored 70.8 / 66.4 / 70.6; even a 76 floor seats zero |
| Config | `event_injection_enabled: true` — the flag is on |
| Desk code | `news.py`, `rest_client.py`, `scheduler.py`, `discovery.py` **untouched since before the outage** (the Nov-21 F14–F17 batch changed none of them) |

The funnel is momentum-first by construction: stage0 keeps the top 30 of ~140 by price-action fast_score, and catalyst symbols are only supposed to beat that cut via the **discovery boost (+100) that comes with event injection**. So everything hangs on injection — and injection is dead.

## 3. The discovery ledger: injection died the day the desk did

`discovery_candidates` by source:

| Source | Distinct symbols | First | Last |
|---|---|---|---|
| CORE | 71 | Aug 31 | **today** |
| MOST_ACTIVE | 553 | Aug 31 | **today** |
| MOVER | 805 | Aug 31 | **today** |
| **ALPACA_NEWS** | **1,272** | Sep 2 | **Nov 13 20:22 — never again** |
| SEC_EVENT | 0 | — | — (global SEC injection deliberately not built: `sec.py` header, config stub `false`) |

`NEWS_INJECTION` fired 9×/day every trading day through Nov 13, then never after the restart. 70 lifetime EVENT councils were born from ALPACA_NEWS-injected symbols.

## 4. Root cause: the feed itself changed while the desk was down

The collector's own per-sweep stats, before vs after the outage window:

| Sweep stat | Nov 3 / Nov 9 / Nov 13 | Nov 23 / Dec 14 |
|---|---|---|
| Items fetched (18h window) | 472 / 219 / 328 | **63 / 88** |
| Duplicates across publishers | 31 / 13 / 23 | **0 / 1** |
| Events vs clusters | ~1.8× fan-out (581–722 events) | **events == clusters exactly** |
| Symbols with events | 257 / 213 / 232 | **39 / 51** |

A live probe of the API today settles it:

- Targeted query (AAPL/TSLA/NVDA/MRK/INTC, 48h): 17 items, **every one `source: fiscal.ai`**, **every one tagged exactly 1 symbol** (the old feed tagged up to 5+ — e.g., the desk's last-ever injection batch on Nov 13 came from a story tagged Cerebras + AMAT + Cisco + SMCI + Nu).
- **Market-wide query (empty symbol list): 0 items.** The §10.2 sweep returns nothing — silently, since an empty result is not an error.
- Alpaca's current streaming-news docs show `"source": "fiscal.ai"` sample payloads, while the News API launch material says all news "provided by Benzinga" — consistent with an unannounced provider swap.

With one symbol per story and a dead market-wide sweep, `_inject_offcore_news` can never see an off-universe symbol: the off-core co-tag fan-out it fed on no longer exists. The injection code is fine; its raw material is gone.

## 5. The misattribution exhibit

Today's probe returned, tagged **MRK**: *"Competition and Markets Authority Fines Marks Electrical"* — **Marks Electrical Group plc, a UK appliance retailer**. The desk duly carries a "MRK regulatory BEARISH catalyst 80 / materiality 88" event tonight that has nothing to do with Merck. This is the mechanism behind the PM abstentions citing "symbol-misattributed catalysts" and tonight's INTELLIGENCE lesson (12 abstention records; 5,155 events, 3,161 material, 182 symbols — and the PM still couldn't find a usable catalyst). The new provider appears to map company names to tickers loosely; the old feed's tags were exchange-grade.

Two quieter corruptions ride along:
- **Corroboration is structurally zero now** (duplicates 0, no cross-publisher clusters) — EVENT scoring's corroboration component reads "uncorroborated" for every story, true or not.
- **The EVENT track's lifetime P&L (−3,986/74) now spans two feed regimes** — post-Nov-23 "EVENT" labels are thinner and dirtier than the ones the Dec-11 batch was calibrated on.

## 6. What this means for the governed desk

- **The EVENT-only options gate is starved at the source.** EVENT candidates can now only be universe symbols (CORE/screener) whose thin fiscal.ai events pass floors AND whose price action survives the momentum-weighted stage0 cut AND who then clear 78 — today's best was 70.8.
- Combined with the DOWN regime (which blocks catalyst-less bullish stock councils), **the desk is structurally idle until the tape turns up or the catalyst supply is repaired**. Safe — $0.15/day, exits unaffected — but idle.
- The floor-78 watch item is answered: **the knob is not the problem and should not be lowered to compensate** — that would just seat fiscal.ai-flavored noise.

## 7. Remediation menu (nothing implemented — your word required)

| | Option | Size | Effect |
|---|---|---|---|
| **a** | **Ticker↔name validation on events** — require the story headline/body to actually reference the tagged symbol's company name before an event is scored (reject "Marks Electrical"→MRK) | Small | Kills misattributed catalysts at the door; helps immediately, whatever feed is in use |
| **b** | **Build SEC EDGAR global injection** — the config stub (`sec_global_injection_enabled`) exists, deliberately unbuilt; EDGAR full-index polling is first-party, free, and vendor-stable. Filings (8-K, S-1, 13D, merger docs) become the catalyst-first discovery lane | Moderate | Restores off-universe event injection on a feed no vendor can swap out from under us; directly feeds the EVENT-only options gate with genuinely dated catalysts |
| **c** | **Add/replace the news source** (Polygon, Finnhub, direct Benzinga, etc.) | Larger + likely paid tier | Restores volume and multi-symbol tags; new vendor dependency |
| **d** | **Recalibrate scoring to single-source reality** (redistribute the corroboration weight, revisit reliability tier for fiscal.ai) | Small | Honest scoring of the thinner feed; do after (a), not instead |
| **e** | **Do nothing** | — | Desk stays safe-idle; EVENT seats stay near zero in practice |

**Recommendation: a + b** (validation guard first, EDGAR injection as the durable catalyst lane), then d. Option c is the only way to get *news*-speed catalysts back, but EDGAR covers the filing class of events the desk's EVENT thesis actually wants, with no vendor risk. The Dec-11 gates themselves need no change — the fix belongs on the supply side.

---

*Evidence: `discovery_candidates`/`intelligence_events`/`system_events` queries (read-only), live `get_news` probe via the desk's own client, git history of the fetch path, Alpaca docs. Conducted 2026-12-14 evening; desk untouched.*
