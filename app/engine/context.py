"""Built-in candidate context and screening-answer store for Alex Morgan."""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from app.config import Settings, get_settings, load_answers, load_profile, save_yaml_file
from app.db import utc_now_iso
from app.engine.normalize import clean_generated_text, normalise_company


def _slug_key(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "_", (text or "").strip().lower()).strip("_")
    return cleaned[:80] or "question"


def answers_from_profile(settings: Settings | None = None) -> dict[str, str]:
    """Seed known answers from the verified profile when answers.yaml is missing a key."""
    profile = load_profile(settings)
    candidate = profile.get("candidate") or {}
    targets = profile.get("targets") or {}
    seeded = {
        "full_name": str(candidate.get("name") or "Alex Morgan"),
        "email": str(candidate.get("email") or ""),
        "phone": str(candidate.get("phone") or ""),
        "location": str(candidate.get("location") or ""),
        "right_to_work_uk": "Yes" if candidate.get("right_to_work") else "",
        "notice_period": str(candidate.get("availability") or ""),
        "availability": str(candidate.get("availability") or ""),
        "reason_for_leaving": str(candidate.get("reason_for_leaving") or ""),
        "driving_licence": "Yes" if candidate.get("driving_licence") else "No",
        "owns_car": "Yes" if candidate.get("owns_car") else "No",
        "security_clearance": str(candidate.get("security_clearance") or ""),
        "welsh_language": "Yes" if candidate.get("welsh_language") else "No",
        "highest_education": str(candidate.get("highest_education_form") or ""),
        "salary_expectation_permanent": str(targets.get("permanent_priority_gbp") or ""),
        "salary_minimum_permanent": str(targets.get("permanent_min_gbp") or ""),
        "contract_day_rate": str(targets.get("contract_benchmark_day_gbp") or ""),
        "linkedin": str(candidate.get("linkedin") or ""),
        "require_sponsorship": "No",
        "british_citizen": "Yes",
        "country": "United Kingdom",
    }
    return {k: clean_generated_text(v) for k, v in seeded.items() if str(v).strip()}


def load_known_answers(settings: Settings | None = None) -> dict[str, Any]:
    s = settings or get_settings()
    data = load_answers(s)
    answers = dict(answers_from_profile(s))
    raw_answers = data.get("answers")
    file_answers = raw_answers if isinstance(raw_answers, dict) else {}
    for key, value in file_answers.items():
        if value is None:
            continue
        answers[str(key)] = clean_generated_text(str(value))
    raw_aliases = data.get("question_aliases")
    aliases = raw_aliases if isinstance(raw_aliases, dict) else {}
    return {"answers": answers, "aliases": aliases, "raw": data}


def save_known_answer(key: str, value: str, settings: Settings | None = None) -> dict[str, Any]:
    """Persist a newly stated answer into answers.yaml."""
    s = settings or get_settings()
    data = load_answers(s)
    raw_answers = data.get("answers")
    answers = dict(raw_answers) if isinstance(raw_answers, dict) else {}
    raw_aliases = data.get("question_aliases")
    aliases = raw_aliases if isinstance(raw_aliases, dict) else {}
    clean_key = _slug_key(key)
    answers[clean_key] = clean_generated_text(value)
    data["answers"] = answers
    data["question_aliases"] = aliases
    save_yaml_file(s.answers_path, data)
    return {"key": clean_key, "value": answers[clean_key]}


def match_question_to_answer(question: str, settings: Settings | None = None) -> dict[str, str] | None:
    """Return a known answer for a screening question, or None if Alex needs to answer it."""
    store = load_known_answers(settings)
    answers: dict[str, str] = store["answers"]
    aliases: dict[str, Any] = store["aliases"]
    hay = (question or "").strip().lower()
    if not hay:
        return None
    for key, phrases in aliases.items():
        if key not in answers:
            continue
        for phrase in phrases or []:
            token = str(phrase).lower()
            if token and token in hay:
                leftover = hay.replace(token, " ")
                leftover = re.sub(r"[^a-z0-9]+", " ", leftover).strip()
                stop = {
                    "do",
                    "you",
                    "have",
                    "the",
                    "a",
                    "an",
                    "your",
                    "please",
                    "confirm",
                    "what",
                    "is",
                    "are",
                    "in",
                    "to",
                    "of",
                    "or",
                    "and",
                    "for",
                }
                leftover_words = [w for w in leftover.split() if w not in stop]
                # A known phrase inside a longer unknown question must still pause.
                if len(leftover_words) > 3:
                    continue
                return {"key": str(key), "answer": answers[str(key)], "question": question}
    for key, value in answers.items():
        label = key.replace("_", " ")
        if label and label in hay:
            return {"key": key, "answer": value, "question": question}
    return None


def record_open_question(
    conn: sqlite3.Connection,
    question_text: str,
    job_id: int | None = None,
) -> int:
    key = _slug_key(question_text)
    existing = conn.execute(
        """
        SELECT id FROM context_questions
        WHERE question_key = ? AND IFNULL(job_id, 0) = IFNULL(?, 0) AND status = 'open'
        """,
        (key, job_id),
    ).fetchone()
    if existing:
        return int(existing["id"])
    cur = conn.execute(
        """
        INSERT INTO context_questions (question_key, question_text, job_id, status, created_at)
        VALUES (?, ?, ?, 'open', ?)
        """,
        (key, clean_generated_text(question_text), job_id, utc_now_iso()),
    )
    return int(cur.lastrowid or 0)


def list_open_questions(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in conn.execute(
            """
            SELECT q.*, j.title AS job_title, j.company AS job_company
            FROM context_questions q
            LEFT JOIN jobs j ON j.id = q.job_id
            WHERE q.status = 'open'
            ORDER BY q.id DESC
            """
        ).fetchall()
    ]


def answer_open_question(
    conn: sqlite3.Connection,
    question_id: int,
    answer_text: str,
    settings: Settings | None = None,
) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM context_questions WHERE id = ?", (question_id,)).fetchone()
    if row is None:
        return {"ok": False, "message": "Question not found."}
    saved = save_known_answer(str(row["question_key"]), answer_text, settings=settings)
    conn.execute(
        """
        UPDATE context_questions
        SET status = 'answered', answer_text = ?, resolved_at = ?
        WHERE id = ?
        """,
        (clean_generated_text(answer_text), utc_now_iso(), question_id),
    )
    return {"ok": True, "saved": saved, "job_id": row["job_id"]}


def employer_norm(name: str) -> str:
    return normalise_company(name or "")
