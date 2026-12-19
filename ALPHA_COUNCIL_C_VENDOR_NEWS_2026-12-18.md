# C + riders: the vendor-news lane and three week-one fixes

**Date:** 2026-12-18, Friday evening (operator word: "Implement C with the riders")
**Commit:** a566b55 · **Tests:** 704 passed (25 new) · **Restart:** SOP 21:14 ET, clean
**Prior art:** week review `DESK_WEEK_REVIEW_2026-12-14_18.md` §4 (the C/D decision package), F23 remediation `ALPHA_COUNCIL_F23_REMEDIATION_2026-12-14.md`

---

## 1. What shipped

### C — independent news vendors (`alpha_council/intelligence/vendors.py`, new)

F23's lesson was structural: the desk's only news-speed catalyst source was one
vendor relationship it did not control, and a silent provider swap starved the
EVENT track for a month. Week one then moved the binding constraint from
*supply* to *catalyst quality* — the PM kept abstaining for want of dated,
verified, **directional** catalysts, which 8-K filings often lack and news
wires carry.

Two adapters behind one `VendorNewsClient` interface, feeding the **same**
normalize → cluster → validate → score pipeline as Alpaca news:

| Vendor | Key (.env) | Free tier | Sweep shape |
|---|---|---|---|
| Finnhub | `FINNHUB_API_KEY` | ~60 req/min | per-symbol company news (cap 30, paced 1.05 s) + one market-wide general pull |
| Polygon | `POLYGON_API_KEY` | ~5 req/min | one global pull (limit 100), curated multi-ticker tags |

What the shared pipeline buys:

- **Cross-source corroboration, finally.** Clustering is title-fuzzy across
  sources, so a story carried by Alpaca's provider *and* a vendor forms a
  real multi-source cluster — structurally impossible on a single feed.
- **Union tagging.** Events now spawn from the union of a cluster's symbol
  tags, so the earliest copy's thin tagging (fiscal.ai: single-symbol) no
  longer caps what later copies know. The F23a guard still vets every
  (symbol, story) pair individually.
- **Outage resilience.** An Alpaca news failure now costs one lane, not the
  sweep — the exact failure mode F23 punished.
- **Contained failure.** A vendor error logs `VENDOR_NEWS_FAILED` and costs
  that vendor one sweep. A rejected key logs `VENDOR_NEWS_DISABLED` once and
  kills the adapter for the session — no nine-warnings-a-day.
- **Observability.** Startup logs `VENDOR_NEWS_STATUS` (active vs missing-key
  lanes); `INTEL_COLLECTED` context gains `by_source` and `vendor_errors`.

Config: `vendor_news:` block in `config/scoring.yaml` (enabled, providers,
`max_symbols_per_item: 8` so roundup listicles cannot spray tags). Keys load
through `Settings` (`safe_summary` reports present/missing, never values).

**The lane is parked until a key exists** — see §4. The desk runs unchanged
without one; tonight's startup printed
`VENDOR_NEWS_STATUS: 0 vendor(s) active: none (no key: finnhub, polygon)`.

### Rider 1 — F23-w1: the validator matches any distinctive token

Week one's kills included three **real** stories: a Citi leadership change
("Citi" ≠ `\bcitigroup\b`), the UNH Mangione sentencing ("UnitedHealthcare"
defeats the right word boundary of `unitedhealth`), and Disney+ items (the
phrase anchored on "walt"). The guard now accepts, in order:

1. the registered name phrase (unchanged, tier 1);
2. **any distinctive title token** — `distinctive_tokens()` drops corporate
   suffixes, generic leads, generic fillers (`entertainment`, `motors`, …)
   and common English words (`gold` — Barrick must not match bullion
   stories); tokens of 8+ letters also match as prefixes
   (`unitedhealth` → "UnitedHealthcare");
3. **press abbreviations** — a standalone story word (4+ chars, stop-listed
   words excluded) that prefixes a 7+-letter token: "Citi" → CITIGROUP.
   The reverse direction is deliberately absent, so "SpaceX" still cannot
   satisfy a title token `spac`, and "united" alone never satisfies
   UNITEDHEALTH (United Airlines stories stay dead).

**Replay against all 24 real kills logged since Dec 14** (live SEC map,
`scratchpad/replay_validator_kills.py`): the **6** genuinely-about-the-company
stories flip to pass (3 Citi, 2 Disney — including a Disney EVP share-sale,
a Form-4-class catalyst — and UNH/Mangione); all **18** wrong-company tags
still die (SpaceX→SPCX ×9, Carvolix→CVX, Amica→AMC, TELUS→T, Anglo
American→AAL, Decisive Dividend→DE, Airtel Money→AMC). Accepted residuals,
both deliberate: "Nubank" ≠ NU (2-letter token; prefix tolerance below 8
chars would be unsafe) and "Hong Kong Disneyland" ≠ DIS ("disney" is 6
letters; those stories are peripheral).

### Rider 2 — F24: direction-aware target audits

The exit auditor's `UNDERLYING_TARGET` comparator required bars to *touch*
the short strike, so IBIT's correct bear-put exit — bars [24.41, 24.67]
entirely **below** the 25.00 strike, the target met decisively — was graded
INCONSISTENT. The comparator now reads the proposal's direction (falling back
to spread geometry: long strike above short = bearish; then to the legacy
touch test): bearish target met when `low ≤ strike`, bullish when
`high ≥ strike`, tolerance unchanged. The IBIT false alarm is the pinned test.

### Rider 3 — the abstain cooldown is directional (root cause found)

The week doc scoped this as "options track lacks a post-abstain cooldown."
Investigation found the cooldown **exists** — the Dec-17 RKLB duplicate got
through because the rescore escape used `abs(new − then) ≥ 4` as "evidence
changed," and natural freshness decay (85.72 → 80.16 in 35 minutes, same
8-K) qualified. A catalyst that got *weaker* re-earned the council it had
just abstained from, for an identical abstention.

The escape is now directional in both places that had the bug: the options
seat allocator and the stock sleeve's `_abstained_recently`. Only evidence
**materially stronger** (`new − then ≥ abstain_rescore_delta`) re-earns a
seat; the skip event names both scores.

## 2. Verification

- **704/704 tests** (25 new in `tests/test_c_vendor_news_and_riders.py`:
  adapter shaping/transport mocks/auth-death, collect-pipeline merge +
  corroboration + outage resilience + guard-on-vendor-items, all six
  F23-w1 classes + regressions, five F24 direction cases, four cooldown
  cases). One pre-existing test caught a real gap mid-build — `GOLD` as a
  distinctive token — and drove the common-word screen.
- **Live replay** of every logged validator kill since Dec 14 (§1, rider 1).
- **SOP restart 21:14 ET:** 8 stopped → 0 → task exit 0; `CALENDAR_LOADED`
  (44 sessions into Feb 2027), 54 MCP tools, `VENDOR_NEWS_STATUS` (the new
  line, correct on first fire), `SESSION_STARTED` live max 25, **zero
  WARN/ERROR**, fresh heartbeat from the new lineage. Options book empty,
  7 ETF legs at the broker, nothing to restore.

## 3. What did NOT change

Floor 78, all Dec-11 gates and governor settings, D (the single-source
rescore — still shelved until mixed-lane data exists), `assert_paper_only`,
and every evolution-immutable knob. No vendor accounts were created; that
is the operator's action by standing rule.

## 4. Operator runbook: switching the lane on

1. Create a free account at **finnhub.io** (recommended first: 60 req/min
   allows per-symbol coverage) and/or **polygon.io**; copy the API key from
   the dashboard.
2. Add to `.env` (template lines already in `.env.example`):

   ```
   FINNHUB_API_KEY=<your key>
   POLYGON_API_KEY=<your key>
   ```

3. Say the word and I run the restart SOP. Startup then logs
   `VENDOR_NEWS_STATUS: N vendor(s) active: …`, and each scan's
   `INTEL_COLLECTED` shows the lane in `by_source`.

Either key alone works; both is better (corroboration across them). Until
then the desk trades exactly as it did this week: Alpaca news + EDGAR,
with the sharper validator, auditor, and cooldown already live.

## 5. Monday watch (first session on this code)

- `INTEL_COLLECTED` context carries `by_source` (alpaca_news only until keys
  land) and `vendor_errors` (should be absent/empty).
- F23-w1 flips: if Citi/UNH/Disney-class stories recur, they should now
  reach scoring as EVENT candidates instead of dying in `rejected_examples`.
- `COUNCIL_SKIP_RECENT_ABSTAIN` messages now read "score X vs Y then;
  evidence not materially improved" — decayed re-offers skipped.
- Dec 24 (Wed) remains the first live F20 early-close test (12:35 cutoff).
