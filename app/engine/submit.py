"""Application submission adapters.

SAFETY:
- Real HTTP submission stays off unless AUTO_APPLY_ENABLED and AUTO_APPLY_REVIEWED are both true.
- This module never sends email, never creates accounts, and never replies to employers.
- Account-needed boards pause instead of attempting a login.
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import httpx

from app.config import USER_AGENT, Settings, get_settings
from app.engine.normalize import classify_apply_path
from app.engine.screening import parse_greenhouse_source

GREENHOUSE_APPLY_URL = "https://boards-api.greenhouse.io/v1/boards/{token}/jobs/{job_id}"


def submission_gate(settings: Settings | None = None) -> dict[str, Any]:
    s = settings or get_settings()
    allowed = s.submission_allowed()
    return {
        "allowed": allowed,
        "enabled": s.auto_apply_enabled,
        "reviewed": s.auto_apply_reviewed,
        "message": (
            "Submission is enabled after review." if allowed else "Applications are not sent automatically."
        ),
    }


def build_application_payload(
    job: dict[str, Any], answers: dict[str, str], cv_pdf_path: str = ""
) -> dict[str, Any]:
    return {
        "first_name": answers.get("first_name") or "Alex",
        "last_name": answers.get("last_name") or "Morgan",
        "email": answers.get("email") or "alex.morgan@example.com",
        "phone": answers.get("phone") or "",
        "location": answers.get("location") or "Riverdale, UK",
        "resume_path": cv_pdf_path,
        "job_id": job.get("id"),
        "job_title": job.get("title"),
        "company": job.get("company"),
        "url": job.get("resolved_url") or job.get("url"),
        "answers": answers,
    }


def submit_greenhouse_application(
    job: dict[str, Any],
    payload: dict[str, Any],
    settings: Settings | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """POST a Greenhouse application. Refuses unless the review gate is open."""
    s = settings or get_settings()
    gate = submission_gate(s)
    if not gate["allowed"]:
        return {"ok": False, "status": "switched_off", "message": gate["message"]}
    if not s.greenhouse_job_board_api_key:
        return {
            "ok": False,
            "status": "needs_integration",
            "message": (
                "Greenhouse Job Board application POST needs the employer's Job Board API key. "
                "Public candidate apply pages also need a reviewed browser submit path."
            ),
        }
    parsed = parse_greenhouse_source(str(job.get("source") or ""), str(job.get("url") or ""))
    token = parsed[0] if parsed else ""
    job_post_id = (parsed[1] if parsed and parsed[1] else "") or str(job.get("source_job_id") or "")
    if not token or not job_post_id:
        return {
            "ok": False,
            "status": "unsupported",
            "message": "Could not read the Greenhouse board token or job id.",
        }

    data = {
        "first_name": payload.get("first_name"),
        "last_name": payload.get("last_name"),
        "email": payload.get("email"),
        "phone": payload.get("phone"),
        "location": payload.get("location"),
    }
    files = None
    resume_path = str(payload.get("resume_path") or "")
    if resume_path and Path(resume_path).exists():
        files = {"resume": (Path(resume_path).name, Path(resume_path).read_bytes(), "application/pdf")}

    token_b64 = base64.b64encode(s.greenhouse_job_board_api_key.encode("utf-8")).decode("ascii")
    own = client is None
    http = client or httpx.Client(timeout=30.0, headers={"User-Agent": USER_AGENT})
    try:
        resp = http.post(
            GREENHOUSE_APPLY_URL.format(token=token, job_id=job_post_id),
            data=data,
            files=files,
            headers={"Authorization": f"Basic {token_b64}"},
        )
        if resp.status_code >= 400:
            return {
                "ok": False,
                "status": "submit_failed",
                "message": f"Greenhouse returned HTTP {resp.status_code}.",
            }
        return {"ok": True, "status": "submitted", "message": "Greenhouse application submitted."}
    except httpx.HTTPError as exc:
        return {"ok": False, "status": "submit_failed", "message": f"{type(exc).__name__}: {exc}"}
    finally:
        if own:
            http.close()


def submit_application(
    job: dict[str, Any],
    payload: dict[str, Any],
    settings: Settings | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Submit one prepared application, or refuse while the gate is closed."""
    s = settings or get_settings()
    gate = submission_gate(s)
    if not gate["allowed"]:
        return {"ok": False, "status": "switched_off", "message": gate["message"]}

    path = classify_apply_path(str(job.get("source") or ""), str(job.get("url") or ""))
    if path == "account_needed":
        return {
            "ok": False,
            "status": "needs_login",
            "message": "This board needs a job-board login. Accounts are not created automatically.",
        }
    source = str(job.get("source") or "").lower()
    url = str(job.get("url") or "").lower()
    if "greenhouse" in source or "greenhouse.io" in url:
        return submit_greenhouse_application(job, payload, settings=s, client=client)
    if "lever" in source or "lever.co" in url:
        return {
            "ok": False,
            "status": "needs_integration",
            "message": "Lever public apply pages need a reviewed hosted-form submit path. No Lever apply API key is configured.",
        }
    if "ashby" in source or "ashbyhq.com" in url:
        return {
            "ok": False,
            "status": "needs_integration",
            "message": "Ashby public apply pages need a reviewed hosted-form submit path.",
        }
    return {
        "ok": False,
        "status": "needs_integration",
        "message": "This listing cannot be applied to from here yet.",
    }
