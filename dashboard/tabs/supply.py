"""Intel Supply & Ops tab.

The December 2026 upgrade wave, read live from SQLite: the three-lane
vendor news supply (F23/C batch), the ticker-name validator, the
corroboration revival, off-universe injections, the 08:45 morning chain
(sweep -> brief -> email), regime/benchmark governance, and the F25
liveness pulse. Everything here is an event the desk already logs; the
tab adds no new instrumentation.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

from dashboard import queries, theme
from dashboard.formatting import empty_message, format_et

SOURCE_LABELS = {
    "alpaca_news": "Alpaca",
    "finnhub_news": "Finnhub",
    "polygon_news": "Massive (Polygon)",
    "sec_edgar": "SEC EDGAR",
}

STATUS_TYPES = (
    "VENDOR_NEWS_STATUS",
    "MORNING_EMAIL_STATUS",
    "MORNING_EMAIL_SENT",
    "REGIME_COMPUTED",
    "BENCHMARK_REPORT",
    "SCHEDULER_PULSE_STATUS",
)

MORNING_TYPES = (
    "PREMARKET_SWEEP",
    "PREMARKET_BRIEF",
    "MORNING_EMAIL_SENT",
    "MORNING_EMAIL_FAILED",
)

LIVENESS_TYPES = (
    "WAKE_RESUMED",
    "WAKE_CATCHUP",
    "JOB_MISSED",
    "GUARD_REPLACED",
    "SESSION_STARTED",
    "SCHEDULER_PULSE_STATUS",
    "VENDOR_NEWS_FAILED",
)


def _context(raw: Any) -> dict[str, Any]:
    try:
        parsed = json.loads(raw or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def _since_utc(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def _et_day(occurred_at: str) -> str:
    stamp = pd.to_datetime(occurred_at, utc=True)
    return stamp.tz_convert("America/New_York").strftime("%a %m-%d")


def _et_hhmm(occurred_at: str) -> str:
    stamp = pd.to_datetime(occurred_at, utc=True)
    return stamp.tz_convert("America/New_York").strftime("%m-%d %H:%M")


def _status_strip(database_path: str | Path) -> None:
    latest = queries.get_latest_events(database_path, STATUS_TYPES)
    rows = {row["event_type"]: row for _, row in latest.iterrows()}
    strip = st.columns(5)

    vendor = rows.get("VENDOR_NEWS_STATUS")
    strip[0].metric(
        "News vendors",
        vendor["message"].split(" vendor")[0] if vendor is not None else "0",
        help=vendor["message"] if vendor is not None else
        "No VENDOR_NEWS_STATUS event yet.",
    )

    email_status = rows.get("MORNING_EMAIL_STATUS")
    email_sent = rows.get("MORNING_EMAIL_SENT")
    email_value = "off"
    if email_status is not None:
        email_value = ("SMTP on" if "SMTP configured"
                       in email_status["message"] else "HTML only")
    strip[1].metric(
        "Morning email", email_value,
        delta=(f"last sent {format_et(email_sent['occurred_at'])}"
               if email_sent is not None else None),
        delta_color="off",
        help=email_status["message"] if email_status is not None else None,
    )

    regime = rows.get("REGIME_COMPUTED")
    regime_ctx = _context(regime["context_json"]) if regime is not None else {}
    strip[2].metric(
        "Regime", str(regime_ctx.get("trend", "n/a")),
        delta=(f"{regime_ctx.get('distance_pct', 0):+.2f}% vs SMA20"
               if regime is not None else None),
        delta_color="off",
        help=regime["message"] if regime is not None else None,
    )

    bench = rows.get("BENCHMARK_REPORT")
    bench_ctx = _context(bench["context_json"]) if bench is not None else {}
    desk_pct = bench_ctx.get("desk_return_pct")
    alpha_spy = bench_ctx.get("alpha_vs_spy_pct")
    strip[3].metric(
        "Desk vs baseline",
        f"{desk_pct:+.2f}%" if desk_pct is not None else "n/a",
        delta=(f"{alpha_spy:+.2f}% vs SPY" if alpha_spy is not None else None),
        help=bench["message"] if bench is not None else None,
    )

    beacon = Path(database_path).parent / "scheduler_heartbeat.txt"
    if beacon.exists():
        age = (datetime.now(timezone.utc)
               - datetime.fromtimestamp(beacon.stat().st_mtime,
                                        tz=timezone.utc)).total_seconds()
        strip[4].metric(
            "Loop beacon (F25)",
            f"{age:,.0f} s ago",
            help="The event loop rewrites this file every 60 s. The "
                 "launcher guard replaces the desk when it stays stale.",
        )
        if age > 600:
            st.warning(
                f"The scheduler beacon is {age / 60:,.0f} minutes old. If "
                "this machine has been awake, the event loop is wedged and "
                "the next guard run will replace the desk."
            )
    else:
        strip[4].metric(
            "Loop beacon (F25)", "not yet",
            help="data/scheduler_heartbeat.txt appears after the first "
                 "restart on the F25 build.",
        )


def _morning_chain(database_path: str | Path) -> None:
    st.markdown("#### The 08:45 morning chain")
    events = queries.get_events_of_types(
        database_path, MORNING_TYPES, _since_utc(10), limit=120)
    if events.empty:
        st.info(empty_message("morning chain"))
        return
    days: dict[str, dict[str, str]] = {}
    for _, row in events.sort_values("occurred_at").iterrows():
        day = _et_day(row["occurred_at"])
        entry = days.setdefault(day, {"Day": day})
        ctx = _context(row["context_json"])
        if row["event_type"] == "PREMARKET_SWEEP":
            entry["Sweep"] = (
                f"{ctx.get('fetched', '?')} raw / "
                f"{ctx.get('events', '?')} events / "
                f"{ctx.get('validation_rejected', '?')} killed")
        elif row["event_type"] == "PREMARKET_BRIEF":
            entry["Brief"] = row["message"]
        elif row["event_type"] == "MORNING_EMAIL_SENT":
            entry["Email"] = f"sent {_et_hhmm(row['occurred_at'])[-5:]} ET"
        elif row["event_type"] == "MORNING_EMAIL_FAILED":
            entry["Email"] = f"FAILED: {row['message'][:60]}"
    frame = pd.DataFrame(list(days.values())[::-1])
    for column in ("Sweep", "Brief", "Email"):
        if column not in frame.columns:
            frame[column] = "—"
    st.dataframe(frame[["Day", "Sweep", "Brief", "Email"]].fillna("—"),
                 width="stretch", hide_index=True)
    st.caption(
        "Sweep (cf186a4) fills intelligence_events with the actual "
        "overnight before the brief composes; the email (7bc86aa) "
        "translates the brief for the operator's inbox. A missing day "
        "means the machine was asleep or the market was closed."
    )


def _supply_charts(database_path: str | Path) -> None:
    st.markdown("#### News supply per scan")
    intel = queries.get_events_of_types(
        database_path, ("INTEL_COLLECTED",), _since_utc(7), limit=90)
    if intel.empty:
        st.info(empty_message("intel"))
        return
    palette = theme.active_palette()
    supply_rows: list[dict[str, Any]] = []
    kill_rows: list[dict[str, Any]] = []
    for _, row in intel.sort_values("occurred_at").iterrows():
        ctx = _context(row["context_json"])
        scan = _et_hhmm(row["occurred_at"])
        for source, count in (ctx.get("by_source") or {}).items():
            supply_rows.append({
                "Scan": scan,
                "Source": SOURCE_LABELS.get(source, source),
                "Items": count,
            })
        kill_rows.append({
            "Scan": scan,
            "Killed": ctx.get("validation_rejected", 0),
            "Events": ctx.get("events", 0),
        })
    chart_col, kills_col = st.columns([3, 2])
    with chart_col:
        figure = px.bar(
            pd.DataFrame(supply_rows), x="Scan", y="Items", color="Source",
            color_discrete_map={
                "Alpaca": palette.blue,
                "Finnhub": palette.gold,
                "Massive (Polygon)": palette.purple,
            },
        )
        figure.update_layout(margin=dict(l=10, r=10, t=25, b=10),
                             legend_title_text="")
        theme.plot(figure, height=330)
        st.caption(
            "Items fetched per scan by lane. Before Dec 21 there was one "
            "lane; a missing color is a vendor outage costing one scan, "
            "not a dead desk (F23's lesson, by design)."
        )
    with kills_col:
        kills = pd.DataFrame(kill_rows)
        figure = go.Figure()
        figure.add_bar(x=kills["Scan"], y=kills["Killed"],
                       name="Wrong-ticker kills",
                       marker_color=palette.muted)
        figure.add_scatter(x=kills["Scan"], y=kills["Events"],
                           name="Events persisted", mode="lines+markers",
                           line={"color": palette.green})
        figure.update_layout(margin=dict(l=10, r=10, t=25, b=10),
                             legend=dict(orientation="h", y=1.1))
        theme.plot(figure, height=330)
        st.caption(
            "The F23a validator kills wrong-company tags before they "
            "become catalysts (SpaceX stories tagged NVDA, and friends)."
        )


def _corroboration(database_path: str | Path) -> None:
    st.markdown("#### Corroboration, revived")
    daily = queries.get_corroboration_daily(database_path, "2026-11-20")
    if daily.empty:
        st.info(empty_message("intelligence"))
        return
    palette = theme.active_palette()
    figure = go.Figure()
    figure.add_scatter(x=daily["day"], y=daily["events"],
                       name="Intelligence events", mode="lines",
                       line={"color": palette.muted})
    figure.add_scatter(x=daily["day"], y=daily["corroborated"],
                       name="Corroboration ≥ 70", mode="lines",
                       fill="tozeroy", line={"color": palette.gold})
    figure.update_layout(margin=dict(l=10, r=10, t=25, b=10),
                         legend=dict(orientation="h", y=1.12))
    theme.plot(figure, height=300)
    st.caption(
        "A score ≥ 70 needs the same story from more than one source - "
        "structurally impossible from Nov 13 (Alpaca's silent provider "
        "swap, F23) until the Finnhub and Massive lanes went live on "
        "Dec 21."
    )


def _injections_and_durations(database_path: str | Path) -> None:
    left, right = st.columns(2)
    palette = theme.active_palette()
    with left:
        st.markdown("#### Off-universe injections")
        injections = queries.get_events_of_types(
            database_path, ("NEWS_INJECTION",), _since_utc(7), limit=90)
        if injections.empty:
            st.info(empty_message("injections"))
        else:
            rows = []
            for _, row in injections.sort_values("occurred_at").iterrows():
                ctx = _context(row["context_json"])
                scan = _et_hhmm(row["occurred_at"])
                rows.append({"Scan": scan, "Lane": "News",
                             "Injections": ctx.get("news", 0)})
                rows.append({"Scan": scan, "Lane": "SEC filings",
                             "Injections": ctx.get("sec", 0)})
            figure = px.bar(
                pd.DataFrame(rows), x="Scan", y="Injections", color="Lane",
                barmode="group",
                color_discrete_map={"News": palette.gold,
                                    "SEC filings": palette.blue},
            )
            figure.update_layout(margin=dict(l=10, r=10, t=25, b=10),
                                 legend_title_text="")
            theme.plot(figure, height=300)
            st.caption(
                "Catalysts for symbols outside the scanned universe, "
                "injected into discovery. The news lane was dead for five "
                "weeks until the vendor supply revived it on Dec 21; the "
                "SEC lane is F23's EDGAR global 8-K poll."
            )
    with right:
        st.markdown("#### Scan duration under the firehose")
        scans = queries.get_events_of_types(
            database_path, ("SCAN_COMPLETE",), _since_utc(7), limit=90)
        if scans.empty:
            st.info(empty_message("scans"))
        else:
            rows = []
            for _, row in scans.sort_values("occurred_at").iterrows():
                ctx = _context(row["context_json"])
                rows.append({
                    "Scan": _et_hhmm(row["occurred_at"]),
                    "Minutes": round(
                        float(ctx.get("duration_seconds", 0)) / 60.0, 1),
                })
            frame = pd.DataFrame(rows)
            figure = go.Figure()
            figure.add_scatter(x=frame["Scan"], y=frame["Minutes"],
                               mode="lines+markers", name="Duration",
                               line={"color": palette.blue})
            figure.add_hline(y=7.0, line_dash="dot",
                             line_color=palette.muted,
                             annotation_text="SCAN_SLOW line (7 min)")
            figure.update_layout(margin=dict(l=10, r=10, t=25, b=10),
                                 showlegend=False)
            theme.plot(figure, height=300)
            st.caption(
                "Three news lanes added ~90 s per scan (Finnhub's "
                "per-symbol pacing). Budget is 15 minutes; the slow-scan "
                "warning fires at 7."
            )


def _governance(database_path: str | Path) -> None:
    st.markdown("#### Seat filters (floor 78 · EVENT-only options · regime gate)")
    seats = queries.get_events_of_types(
        database_path, ("COUNCIL_SEAT_FILTERS",), _since_utc(7), limit=30)
    if seats.empty:
        st.info(empty_message("seat filters"))
        return
    display = pd.DataFrame({
        "When (ET)": seats["occurred_at"].map(_et_hhmm),
        "What the gates did": seats["message"],
    })
    st.dataframe(display, width="stretch", hide_index=True)
    st.caption(
        "Why candidates did not become councils: the effectiveness batch "
        "(Dec 11) made every refusal explicit. An empty day means no scan "
        "produced finalists, not silence."
    )


def _liveness_log(database_path: str | Path) -> None:
    st.markdown("#### Liveness & gaps (F25)")
    events = queries.get_events_of_types(
        database_path, LIVENESS_TYPES, _since_utc(14), limit=60)
    if events.empty:
        st.info(empty_message("liveness"))
        return
    display = pd.DataFrame({
        "When (ET)": events["occurred_at"].map(_et_hhmm),
        "Level": events["level"],
        "Event": events["event_type"],
        "Message": events["message"],
    })
    st.dataframe(display, width="stretch", hide_index=True)
    st.caption(
        "The Dec 22-25 lost week left no trace here - misfire skips went "
        "only to stderr while Modern Standby froze the loop. JOB_MISSED, "
        "WAKE_RESUMED and WAKE_CATCHUP now record every freeze and what "
        "the catch-up did about it; GUARD_REPLACED records the launcher "
        "replacing a wedged desk."
    )


def render(database_path: str | Path) -> None:
    st.subheader("Intel Supply & Ops")
    st.caption(
        "The Dec 11-26 upgrade wave, live: three vendor news lanes + "
        "EDGAR, the wrong-ticker validator, corroboration, off-universe "
        "injections, the 08:45 morning chain, governance gates, and the "
        "F25 scheduler pulse."
    )
    _status_strip(database_path)
    st.divider()
    _morning_chain(database_path)
    st.divider()
    _supply_charts(database_path)
    st.divider()
    _corroboration(database_path)
    st.divider()
    _injections_and_durations(database_path)
    st.divider()
    _governance(database_path)
    st.divider()
    _liveness_log(database_path)
