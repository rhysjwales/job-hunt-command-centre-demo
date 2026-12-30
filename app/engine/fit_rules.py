"""Fit exclusions and parked roles for the application queue."""

from __future__ import annotations

from typing import Any

from app.config import Settings, load_answers
from app.engine.normalize import normalise_company

PARKED_EMPLOYERS = ("paused example ltd",)
DO_NOT_CONTACT = ("blocked example recruiter",)
CV_LIBRARY_BLOCKED_CV = "Outdated-Sample-CV.pdf"


def _hay(job: dict[str, Any]) -> str:
    return " ".join(
        str(job.get(key) or "") for key in ("company", "title", "description", "url", "source")
    ).lower()


def parked_or_blocked_reason(job: dict[str, Any], settings: Settings | None = None) -> str:
    hay = _hay(job)
    company = normalise_company(str(job.get("company") or ""))
    answers = load_answers(settings) if settings else {}
    parked = [str(x).lower() for x in (answers.get("parked_employers") or PARKED_EMPLOYERS)]
    blocked = [str(x).lower() for x in (answers.get("do_not_contact") or DO_NOT_CONTACT)]
    for name in parked or PARKED_EMPLOYERS:
        token = name.lower()
        if token and (token in hay or token in company):
            return f"Paused employer: {job.get('company')}. Leave it parked."
    for name in blocked or DO_NOT_CONTACT:
        token = name.lower()
        if token and token in hay:
            return f"Do not contact {name}."
    return ""


def cv_library_blocker(job: dict[str, Any], cv_path: str) -> str:
    hay = _hay(job)
    is_cv_library = "cv-library" in hay or "cv library" in hay or "cvlibrary" in hay
    if is_cv_library and CV_LIBRARY_BLOCKED_CV.lower() in (cv_path or "").lower():
        return f"CV-Library application blocked while the attached CV is still {CV_LIBRARY_BLOCKED_CV}."
    return ""


def passes_fit_rules(job: dict[str, Any]) -> tuple[bool, str]:
    recommendation = str(job.get("recommendation") or "")
    if recommendation == "Reject (red flag)":
        flags = job.get("red_flags_json") or job.get("red_flags") or ""
        return False, f"Fit rules rejected this role. {flags}".strip()
    if recommendation not in ("Strong fit", "Good fit"):
        return False, "Role does not pass the fit rules."
    blocked = parked_or_blocked_reason(job)
    if blocked:
        return False, blocked
    return True, ""
