"""Plain labels and UK times for user-facing screens."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

UK = ZoneInfo("Europe/London")

ROLE_FAMILY_LABELS = {
    "iam_governance": "IAM and governance",
    "access_admin": "Access administration",
    "business_systems_analyst": "Business systems analyst",
    "app_support_2nd_line": "Second line application support",
    "cyber_ai_governance": "Cyber and AI governance",
    "project_support": "Project support",
    "iam_engineer_bridge": "IAM engineer",
    "general_it": "General IT",
    "other": "Other",
}

SOURCE_BOARD_LABELS = {
    "linkedin": "LinkedIn",
    "civil_service_jobs": "Civil Service Jobs",
    "reed": "Reed",
    "totaljobs": "Totaljobs",
    "indeed": "Indeed",
    "adzuna": "Adzuna",
    "workday": "Workday",
    "greenhouse": "Greenhouse",
    "lever": "Lever",
    "ashby": "Ashby",
    "smartrecruiters": "SmartRecruiters",
    "nhs_jobs": "NHS Jobs / Trac",
    "agency": "Agency / recruiter",
    "company_site": "Direct / company site",
    "other": "Not recorded",
}

ANSWER_LABELS = {
    "full_name": "Full name",
    "first_name": "First name",
    "last_name": "Last name",
    "email": "Email",
    "phone": "Phone",
    "location": "Location",
    "postcode_prefix": "Postcode prefix",
    "website": "Website",
    "github": "GitHub",
    "transport": "Transport",
    "willing_to_travel": "Willing to travel",
    "remote_uk": "Remote UK",
    "previously_worked_here": "Previously worked here",
    "right_to_work_uk": "Right to work in the UK",
    "notice_period": "Notice period",
    "availability": "Availability",
    "reason_for_leaving": "Reason for leaving",
    "driving_licence": "Driving licence",
    "owns_car": "Owns a car",
    "security_clearance": "Security clearance",
    "welsh_language": "Welsh language",
    "highest_education": "Highest education",
    "salary_expectation_permanent": "Permanent salary expectation",
    "salary_minimum_permanent": "Minimum permanent salary",
    "contract_day_rate": "Contract day rate",
    "linkedin": "LinkedIn",
    "require_sponsorship": "Needs sponsorship",
    "british_citizen": "British citizen",
    "country": "Country",
}

IMPORT_LABELS = {
    "seed_broad": "Saved search",
    "defaults": "Default search",
    "paste": "Pasted list",
    "paste_api": "Pasted list",
    "api_ingest": "Imported list",
    "gemini-chat": "Pasted list",
    "gemini_chat": "Pasted list",
    "grok-bot-assistant": "Pasted list",
    "grok_bot_assistant": "Pasted list",
    "manual-paste": "Pasted list",
    "manual_paste": "Pasted list",
}

OUTCOME_LABELS = {
    "awaiting": "Awaiting reply",
    "interview": "Interview",
    "in_progress": "In progress",
    "rejected": "Rejected",
    "no_response": "No reply",
    "offer": "Offer",
    "withdrawn": "Withdrawn",
    "closed": "Closed",
}

USER_STATUS_LABELS = {
    "inbox": "New",
    "shortlisted": "Shortlisted",
    "dismissed": "Dismissed",
}

WORK_MODE_LABELS = {
    "remote": "Remote",
    "hybrid": "Hybrid",
    "onsite": "On site",
    "unknown": "Not stated",
}

LIVENESS_LABELS = {
    "live": "Still open",
    "closed": "Closed",
    "unknown": "Open status unknown",
}

QUEUE_STAGE_LABELS = {
    "cv_ready": "CV ready",
    "needs_answer": "Needs an answer",
    "blocked": "Blocked",
    "ready": "Ready to review",
    "queued": "Queued",
    "found": "Queued",
    "applied": "Applied",
    "contact_started": "Contact started",
    "contact_unclear": "Check contact",
    "parked": "Parked",
    "awaiting_confirmation": "Waiting for confirmation",
    "paused": "Paused",
    "prepared": "Ready to review",
}

PLACEHOLDER_EMPLOYERS = {
    "",
    "-",
    "--",
    "?",
    "n/a",
    "na",
    "none",
    "null",
    "nil",
    "unknown",
    "unknown employer",
    "unknown company",
    "jobsite listing",
    "jobsite",
    "unnamed",
    "placeholder",
    "tbd",
    "company name",
    "employer",
    "confidential",
}

_CLIENT_UNNAMED = re.compile(
    r"""
    \s*
    (?:
        [\(\[]\s*client\s*:?\s*[^)\]]*unnamed[^)\]]*[\)\]]
      | [\(\[]\s*unnamed\s+client\s*[\)\]]
      | [\(\[]\s*client\s+unnamed\s*[\)\]]
      | [,;:\-]\s*client\s*:?\s*unnamed
      | \bclient\s+unnamed\b
    )
    """,
    re.I | re.X,
)
_UNNAMED_WORD = re.compile(r"\bunnamed\b", re.I)

FLAG_PHRASES = {
    "closed_job": "Vacancy closed",
    "non_uk": "Outside the UK",
    "own_car_required": "Needs a car",
    "shifts_or_oncall": "Night shifts",
    "frequent_distant_hybrid": "Frequent travel",
    "distant_onsite": "On site away from home",
    "senior_software_dev": "Heavy software role",
    "people_manager": "People manager role",
    "dv_clearance_required": "Needs DV clearance",
    "senior_level": "More senior than usual",
    "welsh_essential": "Welsh is essential",
    "never_claim_okta": "Needs Okta experience",
    "unheld_cert_essential": "Needs a certificate",
    "pay_above_band": "Pay looks senior",
    "pay_far_above_band": "Pay looks senior",
}


def uk_time(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    raw = text.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return text[:16].replace("T", " ")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    local = parsed.astimezone(UK)
    return local.strftime("%d %b %Y, %H:%M")


def uk_deadline(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    raw = text.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return uk_date(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UK)
    local = parsed.astimezone(UK)
    if "T" in text or " " in text[10:]:
        return local.strftime("%d %b %Y, %H:%M") + " UK"
    return local.strftime("%d %b %Y")


def uk_date_input(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    day = text[:10]
    if len(day) == 10 and day[4] == "-" and day[7] == "-":
        year, month, date_part = day.split("-")
        return f"{date_part}/{month}/{year}"
    return text


def uk_date(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    raw = text.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(raw[:10] if len(raw) >= 10 and raw[4] == "-" else raw)
    except ValueError:
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            return text
    return parsed.strftime("%d %b %Y")


def plain_notes(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    kept: list[str] = []
    for line in text.splitlines():
        lowered = line.strip().lower()
        if not lowered:
            continue
        if "kanban" in lowered or lowered.startswith("created from "):
            continue
        kept.append(line.strip())
    return "\n".join(kept)


def plain_employer(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return "Employer not named"
    cleaned = _CLIENT_UNNAMED.sub("", text).strip(" -|,")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    lowered = cleaned.lower()
    if lowered in PLACEHOLDER_EMPLOYERS or lowered.startswith("jobsite"):
        return "Employer not named"
    if _UNNAMED_WORD.search(cleaned) and ("client" in lowered or lowered in PLACEHOLDER_EMPLOYERS):
        remainder = _UNNAMED_WORD.sub("", cleaned)
        remainder = re.sub(r"\bclient\b", " ", remainder, flags=re.I)
        remainder = re.sub(r"[\(\)\[\]:,|-]+", " ", remainder)
        remainder = re.sub(r"\s+", " ", remainder).strip()
        if not remainder or remainder.lower() in PLACEHOLDER_EMPLOYERS:
            return "Employer not named"
        return remainder
    return cleaned or "Employer not named"


def plain_outcome(value: Any) -> str:
    key = str(value or "").strip()
    if key in OUTCOME_LABELS:
        return OUTCOME_LABELS[key]
    return key.replace("_", " ")


def outcome_badge_class(value: Any) -> str:
    key = str(value or "").strip()
    if key in ("interview", "in_progress", "offer"):
        return "badge-emerald"
    if key == "rejected":
        return "badge-red"
    if key == "awaiting":
        return "badge-sky"
    if key == "no_response":
        return "badge-amber"
    return "badge-slate"


def plain_user_status(value: Any) -> str:
    key = str(value or "").strip()
    return USER_STATUS_LABELS.get(key, key.replace("_", " "))


def plain_work_mode(value: Any) -> str:
    key = str(value or "").strip()
    return WORK_MODE_LABELS.get(key, key.replace("_", " ") or "Not stated")


def plain_liveness(value: Any) -> str:
    key = str(value or "").strip()
    return LIVENESS_LABELS.get(key, key.replace("_", " ") or "Open status unknown")


def plain_queue_stage(value: Any) -> str:
    key = str(value or "").strip()
    return QUEUE_STAGE_LABELS.get(key, key.replace("_", " "))


def _flag_parts(flag: Any) -> tuple[str, str]:
    if isinstance(flag, dict):
        return str(flag.get("code") or ""), str(flag.get("severity") or "")
    return str(getattr(flag, "code", "") or ""), str(getattr(flag, "severity", "") or "")


def plain_flag(flag: Any) -> str:
    code, _severity = _flag_parts(flag)
    if code in FLAG_PHRASES:
        return FLAG_PHRASES[code]
    if isinstance(flag, dict):
        label = str(flag.get("label") or "").strip()
    else:
        label = str(getattr(flag, "label", "") or flag or "").strip()
    if not label:
        return "Check this role"
    lowered = label.lower()
    if "alex" in lowered or "target band" in lowered or "red flag" in lowered:
        return "Check this role"
    return label


_REASON_LABELS = {
    "Non-UK location": "Outside the UK",
    "Seniority stretch (Alex is mid-level)": "More senior than usual",
    "Pay above target band (likely senior)": "Pay looks senior",
    "Pay far above target band": "Pay looks senior",
    "Pay above target band": "Pay looks senior",
    "Vacancy closed": "Vacancy closed",
    "Own car or multi-site driving required": "Needs a car",
    "Night shifts or 24/7 rota that includes nights": "Night shifts",
    "Frequent hybrid outside South Wales or Bristol (>2 days/month)": "Frequent travel",
    "Onsite role outside South Wales": "On site away from home",
    "5 days onsite outside South Wales": "On site away from home",
    "Senior software developer or heavy engineering role": "Heavy software role",
    "Heavy commercial software development required": "Heavy software role",
    "People manager, Team Lead, Director, or Head of role": "People manager role",
    "People management focus": "People manager role",
    "DV clearance required": "Needs DV clearance",
    "Welsh language listed as essential": "Welsh is essential",
    "Requires hands-on Okta (not in Alex's experience)": "Needs Okta experience",
    "Requires certification not held (CISSP/CISM/CRISC)": "Needs a certificate",
}


def plain_reason(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    text = re.sub(r"^(Hard|Soft) red flag:\s*", "", text, flags=re.I)
    for old, new in _REASON_LABELS.items():
        text = text.replace(old, new)
    text = text.replace("Alex is mid-level", "more senior than usual")
    text = text.replace("likely senior", "looks senior")
    return text


def plain_job_warning(job: Any) -> str:
    if isinstance(job, dict):
        flags = job.get("red_flags") or []
    else:
        flags = getattr(job, "red_flags", None) or []
    for flag in flags:
        _code, severity = _flag_parts(flag)
        if severity == "hard":
            return plain_flag(flag)
    return ""


def plain_recommendation(value: Any) -> str:
    text = str(value or "")
    if text == "Reject (red flag)":
        return "Not a fit"
    return text


def plain_role_family(value: Any) -> str:
    key = str(value or "")
    return ROLE_FAMILY_LABELS.get(key, key.replace("_", " "))


def plain_import_label(value: Any) -> str:
    key = str(value or "").strip()
    if key in IMPORT_LABELS:
        return IMPORT_LABELS[key]
    return key.replace("_", " ").replace("-", " ")


def plain_source_board(value: Any) -> str:
    key = str(value or "").strip()
    if key in SOURCE_BOARD_LABELS:
        return SOURCE_BOARD_LABELS[key]
    return key.replace("_", " ").strip() or "Not recorded"


def plain_answer_label(value: Any) -> str:
    key = str(value or "").strip()
    if key in ANSWER_LABELS:
        return ANSWER_LABELS[key]
    label = key.replace("_", " ").strip()
    return label[:1].upper() + label[1:] if label else ""


def plain_sync_message(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    lowered = text.lower()
    if "metadata key" in lowered or "google sheets sync completed" in lowered:
        inserted = re.search(r"(\d+)\s+inserted", text, re.I)
        updated = re.search(r"(\d+)\s+updated", text, re.I)
        parts = []
        if inserted:
            parts.append(f"{inserted.group(1)} new")
        if updated:
            parts.append(f"{updated.group(1)} updated")
        if parts:
            return "Tracker sync finished: " + ", ".join(parts) + "."
        return "Tracker sync finished."
    return text


def plain_run_message(value: Any) -> str:
    text = str(value or "")
    upper = text.upper()
    if "ADZUNA_APP_ID" in upper or "ADZUNA_APP_KEY" in upper:
        return "Adzuna search is not connected."
    if "REED_API_KEY" in upper:
        return "Reed search is not connected."
    if "SKIPPED GRACEFULLY" in upper:
        return "This search was skipped."
    return text


def register_display_filters(env: Any) -> None:
    env.filters["uk_time"] = uk_time
    env.filters["uk_date"] = uk_date
    env.filters["uk_date_input"] = uk_date_input
    env.filters["uk_deadline"] = uk_deadline
    env.filters["plain_recommendation"] = plain_recommendation
    env.filters["plain_role_family"] = plain_role_family
    env.filters["plain_import_label"] = plain_import_label
    env.filters["plain_run_message"] = plain_run_message
    env.filters["plain_source_board"] = plain_source_board
    env.filters["plain_answer_label"] = plain_answer_label
    env.filters["plain_sync_message"] = plain_sync_message
    env.filters["plain_employer"] = plain_employer
    env.filters["plain_notes"] = plain_notes
    env.filters["plain_outcome"] = plain_outcome
    env.filters["outcome_badge_class"] = outcome_badge_class
    env.filters["plain_user_status"] = plain_user_status
    env.filters["plain_work_mode"] = plain_work_mode
    env.filters["plain_liveness"] = plain_liveness
    env.filters["plain_queue_stage"] = plain_queue_stage
    env.filters["plain_flag"] = plain_flag
    env.filters["plain_reason"] = plain_reason
    env.filters["plain_job_warning"] = plain_job_warning
