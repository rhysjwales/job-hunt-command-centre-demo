"""Read-only IMAP connector, .eml parser, pasted-text parser, job-alert extractor, and email outcome proposals."""

from __future__ import annotations

import email
import hashlib
import imaplib
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.header import decode_header
from email.message import Message
from typing import Any
from urllib.parse import urlparse

from bs4 import BeautifulSoup
from rapidfuzz import fuzz

from app.collectors.base import CollectedJob, upsert_collected_job
from app.config import Settings, get_settings
from app.db import utc_now_iso
from app.engine.normalize import (
    clean_generated_text,
    normalise_company,
    normalise_title,
    parse_flexible_date,
)
from app.engine.resolver import canonicalise_url, needs_url_resolution, resolve_url


@dataclass
class ParsedEmailResult:
    message_id: str
    received_at: str
    sender: str
    subject: str
    alert_source: str  # "" if not a job alert, else linkedin|indeed|totaljobs|civil_service_jobs|nhs_jobs
    extracted_jobs: list[CollectedJob] = field(default_factory=list)
    proposal_type: str = "Other"  # Receipt | Interview | Rejected | Offer | Alert | Other
    proposed_outcome: str = ""
    snippet: str = ""


ALERT_DOMAINS: dict[str, tuple[str, ...]] = {
    "linkedin": ("linkedin.com", "jobalerts-noreply@linkedin.com"),
    "indeed": ("indeed.com", "indeedemail.com", "alert@indeed.com"),
    "totaljobs": ("totaljobs.com", "totaljobs"),
    "civil_service_jobs": ("civilservicejobs.service.gov.uk", "civil service jobs"),
    "nhs_jobs": ("jobs.nhs.uk", "beta.jobs.nhs.uk", "healthjobsuk.com", "trac.jobs", "nhs jobs"),
}

JOB_URL_PATTERNS: dict[str, re.Pattern[str]] = {
    "linkedin": re.compile(r"https?://(?:www\.)?linkedin\.com/(?:comm/)?jobs/view/(\d+)[^\s\"'<>]*", re.I),
    "indeed": re.compile(r"https?://(?:uk\.)?indeed\.com/(?:viewjob|rc/clk|pagead/clk)[^\s\"'<>]*", re.I),
    "totaljobs": re.compile(r"https?://(?:www\.)?totaljobs\.com/job/[^\s\"'<>]*", re.I),
    "civil_service_jobs": re.compile(
        r"https?://(?:www\.)?civilservicejobs\.service\.gov\.uk/csr/[^\s\"'<>]*", re.I
    ),
    "nhs_jobs": re.compile(
        r"https?://(?:www\.|beta\.)?(?:jobs\.nhs\.uk|apps\.trac\.jobs)/(?:xi/vacancy|candidate/jobadvert|vacancy)[^\s\"'<>]*",
        re.I,
    ),
}


def _decode_mime_header(value: str | None) -> str:
    if not value:
        return ""
    parts = decode_header(value)
    decoded: list[str] = []
    for chunk, charset in parts:
        if isinstance(chunk, bytes):
            decoded.append(chunk.decode(charset or "utf-8", errors="replace"))
        else:
            decoded.append(str(chunk))
    return "".join(decoded).strip()


def _extract_bodies(msg: Message) -> tuple[str, str]:
    plain_parts: list[str] = []
    html_parts: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "")
            if "attachment" in disp.lower():
                continue
            payload = part.get_payload(decode=True)
            if not isinstance(payload, bytes):
                continue
            charset = part.get_content_charset() or "utf-8"
            text = payload.decode(charset, errors="replace")
            if ctype == "text/plain":
                plain_parts.append(text)
            elif ctype == "text/html":
                html_parts.append(text)
    else:
        payload = msg.get_payload(decode=True)
        if isinstance(payload, bytes):
            charset = msg.get_content_charset() or "utf-8"
            text = payload.decode(charset, errors="replace")
            if msg.get_content_type() == "text/html":
                html_parts.append(text)
            else:
                plain_parts.append(text)
        elif isinstance(msg.get_payload(), str):
            plain_parts.append(str(msg.get_payload()))
    return ("\n".join(plain_parts).strip(), "\n".join(html_parts).strip())


def _detect_alert_source(sender: str, subject: str, body_text: str, body_html: str) -> str:
    hay = f"{sender}\n{subject}\n{body_text[:1500]}\n{body_html[:1500]}".lower()
    # Must look like a job alert or have job board alert URLs
    for src, markers in ALERT_DOMAINS.items():
        has_marker = any(m in hay for m in markers)
        has_alert_cue = any(
            w in hay
            for w in (
                "job alert",
                "jobs for you",
                "new jobs",
                "recommended jobs",
                "jobs matching",
                "vacancies matching",
                "saved search",
                "jobs you may be interested in",
            )
        ) or bool(JOB_URL_PATTERNS[src].search(f"{body_text}\n{body_html}"))
        if has_marker and has_alert_cue:
            return src
    return ""


_LINKEDIN_NOISE = re.compile(
    r"^(easy apply|promoted|actively recruiting|be an early applicant|view job|apply|apply now|"
    r"\d+\s+(?:minute|hour|day|week|month)s?\s+ago)$",
    re.IGNORECASE,
)
_PAY_TEXT = re.compile(
    r"(£|\$|€)\s*\d|\b\d[\d,]*(?:\.\d+)?\s*(?:-|to)\s*(?:£|\$|€)?\s*\d|\b(?:salary|per annum|a year)\b",
    re.IGNORECASE,
)


def linkedin_noise_location(value: str) -> bool:
    text = re.sub(r"\s+", " ", value or "").strip()
    if not text:
        return True
    if _LINKEDIN_NOISE.match(text):
        return True
    return bool(_PAY_TEXT.search(text))


def split_company_and_city(value: str) -> tuple[str, str]:
    """Split LinkedIn's 'Company · City' employer field."""
    text = re.sub(r"\s+", " ", value or "").strip()
    for sep in (" · ", " • ", "·", "•"):
        if sep in text:
            company, city = text.split(sep, 1)
            company = company.strip()
            city = city.strip()
            if company and city and not linkedin_noise_location(city):
                return company, city
    return text, ""


def clean_linkedin_fields(company: str, location: str) -> tuple[str, str]:
    company_name, city = split_company_and_city(company)
    loc = (location or "").strip()
    if linkedin_noise_location(loc):
        loc = city or ""
    elif city and (not loc or loc.upper() == "UK"):
        loc = city
    if linkedin_noise_location(loc):
        loc = city
    return company_name or company, loc


def _parse_job_line_metadata(text: str) -> tuple[str, str, str]:
    """Best-effort parse of 'Title | Company | Location' or 'Title - Company - Location'."""
    cleaned = re.sub(r"\s+", " ", text).strip()
    cleaned = cleaned.replace("\u2014", " - ").replace("\u2013", " - ")
    for sep in (" | ", " - ", " at "):
        if sep in cleaned:
            parts = [p.strip() for p in cleaned.split(sep) if p.strip()]
            parts = [part for part in parts if not linkedin_noise_location(part) or part == parts[0]]
            if len(parts) >= 3:
                company, city = split_company_and_city(parts[1])
                location = parts[2]
                if linkedin_noise_location(location):
                    location = city or parts[2]
                elif city and linkedin_noise_location(parts[1]):
                    location = city
                if city and (linkedin_noise_location(location) or location.upper() == "UK"):
                    location = city
                return (parts[0], company, location)
            if len(parts) == 2:
                company, city = split_company_and_city(parts[1])
                return (parts[0], company, city or "UK")
    company, city = split_company_and_city(cleaned)
    if city:
        return (cleaned, company, city)
    return (cleaned, "Unknown", "UK")


def _extract_alert_jobs(alert_source: str, body_text: str, body_html: str) -> list[CollectedJob]:
    """Extract job listings (links, titles, company, location) from alert emails."""
    jobs: list[CollectedJob] = []
    seen_urls: set[str] = set()
    url_pat = JOB_URL_PATTERNS.get(alert_source)

    def add_job(url: str, title: str, company: str, location: str) -> None:
        canon = canonicalise_url(url)
        if not canon or canon in seen_urls:
            return
        seen_urls.add(canon)
        title_clean = clean_generated_text(title.strip()) or "Alert job listing"
        if len(title_clean) < 3 or title_clean.lower() in (
            "view job",
            "apply",
            "apply now",
            "see job",
            "read more",
        ):
            return
        company_clean = clean_generated_text(company.strip()) or alert_source.replace("_", " ").title()
        location_clean = clean_generated_text(location.strip()) or "UK"
        country = "GB"
        if alert_source == "linkedin":
            company_clean, location_clean = clean_linkedin_fields(company_clean, location_clean)
            location_clean = location_clean or "UK"
            from app.engine.normalize import is_uk_location

            country = "GB" if is_uk_location(location_clean) else ""
        jid = hashlib.sha1(canon.encode("utf-8")).hexdigest()[:16]
        jobs.append(
            CollectedJob(
                source=f"email_alert:{alert_source}",
                source_job_id=jid,
                url=canon,
                title=title_clean[:180],
                company=company_clean,
                location=location_clean,
                country_code=country,
                description=f"Extracted from {alert_source} email alert.",
            )
        )

    # 1. HTML anchor extraction (preferred for structured alerts)
    if body_html:
        soup = BeautifulSoup(body_html, "lxml")
        for a in soup.find_all("a", href=True):
            href = str(a["href"]).strip()
            if not href.startswith(("http://", "https://")):
                continue
            if url_pat and not url_pat.search(href):
                continue
            anchor_text = a.get_text(" ", strip=True)
            parent_text = a.parent.get_text(" | ", strip=True) if a.parent else anchor_text
            title, company, location = _parse_job_line_metadata(anchor_text)
            if company == "Unknown" and parent_text and len(parent_text) < 240:
                p_title, p_comp, p_loc = _parse_job_line_metadata(parent_text)
                if p_comp != "Unknown":
                    title = title if len(title) >= 4 else p_title
                    company = p_comp
                    location = p_loc
            add_job(href, title, company, location)

    # 2. Plain text line extraction
    lines = [ln.strip() for ln in body_text.splitlines() if ln.strip()]
    for idx, line in enumerate(lines):
        matches = (
            list(url_pat.finditer(line)) if url_pat else list(re.finditer(r"https?://[^\s<>\"']+", line))
        )
        for m in matches:
            url = m.group(0).rstrip(".,;)")
            # Look at the current line (before URL) or previous 1-2 lines for title/company/location
            before_url = line[: m.start()].strip(" :-|")
            ctx_line = before_url if len(before_url) >= 6 else (lines[idx - 1] if idx > 0 else "")
            extra_line = lines[idx - 2] if (not before_url and idx > 1 and len(ctx_line) < 25) else ""
            combined_meta = f"{extra_line} | {ctx_line}".strip(" |") if extra_line else ctx_line
            title, company, location = _parse_job_line_metadata(combined_meta)
            # Check if next line has company/location when missing
            if company == "Unknown" and idx + 1 < len(lines) and "http" not in lines[idx + 1]:
                nxt = lines[idx + 1]
                if " - " in nxt or " | " in nxt:
                    parts = [p.strip() for p in re.split(r"\s*(?:\||-)\s*", nxt) if p.strip()]
                    if len(parts) >= 2:
                        company, location = parts[0], parts[1]
            add_job(url, title, company, location)

    return jobs


def repair_linkedin_alert_jobs(
    conn: sqlite3.Connection,
    *,
    apply: bool = False,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Repair LinkedIn alert rows whose employer or location was parsed badly. Dry run by default."""
    rows = conn.execute(
        """
        SELECT id, company, location, source, url
        FROM jobs
        WHERE source LIKE 'email_alert:linkedin%'
           OR url LIKE '%linkedin.com/jobs/%'
        ORDER BY id
        """
    ).fetchall()
    planned: list[dict[str, Any]] = []
    for row in rows:
        company, location = clean_linkedin_fields(str(row["company"] or ""), str(row["location"] or ""))
        from app.engine.normalize import is_uk_location

        if company == str(row["company"] or "") and location == str(row["location"] or ""):
            continue
        planned.append(
            {
                "id": int(row["id"]),
                "company_before": row["company"],
                "location_before": row["location"],
                "company_after": company,
                "location_after": location,
                "uk_location": bool(location and is_uk_location(location)),
            }
        )
        if apply:
            conn.execute(
                """
                UPDATE jobs
                SET company = ?, company_norm = ?, location = ?, location_norm = ?
                WHERE id = ?
                """,
                (company, normalise_company(company), location, location.lower(), int(row["id"])),
            )
            from app.engine.scorer import score_one_job

            score_one_job(conn, int(row["id"]), settings=settings, use_gemini=False)
    return {"ok": True, "dry_run": not apply, "matched": len(planned), "changes": planned}


def classify_employer_email(subject: str, body_text: str) -> tuple[str, str]:
    """Classify a recruiter/employer email into (proposal_type, proposed_outcome)."""
    hay = f"{subject}\n{body_text[:4000]}".lower()

    # (a) Specific rejection markers first (everything except bare "unfortunately") so
    # negated phrases like "not selected for interview" or "unable to offer you" stay Rejected
    specific_rejection_markers = (
        "regret to inform",
        "not been selected",
        "not selected for interview",
        "not selected for an interview",
        "not selected to progress",
        "not selected for this",
        "not shortlisted",
        "decided not to progress",
        "not moving forward",
        "won't be moving forward",
        "will not be moving forward",
        "not be taking your application further",
        "not to take your application further",
        "other candidates whose experience",
        "unsuccessful on this occasion",
        "not successful on this occasion",
        "no longer under consideration",
        "position has been filled",
        "unable to offer you",
        "not able to offer you",
        "cannot offer you",
    )
    if any(m in hay for m in specific_rejection_markers):
        return ("Rejected", "rejected")

    # (b) Offer
    offer_markers = (
        "pleased to offer you",
        "delighted to offer you",
        "happy to offer you",
        "formal offer of employment",
        "offer of employment",
        "conditional offer",
        "written offer",
        "verbal offer",
        "job offer",
        "offer letter",
        "we would like to offer you the",
        "offer you the role",
        "offer you the position",
    )
    if any(m in hay for m in offer_markers):
        return ("Offer", "offer")

    # (c) Interview / screening / assessment
    interview_markers = (
        "invite you to interview",
        "invitation to interview",
        "interview invitation",
        "book an interview",
        "schedule an interview",
        "schedule a call",
        "screening call",
        "teams interview",
        "video interview",
        "telephone interview",
        "screening questions",
        "online assessment",
        "next stage of the process",
        "move forward to the interview",
        "shortlisted for interview",
        "would like to arrange a call",
    )
    if any(m in hay for m in interview_markers):
        return ("Interview", "interview")

    # (d) Broad rejection fallback ("unfortunately" alone, after offer/interview checks)
    if "unfortunately" in hay:
        return ("Rejected", "rejected")

    # (e) Application receipt / confirmation
    receipt_markers = (
        "thank you for applying",
        "thanks for applying",
        "thank you for your application",
        "thanks for your application",
        "we have received your application",
        "application received",
        "application confirmation",
        "successfully submitted your application",
        "confirm receipt of your application",
    )
    if any(m in hay for m in receipt_markers):
        return ("Receipt", "awaiting")

    return ("Other", "")


def parse_eml_bytes(raw_bytes: bytes) -> ParsedEmailResult:
    """Parse a raw RFC-822 .eml message into job alerts or status update proposals."""
    msg = email.message_from_bytes(raw_bytes)
    subject = _decode_mime_header(msg.get("Subject"))
    sender = _decode_mime_header(msg.get("From"))
    date_hdr = _decode_mime_header(msg.get("Date"))
    msg_id = _decode_mime_header(msg.get("Message-ID"))
    if not msg_id:
        msg_id = "hash-" + hashlib.sha1(raw_bytes[:4096]).hexdigest()[:20]

    plain, html_body = _extract_bodies(msg)
    if not plain and html_body:
        plain = BeautifulSoup(html_body, "lxml").get_text("\n", strip=True)

    received_iso = parse_flexible_date(date_hdr).iso or utc_now_iso()[:10]
    alert_source = _detect_alert_source(sender, subject, plain, html_body)

    if alert_source:
        extracted = _extract_alert_jobs(alert_source, plain, html_body)
        return ParsedEmailResult(
            message_id=msg_id,
            received_at=received_iso,
            sender=sender,
            subject=subject,
            alert_source=alert_source,
            extracted_jobs=extracted,
            proposal_type="Alert",
            proposed_outcome="",
            snippet=clean_generated_text(
                f"Extracted {len(extracted)} job link(s) from {alert_source} alert."
            ),
        )

    prop_type, prop_outcome = classify_employer_email(subject, plain)
    snippet = clean_generated_text(re.sub(r"\s+", " ", plain)[:260])
    return ParsedEmailResult(
        message_id=msg_id,
        received_at=received_iso,
        sender=sender,
        subject=subject,
        alert_source="",
        extracted_jobs=[],
        proposal_type=prop_type,
        proposed_outcome=prop_outcome,
        snippet=snippet,
    )


def parse_pasted_email_text(raw_text: str, subject: str = "", sender: str = "") -> ParsedEmailResult:
    """Parse pasted email text (either raw RFC-822 headers or plain body text)."""
    text = raw_text.strip()
    if re.match(r"^(?:From|Subject|Date|To|MIME-Version):", text, flags=re.I):
        return parse_eml_bytes(text.encode("utf-8", errors="replace"))

    subj = subject.strip()
    snd = sender.strip()
    if not subj:
        first_line = text.splitlines()[0].strip() if text else "Pasted email"
        subj = first_line[:120]

    msg_id = "paste-" + hashlib.sha1(f"{snd}|{subj}|{text[:1000]}".encode()).hexdigest()[:20]
    alert_source = _detect_alert_source(snd, subj, text, "")
    if alert_source:
        extracted = _extract_alert_jobs(alert_source, text, "")
        return ParsedEmailResult(
            message_id=msg_id,
            received_at=utc_now_iso()[:10],
            sender=snd or alert_source,
            subject=subj,
            alert_source=alert_source,
            extracted_jobs=extracted,
            proposal_type="Alert",
            proposed_outcome="",
            snippet=clean_generated_text(
                f"Extracted {len(extracted)} job link(s) from {alert_source} alert."
            ),
        )

    prop_type, prop_outcome = classify_employer_email(subj, text)
    snippet = clean_generated_text(re.sub(r"\s+", " ", text)[:260])
    return ParsedEmailResult(
        message_id=msg_id,
        received_at=utc_now_iso()[:10],
        sender=snd or "Pasted text",
        subject=subj,
        alert_source="",
        extracted_jobs=[],
        proposal_type=prop_type,
        proposed_outcome=prop_outcome,
        snippet=snippet,
    )


def match_email_to_application(
    conn: sqlite3.Connection,
    sender: str,
    subject: str,
    snippet: str,
) -> tuple[int | None, str, float]:
    """Match an employer/recruiter email to a tracked application by reference, employer, and role."""
    hay = f"{sender}\n{subject}\n{snippet}"
    hay_low = hay.lower()
    hay_norm_title = normalise_title(subject)

    # Extract sender domain token (e.g. 'employer' from 'no-reply@employer.example')
    sender_domain = ""
    m_dom = re.search(r"@([A-Za-z0-9.-]+)", sender)
    if m_dom:
        host = m_dom.group(1).lower()
        # Ignore generic ATS mailers
        if not any(
            g in host
            for g in (
                "greenhouse",
                "workday",
                "lever",
                "ashby",
                "smartrecruiters",
                "gmail",
                "yahoo",
                "outlook",
                "reed",
                "indeed",
                "linkedin",
            )
        ):
            sender_domain = host.split(".")[0]

    best_id: int | None = None
    best_label = ""
    best_score = 0.0

    for row in conn.execute(
        "SELECT id, hunt_number, role, role_norm, employer, employer_norm, reference, status_raw FROM applications"
    ).fetchall():
        score = 0.0
        ref = (row["reference"] or "").strip()
        if ref:
            # Reference tokens must include at least one digit (ignore plain words like 'careers' or 'vacancy')
            for tok in re.findall(r"(?=[A-Za-z0-9]*\d)[A-Za-z0-9]{5,}", ref):
                if tok.lower() in hay_low:
                    score = max(score, 98.0)

        emp_norm = row["employer_norm"] or normalise_company(row["employer"])
        role_norm = row["role_norm"] or normalise_title(row["role"])

        emp_hit = False
        if emp_norm and len(emp_norm) >= 3:
            if emp_norm in hay_low or (sender_domain and emp_norm.replace(" ", "") in sender_domain):
                emp_hit = True
                score = max(score, 62.0)
            else:
                e_sim = fuzz.partial_ratio(emp_norm, hay_low)
                if e_sim >= 85:
                    emp_hit = True
                    score = max(score, 55.0)

        if role_norm and len(role_norm) >= 4:
            r_sim = float(fuzz.token_set_ratio(role_norm, hay_norm_title or hay_low))
            if r_sim >= 70:
                if emp_hit:
                    score = max(score, min(97.0, 45.0 + 0.55 * r_sim))
                elif r_sim >= 85:
                    score = max(score, round(r_sim * 0.85, 1))

        if score > best_score:
            best_score = round(score, 1)
            best_id = int(row["id"])
            num = f"#{row['hunt_number']} " if row["hunt_number"] else ""
            best_label = f"{num}{row['employer']} - {row['role']}"

    if best_score < 55.0:
        return (None, "", 0.0)
    return (best_id, best_label, best_score)


def ingest_parsed_email(
    conn: sqlite3.Connection,
    parsed: ParsedEmailResult,
    resolve_redirects: bool = False,
    http_client: Any | None = None,
    *,
    source: str = "eml",
    gmail_message_id: str = "",
    gmail_thread_id: str = "",
    is_unread: int = 0,
) -> dict[str, Any]:
    """Store extracted alert jobs and queue an email proposal (never modifies applications automatically)."""
    # 1. Deduplicate by Gmail message ID or RFC Message-ID before inserting or creating duplicate proposals
    if gmail_message_id:
        existing_gmail = conn.execute(
            "SELECT id, proposal_type, proposed_outcome, matched_application_id, matched_label, match_confidence FROM email_proposals WHERE gmail_message_id = ?",
            (gmail_message_id,),
        ).fetchone()
        if existing_gmail is not None:
            return {
                "proposal_id": int(existing_gmail["id"]),
                "proposal_type": str(existing_gmail["proposal_type"]),
                "proposed_outcome": str(existing_gmail["proposed_outcome"]),
                "matched_application_id": existing_gmail["matched_application_id"],
                "matched_label": str(existing_gmail["matched_label"]),
                "match_confidence": float(existing_gmail["match_confidence"]),
                "extracted_jobs": 0,
                "jobs_added": 0,
                "duplicate": True,
                "duplicate_reason": "gmail_message_id",
                "status": "duplicate",
            }

    existing_rfc = conn.execute(
        "SELECT id, proposal_type, proposed_outcome, matched_application_id, matched_label, match_confidence FROM email_proposals WHERE message_id = ?",
        (parsed.message_id,),
    ).fetchone()
    if existing_rfc is not None:
        return {
            "proposal_id": int(existing_rfc["id"]),
            "proposal_type": str(existing_rfc["proposal_type"]),
            "proposed_outcome": str(existing_rfc["proposed_outcome"]),
            "matched_application_id": existing_rfc["matched_application_id"],
            "matched_label": str(existing_rfc["matched_label"]),
            "match_confidence": float(existing_rfc["match_confidence"]),
            "extracted_jobs": 0,
            "jobs_added": 0,
            "duplicate": True,
            "duplicate_reason": "message_id",
            "status": "duplicate",
        }

    jobs_added = 0
    for job in parsed.extracted_jobs:
        if resolve_redirects and job.url and needs_url_resolution(job.url):
            job.resolved_url = resolve_url(job.url, client=http_client)
        outcome = upsert_collected_job(conn, job)
        if outcome == "new":
            jobs_added += 1

    matched_id: int | None = None
    matched_label = ""
    confidence = 0.0
    if parsed.proposal_type in ("Receipt", "Interview", "Rejected", "Offer", "Other"):
        matched_id, matched_label, confidence = match_email_to_application(
            conn, parsed.sender, parsed.subject, parsed.snippet
        )

    now = utc_now_iso()
    proposal_status = "pending"
    resolved_at: str | None = None
    duplicate_reason = ""

    # 2. Thread-level dedup: if another message in the same thread already produced the same
    #    proposal_type for the same application, record this message as duplicate-thread rather than pending.
    if gmail_thread_id and matched_id is not None:
        thread_dup = conn.execute(
            """
            SELECT id FROM email_proposals
            WHERE gmail_thread_id = ?
              AND proposal_type = ?
              AND matched_application_id = ?
            LIMIT 1
            """,
            (gmail_thread_id, parsed.proposal_type, matched_id),
        ).fetchone()
        if thread_dup is not None:
            proposal_status = "duplicate-thread"
            resolved_at = now
            duplicate_reason = "duplicate-thread"

    cur = conn.execute(
        """
        INSERT INTO email_proposals (
            message_id, gmail_message_id, gmail_thread_id, source, is_unread,
            received_at, sender, subject, proposal_type,
            proposed_outcome, matched_application_id, matched_label,
            match_confidence, extracted_jobs_count, snippet, status, created_at, resolved_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            parsed.message_id,
            gmail_message_id,
            gmail_thread_id,
            source,
            int(bool(is_unread)),
            parsed.received_at,
            parsed.sender,
            parsed.subject,
            parsed.proposal_type,
            parsed.proposed_outcome,
            matched_id,
            matched_label,
            confidence,
            len(parsed.extracted_jobs),
            parsed.snippet,
            proposal_status,
            now,
            resolved_at,
        ),
    )
    proposal_id = int(cur.lastrowid or 0)

    from app.engine.contact import note_email_contact

    note_email_contact(
        conn,
        sender=parsed.sender,
        subject=parsed.subject,
        proposal_type=parsed.proposal_type,
        matched_application_id=matched_id,
        snippet=parsed.snippet,
    )

    return {
        "proposal_id": proposal_id,
        "proposal_type": parsed.proposal_type,
        "proposed_outcome": parsed.proposed_outcome,
        "matched_application_id": matched_id,
        "matched_label": matched_label,
        "match_confidence": confidence,
        "extracted_jobs": len(parsed.extracted_jobs),
        "jobs_added": jobs_added,
        "duplicate": proposal_status == "duplicate-thread",
        "duplicate_reason": duplicate_reason,
        "status": proposal_status,
    }


def confirm_email_proposal(
    conn: sqlite3.Connection,
    proposal_id: int,
    *,
    enqueue_sheet_writeback: bool = True,
) -> bool:
    """Confirm a queued email proposal, updating the matched application only on explicit user action.

    If the application is indexed in sheet_row_index and enqueue_sheet_writeback is True,
    enqueues a local pending write-back item (never writes to Google Sheets automatically).
    """
    row = conn.execute("SELECT * FROM email_proposals WHERE id = ?", (proposal_id,)).fetchone()
    if row is None:
        return False
    now = utc_now_iso()
    if row["matched_application_id"] and row["proposed_outcome"]:
        app_id = int(row["matched_application_id"])
        status_note = f"{row['proposal_type']} ({row['received_at'] or now[:10]})"
        outcome_date = (
            row["received_at"] if row["proposed_outcome"] in ("rejected", "interview", "offer") else None
        )
        conn.execute(
            """
            UPDATE applications
            SET outcome_category = ?,
                status_raw = ?,
                outcome_date = COALESCE(?, outcome_date),
                updated_at = ?
            WHERE id = ?
            """,
            (
                row["proposed_outcome"],
                status_note,
                outcome_date,
                now,
                app_id,
            ),
        )
        if enqueue_sheet_writeback:
            indexed = conn.execute(
                "SELECT id FROM sheet_row_index WHERE application_id = ? LIMIT 1",
                (app_id,),
            ).fetchone()
            if indexed is not None:
                from app.integrations.sheets_tracker import (
                    TAB_IN_PROGRESS,
                    TAB_REJECTED,
                    queue_status_update,
                )

                target_tab = None
                if row["proposed_outcome"] == "rejected":
                    target_tab = TAB_REJECTED
                elif row["proposed_outcome"] in ("interview", "offer", "in_progress"):
                    target_tab = TAB_IN_PROGRESS
                queue_status_update(
                    conn,
                    application_id=app_id,
                    new_status=status_note,
                    outcome_date=outcome_date,
                    target_tab=target_tab,
                )
    conn.execute(
        "UPDATE email_proposals SET status = 'confirmed', resolved_at = ? WHERE id = ?",
        (now, proposal_id),
    )
    return True


def dismiss_email_proposal(conn: sqlite3.Connection, proposal_id: int) -> bool:
    """Dismiss a queued email proposal without altering any application."""
    cur = conn.execute(
        "UPDATE email_proposals SET status = 'dismissed', resolved_at = ? WHERE id = ?",
        (utc_now_iso(), proposal_id),
    )
    return cur.rowcount > 0


def fetch_imap_emails_readonly(
    conn: sqlite3.Connection,
    settings: Settings | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Read-only IMAP fetch using SELECT(..., readonly=True) and BODY.PEEK[] (never marks as read)."""
    s = settings or get_settings()
    if not (s.imap_host and s.imap_user and s.imap_password):
        return {
            "status": "skipped",
            "message": "Work mailbox is not connected.",
            "processed": 0,
            "jobs_added": 0,
        }
    lookback_days = max(1, int(s.imap_lookback_days))
    max_messages = max(1, int(limit or s.imap_max_messages))

    processed = 0
    jobs_added = 0
    imap: imaplib.IMAP4_SSL | None = None
    conn.commit()
    try:
        imap = imaplib.IMAP4_SSL(s.imap_host, s.imap_port)
        imap.login(s.imap_user, s.imap_password)
        # Strictly read-only SELECT
        typ, _ = imap.select(s.imap_folder, readonly=True)
        if typ != "OK":
            return {
                "status": "error",
                "message": f"Could not select folder {s.imap_folder}",
                "processed": 0,
                "jobs_added": 0,
            }

        since = (datetime.now(UTC) - timedelta(days=lookback_days)).strftime("%d-%b-%Y")
        typ, data = imap.search(None, "SINCE", since)
        if typ != "OK":
            typ, data = imap.search(None, "ALL")
        if typ != "OK" or not data or not data[0]:
            return {"status": "ok", "message": "No messages found.", "processed": 0, "jobs_added": 0}

        msg_ids = data[0].split()[-max_messages:]
        fetched_raw: list[bytes] = []
        for mid in reversed(msg_ids):
            # BODY.PEEK[] ensures the \Seen flag is NEVER modified
            ftyp, msg_data = imap.fetch(mid, "(BODY.PEEK[])")
            if ftyp != "OK" or not msg_data:
                continue
            raw_bytes = b""
            for part in msg_data:
                if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], bytes):
                    raw_bytes = part[1]
                    break
            if raw_bytes:
                fetched_raw.append(raw_bytes)
        try:
            imap.close()
            imap.logout()
        except Exception:
            pass
        imap = None
        for raw_bytes in fetched_raw:
            parsed = parse_eml_bytes(raw_bytes)
            # Only queue job alerts or identifiable employer emails
            if parsed.proposal_type != "Other" or parsed.extracted_jobs:
                res = ingest_parsed_email(conn, parsed, source="imap")
                processed += 1
                jobs_added += int(res["jobs_added"])
                conn.commit()
        return {
            "status": "ok",
            "message": (
                f"Work mailbox checked: {processed} email(s) read from the last {lookback_days} days, "
                f"{jobs_added} job(s) added. Messages were not marked as read."
            ),
            "processed": processed,
            "jobs_added": jobs_added,
        }
    except Exception as exc:
        return {
            "status": "error",
            "message": f"IMAP error: {type(exc).__name__}: {exc}",
            "processed": processed,
            "jobs_added": jobs_added,
        }
    finally:
        if imap is not None:
            try:
                imap.close()
                imap.logout()
            except Exception:
                pass


def is_valid_http_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)
