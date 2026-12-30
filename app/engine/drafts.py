"""Store review-only drafts for screening answers, interview notes and fit explanations."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from app.config import Settings, get_settings, load_profile
from app.db import utc_now_iso
from app.engine.context import load_known_answers
from app.engine.gemini import draft_interview_notes_with_gemini, draft_screening_answers_with_gemini
from app.engine.normalize import clean_generated_text
from app.engine.screening import evaluate_screening
from app.exports.cv_pack import run_accuracy_check


def save_job_draft(conn: sqlite3.Connection, job_id: int, kind: str, content: dict[str, Any]) -> None:
    now = utc_now_iso()
    conn.execute(
        """
        INSERT INTO job_drafts (job_id, kind, content_json, draft_label, created_at, updated_at)
        VALUES (?, ?, ?, 'DRAFT for Alex to review', ?, ?)
        ON CONFLICT(job_id, kind) DO UPDATE SET
            content_json = excluded.content_json,
            draft_label = excluded.draft_label,
            updated_at = excluded.updated_at
        """,
        (job_id, kind, json.dumps(content), now, now),
    )


def load_job_drafts(conn: sqlite3.Connection, job_id: int) -> dict[str, dict[str, Any]]:
    rows = conn.execute(
        "SELECT kind, content_json, draft_label, updated_at FROM job_drafts WHERE job_id = ?",
        (job_id,),
    ).fetchall()
    drafts: dict[str, dict[str, Any]] = {}
    for row in rows:
        try:
            payload = json.loads(row["content_json"] or "{}")
        except json.JSONDecodeError:
            payload = {}
        if isinstance(payload, dict):
            payload["draft_label"] = row["draft_label"]
            payload["updated_at"] = row["updated_at"]
            drafts[str(row["kind"])] = payload
    return drafts


def _deterministic_interview_notes(job: dict[str, Any]) -> list[str]:
    title = str(job.get("title") or "this role")
    company = str(job.get("company") or "the employer")
    notes = [
        f"DRAFT for Alex to review. Interview notes for {title} at {company}.",
        "Use only verified experience: SailPoint IdentityIQ operations, Entra ID support, privileged access administration, and access reviews.",
        "Do not claim tools or projects that are not in the verified profile.",
    ]
    description = str(job.get("description") or "").strip()
    if description:
        notes.append("Saved advert excerpt: " + clean_generated_text(description[:280]))
    return notes


def prepare_job_drafts(
    conn: sqlite3.Connection,
    job_id: int,
    settings: Settings | None = None,
    gemini_client: Any | None = None,
) -> dict[str, Any]:
    """Build screening and interview drafts for review. Nothing is sent to an employer."""
    s = settings or get_settings()
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        raise ValueError(f"Job {job_id} not found")
    job = dict(row)
    screening = evaluate_screening(job, settings=s, conn=None)
    answers_map = load_known_answers(s)["answers"]
    draft_answers: list[dict[str, str]] = []
    for item in screening.get("mapped") or []:
        draft_answers.append(
            {
                "question": str(item.get("question") or item.get("key") or ""),
                "answer": str(item.get("answer") or ""),
                "source": "known answer",
            }
        )
    unknown = [str(q) for q in (screening.get("unknown") or [])]
    gemini_answers = None
    if unknown:
        gemini_answers = draft_screening_answers_with_gemini(
            conn,
            job,
            unknown,
            {str(k): str(v) for k, v in answers_map.items()},
            settings=s,
            client=gemini_client,
        )
    gemini_by_question = {
        str(item.get("question") or "").strip().lower(): item for item in (gemini_answers or [])
    }
    if unknown:
        profile = load_profile(s)
        for question in unknown:
            gem_item = gemini_by_question.get(question.strip().lower())
            if gem_item:
                answer_text = str(gem_item.get("answer") or "")
                accuracy = run_accuracy_check(answer_text, answer_text, profile)
                if accuracy.passed:
                    draft_answers.append(
                        {
                            "question": question,
                            "answer": str(gem_item.get("answer") or ""),
                            "source": "Gemini draft",
                        }
                    )
                    continue
                draft_answers.append(
                    {
                        "question": question,
                        "answer": "Alex needs to review this answer. The draft did not pass the accuracy check.",
                        "source": "accuracy fallback",
                    }
                )
                continue
            draft_answers.append(
                {
                    "question": question,
                    "answer": "Alex needs to answer this. No known answer is saved yet.",
                    "source": "needs answer",
                }
            )

    interview_notes = draft_interview_notes_with_gemini(conn, job, settings=s, client=gemini_client)
    interview_mode = "gemini" if interview_notes else "deterministic"
    if interview_notes:
        profile = load_profile(s)
        joined = "\n".join(interview_notes)
        accuracy = run_accuracy_check(joined, joined, profile)
        if not accuracy.passed:
            interview_notes = _deterministic_interview_notes(job)
            interview_mode = "deterministic_fallback"
    else:
        interview_notes = _deterministic_interview_notes(job)

    screening_payload = {
        "answers": draft_answers,
        "draft_label": "DRAFT for Alex to review",
    }
    interview_payload = {
        "notes": interview_notes,
        "mode": interview_mode,
        "draft_label": "DRAFT for Alex to review",
    }
    save_job_draft(conn, job_id, "screening", screening_payload)
    save_job_draft(conn, job_id, "interview", interview_payload)
    conn.commit()
    return {"screening": screening_payload, "interview": interview_payload}
