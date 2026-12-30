"""Plain-English analytics insights and chart data (v3.0)."""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from typing import Any

from app.engine.kanban import application_stage
from app.engine.learner import _salary_band_for_row

RESPONSE_OUTCOMES = ("interview", "in_progress", "offer", "rejected")
PROGRESS_OUTCOMES = ("interview", "in_progress", "offer")


def _parse(value: Any) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _pct(part: int, whole: int) -> float:
    return round(100.0 * part / whole, 1) if whole else 0.0


def _hbar_rows(items: list[dict[str, Any]], value_key: str, max_rows: int = 10) -> list[dict[str, Any]]:
    rows = sorted(items, key=lambda x: -float(x[value_key]))[:max_rows]
    top = max((float(r[value_key]) for r in rows), default=0.0) or 1.0
    for r in rows:
        r["width_pct"] = round(100.0 * float(r[value_key]) / top, 1)
    return rows


def compute_insights(conn: sqlite3.Connection, today: date | None = None, weeks: int = 10) -> dict[str, Any]:
    ref = today or date.today()
    apps = conn.execute("SELECT * FROM applications").fetchall()
    total = len(apps)

    responded = sum(1 for a in apps if a["outcome_category"] in RESPONSE_OUTCOMES)
    progressed = sum(1 for a in apps if a["outcome_category"] in PROGRESS_OUTCOMES)
    rejected = sum(1 for a in apps if a["outcome_category"] == "rejected")
    offers = sum(1 for a in apps if a["outcome_category"] == "offer")

    # Waiting applications and ageing
    waiting_days: list[int] = []
    stale: list[dict[str, Any]] = []
    ageing_buckets = {"0 to 7 days": 0, "8 to 14 days": 0, "15 to 30 days": 0, "Over 30 days": 0}
    for a in apps:
        if a["outcome_category"] not in ("awaiting", "no_response"):
            continue
        d = _parse(a["date_applied"])
        if d is None:
            continue
        days = max(0, (ref - d).days)
        if days > 180:
            continue
        waiting_days.append(days)
        if days <= 7:
            ageing_buckets["0 to 7 days"] += 1
        elif days <= 14:
            ageing_buckets["8 to 14 days"] += 1
        elif days <= 30:
            ageing_buckets["15 to 30 days"] += 1
        else:
            ageing_buckets["Over 30 days"] += 1
        if days > 14:
            stale.append(
                {
                    "id": int(a["id"]),
                    "employer": str(a["employer"]),
                    "role": str(a["role"]),
                    "days": days,
                    "followed_up": bool(a["followed_up_at"]),
                    "date_applied": d.isoformat(),
                }
            )
    stale.sort(key=lambda x: -int(x["days"]))
    avg_waiting = round(sum(waiting_days) / len(waiting_days), 1) if waiting_days else 0.0

    # Weekly momentum (Monday-based weeks)
    this_monday = ref - timedelta(days=ref.weekday())
    week_starts = [this_monday - timedelta(weeks=i) for i in range(weeks - 1, -1, -1)]
    weekly: list[dict[str, Any]] = []
    for ws in week_starts:
        we = ws + timedelta(days=6)
        submitted = sum(1 for a in apps if (d := _parse(a["date_applied"])) is not None and ws <= d <= we)
        responses = sum(
            1
            for a in apps
            if a["outcome_category"] in RESPONSE_OUTCOMES
            and (d := _parse(a["outcome_date"])) is not None
            and ws <= d <= we
        )
        weekly.append(
            {
                "week_start": ws.isoformat(),
                "label": ws.strftime("%d %b"),
                "submitted": submitted,
                "responses": responses,
            }
        )
    max_week = max([max(int(w["submitted"]), int(w["responses"])) for w in weekly] + [1])
    chart_h = 160
    slot = 56
    for i, w in enumerate(weekly):
        w["x"] = 40 + i * slot
        w["h_sub"] = round(chart_h * int(w["submitted"]) / max_week, 1)
        w["h_resp"] = round(chart_h * int(w["responses"]) / max_week, 1)
        w["y_sub"] = round(20 + chart_h - w["h_sub"], 1)
        w["y_resp"] = round(20 + chart_h - w["h_resp"], 1)
    weekly_width = 40 + slot * len(weekly) + 10
    this_week = int(weekly[-1]["submitted"]) if weekly else 0
    prev_week = int(weekly[-2]["submitted"]) if len(weekly) > 1 else 0
    last4 = [int(w["submitted"]) for w in weekly[-5:-1]]
    avg_prev4 = round(sum(last4) / len(last4), 1) if last4 else 0.0

    # Funnel
    shortlist_count = int(
        conn.execute("SELECT COUNT(*) FROM tracker_items WHERE list_type = 'shortlist'").fetchone()[0]
    )
    shortlist_count += int(
        conn.execute("SELECT COUNT(*) FROM jobs WHERE user_status = 'shortlisted'").fetchone()[0]
    )
    applied_total = total
    in_progress = sum(1 for a in apps if application_stage(a) == "in_progress")
    funnel_items = [
        {"label": "Shortlist", "value": shortlist_count, "colour": "#0ea5e9"},
        {"label": "Applied (all time)", "value": applied_total, "colour": "#6366f1"},
        {"label": "In progress / interview", "value": in_progress + offers, "colour": "#10b981"},
        {"label": "Offer", "value": offers, "colour": "#059669"},
        {"label": "Rejected", "value": rejected, "colour": "#ef4444"},
    ]
    funnel = _hbar_rows([dict(f) for f in funnel_items], "value", max_rows=10)
    order = {f["label"]: i for i, f in enumerate(funnel_items)}
    funnel.sort(key=lambda f: order[f["label"]])

    # Response rate by source
    by_source: dict[str, dict[str, int]] = {}
    for a in apps:
        src = str(a["source_board"] or "other")
        b = by_source.setdefault(src, {"applications": 0, "responses": 0, "progressed": 0})
        b["applications"] += 1
        if a["outcome_category"] in RESPONSE_OUTCOMES:
            b["responses"] += 1
        if a["outcome_category"] in PROGRESS_OUTCOMES:
            b["progressed"] += 1
    source_rows = [
        {
            "label": k.replace("_", " "),
            "applications": v["applications"],
            "responses": v["responses"],
            "progressed": v["progressed"],
            "response_rate": _pct(v["responses"], v["applications"]),
        }
        for k, v in by_source.items()
    ]
    source_rows = _hbar_rows(source_rows, "applications", max_rows=12)
    for r in source_rows:
        r["resp_width_pct"] = round(float(str(r["width_pct"])) * float(str(r["response_rate"])) / 100.0, 1)

    # Salary bands
    by_band: dict[str, dict[str, int]] = {}
    for a in apps:
        band = _salary_band_for_row(a)
        b = by_band.setdefault(band, {"applications": 0, "progressed": 0})
        b["applications"] += 1
        if a["outcome_category"] in PROGRESS_OUTCOMES:
            b["progressed"] += 1
    band_rows = [
        {"label": k.replace("_", " "), "applications": v["applications"], "progressed": v["progressed"]}
        for k, v in by_band.items()
    ]
    band_rows = _hbar_rows(band_rows, "applications", max_rows=10)

    ageing_rows = _hbar_rows(
        [{"label": k, "value": v} for k, v in ageing_buckets.items()], "value", max_rows=4
    )
    order_age = list(ageing_buckets)
    ageing_rows.sort(key=lambda r: order_age.index(r["label"]))
    for r in ageing_rows:
        r["stale"] = r["label"] in ("15 to 30 days", "Over 30 days")

    response_rate = _pct(responded, total)
    interview_conversion = _pct(progressed, total)
    progressed_of_responded = _pct(progressed, responded)

    # Plain-English summary
    summary: list[str] = []
    if total:
        summary.append(
            f"You have sent {total} applications. {responded} ({response_rate}%) have had a response, "
            f"and {progressed} ({interview_conversion}%) reached an interview, call, assessment or offer."
        )
    else:
        summary.append(
            "No applications are tracked yet. Import your tracker or sync Google Sheets to see insights."
        )
    if responded:
        summary.append(
            f"Of the applications that got a response, {progressed_of_responded}% moved forward rather than being rejected."
        )
    if ref.weekday() == 0 and this_week == 0:
        summary.append(
            f"This week has only just started. Last week you submitted {prev_week} applications. Your average over the previous four weeks is {avg_prev4} per week."
        )
    else:
        if this_week > prev_week:
            momentum = f"up from {prev_week} last week"
        elif this_week < prev_week:
            momentum = f"down from {prev_week} last week"
        else:
            momentum = f"the same as last week ({prev_week})"
        summary.append(
            f"This week so far you have submitted {this_week} applications, {momentum}. Your average over the previous four weeks is {avg_prev4} per week."
        )
    if waiting_days:
        summary.append(
            f"{len(waiting_days)} applications are still waiting for a reply, for {avg_waiting} days on average. "
            f"{len(stale)} have waited more than 14 days."
        )

    stale_unfollowed = [s for s in stale if not s["followed_up"]]
    if in_progress:
        next_action = f"Prepare for your {in_progress} active interview or in-progress application(s) first."
        bottleneck = "Active interview stages need preparation"
    elif stale_unfollowed:
        next_action = (
            f"Follow up on {len(stale_unfollowed)} application(s) waiting over 14 days, starting with "
            f"{stale_unfollowed[0]['employer']} ({stale_unfollowed[0]['days']} days)."
        )
        bottleneck = "Applications waiting over 14 days without a follow-up"
    elif shortlist_count:
        next_action = f"Work through your shortlist of {shortlist_count} roles and apply to the best fits."
        bottleneck = "Shortlisted roles not yet applied for"
    else:
        next_action = "Find fresh leads from Search, then review the best fits."
        bottleneck = "No fresh leads in the pipeline"
    if this_week < avg_prev4 and total:
        bottleneck = "Application momentum is slower than your recent average"

    return {
        "total": total,
        "responded": responded,
        "progressed": progressed,
        "rejected": rejected,
        "offers": offers,
        "response_rate": response_rate,
        "interview_conversion": interview_conversion,
        "progressed_of_responded": progressed_of_responded,
        "waiting_count": len(waiting_days),
        "avg_waiting_days": avg_waiting,
        "stale": stale,
        "stale_count": len(stale),
        "this_week": this_week,
        "prev_week": prev_week,
        "avg_prev4": avg_prev4,
        "shortlist_count": shortlist_count,
        "in_progress": in_progress,
        "summary_lines": summary,
        "next_action": next_action,
        "bottleneck": bottleneck,
        "funnel": funnel,
        "weekly": weekly,
        "weekly_width": weekly_width,
        "weekly_max": max_week,
        "sources": source_rows,
        "salary_bands": band_rows,
        "ageing": ageing_rows,
    }
