"""F26: the external watchdog's judgment (pure logic).

The Dec 22-25 outage ran four days in silence; these tests pin the
conditions under which the watchdog screams, stays quiet, and - just as
important - gives a recovering desk room to catch up instead of paging
the operator about a thaw F25 is already handling.
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from alpha_council.liveness import WatchdogFinding, watchdog_assess

ET = ZoneInfo("America/New_York")


def at(hour: int, minute: int = 0) -> datetime:
    # Mon 2026-12-28, a normal trading day.
    return datetime(2026, 12, 28, hour, minute, tzinfo=ET)


def assess(**overrides) -> WatchdogFinding:
    base = dict(
        trading_day=True, now_et=at(10, 30),
        beacon_age_seconds=30.0, scans_today=2, email_sent_today=True,
        smtp_configured=True, seconds_since_lifecycle=7200.0,
        alerted_today=False)
    base.update(overrides)
    return watchdog_assess(**base)


def test_healthy_desk_is_quiet():
    finding = assess()
    assert not finding.alert
    assert finding.problems == []


def test_non_trading_day_never_alerts():
    finding = assess(trading_day=False, beacon_age_seconds=None,
                     scans_today=0, email_sent_today=False)
    assert not finding.alert


def test_before_window_never_alerts():
    finding = assess(now_et=at(9, 40), beacon_age_seconds=9999.0)
    assert not finding.alert


def test_one_alert_per_day():
    finding = assess(alerted_today=True, beacon_age_seconds=9999.0)
    assert not finding.alert


def test_stale_beacon_alerts():
    finding = assess(beacon_age_seconds=1200.0)
    assert finding.alert
    assert "frozen or down" in finding.problems[0]


def test_missing_beacon_alerts():
    finding = assess(beacon_age_seconds=None)
    assert finding.alert
    assert "no scheduler beacon" in finding.problems[0]


def test_alive_but_no_scan_alerts():
    finding = assess(scans_today=0)
    assert finding.alert
    assert "no scan has run today" in finding.problems[0]


def test_recent_thaw_gets_grace():
    # Desk woke 5 minutes ago; F25 catch-up is in flight.
    finding = assess(scans_today=0, email_sent_today=False,
                     seconds_since_lifecycle=300.0)
    assert not finding.alert
    assert "catch-up" in finding.note


def test_missing_email_alerts_when_scans_fine():
    finding = assess(email_sent_today=False)
    assert finding.alert
    assert "morning email" in finding.problems[0]


def test_missing_email_ignored_without_smtp():
    finding = assess(email_sent_today=False, smtp_configured=False)
    assert not finding.alert


def test_scan_problem_outranks_email_noise():
    # One alert; the scan failure is the story, not the email it implies.
    finding = assess(scans_today=0, email_sent_today=False)
    assert finding.alert
    assert len(finding.problems) == 1
    assert "no scan" in finding.problems[0]
