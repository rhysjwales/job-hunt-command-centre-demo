"""Jobcentre Work Search Review evidence HTML and A4 PDF generator."""

from __future__ import annotations

import html
import json
import sqlite3
from datetime import date
from typing import Any

from app.config import Settings, get_settings
from app.db import utc_now_iso
from app.engine.normalize import clean_generated_text
from app.exports.pdf import render_html_to_pdf


def _fmt_uk_date(iso_str: str | None) -> str:
    if not iso_str:
        return ""
    try:
        d = date.fromisoformat(iso_str[:10])
        return d.strftime("%d %b %Y")
    except ValueError:
        return clean_generated_text(iso_str)


def generate_jobcentre_report(
    conn: sqlite3.Connection,
    since_date: str,
    until_date: str | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Generate a print-ready A4 Jobcentre Work Search Review HTML and PDF for a date window."""
    s = settings or get_settings()
    end_date = until_date or date.today().isoformat()

    submitted_rows = conn.execute(
        """
        SELECT * FROM applications
        WHERE date_applied IS NOT NULL
          AND date_applied >= ?
          AND date_applied <= ?
        ORDER BY date_applied DESC, id DESC
        """,
        (since_date, end_date),
    ).fetchall()

    outcome_rows = conn.execute(
        """
        SELECT * FROM applications
        WHERE outcome_date IS NOT NULL
          AND outcome_date >= ?
          AND outcome_date <= ?
          AND outcome_category IN ('rejected', 'interview', 'in_progress', 'offer', 'withdrawn', 'closed')
        ORDER BY outcome_date DESC, id DESC
        """,
        (since_date, end_date),
    ).fetchall()

    submitted_count = len(submitted_rows)
    # Count distinct applications with genuine interview/call/offer outcomes in the period
    # (never counting rejected rows or awaiting-reply recruiter messages as interviews)
    interview_app_ids: set[int] = set()
    for r in submitted_rows:
        if r["outcome_category"] in ("interview", "offer"):
            interview_app_ids.add(int(r["id"]))
    for r in outcome_rows:
        if r["outcome_category"] in ("interview", "offer"):
            interview_app_ids.add(int(r["id"]))
    interviews_total = len(interview_app_ids)
    rejections_period = sum(1 for r in outcome_rows if r["outcome_category"] == "rejected")
    awaiting_count = sum(1 for r in submitted_rows if r["outcome_category"] == "awaiting")

    # Gather distinct application IDs in this review window for provenance & email evidence
    window_app_ids = sorted({int(r["id"]) for r in submitted_rows} | {int(r["id"]) for r in outcome_rows})

    # 1. Confirmed email outcome evidence matched to applications in window (or received in window)
    if window_app_ids:
        placeholders = ",".join("?" for _ in window_app_ids)
        email_evidence_rows = conn.execute(
            f"""
            SELECT ep.received_at, ep.sender, ep.subject, ep.proposal_type,
                   ep.matched_label, ep.source, a.employer, a.role
            FROM email_proposals ep
            JOIN applications a ON a.id = ep.matched_application_id
            WHERE ep.status = 'confirmed'
              AND (
                ep.matched_application_id IN ({placeholders})
                OR (ep.received_at >= ? AND ep.received_at <= ?)
              )
            ORDER BY ep.received_at DESC, ep.id DESC
            """,
            (*window_app_ids, since_date, end_date),
        ).fetchall()
    else:
        email_evidence_rows = conn.execute(
            """
            SELECT ep.received_at, ep.sender, ep.subject, ep.proposal_type,
                   ep.matched_label, ep.source, a.employer, a.role
            FROM email_proposals ep
            JOIN applications a ON a.id = ep.matched_application_id
            WHERE ep.status = 'confirmed'
              AND ep.received_at >= ? AND ep.received_at <= ?
            ORDER BY ep.received_at DESC, ep.id DESC
            """,
            (since_date, end_date),
        ).fetchall()

    # 2. Google Sheets tracker sync provenance
    last_sheet_sync = conn.execute(
        """
        SELECT finished_at, started_at, message FROM sheet_sync_runs
        WHERE status = 'ok'
        ORDER BY id DESC
        LIMIT 1
        """
    ).fetchone()
    sheets_last_synced_at = (
        str(last_sheet_sync["finished_at"] or last_sheet_sync["started_at"] or "")
        if last_sheet_sync is not None
        else ""
    )

    sheet_provenance_rows: list[sqlite3.Row] = []
    if window_app_ids:
        placeholders = ",".join("?" for _ in window_app_ids)
        sheet_provenance_rows = conn.execute(
            f"""
            SELECT sri.tab, sri.row_number, sri.hunt_number, sri.synced_at,
                   a.employer, a.role, a.outcome_category
            FROM sheet_row_index sri
            JOIN applications a ON a.id = sri.application_id
            WHERE sri.application_id IN ({placeholders})
            ORDER BY sri.tab ASC, sri.row_number ASC
            """,
            tuple(window_app_ids),
        ).fetchall()

    def render_rows(rows: list[sqlite3.Row], use_outcome_date: bool = False) -> str:
        if not rows:
            return "<tr><td colspan='6' class='empty'>No records in this period.</td></tr>"
        out = []
        for r in rows:
            d_val = _fmt_uk_date(r["outcome_date"] if use_outcome_date else r["date_applied"])
            employer = html.escape(clean_generated_text(str(r["employer"] or "")))
            role = html.escape(clean_generated_text(str(r["role"] or "")))
            loc = html.escape(clean_generated_text(str(r["location_work_pattern"] or "")))
            via = html.escape(clean_generated_text(str(r["applied_via_raw"] or "")))
            status = html.escape(clean_generated_text(str(r["status_raw"] or r["outcome_category"] or "")))
            out.append(
                f"<tr><td class='col-date'>{html.escape(d_val)}</td><td><strong>{employer}</strong></td>"
                f"<td>{role}</td><td>{loc}</td><td>{via}</td><td>{status}</td></tr>"
            )
        return "\n".join(out)

    def render_outcome_evidence_section() -> str:
        parts: list[str] = ["<h2>Outcome Evidence</h2>"]
        if email_evidence_rows:
            ev_trs: list[str] = []
            for r in email_evidence_rows:
                rec_date = html.escape(_fmt_uk_date(str(r["received_at"] or "")))
                ptype = html.escape(clean_generated_text(str(r["proposal_type"] or "")))
                sender = html.escape(clean_generated_text(str(r["sender"] or "")))
                subject = html.escape(clean_generated_text(str(r["subject"] or "")))
                app_lbl = html.escape(
                    clean_generated_text(str(r["matched_label"] or f"{r['employer']} - {r['role']}"))
                )
                ev_trs.append(
                    f"<tr><td class='col-date'>{rec_date}</td><td><strong>{ptype}</strong></td>"
                    f"<td>{app_lbl}</td><td>{sender}</td><td>{subject}</td></tr>"
                )
            parts.append(
                f"""<table>
  <colgroup>
    <col style="width:12%;">
    <col style="width:12%;">
    <col style="width:24%;">
    <col style="width:22%;">
    <col style="width:30%;">
  </colgroup>
  <thead>
    <tr>
      <th>Date received</th>
      <th>Type</th>
      <th>Application</th>
      <th>Sender</th>
      <th>Subject</th>
    </tr>
  </thead>
  <tbody>
    {"".join(ev_trs)}
  </tbody>
</table>"""
            )
        else:
            parts.append(
                "<p class='note'>No confirmed email outcome evidence recorded for applications in this period.</p>"
            )

        if sheets_last_synced_at or sheet_provenance_rows:
            sync_disp = (
                html.escape(clean_generated_text(sheets_last_synced_at[:19].replace("T", " ")))
                if sheets_last_synced_at
                else "Not recorded"
            )
            parts.append(
                f"<p class='note'><strong>Google Sheets tracker sync provenance:</strong> "
                f"Last sync {sync_disp} UTC ({len(sheet_provenance_rows)} application(s) indexed in window).</p>"
            )
            if sheet_provenance_rows:
                prov_trs: list[str] = []
                for r in sheet_provenance_rows:
                    tab_s = html.escape(clean_generated_text(str(r["tab"] or "")))
                    rnum = int(r["row_number"])
                    emp = html.escape(clean_generated_text(str(r["employer"] or "")))
                    role = html.escape(clean_generated_text(str(r["role"] or "")))
                    synced = html.escape(
                        clean_generated_text(str(r["synced_at"] or "")[:19].replace("T", " "))
                    )
                    prov_trs.append(
                        f"<tr><td>{tab_s}</td><td>Row {rnum}</td><td><strong>{emp}</strong> - {role}</td>"
                        f"<td class='col-date'>{synced}</td></tr>"
                    )
                parts.append(
                    f"""<table>
  <colgroup>
    <col style="width:24%;">
    <col style="width:12%;">
    <col style="width:44%;">
    <col style="width:20%;">
  </colgroup>
  <thead>
    <tr>
      <th>Sheet tab</th>
      <th>Row</th>
      <th>Application</th>
      <th>Last synced (UTC)</th>
    </tr>
  </thead>
  <tbody>
    {"".join(prov_trs)}
  </tbody>
</table>"""
                )
        else:
            parts.append(
                "<p class='note'>Google Sheets tracker provenance not recorded (using local tracker database).</p>"
            )

        return "\n".join(parts)

    outcome_evidence_html = render_outcome_evidence_section()

    period_label = f"{_fmt_uk_date(since_date)} to {_fmt_uk_date(end_date)}"
    html_doc = clean_generated_text(
        f"""<!DOCTYPE html>
<html lang="en-GB">
<head>
<meta charset="UTF-8">
<title>Alex Morgan - Job search evidence ({html.escape(period_label)})</title>
<style>
  @page {{ size: A4 portrait; margin: 12mm 10mm; }}
  * {{ box-sizing: border-box; }}
  body {{
    font-family: Carlito, Calibri, "Liberation Sans", Arial, sans-serif;
    font-size: 8.6pt;
    color: #1f2937;
    background: #fff;
    margin: 0;
    padding: 0;
    -webkit-print-color-adjust: exact;
    print-color-adjust: exact;
  }}
  header {{
    border-bottom: 2pt solid #0f766e;
    padding-bottom: 6pt;
    margin-bottom: 10pt;
    display: flex;
    justify-content: space-between;
    align-items: flex-end;
    gap: 8pt;
  }}
  h1 {{ margin: 0; font-size: 15pt; color: #1b365d; }}
  .sub {{ margin: 2pt 0 0 0; font-size: 9.5pt; color: #0f766e; font-weight: 700; }}
  .meta {{ text-align: right; font-size: 8pt; color: #475569; line-height: 1.35; }}
  .cards {{
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 6pt;
    margin-bottom: 11pt;
  }}
  .card {{
    background: #f8fafc;
    border: 0.7pt solid #cbd5e1;
    border-left: 2.8pt solid #0f766e;
    border-radius: 3pt;
    padding: 5pt 7pt;
  }}
  .card .num {{ font-size: 13.5pt; font-weight: 700; color: #1b365d; line-height: 1.15; }}
  .card .lbl {{ font-size: 7.4pt; color: #475569; text-transform: uppercase; letter-spacing: 0.3pt; }}
  h2 {{
    font-size: 9.5pt;
    color: #1b365d;
    text-transform: uppercase;
    letter-spacing: 0.5pt;
    border-left: 3pt solid #0f766e;
    padding-left: 6pt;
    margin: 10pt 0 5pt 0;
    page-break-after: avoid;
  }}
  table {{
    width: 100%;
    table-layout: fixed;
    border-collapse: collapse;
    margin-bottom: 9pt;
    font-size: 7.8pt;
    line-height: 1.28;
  }}
  thead {{ display: table-header-group; }}
  tr {{ page-break-inside: avoid; break-inside: avoid; }}
  th {{
    background: #1b365d;
    color: #fff;
    text-align: left;
    padding: 4pt 4.5pt;
    font-weight: 700;
    overflow-wrap: break-word;
  }}
  td {{
    border-bottom: 0.5pt solid #e2e8f0;
    padding: 3.8pt 4.5pt;
    vertical-align: top;
    overflow-wrap: anywhere;
    word-wrap: break-word;
  }}
  tr:nth-child(even) td {{ background: #f8fafc; }}
  .col-date {{ white-space: nowrap; }}
  .empty {{ text-align: center; color: #64748b; padding: 8pt; }}
  .note {{ font-size: 7.8pt; color: #475569; margin: 3pt 0 7pt 0; }}
  footer {{
    margin-top: 8pt;
    font-size: 7.6pt;
    color: #64748b;
    border-top: 0.6pt solid #cbd5e1;
    padding-top: 4pt;
    display: flex;
    justify-content: space-between;
  }}
</style>
</head>
<body>
<header>
  <div>
    <h1>Alex Morgan - Job search evidence</h1>
    <p class="sub">Jobcentre Work Search Review</p>
  </div>
  <div class="meta">
    <div><strong>Period:</strong> {html.escape(period_label)}</div>
    <div><strong>Candidate:</strong> Alex Morgan (Riverdale, South Wales) | alex.morgan@example.com</div>
  </div>
</header>

<section class="cards">
  <div class="card"><div class="num">{submitted_count}</div><div class="lbl">Applications submitted</div></div>
  <div class="card"><div class="num">{interviews_total}</div><div class="lbl">Interviews and calls</div></div>
  <div class="card"><div class="num">{rejections_period}</div><div class="lbl">Rejections in period</div></div>
  <div class="card"><div class="num">{awaiting_count}</div><div class="lbl">Awaiting reply</div></div>
</section>

<h2>Applications Submitted ({submitted_count})</h2>
<table>
  <colgroup>
    <col style="width:12%;">
    <col style="width:16%;">
    <col style="width:24%;">
    <col style="width:15%;">
    <col style="width:14%;">
    <col style="width:19%;">
  </colgroup>
  <thead>
    <tr>
      <th>Date applied</th>
      <th>Employer</th>
      <th>Job title</th>
      <th>Location</th>
      <th>How applied</th>
      <th>Current status</th>
    </tr>
  </thead>
  <tbody>
    {render_rows(submitted_rows, use_outcome_date=False)}
  </tbody>
</table>

<h2>Rejections and Outcomes Recorded in Period ({len(outcome_rows)})</h2>
<table>
  <colgroup>
    <col style="width:12%;">
    <col style="width:16%;">
    <col style="width:24%;">
    <col style="width:15%;">
    <col style="width:14%;">
    <col style="width:19%;">
  </colgroup>
  <thead>
    <tr>
      <th>Outcome date</th>
      <th>Employer</th>
      <th>Job title</th>
      <th>Location</th>
      <th>How applied</th>
      <th>Current status</th>
    </tr>
  </thead>
  <tbody>
    {render_rows(outcome_rows, use_outcome_date=True)}
  </tbody>
</table>

{outcome_evidence_html}

<footer>
  <span>Prepared for Jobcentre Work Search Review (Riverdale).</span>
  <span>Generated {html.escape(utc_now_iso()[:10])}</span>
</footer>
</body>
</html>
"""
    )

    s.exports_dir.mkdir(parents=True, exist_ok=True)
    stem = f"jobcentre-evidence-{since_date}-to-{end_date}"
    html_path = s.exports_dir / f"{stem}.html"
    pdf_path = s.exports_dir / f"{stem}.pdf"
    html_path.write_text(html_doc, encoding="utf-8")

    pdf_res = render_html_to_pdf(html_path, pdf_path, settings=s)

    summary = {
        "since_date": since_date,
        "until_date": end_date,
        "applications_submitted": submitted_count,
        "interviews_and_calls": interviews_total,
        "rejections_in_period": rejections_period,
        "awaiting_reply": awaiting_count,
        "outcomes_in_period": len(outcome_rows),
        "confirmed_email_evidence": len(email_evidence_rows),
        "sheets_last_synced_at": sheets_last_synced_at,
        "sheets_indexed_in_window": len(sheet_provenance_rows),
    }

    cur = conn.execute(
        """
        INSERT INTO exports_log (export_type, job_id, title, html_path, pdf_path, meta_json, created_at)
        VALUES ('jobcentre_review', NULL, ?, ?, ?, ?, ?)
        """,
        (
            f"Jobcentre Review ({since_date} to {end_date})",
            str(html_path),
            str(pdf_path) if pdf_res.ok else "",
            json.dumps(summary),
            utc_now_iso(),
        ),
    )

    return {
        "export_id": int(cur.lastrowid or 0),
        "html_path": str(html_path),
        "pdf_path": str(pdf_path) if pdf_res.ok else "",
        "pdf_ok": pdf_res.ok,
        "pdf_message": pdf_res.message,
        "summary": summary,
    }
