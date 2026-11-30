# Desk Review — 2026-11-30 (Three-Sleeve Days Seven–Nine)

**Scope:** Wed 2026-11-25 (day seven, the internet-outage day), Fri 2026-11-27 (day
eight, Thanksgiving half-day), and Mon 2026-11-30 (day nine). Thursday was the
holiday. Read-only review: no code, config, or schedule was changed. Also covers
readiness for the operator's **planned internet outage tomorrow (Tue Dec 1,
05:00–~13:00 ET)**.

**Lineage:** the desk has run continuously on the Task Scheduler lineage started
Sat 2026-11-21 21:10:39 ET — through an 9.7-hour internet outage, two laptop
sleeps, a holiday, and a half-day it didn't know about. Guard passes: Mon 11-23,
Tue, Wed ✓; Thu/Fri 08:20 missed while asleep (fixed — StartWhenAvailable enabled
11-27); Mon 11-30 08:20 exit 0 ✓, the first pass under the new setting.

**Verdict:** the best stretch on the books. Three consecutive green days (+$68.38,
+$102.91, +$251.00), the first-ever target exits (five on Wednesday, CRWD +$220 on
Monday), and — after eight sessions of zero — **the stock sleeve's first trade**
(MARA, Monday 14:59). The safety rails were all tested for real: F16 took 292
transport failures without a single phantom exit, F11 caught two sleep gaps, the
premium stop resolved the dangling SNDK position better than its marks. Two new
findings (F19 time-counter arithmetic, F20 early-close calendar) and one open item
going into tomorrow's planned outage: CIFR carries an already-triggered,
unfilled stop, and MARA's stop lives in the desk, not at the broker.

---

## 1. Scoreboard

| Measure | Value |
|---|---|
| Equity, Mon 16:53 ET (official close prints overnight) | **$91,274.65** |
| Day nine P&L (Mon) | **+$251.00 (+0.28 %)** |
| Day eight P&L (Fri, official) | **+$102.91 (+0.11 %)** |
| Day seven P&L (Wed, official) | **+$68.38 (+0.08 %)** |
| Span since restart (Nov 21 → now) | **+$862.19 (+0.95 %)** |
| Lifetime (from $100,000) | **−$8,725.35 (−8.73 %)** |

Three consecutive green days — the longest green streak the desk has had. Monday's
+$251 decomposes into +$65 realized options (GDX −85, SNDK −70, CRWD +220), an ETF
sleeve that rode the QQQ bounce, MARA −$37 day-one mark, and net positive marks on
the three carried spreads (ANT +160, GOOGL +95, CIFR ≈ −160 against junky
after-hours quotes).

## 2. Day seven in brief (Wed 11-25) — the outage day, now on the record

Reviewed live in chat on 11-27; summarized here for the file.

- **Morning: five-for-five target exits, +$233** — CRWV, DRAM, IREN ×2, COIN, BMNR,
  the entire Tuesday bearish book, all UNDERLYING_TARGET. The desk's first target
  exits ever, and a clean sweep.
- Three same-day re-entries then stopped out: WULF −$50, HOOD −$90, SNDK 75/65
  −$110. A second SNDK (72.5/60, approved 34 minutes after the first — both bear
  puts, $1,060 in one name) carried into the outage. That pair is the best F5
  single-name-concentration exhibit to date (queued for Dec 14).
- **13:32:54 internet died.** 292 JOB_FAILED transport errors to ~23:13, then the
  laptop slept until Fri 08:33 (MONITOR_GAP 2,000 minutes, F11 detector exact).
  **F16 held: zero phantom exits across all 292 failures** — its definitive live
  validation. Wed official close +$68.38.

## 3. Day eight in brief (Fri 11-27) — half-day

- **SNDK 72.5/60 resolved at 09:36 for −$295** — not by its invalidation rules but
  by a **standing premium stop** (mark ≤ 45 % of entry debit) not previously
  catalogued in these reviews. One walk step, instant fill at 2.15, well inside
  both the −$435 premarket mark and the −$510 max. Dangling positions have a
  tighter net under them than their rule lists imply.
- EWZ bull call: in 09:47, out 11:43 for −$8 — exited 16 seconds after the laptop
  woke from a **second sleep (10:05→11:43, MONITOR_GAP 98 min)**. Its "held 114m"
  counted the unmonitored gap as confirmation time (see F19).
- SNDK came back through council seven minutes after its own stop and was
  correctly risk-rejected. TSLA walked away NO_FILL.
- **12:36 / 12:38 — GDX Dec18 77/85 (3.79) and CRWD Dec18 212.5/232.5 (9.00) bull
  calls opened 24 minutes before the 13:00 early close** the desk didn't know
  about (→ F20), then carried over the weekend. First bullish options since
  Monday's stop-outs — the desk flipped direction with the tape.
- Weekend: clean. Zero gaps, two isolated benign transport blips. Evolution:
  KEEP_CHAMPION, challenger keeps shadowing. Fri official +$102.91.

## 4. Day nine (Mon 11-30)

### The day in numbers

- Premarket brief 08:45: **RISK_ON 0.66 — and the tape was risk-on.** First
  clearly correct regime call since the restart; into the Brier ledger with the
  misses.
- 7 scans (u=113–142), 12 councils → red team **12 MODIFY, 0 PASS, 0 VETO** (risk
  6–7, every trade haircut −0.12 to −0.15). 1 risk rejection (PM confidence).
  Spend $3.67 / 136 calls.
- ETF rebalance 10:05: 0 planned, bands held. Snapshot: one 7-leg record,
  MV $26,876.
- Nightly audit: 40 claims, **0 unsupported**; 3 exits checked, **0 inconsistent**;
  3 lessons, 0 actionable; challenger continues shadowing (cycle tail still
  printing at the 16:53 probe).

### Closed

| Sym | Result | How |
|---|---|---|
| GDX | **−$85** | TIME rule fired **Mon 09:30 open at "2.87 days" elapsed** — see F19. Exit walk: 2 episodes, 6 orders, 3.3 min, filled 2.94 vs first rung 3.34 (F18 pile). |
| SNDK | **−$70** | 12-minute round trip (opened 09:46, out 09:58). PRICE rule "immediately at/below session open 90.60" fired held-0m — **correct per its wording** (contrast F12). SNDK is now 0-for-3 in two directions in four sessions, −$475 cumulative. |
| CRWD | **+$220** | UNDERLYING_TARGET: und 234.25 reached the 232.50 short strike. 9.00 → 11.20. **First target win on a bullish structure** — Friday's half-day entry vindicated. |

### Opened

| Sym | Structure | Debit | Max loss | Mark @ close |
|---|---|---|---|---|
| SNDK | Dec18 92.5/110 BCS | 6.00 | $602 | closed same hour −$70 |
| ANT [EVENT] | Dec18 90/110 BCS | 9.30 | $930 | **+$160** |
| GOOGL | Dec18 287.5/305 BCS | 7.10 | $710 | **+$95** |
| CIFR | Dec11 6.5/7 BCS ×7 | 0.23 | ~$161 | collapsed; **PREMIUM_STOP triggered 15:58, EXIT_NOT_FILLED into the close — carries a live stop into tomorrow** |

### MARA — the stock sleeve's first trade (session nine)

**932 shares @ 5.83 ($5,433), stop 5.58, target 6.33**, opened 14:59:40 after the
sleeve's 13th council of the span. Red team MODIFY r6. Day-one mark −$37. The
sleeve's story changes from "0 trades in 8 sessions" to "1 in 9" — the Dec 4
cohort review's lead agenda item now has a live datapoint. Note for tomorrow: the
5.58 stop is **enforced by the desk's 2-minute monitor, not resident at the
broker** (the broker shows zero open orders).

### Transport wobble (minor, watch)

Three events Monday: 14:02 scan DNS failure, 15:21 ACCOUNT_READ_FAILED →
SCAN_ABORTED (the 14:45 scan's account read), and a 12-minute MONITOR_GAP logged
16:08 — the CIFR exit walk colliding with the 16:00 close plus a transport stall.
Self-recovered; nothing recurred overnight. Possibly ISP pre-work ahead of
tomorrow's planned outage; worth remembering if Tuesday's log looks odd before
05:00.

---

## 5. Findings

### F19 (new, MEDIUM) — TIME-rule day counter uses wall-clock days, not trading days

GDX's rule: *"At the close of the **second trading day**, exit unless GDX has
traded at or above 79.62."* It fired **Monday at the 09:30:44 open** with elapsed
logged as **"2.87 GTE 2.00"** — Fri 12:36 → Mon 09:30 is 68.9 wall-clock hours
÷ 24. The weekend counted. Correct semantics would have evaluated at **Tuesday's
close** (day one Mon, day two Tue). Two defects compound:

1. **Elapsed-days arithmetic counts calendar time** — any position carried over a
   weekend (or a holiday) has its TIME clock inflated by ~2 days.
2. **"At the close" fired at the open** — the F12 close-semantics family.

Same family, Friday: EWZ's VWAP hold-confirmation logged "held 114m" when 98 of
those minutes were an unmonitored sleep gap — wall-clock counting again, with no
notion of observed time. F13 fixed TIME-rule *parsing*; the *evaluation* clock was
never touched. Recommendation (operator-gated): compute elapsed **trading** days
from the market calendar and anchor "close of day N" checks to actual session
closes. **Proposed disposition: fold into the Dec 14 options review** (it is
execution/rule geometry, same bucket as F12/F18) — unless you want it standalone.

### F20 (new, LOW-MEDIUM) — the desk has no early-close calendar

Friday the desk opened GDX and CRWD at 12:36/12:38 against a 13:00 close it
believed was 16:00, left NEW_TRADE_CUTOFF at 15:35, and ran its nightly on
schedule into a closed market. No harm done — CRWD became Monday's +$220 — but
entry timing assumed 3.5 hours of session that didn't exist, and the weekend then
inflated GDX's TIME clock (F19) on a position that had had 24 minutes of live
evaluation. Fix candidate: Alpaca's `/v2/calendar` returns actual session
open/close times; gate entries, the cutoff, and the nightly on it. **Next early
close: Dec 24.** Proposed: bundle with F19 into Dec 14.

### Standing-finding evidence updates

- **F12 (close-worded rules, monitor-only):** now **4-for-4** — GDX's close-worded
  TIME rule fired at the open. Monday's SNDK is the counter-example done right:
  a rule *worded* "immediately" firing immediately. The wording→behavior mapping
  is the issue, not the behavior.
- **F18 (exit limit-walk):** GDX exit added 2 episodes / 6 orders / 3.3 min,
  filled ≈$44/spread below the first rung; CRWD's target exit also needed 2
  episodes. Mild instances, constant pattern.
- **F5 (single-name concentration):** SNDK — bear puts Wed (−110, −295), bull call
  Mon (−70): three trades, both directions, four sessions, −$475, plus the Wed
  double-entry. One name produced a third of the restart span's realized losses.

### Observations (no action)

- **Red team has issued 0 PASS since the restart** (25 MODIFY, 3 VETO across days
  5–9). A uniform −0.12/−0.15 haircut on every trade is a tax, not a filter —
  calibration question for Dec 14.
- First correct premarket regime call (Mon RISK_ON 0.66).
- Post-close stale-quote WARN batch and premarket EXIT_DECISION repeats (12 rows
  Mon) remain the known cosmetic noise.

---

## 6. Tomorrow: planned internet outage, Tue Dec 1, 05:00–~13:00 ET

Operator-scheduled. What the Wed 11-25 precedent says to expect: a JOB_FAILED
wall (~240 events at 2-min cadence), **no 08:45 premarket brief** (first-ever
blind brief — expect an ERROR and a session that starts without a regime call),
morning scans aborting (SCAN_ABORTED, as 15:21 Monday), **no new entries while
blind**, guard 08:20 firing locally and exiting 0 (the heartbeat stays fresh
through transport failures — no false restart), F16 blocking every stale-quote
exit evaluation, and on reconnect ~13:00: exits re-evaluate on first fresh
quotes, scans resume within the hour.

The book riding blind, and what it can cost:

| Position | Size | Blind exposure |
|---|---|---|
| **MARA 932 sh** | $5,396 | **The one to watch.** Stop 5.58 is desk-enforced, not at the broker — a breach before ~13:00 is not acted on. Stop honored ≈ −$233; a 10 % gap-down ≈ −$540; the stop caps nothing while blind. |
| CIFR 6.5/7 ×7 | ~$49 mark | Stop already triggered and unfilled; exits on reconnect. ≤ ~$110 further downside to max loss. |
| ANT 90/110 | +$160 mark | Defined risk; −$930 absolute max from entry. |
| GOOGL 287.5/305 | +$95 mark | Defined risk; −$710 absolute max from entry. |
| 7 ETF legs | $26.9k | No stops by design; beta rides as always. |

Operator options before 05:00 (entirely your call): do nothing — paper account,
defined-risk options, MARA's realistic bad case is a few hundred paper dollars —
or manually trim/close MARA at the Alpaca dashboard tonight or premarket. Caveat
on manual action: the desk doesn't know about external fills; at reconnect it
will find the position changed and log reconciliation noise. Nothing in the desk
needs changing for this outage, and nothing was changed.

A read-only check-in is armed for ~13:30 ET tomorrow to verify the reconnect and
report MARA/CIFR dispositions.

## 7. Going into Tuesday Dec 1

Open book: ANT, GOOGL, CIFR (stop pending) spreads + MARA stock + 7 ETF legs.
Guard 08:20 (local, unaffected by the outage). Scheduled reviews: **ETF cohort
Fri Dec 4** (stock-sleeve utilization — now with its first datapoint), **options
sizing Mon Dec 14** (F5/F10/F12/F18 queued; this review proposes adding
F19/F20 — say the word and the task prompt gets updated).
