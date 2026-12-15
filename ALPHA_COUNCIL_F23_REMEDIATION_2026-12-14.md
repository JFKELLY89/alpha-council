# F23 Remediation — Catalyst Supply Restored (a + b)
**Date:** 2026-12-14 (Mon, evening) · **Operator approval:** "Implement A and B" · **Status:** implemented, tested (682/682), live-probed; desk restart on this code follows this doc.

Companion to `ALPHA_COUNCIL_F23_CATALYST_FEED_2026-12-14.md` (the investigation). F23 recap: Alpaca silently swapped its news provider (multi-symbol Benzinga-style → single-symbol fiscal.ai) during the Nov 14–21 outage, which (1) killed the news-injection discovery lane (zero injections since Nov 13 after 1,272 lifetime), and (2) introduced wrong-company ticker tags. The EVENT-only options gate has been starved at the source since it went live Dec 11.

---

## 1. F23a — Ticker↔name validation guard (`alpha_council/intelligence/validation.py`)

A vendor story must actually reference the company it is tagged with, or the tag is rejected **before** an `IntelligenceEvent` is born — so a wrong tag can never become catalyst evidence, PM context, or an abstention complaint.

**Accept tiers** (any one suffices):
1. **Registered-name phrase** from the SEC company-tickers map, suffixes stripped (`MERCK & CO. INC.` → `merck`); a generic lead word requires the bigram (`AMERICAN AIRLINES GROUP` → `american airlines`, so an American *Express* story can't satisfy AAL). Matching tolerates possessives (`McDonald's` ↔ `MCDONALDS CORP`).
2. **Cashtag** `$MRK`.
3. **Exchange tag** `NYSE: MRK` / `(NASDAQ: MRK)`, or parenthesized `(MRK)`.
4. **Bare uppercase ticker** as a standalone word — for tickers of 4+ letters that aren't common English words, **or** any 2+-letter ticker that is the company's own initialism (`GE` ← GENERAL ELECTRIC, `AMD`, `IBM`, `UPS`): the press writes the initialism; the registered title lags renames.

**Fail-open by design:** symbols the map can't resolve are allowed and counted (`validation_unknown`). The guard kills provably wrong tags; it must never starve the feed a second time. SEC EDGAR events bypass it entirely (CIK-keyed at the primary source — the defect can't occur there).

**Wiring:** `NewsIntelligence.collect()` validates each (symbol, story) pair against title+summary+content before scoring. Rejections appear in every `INTEL_COLLECTED` event: `validation_rejected`, `validation_unknown`, `rejected_examples` (first 5). Name map cached in `system_state` 24 h; a fetch failure falls back to the stale cache.

**Live replay — last 3 days of the real feed (130 tagged pairs):**

| Verdict | n | Notes |
|---|---|---|
| name | 123 | |
| ticker | 3 | incl. GE-initialism matches |
| unknown | 0 | map covered everything the feed tagged |
| **mismatch (rejected)** | **4** | **every one a genuinely wrong tag** |

The four rejects: **Marks Electrical→MRK** (the original exhibit), **Anglo American→AAL**, **National Bank of Canada→NA** (Nano Labs), **SpaceX→SPCX** — note the feed is tagging SpaceX stories onto SPCX *today*, and the desk traded SPCX on Dec 10. The first replay also surfaced two false-rejection classes (`McDonald's` possessive, `GE Aerospace` vs registered title); both were fixed and regression-tested before shipping. Post-fix false-rejection rate on the replay: **0/130**.

## 2. F23b — SEC EDGAR global discovery lane (`sec.py: collect_global`)

The config stub `sec_global_injection_enabled: false` ("deliberately not built") is now built and ON. First-party catalyst supply — no vendor can swap it away.

**Flow, per scan (inside the F21 scan budget):**
1. Read EDGAR's market-wide **current-filings Atom feed** for `global_forms` (default `8-K`, 100 entries, one request).
2. Map new filers' CIKs → tickers (company-tickers map, primary listing wins). Unmapped (private) filers skipped; in-universe filers left to the existing rotating universe poll.
3. Poll each **new** off-universe filer once through the *existing* submissions path — same rate spacing (5/s, declared UA), same accession dedup, same item-weighted scoring (`2.02` results → ~95 materiality; `7.01/8.01` fluff stays under the bar). Cap: `global_max_ciks_per_sweep: 15`.
4. **Injection set:** off-universe symbols whose best filing has materiality ≥ `global_min_materiality: 60` *and* freshness ≥ 25 → injected as `DiscoverySource.SEC_EVENT` (stage-0 boost 100, EVENT track via `classify_track`, visible in `discovery_candidates.source` — the ledger that showed "SEC_EVENT: zero ever").
5. **Re-serve ledger** (`system_state: sec_global_ledger`): injection-worthy filings re-serve as evidence on later scans — freshness/novelty/catalyst recomputed, nothing re-persisted — until they age out (24 h window, freshness floor kills them by ~8 h). An injected symbol keeps its catalyst across scans *and restarts* instead of living for exactly one scan.

Failure anywhere costs the lane for one sweep, never the scan (`SEC_GLOBAL_FEED_FAILED` / `SEC_GLOBAL_POLL_FAILED` WARNs; `SEC_GLOBAL_COLLECTED` INFO each sweep with full stats).

**Live probe tonight (real EDGAR, run against a scratch copy of the DB):** 100 feed entries → 15 new filers polled → 18 events, **10 injectable**, 0 errors, ledger 11. Monday ~18:40 ET the feed tail is small-caps (AVBC, CIIT, GOTV…) — the after-hours burst of larger names files 16:05–17:30 and intraday scans will see a different mix. Downstream eligibility (tradable, has-options, data density), the floor-78 seat gate, and the council still judge every injection; **the lane supplies candidates, it never seats them.**

## 3. Config (scoring.yaml)

```yaml
discovery:
  ticker_validation_enabled: true       # F23a
  sec_global_injection_enabled: true    # F23b (was false)
sec:
  global_forms: ["8-K"]
  global_feed_count: 100
  global_max_ciks_per_sweep: 15
  global_min_materiality: 60            # real items in; 7.01/8.01 fluff out
  global_lookback_hours: 24
```

## 4. Tests & verification

- **682/682 pass** (24 new in `tests/test_f23_catalyst_supply.py`): phrase derivation, all four verdict tiers, the Marks-Electrical/Anglo-American/McDonald's/GE exhibits, collect-wiring (reject before persist), atom parsing incl. junk tolerance, global discover→persist→re-serve→dedup cycle, universe skip, fluff-filing non-injection, ledger aging (10 h: evidence-not-injectable; 30 h: pruned), injection source routing.
- **Tomorrow (Tue Dec 15), what to watch at 09:40:** `SEC_GLOBAL_COLLECTED` on every scan; `INTEL_COLLECTED.validation_rejected` > 0 with fiscal.ai junk named in `rejected_examples`; possibly the first `NEWS_INJECTION … sec-filing` and first-ever `SEC_EVENT` rows in `discovery_candidates`. EVENT candidates reaching finals should now carry *dated, first-party* catalysts; whether any clears seat floor 78 is the council's call, not the lane's.

## 5. The C/D question (not implemented — explainer for the operator)

**C — add a news vendor.** Put a provider adapter behind `NewsCollector` (normalize → same clustering/scoring); candidates: Polygon or Finnhub (budget, per-story ticker arrays), Benzinga direct (what the old feed was; $100s/mo), Tiingo/StockNewsAPI (middle). Multi-symbol tags + a second source restore off-core *news* injection and make corroboration scoring real again (cross-publisher clusters — structurally zero on a single-source feed). ~A day of work + a paid key + one more external dependency that can silently change (F23a's guard applies to any vendor, which is why a is vendor-independent).

**D — rescore for single-source reality.** Retune what the feed's collapse broke statistically: the EVENT weight on corroboration (0.05, now always ~45-floor), novelty skew, and materiality bands tuned for Benzinga-era volume. Half a day in `scoring.yaml` + replay harness. **It needs a target distribution:** retuning against three weeks of broken feed would bake the breakage in; retuning after a+b have run gives it real data.

**Order, not either/or:** C fixes *supply speed* (news-minute catalysts: analyst moves, M&A chatter, FDA headlines — things that never hit EDGAR or hit it hours later). D fixes *measurement* of whatever mix exists. They're complementary, and both are premature tonight: **run a+b for ~5 sessions first.** If the EVENT lane stays thin on filings alone → add C (my pick then: Polygon/Finnhub tier first, Benzinga only if the lane earns it). Do D last, against the data the working lanes produce. If a choice must be one: C over D — supply before calibration.

## 6. Unchanged, by design

Seat floor 78 (vindicated by the investigation — do not lower it to compensate for feed starvation), all Dec-11 effectiveness gates, the universe SEC sweep's behavior, officials convention, and every standing rule. The Dec-14 17:00 independent review task ran tonight per schedule.
