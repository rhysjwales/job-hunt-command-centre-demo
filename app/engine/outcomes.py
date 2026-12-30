"""Outcome status normalisation and outcome date extraction.

Classification rules (evaluated in strict precedence order):
1. Rejected: any status beginning with "Rejected" or containing rejection wording
   ("rejected", "unsuccessful", "not shortlisted", "not moving forward", "not selected",
   "no longer under consideration", "declined by employer", "no interview", "not progressed")
   is ALWAYS 'rejected', even if the wording mentions "interview" or "shortlisted"
   (e.g. "Rejected 18 Dec 2026 (not selected for interview)").
2. Withdrawn: contains "withdrawn".
3. Closed: contains "closed by candidate", "no current vacancy", "vacancy closed",
   "role closed", "on hold", or "no formal outcome".
4. Offer: contains "offer" or "accepted offer".
5. Interview (active interview / call / assessment stage): contains "interview",
   "screening question", "screening call", "assessment", "test due", "call held",
   or "shortlisted" (without negation). Recruiter contact where a call was held
   counts as 'interview'.
6. In progress: recruiter contact still awaiting reply (e.g. "Recruiter contact -
   tailored CV sent ... (awaiting reply)"), "in progress", "section 1 submitted",
   or "progressing".
7. No response: contains "no response" or "ghosted".
8. Awaiting: contains "applied", "submitted", "awaiting", or "received" (or fallback).
"""

from __future__ import annotations

import re

from app.engine.normalize import parse_flexible_date

OUTCOME_CATEGORIES = (
    "awaiting",
    "no_response",
    "rejected",
    "interview",
    "offer",
    "withdrawn",
    "closed",
    "in_progress",
)

REJECTION_PHRASES = (
    "rejected",
    "unsuccessful",
    "not shortlisted",
    "not moving forward",
    "not selected",
    "no longer under consideration",
    "declined by employer",
    "no interview",
    "not progressed",
    "not successful",
)


def normalise_outcome(status_raw: str | None, source_tab: str = "") -> str:
    """Map free-text status values to canonical outcome categories.

    Categories: awaiting, no_response, rejected, interview, offer, withdrawn, closed, in_progress.
    """
    s = (status_raw or "").strip().lower()
    tab = (source_tab or "").strip().lower()

    if not s:
        if tab == "rejected":
            return "rejected"
        if tab == "in_progress":
            return "in_progress"
        return "awaiting"

    # 1. Rejection MUST be checked before interview/shortlisted so phrases like
    #    "Rejected 18 Dec 2026 (not selected for interview)" are never misclassified.
    if s.startswith("rejected") or any(k in s for k in REJECTION_PHRASES):
        return "rejected"

    # 2. Withdrawn
    if "withdrawn" in s:
        return "withdrawn"

    # 3. Closed / no vacancy / on hold
    if any(
        k in s
        for k in (
            "closed by candidate",
            "no current vacancy",
            "vacancy closed",
            "role closed",
            "on hold",
            "no formal outcome",
        )
    ):
        return "closed"

    # 4. Offer
    if any(
        k in s for k in ("accepted offer", "offer received", "job offer", "verbal offer", "written offer")
    ) or re.search(r"\boffer\b", s):
        return "offer"

    # 5. Active interview / screening / call held stage
    if any(
        k in s
        for k in (
            "interview",
            "screening question",
            "screening call",
            "assessment",
            "test due",
            "call held",
            "shortlisted",
        )
    ):
        return "interview"

    # 6. In progress (e.g. recruiter contact still awaiting reply, tailored CV sent)
    if any(
        k in s
        for k in (
            "recruiter contact",
            "tailored cv sent",
            "cv being sent",
            "in progress",
            "section 1 submitted",
            "progressing",
        )
    ):
        return "in_progress"

    # 7. No response / ghosted
    if "no response" in s or "ghosted" in s:
        return "no_response"

    # 8. Applied / awaiting reply
    if any(k in s for k in ("applied", "submitted", "awaiting", "received")):
        if tab == "in_progress":
            return "in_progress"
        return "awaiting"

    if tab == "rejected":
        return "rejected"
    if tab == "in_progress":
        return "in_progress"
    return "awaiting"


def extract_outcome_date(status_raw: str | None, explicit_outcome_date: str | None = None) -> str | None:
    """Extract an ISO outcome date from explicit column or embedded in status text (e.g. 'Rejected 16 Dec 2026')."""
    if explicit_outcome_date and explicit_outcome_date.strip():
        parsed = parse_flexible_date(explicit_outcome_date)
        if parsed.iso:
            return parsed.iso

    if not status_raw:
        return None

    # Look for a date inside status text
    m = re.search(r"(\d{4}-\d{2}-\d{2}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})", status_raw)
    if m:
        parsed = parse_flexible_date(m.group(1))
        if parsed.iso:
            return parsed.iso
    return None
