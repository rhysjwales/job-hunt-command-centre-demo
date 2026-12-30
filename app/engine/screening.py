"""Extract likely screening questions and map them to known answers."""

from __future__ import annotations

import re
from typing import Any

import httpx

from app.config import USER_AGENT, Settings, get_settings
from app.engine.context import match_question_to_answer, record_open_question

QUESTION_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"right to work|eligible to work|authori[sz]ed to work", "Do you have the right to work in the UK?"),
    (r"sponsor|visa", "Will you require visa sponsorship?"),
    (r"notice period|when can you start|available to start", "What is your notice period or start date?"),
    (r"salary expectation|expected salary|salary requirement", "What is your salary expectation?"),
    (r"driving licen[cs]e", "Do you hold a full UK driving licence?"),
    (r"security clearance|sc clear", "Do you hold security clearance?"),
    (r"welsh", "Do you speak Welsh?"),
    (r"willing to travel|travel requirement", "Are you willing to travel?"),
    (
        r"previously (worked|employed)|worked (for|with) (us|this company)",
        "Have you previously worked for this employer?",
    ),
)

GREENHOUSE_JOB_URL = "https://boards-api.greenhouse.io/v1/boards/{token}/jobs/{job_id}?questions=true"


def extract_questions_from_text(text: str) -> list[str]:
    hay = text or ""
    found: list[str] = []
    for pattern, label in QUESTION_PATTERNS:
        if re.search(pattern, hay, flags=re.I):
            found.append(label)
    for raw in re.findall(r"(?:^|[.\n]\s*)([A-Z][^?\n.]{8,160}\?)", hay):
        cleaned = " ".join(raw.split())
        if cleaned not in found:
            found.append(cleaned)
    return found


def parse_greenhouse_source(source: str, url: str = "") -> tuple[str, str] | None:
    src = (source or "").strip()
    if src.lower().startswith("greenhouse:"):
        token = src.split(":", 1)[1].strip()
        return token, ""
    match = re.search(r"greenhouse\.io/([^/]+)/jobs/(\d+)", url or "", flags=re.I)
    if match:
        return match.group(1), match.group(2)
    match = re.search(r"boards-api\.greenhouse\.io/v1/boards/([^/]+)/jobs/(\d+)", url or "", flags=re.I)
    if match:
        return match.group(1), match.group(2)
    return None


def fetch_greenhouse_questions(
    token: str,
    job_id: str,
    client: httpx.Client | None = None,
) -> list[str]:
    """Read public Greenhouse application questions (HTTP GET only)."""
    if not token or not job_id:
        return []
    own = client is None
    http = client or httpx.Client(timeout=15.0, headers={"User-Agent": USER_AGENT})
    try:
        resp = http.get(GREENHOUSE_JOB_URL.format(token=token, job_id=job_id))
        if resp.status_code != 200:
            return []
        payload = resp.json()
        questions = payload.get("questions") or []
        labels: list[str] = []
        for item in questions:
            label = str(item.get("label") or item.get("description") or "").strip()
            if label:
                labels.append(label)
        return labels
    except (httpx.HTTPError, ValueError, TypeError):
        return []
    finally:
        if own:
            http.close()


def evaluate_screening(
    job: dict[str, Any],
    settings: Settings | None = None,
    client: httpx.Client | None = None,
    conn: Any | None = None,
) -> dict[str, Any]:
    """Map screening questions to known answers. Unknown required questions pause the role."""
    s = settings or get_settings()
    questions = extract_questions_from_text(f"{job.get('title', '')}\n{job.get('description', '')}")
    parsed = parse_greenhouse_source(str(job.get("source") or ""), str(job.get("url") or ""))
    source_job_id = str(job.get("source_job_id") or "")
    if parsed:
        token, url_job_id = parsed
        questions.extend(fetch_greenhouse_questions(token, url_job_id or source_job_id, client=client))

    mapped: list[dict[str, str]] = []
    unknown: list[str] = []
    seen: set[str] = set()
    for question in questions:
        key = question.strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        matched = match_question_to_answer(question, settings=s)
        if matched:
            mapped.append(matched)
        else:
            unknown.append(question)
            if conn is not None:
                record_open_question(conn, question, job_id=int(job["id"]) if job.get("id") else None)

    answers = {item["key"]: item["answer"] for item in mapped}
    unique_questions = []
    for question in questions:
        if question not in unique_questions:
            unique_questions.append(question)
    return {
        "questions": unique_questions,
        "mapped": mapped,
        "unknown": unknown,
        "answers": answers,
        "paused": bool(unknown),
        "pause_reason": ("Unknown screening question: " + "; ".join(unknown[:3]) if unknown else ""),
    }
