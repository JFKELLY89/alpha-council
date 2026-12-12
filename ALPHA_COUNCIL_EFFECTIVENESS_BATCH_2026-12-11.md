# Alpha Council — Effectiveness Batch (2026-12-11, evening)

**Operator instruction:** *"implement all recommendations"* — the eleven
effectiveness recommendations issued after the Dec-11 full review, plus the
operator's two questions: does this cover all three sleeves, and are the ETF
and stock sleeves fully active? (Answers: §2 and §1.)

This batch is strategy-layer and learning-layer. The Dec-11 full review
(`ALPHA_COUNCIL_FULL_REVIEW_2026-12-11.md`, commit 9494b6c) fixed the
*mechanics* — rule wording, clocks, calendars, caps, walks. This batch makes
the desk **govern its own exposure, learn from its own data, and account for
its own economics**. Shipped same evening, 658 tests green (34 new), desk
restarted on the new code.

---

## 1. Sleeve status (verified from code + DB, not notes)

| Sleeve | Active? | Evidence |
|---|---|---|
| **ETF** (30% target) | **Yes — fully.** | `sleeves.etf.enabled: true`; 7 legs (VOO/QQQ/VUG/SCHD/GLD/TLT/IWM) snapshotted nightly at 16:15 ET, band-rebalanced daily at 10:05 ET (trades only out-of-band). No LLM touches it, by design. |
| **Stock** (30% target) | **Yes — active, structurally throttled.** | `sleeves.stock.enabled: true`. 4 lifetime closed trades, **+$707.91, 3W/1L** (AMD +439, AMD +270, CRWV −532, MARA +531). Throttle: it is offered only the finalists options councils *didn't* seat, bullish-only, max 1 council/scan, and its abstain-cooldown applies. Low volume was the design, not a defect. |
| **Options** | Yes (the main pipeline) | Lifetime 171 closed, −$9.8k; the subject of most gates below. |

The correction to my own running notes: the stock sleeve was not "1 lifetime
trade" — it is **1-for-1 since the restart** (MARA +531) and **3-for-4
lifetime**, the only positive-expectancy expression on the desk.

## 2. Coverage matrix — which change touches which sleeve

| # | Change | Options | Stock | ETF |
|---|---|---|---|---|
| 1 | Loss governor (streak/drawdown → half/halt) | ✅ trade_journal-based | ✅ sleeve_trades-based, own halt flag | — (passive beta; a governor here would be market timing) |
| 2 | Catalyst gate: options = EVENT track only | ✅ seat filter + `RISK_NO_CATALYST` | ➡️ receives the rerouted MOMENTUM names (bullish ones) | — |
| 3 | Counter-regime gate (SPY vs 20-day SMA) | ✅ seat filter + `RISK_COUNTER_REGIME` | ✅ no catalyst-free longs in a DOWN trend | — |
| 4 | Stop floor 1.0 → 1.5% + R-A breakeven geometry | ✅ both | ✅ floor (R-A is options-geometry) | — |
| 5 | Sector **count** cap (max 2/bucket) + CRYPTO & AI_INFRA buckets | ✅ | — (max_positions 6 + 6% position cap already bind) | — |
| 6 | Lessons-in-force → PM/Red-Team evidence | ✅ | ✅ | — |
| 7 | Analyst calibration (nightly Brier, injected) | ✅ | ✅ (same analysts) | — |
| 8 | Challenger retirement after 5 losing nights | council-level (both tracks) | | |
| 9 | Red-team recalibration (PASS is real; MODIFY = top-2, quantified) | ✅ prompt | ✅ equity prompt | — |
| 10 | Council economy: score floor 78 + day cap 30→12 | ✅ | ✅ same floor | — |
| 11 | Nightly benchmark line (alpha vs SPY/QQQ) | whole account | whole account | whole account |
| + | Stock sleeve TIME stop now counts **trading days** (F19's sibling, found during implementation) | — | ✅ | — |

The ETF sleeve is deliberately untouched everywhere except the benchmark
report, which measures the whole account: it is passive beta and the one part
of the desk that has done its job all along.

## 3. The loss governor (the headline change)

Pure arithmetic in `alpha_council/risk/governor.py`, per sleeve:

- **HALF** — 5 consecutive losses, OR realized P&L over the last 5 trading
  dates ≤ −2.0% of sleeve NAV → every new entry sizes at **half** the
  requested risk (`RISK_GOVERNOR_HALVED` on the evaluation).
- **HALTED** — 8 consecutive losses → **no new entries** (options councils
  are not even seated, saving the LLM spend; `RISK_SLEEVE_HALTED` backstops
  at risk). Exits are **never** gated.
- **Clearing a halt is yours alone:** `uv run python scripts/governor_clear.py options|stock`
  (`--status` to inspect). A cleared sleeve resumes at HALF until a win
  resets the streak.
- **Anchored at `2026-12-12`** (`governor.effective_from`): the Dec-11 fixes
  changed the trade-generating process, so the 0-for-15 streak booked by the
  *old* process does not pre-arm the brake against the new one. Verified
  against the live ledger: both sleeves start Monday at **NORMAL, streak 0**.
  Had this existed last week, the bleed would have halved at loss 5 (Tue)
  and stopped at loss 8 (Wed morning): roughly **$1,100 of the −$2,202 and
  all of Thursday's −$664 options damage would not have printed.**

## 4. Selection and routing

- **Options entries require a dated catalyst.** `council_seats.options_require_event_track: true`.
  Evidence: lifetime MOMENTUM options −$5,851/96 closed vs EVENT −$3,986/74 —
  neither has edge, and the catalyst-free majority bleeds hardest. MOMENTUM
  theses still express: bullish ones flow to the stock sleeve (shares: no
  theta, no spread crossing, clean fills — and the sleeve's record is
  3-for-4). Bearish catalyst-free theses are now a no-trade, accepted.
- **Score floor 78 at seat allocation** (both tracks) +
  `max_councils_per_day` 30→12. Replayed against Dec 7–11: **106 councils
  ran; 3 would have seated as options councils** (EVENT ≥78), with the
  bullish high-scorers rerouting to stock councils. At ~$0.15–0.20/council
  this cuts spend ~5–8× while removing exactly the marginal councils whose
  approvals were the losing trades. *Watch item: if no options council seats
  by Wednesday, the floor may be a notch tight — dropping to 76 or giving
  EVENT the 2-point discount the tier floors already use is a one-line
  change, your call.*
- **Counter-regime gate.** Deterministic trend = SPY's last completed close
  vs its 20-day SMA (`quant/benchmark.py`, logged as `REGIME_COMPUTED` once
  per day — NOT the premarket brief's LLM prose, which on Dec 11 described a
  stale overnight move). Catalyst-free candidacies against the trend are
  filtered at seats and refused at risk. Dec 7's five bearish spreads into a
  rising tape were exactly this signature.
- **Geometry:** `hard.min_stop_distance_pct: 1.5` (the week's stops died at
  up to 1.6% cushions; 1.0 admitted the whole exhibit class) and the R-A
  gate `hard.max_breakeven_to_stop_ratio: 2.0` — a spread needing a +3% move
  to break even while its stop exits at −1% is 3:1 against before theta;
  rejected as `RISK_BREAKEVEN_GEOMETRY`.
- **Correlation:** `hard.max_positions_per_sector: 2` (count, not dollars) +
  new buckets `CRYPTO` (COIN and HOOD moved here from FINANCIAL, plus the
  miners and IBIT) and `AI_INFRA` (CRWV, NBIS, APLD, SMCI). Dec 10 stacked
  four correlated same-direction names under the dollar cap and lost on all
  four at once; the count cap makes that structurally impossible.

## 5. The learning loop (new plumbing)

- **Lessons in force** (`evolution/lessons.py::lessons_in_force`): the newest
  MEDIUM/HIGH change-recommending lesson per type (14-day window, max 5)
  now rides into every PM/Red-Team/revision package as `lessons_in_force`.
  The generator ran for weeks with zero consumers; the SELECTION lesson
  ("the marginal approved trade is the losing trade") was followed the next
  morning by more marginal approvals. The PM prompt instructs: repeat a
  described failure pattern only with an explicit reason this time differs.
- **Analyst calibration** (`evolution/calibration.py` + table
  `analyst_prediction_scores`): nightly, every matured bull/bear/PM
  prediction is Brier-scored against the symbol's realized 5-trading-day
  forward close (from the desk's own bars — abstained and vetoed councils
  teach too, which trades alone never could). The rolling record (window 60,
  min 10 to report) is injected as `analyst_calibration` and logged as
  `ANALYST_CALIBRATION`. There are ~900 stored runs per analyst, so the
  record populates within the first nights. Measurement first: no
  deterministic re-weighting until the record justifies one.
- **Challenger retirement**: a challenger that loses to the champion with
  sufficient evidence for **5 consecutive nightly recommendations** is
  retired (`CHALLENGER_RETIRED`), freeing the single shadow slot for a fresh
  hypothesis. alpha_v2_5_c2 has been failing the same three promotion rules
  night after night with no exit path. Promotion itself stays
  operator-gated, unchanged.
- **Red-team recalibration** (both prompts): the measured record
  (488 MODIFY / 50 VETO / 0 PASS in 538; vetoes validated at −$244/spread
  n=38) is now in the prompt with discipline rules — PASS is a real verdict;
  MODIFY names at most the top two problems, each with a number; VETO stays
  reserved and respected.

## 6. Economics

- **Nightly benchmark line** (`BENCHMARK_REPORT`): desk return vs SPY and
  QQQ since the stored baseline — seeded at the restart-era anchor
  (2026-11-20: equity 90,412.46, SPY 690.68, QQQ 609.75) by
  `scripts/seed_benchmark_baseline.py`. The desk now states its own alpha
  every night instead of leaving it to the weekly review.
- **Council spend**: the seat gates above are the budget fix — at last
  week's mix, ~$3.3–4.4/day drops to well under $1/day, which turns the
  ~$17 OpenAI headroom from ~4 sessions into weeks. (Budget decision §5f of
  the full review is thereby much less urgent, but still yours.)

## 7. What Monday looks like

- 09:40 first scan: `REGIME_COMPUTED` (SPY vs SMA20), `GOVERNOR` silent
  (NORMAL, streak 0), seat filters log one `COUNCIL_SEAT_FILTERS` line per
  scan. Expect **0–2 options councils/day** (EVENT ≥78 only) and up to
  ~9 stock-sleeve councils/day of rerouted bullish momentum.
- Nightly 16:15: `ANALYST_CALIBRATION` (first scoring backfills up to 400
  runs/40 symbols), `BENCHMARK_REPORT` vs the Nov-20 anchor, evolution cycle
  now able to retire the stale challenger (first eligible night: it already
  has 3+ consecutive keeps on record; retirement requires 5).
- Carried positions (MARA ×2, ARM, HOOD, IBIT spreads) monitor and exit
  under the Dec-11 fixed rules; nothing in this batch touches open-position
  management except that exits are explicitly never governor-gated.

## 8. Verification shipped with the batch

- `tests/test_effectiveness_dec12.py` — 34 tests: governor levels, streak
  resets, drawdown window, anchor semantics (live-DB wiring test), halt-flag
  persistence and idempotent clear; every new risk gate including the
  calibration exemption; seat-gate filtering incl. EVENT regime exemption;
  evidence plumbing (deciders see lessons/calibration, analysts don't);
  lessons dedup/filters; keep-champion streak + retirement; trading-day
  stock time stop (weekend no longer ages a position); benchmark arithmetic
  against the real restart-era numbers; and a live-YAML test that fails if
  any knob of this batch is ever silently reverted.
- Full suite: **658 passed, 0 failed.** Schema migration verified against a
  copy of the production DB (`verify_schema: NONE`).
- One pre-existing test updated to the new trading-day semantics
  (`test_stock_exit_time_stop_uses_the_horizon_multiple`), now also pinning
  the hold case the old arithmetic got wrong.

## 9. Knob reference (all operator-tunable, all evolution-immutable)

```
risk_constitution.yaml   governor.{enabled, effective_from, consecutive_loss_half: 5,
                                   consecutive_loss_halt: 8, drawdown_window_sessions: 5,
                                   drawdown_half_pct: 2.0}
                         hard.{min_stop_distance_pct: 1.5, max_breakeven_to_stop_ratio: 2.0,
                               max_positions_per_sector: 2}
                         sectors.{CRYPTO, AI_INFRA}
scoring.yaml             council_seats.{options_require_event_track: true, min_council_score: 78.0}
                         regime_gate.{enabled: true, sma_days: 20, counter_regime_requires_event: true}
                         analyst_calibration.{enabled, horizon_trading_days: 5, ...}
                         benchmark.{enabled: true, symbols: [SPY, QQQ]}
                         tiers.*.max_councils_per_day: 12
                         alpha_evolution.challenger_retirement_consecutive_keeps: 5
scripts                  governor_clear.py (halt release — yours alone)
                         seed_benchmark_baseline.py (run once, done)
```
