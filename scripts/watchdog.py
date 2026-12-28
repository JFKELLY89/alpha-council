"""F26: the external watchdog - the desk's dead-man's switch.

Runs as its own Windows scheduled task (AlphaCouncilWatchdog, weekdays
from 10:00 ET, repeating through the afternoon), deliberately OUTSIDE
the desk process: a frozen loop cannot report its own freeze, which is
exactly how Dec 22-25 cost four sessions in silence.

Read-only by design: it reads the F25 beacon and the database, decides
via alpha_council.liveness.watchdog_assess, and on a problem sends ONE
email per day (plus a Windows toast) through the same SMTP settings the
morning email uses. It never writes the desk's database, never starts
or stops the desk, never trades. Recovery stays where it lives: the
07:20 launcher guard and the F25 thaw catch-up.

Exit code 0 always (including after a sent alert); only an unexpected
crash exits nonzero, which Task Scheduler records as the last result.
"""
from __future__ import annotations

import smtplib
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from alpha_council.liveness import watchdog_assess  # noqa: E402
from alpha_council.settings import Settings  # noqa: E402
from alpha_council.utils.time import et_now, is_trading_day  # noqa: E402

DB_PATH = ROOT / "data" / "alpha_council.db"
BEACON = ROOT / "data" / "scheduler_heartbeat.txt"
ALERT_STAMP = ROOT / "data" / "watchdog_alert_sent.txt"
LOG = ROOT / "data" / "watchdog.log"

LIFECYCLE_EVENTS = ("SESSION_STARTED", "WAKE_RESUMED", "WAKE_CATCHUP")


def log_line(text: str) -> None:
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(f"{stamp} {text}\n")
    except OSError:
        pass


def beacon_age_seconds(now_utc: datetime) -> float | None:
    try:
        raw = BEACON.read_text(encoding="utf-8").strip()
        then = datetime.fromisoformat(raw)
        if then.tzinfo is None:
            then = then.replace(tzinfo=timezone.utc)
        return max(0.0, (now_utc - then).total_seconds())
    except (OSError, ValueError):
        try:
            mtime = BEACON.stat().st_mtime
            return max(0.0, now_utc.timestamp() - mtime)
        except OSError:
            return None


def read_db(start_utc_iso: str) -> tuple[int, bool, float | None, str]:
    """(scans_today, email_sent_today, seconds_since_lifecycle, note)."""
    try:
        con = sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro",
                              uri=True, timeout=10)
        con.row_factory = sqlite3.Row
        try:
            scans = con.execute(
                "SELECT COUNT(*) AS n FROM system_events "
                "WHERE event_type='INTEL_COLLECTED' AND occurred_at >= ?",
                (start_utc_iso,)).fetchone()["n"]
            email = con.execute(
                "SELECT COUNT(*) AS n FROM system_events "
                "WHERE event_type='MORNING_EMAIL_SENT' AND occurred_at >= ?",
                (start_utc_iso,)).fetchone()["n"]
            marks = ",".join("?" for _ in LIFECYCLE_EVENTS)
            row = con.execute(
                f"SELECT MAX(occurred_at) AS newest FROM system_events "
                f"WHERE event_type IN ({marks})",
                LIFECYCLE_EVENTS).fetchone()
            since = None
            if row and row["newest"]:
                newest = datetime.fromisoformat(row["newest"])
                since = (datetime.now(timezone.utc) - newest).total_seconds()
            return int(scans), bool(email), since, "ok"
        finally:
            con.close()
    except sqlite3.Error as exc:
        # An unreadable database with a fresh beacon is odd but not an
        # emergency; with a stale beacon the beacon already alerts.
        return 0, False, None, f"db unreadable: {exc}"


def already_alerted(today_et: str) -> bool:
    try:
        return ALERT_STAMP.read_text(encoding="utf-8").strip() == today_et
    except OSError:
        return False


def send_alert(settings: Settings, subject: str, body: str) -> bool:
    if not settings.has_smtp():
        return False
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = settings.smtp_user
    msg["To"] = settings.morning_email_to
    msg.set_content(body)
    with smtplib.SMTP(settings.smtp_host, int(settings.smtp_port),
                      timeout=30) as server:
        server.starttls()
        server.login(settings.smtp_user,
                     settings.smtp_password.get_secret_value())
        server.send_message(msg)
    return True


def toast(subject: str) -> None:
    script = (
        "[Windows.UI.Notifications.ToastNotificationManager, "
        "Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null; "
        "$t=[Windows.UI.Notifications.ToastTemplateType]::ToastText02; "
        "$x=[Windows.UI.Notifications.ToastNotificationManager]::"
        "GetTemplateContent($t); "
        "$n=$x.GetElementsByTagName('text'); "
        "$n.Item(0).AppendChild($x.CreateTextNode('Alpha Council watchdog')) "
        "| Out-Null; "
        f"$n.Item(1).AppendChild($x.CreateTextNode('{subject}')) | Out-Null; "
        "[Windows.UI.Notifications.ToastNotificationManager]::"
        "CreateToastNotifier('Alpha Council').Show("
        "[Windows.UI.Notifications.ToastNotification]::new($x))")
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command", script],
                       capture_output=True, timeout=20, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


def main() -> int:
    now_et = et_now()
    now_utc = datetime.now(timezone.utc)
    today = now_et.date()
    trading = is_trading_day(today)

    start_et = now_et.replace(hour=0, minute=0, second=0, microsecond=0)
    start_utc_iso = start_et.astimezone(timezone.utc).isoformat()

    scans, email_sent, since_lifecycle, db_note = read_db(start_utc_iso)
    settings = Settings()
    finding = watchdog_assess(
        trading_day=trading, now_et=now_et,
        beacon_age_seconds=beacon_age_seconds(now_utc),
        scans_today=scans, email_sent_today=email_sent,
        smtp_configured=settings.has_smtp(),
        seconds_since_lifecycle=since_lifecycle,
        alerted_today=already_alerted(today.isoformat()))

    log_line(f"trading={trading} scans={scans} email={email_sent} "
             f"db={db_note} alert={finding.alert} "
             f"{'; '.join(finding.problems) or finding.note}")

    if not finding.alert:
        return 0

    subject = f"Alpha Council watchdog: {finding.problems[0]}"[:140]
    body = "\n".join([
        f"Watchdog check at {now_et:%Y-%m-%d %H:%M} ET found:",
        "",
        *[f"  - {p}" for p in finding.problems],
        "",
        f"Scans today: {scans}. Morning email sent: {email_sent}. "
        f"DB: {db_note}.",
        "",
        "What usually fixes it: open or reboot the laptop; the 07:20 task "
        "and the launcher guard restart a wedged desk on the next run. "
        "Nothing is trading while the desk is down - existing brackets "
        "live at the broker.",
        "",
        "This is the only watchdog email you will get today.",
    ])
    sent = False
    try:
        sent = send_alert(settings, subject, body)
    except (OSError, smtplib.SMTPException) as exc:
        log_line(f"alert send failed: {exc}")
    toast(finding.problems[0][:120])
    if sent:
        try:
            ALERT_STAMP.write_text(today.isoformat(), encoding="utf-8")
        except OSError:
            pass
    log_line(f"ALERT {'emailed' if sent else 'toast-only'}: {subject}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
