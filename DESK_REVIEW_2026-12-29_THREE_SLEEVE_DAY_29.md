# Desk Review — Tuesday 2026-12-29 (Three-Sleeve Day 29)

**Verdict: a red-tape day the desk read correctly and sat out — marred by one self-inflicted
casualty (F27: the 09:40 scan crashed on the desk's own track-invariant, first scan-slot loss
since Dec 7) — while the shadow book's second verdict landed emphatically on the side of
discipline: all 18 abstentions now marked at day 5, averaging −7.09%.**

Zero trades, zero orders. Mon official **90,009.87** (−60.69). Tue prelim **89,885.60**
(−124.27, all seven ETF legs red). Day cost $0.12.

---

## 1. F27 — the 09:40 scan died on a contradiction between two of the desk's own guards

The only ERROR of the day, 09:43:41:

```
scan_0: ValidationError: CandidateFeatures
  a SEC-injected symbol on the MOMENTUM track discards the very evidence
  that surfaced it; use the EVENT track
  symbol: NMAD, day_return_pct: 17.647
```

Root cause, fully traced (read-only):

1. **NMAD** (+17.6% on the day) was one of the 13 SEC off-universe injections of the
   09:40 scan — a filing surfaced it.
2. By scoring time its per-symbol `IntelSummary` came back with `event_count == 0`
   (the tag didn't survive to the evidence window — validated away or deduplicated).
3. `classify_track` (`alpha_council/quant/scoring.py:134`) handles exactly this case
   **by design**: its docstring says a symbol that fails the materiality bar "falls back
   to MOMENTUM rather than being dropped." The EVENT rescue at line 144 requires
   `event_count > 0`, so NMAD fell through to MOMENTUM.
4. The model invariant (`alpha_council/models/candidate.py:113`) forbids precisely that
   combination — `SEC_EVENT` + `MOMENTUM` — and raised.
5. **Blast radius is the real defect**: the per-symbol loop in
   `alpha_council/quant/scanner.py` (`build_candidate` call at line 134) handles known
   gates with `continue`, but a `ValidationError` escapes the loop, the `_guarded`
   wrapper catches it at job level, and the **entire scan is discarded** — ~200 symbols'
   work, the day's freshest-evidence slot, lost to one micro-cap.

The desk recovered on its own: all 8 remaining scans COMPLETE (4.2–5.2 min). Intel
collection for the doomed scan had already persisted (09:42:53, 881 events), so nothing
was lost but the scan itself. The fast-scan streak ends at **108**; today 8/9.

**Watchdog note (by design, not a gap):** the 10:00 watchdog check saw `scans=1` and
stayed correctly quiet — intel for the failed scan had landed before the crash. The
watchdog measures *liveness*; F27 is a *per-job* failure class. Complementary, not
overlapping.

**Proposed fix (two halves, awaiting operator word — not built):**
- **(a) Isolation**: wrap the per-candidate `build_candidate` in `try/except
  ValidationError` → record a rejection row (`FEATURE_VALIDATION`) and `continue`.
  Protects every scan from any future per-candidate model error.
- **(b) Root cause**: in `classify_track`, a SEC-injected symbol whose evidence has
  evaporated should be **dropped with an explicit rejection** (`SEC_EVIDENCE_EVAPORATED`)
  rather than relabeled MOMENTUM — the model's invariant is the desk's stated philosophy;
  the fallback contradicts it. (The docstring's "price action may still be worth trading"
  loses: that price action without its filing is an uncorroborated mover, exactly what
  the desk refuses elsewhere.)

Recurrence risk until fixed: any scan, any day a SEC injection's tag dies between
injection and scoring. First occurrence in ~45 scans of the injection era.

## 2. The shadow book's second verdict — discipline is money

The Dec-21 cohort hit trading day 5 today (bars: Dec 22, 23, 24, 28, 29). **7 of 9
negative.** The whole book is now 18/18 marked at day 5, **average −7.09%**:

| Cohort | Shadow | 5d return |
|---|---|---|
| Dec-21 | LAES | **−32.24%** |
| Dec-21 | ASTS (the 92.6 — highest score of the vendor era) | **−21.42%** |
| Dec-21 | OKLO | −8.92% |
| Dec-21 | RIVN ×2 | −6.42% / −4.64% |
| Dec-21 | COIN ×2 | −1.01% / +0.92% |
| Dec-21 | PLTR (first vendor-era EVENT seat) | −0.42% |
| Dec-21 | MSTR | +4.68% |
| Dec-18 | (nine, reported day 28) | mean −6.47% |

The counterfactual December portfolio — had the PM seated every offer — is down ~7% in a
week. The wall was wisdom. First 10-day closures land ~Jan 5–6, in time for the Jan-9
checkpoint. No new shadows today (0 councils → 0 abstentions).

## 3. A red day, read correctly

- **Premarket brief: RISK_OFF, confidence 0.66** (08:47:35) — the first risk-off brief of
  the vendor era, and the tape agreed all day. The *computed* regime stayed UP
  (SPY 738.63 vs SMA20 722.91 at 10:19) — a 20-day average lags; the brief front-ran it.
- **Busiest funnel day of the vendor era**: 12 candidates ≥68, **five cleared floor 78**
  — DJT 87.1, EOSE 84.9, COIN 83.6, HOOD 83.0, DJT 81.6 — all MOMENTUM track, nearly all
  **bearish** (DJT −5.6%, CIFR −5.7%, COIN −2.4% on the day). The long-only stock sleeve
  refused all 17 offers (`non-bullish`); the options seats are EVENT-only. Zero councils,
  $0.00 council spend — over-determined, and correct on a −0.9% QQQ day.
- Conversion-chain ledger: the famine is now visibly *directional* — the desk has supply
  and scores but no **bullish, dated** catalyst yet. Earnings season (~Jan 13) remains
  the test.

## 4. Money

| Close | Equity | Δ |
|---|---|---|
| Thu 12-24 official | 90,070.56 | +215.83 (Tue–Thu) |
| **Mon 12-28 official** | **90,009.87** | **−60.69** |
| Tue 12-29 prelim | 89,885.60 | −124.27 |

ETF sleeve snapshot (16:15): 7 legs, MV $26,848, invested $27,173, P&L **−325**.
Benchmark gap since Nov 20: **−0.57%** — the narrowest yet (−0.63% Thu, −1.81% two weeks
ago). Cash 63,038.90. Zero open orders.

## 5. Dec-28 batch, day 2 — all three still clean

- **Watchdog**: 13 runs (10:00–16:00), **zero false alerts**, scan counter tracked 1→9,
  correctly silent through the F27 crash window.
- **Earnings lane**: 128 confirmed dates (14-day window slid into January). Email's
  "7 companies report today, 45 within the week" matched yesterday's review prediction
  of 7 Tuesday reporters exactly.
- **Morning email day 8**: sent 08:47:45 to Yahoo; SCHD holding-news lines rendered;
  no ex-date alerts (correct — none within 7 days per Alpaca corporate actions).

## 6. Yesterday's blemish cleared — the nightly came back whole

All five DNS casualties of Dec 28 recovered tonight at 16:15: SLEEVE_SNAPSHOT (7 rows),
ANALYST_CALIBRATION (33 scored), BENCHMARK_REPORT (−0.57%), **PRIORS_SCORED 154** (the
Dec 21–24 backlog cleared in one pass), LESSONS_GENERATED (3, 0 actionable). RHETORIC_AUDIT
0/0. Challenger c3 CONTINUE_SHADOW (INSUFFICIENT, 22 shadow decisions).

## 7. Supply baselines (Jan-9 checkpoint inputs)

- 9/9 intel collections (including the doomed scan's), **zero vendor errors** — Finnhub
  921–1,496/scan on a heavy news day, Massive steady at 100, Alpaca 50–61.
- Injections: 42 news + 13 SEC (first scan); NEWS_INJECTION ×9.
- Scan durations 4.2–5.2 min — a new high-water mark (12:30 hit 5.2) worth one eye;
  warn line is 7.0.
- Budgets: openai $18.83/48 (daily 0.05), anthropic $8.25/48. API today: 3 calls, $0.12.

## 8. Watch for Wednesday Dec 30

1. **F27 recurrence** at any scan until the operator rules on the fix.
2. Tue official (Wednesday's `last_equity`) — prelim says ~−124.
3. Watchdog day 3; nightly stays clean; scan durations vs the 5-min creep.
4. If the tape flips green, today's bearish 80s (EOSE/HOOD/COIN) are the first candidates
   that could re-offer **bullish** — the stock sleeve's first real test since Dec 21.
5. First 10-day shadow closures ~Jan 5–6.

*Review conducted read-only per standing rules. F27 fix proposed above awaits the
operator's word; nothing was changed on the desk.*
