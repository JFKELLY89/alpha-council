"""F27: one bad candidate must cost that candidate, never the scan.

On 2026-12-29 the 09:40 scan died whole: NMAD, SEC-injected with no
surviving evidence, fell to MOMENTUM via classify_track's fallback, and
CandidateFeatures' invariant (SEC_EVENT + MOMENTUM is forbidden) raised
out of the scanner loop. Two properties are pinned here:

  (a) isolation - a ValidationError inside build_candidate becomes a
      FEATURE_VALIDATION rejection and the loop continues;
  (b) the root cause - a SEC-injected symbol whose evidence evaporated
      is rejected explicitly (SEC_EVIDENCE_EVAPORATED), while the
      NEWS-injected fallback to MOMENTUM (which the model allows) and
      the SEC EVENT rescue both keep working.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest
import pytest_asyncio
from pydantic import ValidationError

import alpha_council.quant.scanner as scanner_mod
from alpha_council.db.engine import Database
from alpha_council.models.enums import CandidateTrack, Direction, DiscoverySource, GateStage
from alpha_council.quant.discovery import Stage0Result
from alpha_council.quant.indicators import IndicatorSet
from alpha_council.quant.scanner import FunnelScanner, ScanResult, _validation_detail
from alpha_council.quant.scoring import IntelSummary, build_candidate, classify_track

SCHEMA = Path("alpha_council/db/schema.sql")
NOW = datetime(2026, 12, 29, 14, 40, tzinfo=timezone.utc)

# pre_score_floor 99 stops every test at stage 1: option chains are never
# fetched, so the chain service can be a tripwire.
CONFIG: dict = {"tiers": {1: {"pre_score_floor": 99.0}}}


def _stage0(symbol: str, source: DiscoverySource,
            direction: int = 1) -> Stage0Result:
    return Stage0Result(
        symbol=symbol, fast_score=70.0, direction=direction,
        combined_direction=0.45 * direction, momentum=75.0,
        relative_volume=70.0, relative_strength=65.0, trend_regime=75.0,
        discovery_boost=40.0, source=source,
        indicators=IndicatorSet(symbol=symbol, as_of=NOW, last_price=100.0,
                                bars_used=100),
        metrics={"rvol": 2.0, "rs15": 0.004, "rs60": 0.008, "data_gaps": 0},
    )


class StubDiscovery:
    def __init__(self, stage0: list[Stage0Result]):
        self._stage0 = stage0

    async def refresh(self, now=None):
        return [s.symbol for s in self._stage0]

    async def stage0(self, symbols, top_n=30, now=None):
        return self._stage0

    async def persist(self, *args, **kwargs):
        return None

    async def persist_rejections(self, *args, **kwargs):
        return None


class TripwireChains:
    async def fetch(self, *args, **kwargs):  # pragma: no cover - guard
        raise AssertionError("option chains must not be fetched at floor 99")


def _scanner(stage0: list[Stage0Result], db=None) -> FunnelScanner:
    return FunnelScanner(discovery=StubDiscovery(stage0),
                         chains=TripwireChains(), db=db, config=dict(CONFIG))


def _gates(result: ScanResult) -> dict[str, tuple[str, str, GateStage]]:
    return {sym: (gate, detail, stage)
            for sym, gate, detail, stage in result.rejections}


# ======================================================================
# the invariant itself (documents what the scanner is protecting against)
# ======================================================================

def test_model_forbids_sec_injected_momentum():
    with pytest.raises(ValidationError, match="SEC-injected"):
        build_candidate(_stage0("NMAD", DiscoverySource.SEC_EVENT),
                        IntelSummary(), CandidateTrack.MOMENTUM, as_of=NOW)


# ======================================================================
# (b) root cause: the evaporated SEC injection is rejected, not fatal
# ======================================================================

@pytest.mark.asyncio
async def test_nmad_replay_rejects_and_scan_survives():
    """The 2026-12-29 09:40 crash, replayed: NMAD is dropped with an
    explicit gate and the rest of the scan completes."""
    result = await _scanner([
        _stage0("NMAD", DiscoverySource.SEC_EVENT),   # no intel survived
        _stage0("NVDA", DiscoverySource.CORE),
    ]).run("scan_test", tier=1, intel_by_symbol={}, now=NOW)

    gates = _gates(result)
    gate, detail, stage = gates["NMAD"]
    assert gate == "SEC_EVIDENCE_EVAPORATED"
    assert "event_count=0" in detail
    assert stage is GateStage.PRESCORE
    assert [c.symbol for c in result.prescored] == ["NVDA"]


@pytest.mark.asyncio
async def test_news_injected_fallback_to_momentum_still_allowed():
    """The model only forbids the SEC combination; a news-injected symbol
    whose story evaporated legitimately rides MOMENTUM."""
    result = await _scanner([
        _stage0("ACME", DiscoverySource.ALPACA_NEWS),
    ]).run("scan_test", tier=1, intel_by_symbol={}, now=NOW)

    # It may still fall to the (deliberately high) score floor, but it
    # must be BUILT - neither dropped as evaporated nor crashed.
    gate = _gates(result).get("ACME", ("", "", None))[0]
    assert gate not in ("SEC_EVIDENCE_EVAPORATED", "FEATURE_VALIDATION")
    (candidate,) = result.prescored
    assert candidate.track is CandidateTrack.MOMENTUM


def test_sec_rescue_with_surviving_evidence_still_rides_event():
    intel = IntelSummary(event_count=1)
    assert classify_track(intel, DiscoverySource.SEC_EVENT,
                          Direction.BULLISH) is CandidateTrack.EVENT


# ======================================================================
# (a) isolation: any ValidationError costs one candidate, not the scan
# ======================================================================

@pytest.mark.asyncio
async def test_validation_error_rejects_one_candidate_not_the_scan(
        monkeypatch):
    real = build_candidate

    def exploding(stage0, intel, track, **kwargs):
        if stage0.symbol == "BAD":
            # A genuine ValidationError, produced by the real model.
            return real(_stage0("BAD", DiscoverySource.SEC_EVENT),
                        IntelSummary(), CandidateTrack.MOMENTUM, as_of=NOW)
        return real(stage0, intel, track, **kwargs)

    monkeypatch.setattr(scanner_mod, "build_candidate", exploding)
    result = await _scanner([
        _stage0("BAD", DiscoverySource.CORE),
        _stage0("NVDA", DiscoverySource.CORE),
    ]).run("scan_test", tier=1, intel_by_symbol={}, now=NOW)

    gate, detail, stage = _gates(result)["BAD"]
    assert gate == "FEATURE_VALIDATION"
    assert "SEC-injected" in detail
    assert stage is GateStage.PRESCORE
    assert [c.symbol for c in result.prescored] == ["NVDA"]


def test_validation_detail_is_one_line():
    try:
        build_candidate(_stage0("NMAD", DiscoverySource.SEC_EVENT),
                        IntelSummary(), CandidateTrack.MOMENTUM, as_of=NOW)
    except ValidationError as exc:
        detail = _validation_detail(exc)
    assert "\n" not in detail
    assert len(detail) <= 160
    assert "SEC-injected" in detail


# ======================================================================
# visibility: FEATURE_VALIDATION surfaces as WARN at persist time
# ======================================================================

@pytest_asyncio.fixture
async def db(tmp_path):
    database = Database(tmp_path / "test.db")
    await database.connect()
    await database.apply_schema(SCHEMA)
    # gate_rejections.config_version is a FK; the live desk seeds this
    # row at startup.
    await database.execute(
        "INSERT OR IGNORE INTO config_versions(config_version, activated_at,"
        " tier, scoring_json, risk_json, note) VALUES('v2.4', ?, 1,"
        " '{}', '{}', 'test')", (NOW.isoformat(),))
    yield database
    await database.close()


@pytest.mark.asyncio
async def test_feature_validation_warns_on_persist(db):
    scanner = _scanner([], db=db)
    result = ScanResult(scan_id="scan_warn", as_of=NOW, tier=1)
    result.rejections.append(
        ("BAD", "FEATURE_VALIDATION", "boom", GateStage.PRESCORE))
    await scanner.persist(result)

    row = await db.fetchone(
        "SELECT level, message, context_json FROM system_events "
        "WHERE event_type='FEATURE_VALIDATION_REJECTED'")
    assert row is not None
    assert row["level"] == "WARN"
    assert "scan survived" in row["message"]
    rej = await db.fetchone(
        "SELECT gate_id FROM gate_rejections WHERE scan_id='scan_warn'")
    assert rej["gate_id"] == "FEATURE_VALIDATION"


@pytest.mark.asyncio
async def test_routine_gates_do_not_warn(db):
    scanner = _scanner([], db=db)
    result = ScanResult(scan_id="scan_quiet", as_of=NOW, tier=1)
    result.rejections.append(
        ("NVDA", "PRE_SCORE_FLOOR", "62.0", GateStage.PRESCORE))
    await scanner.persist(result)

    row = await db.fetchone(
        "SELECT 1 FROM system_events "
        "WHERE event_type='FEATURE_VALIDATION_REJECTED'")
    assert row is None
