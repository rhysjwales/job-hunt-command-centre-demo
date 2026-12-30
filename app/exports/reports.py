"""v3.0 reporting: Weekly Executive Job Hunt Report and Jobcentre evidence CSV with activity log."""

from __future__ import annotations

import csv
import html
import io
import json
import sqlite3
from datetime import date, timedelta
from typing import Any

from app.config import Settings, get_settings
from app.db import utc_now_iso
from app.engine.insights import compute_insights
from app.engine.kanban import application_stage
from app.engine.normalize import clean_generated_text
from app.exports.pdf import render_html_to_pdf


def _uk(value: Any) -> str:
    if not value:
        return ""
    try:
        return date.fromisoformat(str(value)[:10]).strftime("%d %b %Y")
    except ValueError:
        return clean_generated_text(str(value))


def _e(value: Any) -> str:
    return html.escape(clean_generated_text("" if value is None else str(value)))


def _md(value: Any) -> str:
    return clean_generated_text(str(value or "")).replace("|", "/").replace("\n", " ")


def build_weekly_report_data(
    conn: sqlite3.Connection,
    week_ending: date | None = None,
) -> dict[str, Any]:
    """Collect the data for the weekly executive report covering the 7 days ending on week_ending."""
    end = week_ending or date.today()
    start = end - timedelta(days=6)
    prev_start = start - timedelta(days=7)
    prev_end = start - timedelta(days=1)
    insights = compute_insights(conn, today=end)

    def apps_between(a: date, b: date) -> list[sqlite3.Row]:
        return conn.execute(
            """
            SELECT * FROM applications
            WHERE date_applied IS NOT NULL AND date_applied >= ? AND date_applied <= ?
            ORDER BY date_applied DESC, id DESC
            """,
            (a.isoformat(), b.isoformat()),
        ).fetchall()

    submitted = apps_between(start, end)
    prev_submitted = apps_between(prev_start, prev_end)
    outcomes = conn.execute(
        """
        SELECT * FROM applications
        WHERE outcome_date IS NOT NULL AND outcome_date >= ? AND outcome_date <= ?
          AND outcome_category IN ('rejected', 'interview', 'in_progress', 'offer', 'withdrawn', 'closed')
        ORDER BY outcome_date DESC
        """,
        (start.isoformat(), end.isoformat()),
    ).fetchall()
    active = [
        dict(a)
        for a in conn.execute(
            "SELECT * FROM applications ORDER BY COALESCE(outcome_date, date_applied) DESC"
        ).fetchall()
        if application_stage(a) in ("in_progress", "offer") and not str(a["kanban_stage"] or "")
    ]
    stalled = [s for s in insights["stale"] if not s["followed_up"]]
    shortlist = [
        dict(r)
        for r in conn.execute(
            "SELECT role, employer, location_work_pattern, priority, closing_date, url FROM tracker_items WHERE list_type = 'shortlist' AND kanban_stage IN ('', 'shortlist') ORDER BY CASE priority WHEN 'High' THEN 0 WHEN 'Medium' THEN 1 ELSE 2 END, id DESC LIMIT 12"
        ).fetchall()
    ]
    top_jobs = [
        dict(r)
        for r in conn.execute(
            "SELECT id, title, company, location, fit_score, recommendation, source FROM jobs WHERE user_status != 'dismissed' AND (dedupe_status = 'new' OR dedupe_override = 1) ORDER BY fit_score DESC LIMIT 8"
        ).fetchall()
    ]
    imports = conn.execute(
        "SELECT COALESCE(SUM(inserted_count), 0) FROM search_import_runs WHERE channel != 'seed' AND created_at >= ? AND created_at <= ?",
        (start.isoformat(), (end + timedelta(days=1)).isoformat()),
    ).fetchone()[0]

    focus: list[str] = []
    if active:
        focus.append(
            f"Prepare for {len(active)} active interview or in-progress application(s) and note any dates due."
        )
    if stalled:
        focus.append(f"Send follow-ups for {len(stalled)} application(s) that have waited more than 14 days.")
    if shortlist:
        focus.append(
            f"Apply to the strongest of the {insights['shortlist_count']} shortlisted roles, starting with High priority."
        )
    focus.append("Open Search, check the job boards, and add any extra leads you find.")
    focus.append(
        "Focus searches on IAM, Entra ID, SailPoint and AI or cyber governance roles at GBP 30,000 to 50,000 in South Wales, Bristol or remote UK."
    )

    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "period_label": f"{_uk(start.isoformat())} to {_uk(end.isoformat())}",
        "insights": insights,
        "submitted": [dict(r) for r in submitted],
        "submitted_count": len(submitted),
        "prev_submitted_count": len(prev_submitted),
        "outcomes": [dict(r) for r in outcomes],
        "active": active,
        "stalled": stalled,
        "shortlist": shortlist,
        "top_jobs": top_jobs,
        "leads_imported": int(imports or 0),
        "focus": focus,
    }


def weekly_report_markdown(data: dict[str, Any]) -> str:
    ins = data["insights"]
    lines = [
        "# Weekly Executive Job Hunt Report",
        "",
        f"Alex Morgan | Week: {data['period_label']}",
        "",
        "## Executive summary",
        "",
    ]
    lines.extend(f"- {_md(s)}" for s in ins["summary_lines"])
    lines.append(f"- Main bottleneck: {_md(ins['bottleneck'])}")
    lines.append(f"- Next action: {_md(ins['next_action'])}")
    lines.extend(
        [
            "",
            "## Funnel KPIs",
            "",
            "| KPI | Value |",
            "|---|---|",
            f"| Applications submitted this week | {data['submitted_count']} (previous week {data['prev_submitted_count']}) |",
            f"| Total applications tracked | {ins['total']} |",
            f"| Response rate | {ins['response_rate']}% ({ins['responded']} responses) |",
            f"| Interview conversion rate | {ins['interview_conversion']}% ({ins['progressed']}) |",
            f"| Rejected | {ins['rejected']} |",
            f"| Offers | {ins['offers']} |",
            f"| Average days waiting | {ins['avg_waiting_days']} |",
            f"| Shortlisted roles | {ins['shortlist_count']} |",
            f"| New leads imported this week | {data['leads_imported']} |",
            "",
            f"## Active interviews and priorities ({len(data['active'])})",
            "",
        ]
    )
    if data["active"]:
        lines.append("| Employer | Role | Status | Outcome date |")
        lines.append("|---|---|---|---|")
        for a in data["active"]:
            lines.append(
                f"| {_md(a['employer'])} | {_md(a['role'])} | {_md(a['status_raw'] or a['outcome_category'])} | {_uk(a['outcome_date'])} |"
            )
    else:
        lines.append("No active interview stages recorded.")
    lines.extend(["", f"## Stalled applications needing follow-up ({len(data['stalled'])})", ""])
    if data["stalled"]:
        lines.append("| Employer | Role | Applied | Days waiting |")
        lines.append("|---|---|---|---|")
        for s in data["stalled"][:20]:
            lines.append(
                f"| {_md(s['employer'])} | {_md(s['role'])} | {_uk(s['date_applied'])} | {s['days']} |"
            )
    else:
        lines.append("No applications have waited more than 14 days without a follow-up.")
    lines.extend(["", f"## Outcomes recorded this week ({len(data['outcomes'])})", ""])
    if data["outcomes"]:
        for o in data["outcomes"]:
            lines.append(
                f"- {_uk(o['outcome_date'])}: {_md(o['employer'])} - {_md(o['role'])} ({_md(o['status_raw'] or o['outcome_category'])})"
            )
    else:
        lines.append("No outcomes recorded this week.")
    lines.extend(["", "## Next-week search focus", ""])
    lines.extend(f"- {_md(f)}" for f in data["focus"])
    if data["top_jobs"]:
        lines.extend(["", "Top scoring leads in Jobs triage:", ""])
        for j in data["top_jobs"]:
            lines.append(
                f"- {_md(j['company'])} - {_md(j['title'])} (fit {j['fit_score']}, {_md(j['recommendation'])})"
            )
    lines.extend(["", "Draft and export only. Nothing is submitted or sent automatically.", ""])
    return clean_generated_text("\n".join(lines))


def _table(headers: list[str], rows: list[list[Any]], empty: str) -> str:
    if not rows:
        return f"<p class='note'>{html.escape(empty)}</p>"
    head = "".join(f"<th>{html.escape(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{_e(c)}</td>" for c in r) + "</tr>" for r in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


REPORT_CSS = """
  @page { size: A4 portrait; margin: 12mm 10mm; }
  * { box-sizing: border-box; }
  body { font-family: Carlito, Calibri, "Liberation Sans", Arial, sans-serif; font-size: 9pt; color: #1f2937; margin: 0; -webkit-print-color-adjust: exact; print-color-adjust: exact; }
  header { border-bottom: 2pt solid #0f766e; padding-bottom: 6pt; margin-bottom: 10pt; }
  h1 { margin: 0; font-size: 16pt; color: #1b365d; }
  h2 { font-size: 10pt; color: #1b365d; text-transform: uppercase; margin: 12pt 0 4pt 0; }
  .sub { margin: 2pt 0 0 0; color: #0f766e; font-weight: 700; }
  .cards { display: grid; grid-template-columns: repeat(4, 1fr); gap: 6pt; margin: 8pt 0; }
  .card { background: #f8fafc; border: 0.7pt solid #cbd5e1; border-left: 2.8pt solid #0f766e; border-radius: 3pt; padding: 5pt 7pt; }
  .card .num { font-size: 13.5pt; font-weight: 700; color: #1b365d; }
  .card .lbl { font-size: 7.4pt; color: #475569; text-transform: uppercase; }
  table { width: 100%; border-collapse: collapse; margin-bottom: 6pt; }
  th, td { border: 0.5pt solid #cbd5e1; padding: 3pt 4pt; text-align: left; vertical-align: top; }
  th { background: #e2e8f0; }
  .note { color: #475569; font-style: italic; }
  .callout { background: #ecfdf5; border-left: 3pt solid #10b981; padding: 5pt 8pt; }
"""


def weekly_report_html(data: dict[str, Any]) -> str:
    ins = data["insights"]
    summary = "".join(f"<li>{_e(s)}</li>" for s in ins["summary_lines"])
    doc = f"""<!DOCTYPE html>
<html lang="en-GB">
<head>
<meta charset="UTF-8">
<title>Weekly Executive Job Hunt Report ({_e(data["period_label"])})</title>
<style>{REPORT_CSS}</style>
</head>
<body>
<header>
  <h1>Weekly Executive Job Hunt Report</h1>
  <p class="sub">Alex Morgan | Week: {_e(data["period_label"])}</p>
</header>
<section class="cards">
  <div class="card"><div class="num">{data["submitted_count"]}</div><div class="lbl">Submitted in report week</div></div>
  <div class="card"><div class="num">{ins["response_rate"]}%</div><div class="lbl">Response rate</div></div>
  <div class="card"><div class="num">{ins["interview_conversion"]}%</div><div class="lbl">Interview conversion</div></div>
  <div class="card"><div class="num">{ins["avg_waiting_days"]}</div><div class="lbl">Average days waiting</div></div>
</section>
<h2>Executive summary</h2>
<ul>{summary}</ul>
<p class="callout"><strong>Main bottleneck:</strong> {_e(ins["bottleneck"])}<br><strong>Next action:</strong> {_e(ins["next_action"])}</p>
<h2>Funnel KPIs</h2>
{_table(["Stage", "Count"], [[f["label"], f["value"]] for f in ins["funnel"]], "No data.")}
<h2>Active interviews and priorities ({len(data["active"])})</h2>
{_table(["Employer", "Role", "Status", "Outcome date"], [[a["employer"], a["role"], a["status_raw"] or a["outcome_category"], _uk(a["outcome_date"])] for a in data["active"]], "No active interview stages recorded.")}
<h2>Stalled applications needing follow-up ({len(data["stalled"])})</h2>
{_table(["Employer", "Role", "Applied", "Days waiting"], [[s["employer"], s["role"], _uk(s["date_applied"]), s["days"]] for s in data["stalled"][:20]], "No applications have waited more than 14 days without a follow-up.")}
<h2>Outcomes recorded this week ({len(data["outcomes"])})</h2>
{_table(["Outcome date", "Employer", "Role", "Status"], [[_uk(o["outcome_date"]), o["employer"], o["role"], o["status_raw"] or o["outcome_category"]] for o in data["outcomes"]], "No outcomes recorded this week.")}
<h2>Next-week search focus</h2>
<ul>{"".join(f"<li>{_e(f)}</li>" for f in data["focus"])}</ul>
{_table(["Company", "Lead", "Fit", "Recommendation"], [[j["company"], j["title"], j["fit_score"], j["recommendation"]] for j in data["top_jobs"]], "No leads in Jobs triage.")}
<p class="note">Draft and export only. Nothing is submitted or sent automatically.</p>
</body>
</html>
"""
    return clean_generated_text(doc)


def generate_weekly_report_files(
    conn: sqlite3.Connection,
    week_ending: date | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    s = settings or get_settings()
    data = build_weekly_report_data(conn, week_ending)
    s.exports_dir.mkdir(parents=True, exist_ok=True)
    stem = f"weekly-report-{data['start']}-to-{data['end']}"
    html_path = s.exports_dir / f"{stem}.html"
    md_path = s.exports_dir / f"{stem}.md"
    pdf_path = s.exports_dir / f"{stem}.pdf"
    html_path.write_text(weekly_report_html(data), encoding="utf-8")
    md_path.write_text(weekly_report_markdown(data), encoding="utf-8")
    pdf_res = render_html_to_pdf(html_path, pdf_path, settings=s)
    meta = {"markdown_path": str(md_path), "start": data["start"], "end": data["end"]}
    cur = conn.execute(
        "INSERT INTO exports_log (export_type, job_id, title, html_path, pdf_path, meta_json, created_at) VALUES ('weekly_report', NULL, ?, ?, ?, ?, ?)",
        (
            f"Weekly Executive Report ({data['start']} to {data['end']})",
            str(html_path),
            str(pdf_path) if pdf_res.ok else "",
            json.dumps(meta),
            utc_now_iso(),
        ),
    )
    return {
        "export_id": int(cur.lastrowid or 0),
        "pdf_ok": pdf_res.ok,
        "pdf_message": pdf_res.message,
        "data": data,
    }


def jobcentre_activity_log(
    conn: sqlite3.Connection,
    from_date: str,
    to_date: str,
) -> list[dict[str, str]]:
    """Chronological activity log of applications and outcomes within a date range."""
    events: list[dict[str, str]] = []
    for r in conn.execute(
        """
        SELECT * FROM applications
        WHERE date_applied IS NOT NULL AND date_applied >= ? AND date_applied <= ?
        """,
        (from_date, to_date),
    ).fetchall():
        events.append(
            {
                "date": str(r["date_applied"]),
                "activity": "Application submitted",
                "employer": str(r["employer"]),
                "role": str(r["role"]),
                "detail": str(r["applied_via_raw"] or r["source_board"] or ""),
                "status": str(r["status_raw"] or r["outcome_category"] or ""),
            }
        )
    for r in conn.execute(
        """
        SELECT * FROM applications
        WHERE outcome_date IS NOT NULL AND outcome_date >= ? AND outcome_date <= ?
          AND outcome_category IN ('rejected', 'interview', 'in_progress', 'offer', 'withdrawn', 'closed')
        """,
        (from_date, to_date),
    ).fetchall():
        events.append(
            {
                "date": str(r["outcome_date"]),
                "activity": "Outcome recorded",
                "employer": str(r["employer"]),
                "role": str(r["role"]),
                "detail": str(r["outcome_category"]).replace("_", " "),
                "status": str(r["status_raw"] or ""),
            }
        )
    for r in conn.execute(
        """
        SELECT * FROM applications
        WHERE followed_up_at IS NOT NULL AND followed_up_at != '' AND substr(followed_up_at, 1, 10) >= ? AND substr(followed_up_at, 1, 10) <= ?
        """,
        (from_date, to_date),
    ).fetchall():
        events.append(
            {
                "date": str(r["followed_up_at"])[:10],
                "activity": "Follow-up sent",
                "employer": str(r["employer"]),
                "role": str(r["role"]),
                "detail": "Marked as followed up",
                "status": str(r["status_raw"] or ""),
            }
        )
    events.sort(key=lambda e: (e["date"], e["employer"]), reverse=True)
    return events


def jobcentre_activity_csv(events: list[dict[str, str]]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Date", "Activity", "Employer", "Role", "Detail", "Status"])
    for e in events:
        writer.writerow(
            [
                clean_generated_text(e["date"]),
                clean_generated_text(e["activity"]),
                clean_generated_text(e["employer"]),
                clean_generated_text(e["role"]),
                clean_generated_text(e["detail"]),
                clean_generated_text(e["status"]),
            ]
        )
    return buf.getvalue()


def attach_jobcentre_extras(
    conn: sqlite3.Connection,
    export_id: int,
    from_date: str,
    to_date: str,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Add an activity log section to a generated Jobcentre HTML report and write a CSV activity log."""
    s = settings or get_settings()
    row = conn.execute("SELECT * FROM exports_log WHERE id = ?", (export_id,)).fetchone()
    if row is None:
        return {"csv_path": "", "activity_count": 0}
    events = jobcentre_activity_log(conn, from_date, to_date)
    s.exports_dir.mkdir(parents=True, exist_ok=True)
    csv_path = s.exports_dir / f"jobcentre-activity-{from_date}-to-{to_date}.csv"
    csv_path.write_text(jobcentre_activity_csv(events), encoding="utf-8")

    html_path = row["html_path"]
    if html_path:
        from pathlib import Path

        p = Path(str(html_path))
        if p.exists():
            doc = p.read_text(encoding="utf-8")
            if "Activity Log" not in doc:
                rows = (
                    "".join(
                        f"<tr><td class='col-date'>{_e(_uk(e['date']))}</td><td>{_e(e['activity'])}</td><td><strong>{_e(e['employer'])}</strong></td>"
                        f"<td>{_e(e['role'])}</td><td>{_e(e['detail'])}</td><td>{_e(e['status'])}</td></tr>"
                        for e in events
                    )
                    or "<tr><td colspan='6' class='empty'>No activity recorded in this period.</td></tr>"
                )
                section = (
                    f"\n<h2>Activity Log ({len(events)})</h2>\n<table><thead><tr><th>Date</th><th>Activity</th>"
                    f"<th>Employer</th><th>Job title</th><th>Detail</th><th>Status</th></tr></thead><tbody>\n{rows}\n</tbody></table>\n"
                )
                doc = doc.replace("<footer>", section + "<footer>", 1) if "<footer>" in doc else doc + section
                doc = clean_generated_text(doc)
                p.write_text(doc, encoding="utf-8")
                if row["pdf_path"]:
                    render_html_to_pdf(p, Path(str(row["pdf_path"])), settings=s)

    meta = {}
    try:
        meta = json.loads(row["meta_json"] or "{}")
    except json.JSONDecodeError:
        meta = {}
    meta["csv_path"] = str(csv_path)
    meta["activity_count"] = len(events)
    conn.execute("UPDATE exports_log SET meta_json = ? WHERE id = ?", (json.dumps(meta), export_id))
    return {"csv_path": str(csv_path), "activity_count": len(events)}
