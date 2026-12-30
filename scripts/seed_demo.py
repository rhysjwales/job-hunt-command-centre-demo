"""Load fictional vacancies, applications and messages into the local demo database."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import get_settings
from app.db import db_session, init_db, utc_now_iso
from app.engine.scorer import score_one_job


def seed() -> None:
    s = get_settings()
    init_db(s)
    jobs = json.loads((s.seed_dir / "demo-jobs.json").read_text(encoding="utf-8"))
    now = utc_now_iso()
    today = datetime.now(UTC)
    with db_session(s.db_path) as conn:
        if conn.execute("SELECT COUNT(*) FROM jobs WHERE source = 'demo'").fetchone()[0]:
            print("Demo data is already loaded. Nothing changed.")
            return
        ids = []
        for i, j in enumerate(jobs, 1):
            day = (today - timedelta(days=i % 5)).date().isoformat()
            row = {
                **j,
                "source": "demo",
                "source_job_id": f"demo-{i}",
                "canonical_url": j["url"],
                "resolved_url": j["url"],
                "title_norm": j["title"].lower(),
                "company_norm": j["company"].lower(),
                "location_norm": j["location"].lower(),
                "salary_period": "year",
                "salary_raw": f"£{j['salary_min']:,} to £{j['salary_max']:,}",
                "posted_date": day,
                "first_seen": now,
                "last_seen": now,
                "liveness_status": "live",
            }
            cols = ", ".join(row)
            marks = ", ".join("?" for _ in row)
            cur = conn.execute(f"INSERT INTO jobs ({cols}) VALUES ({marks})", list(row.values()))
            ids.append(int(cur.lastrowid))
        for job_id in ids:
            score_one_job(conn, job_id, s, use_gemini=False)

        apps = [
            (7, "Interview", "interview"),
            (8, "Awaiting response", "awaiting"),
            (9, "Rejected", "rejected"),
            (10, "Awaiting response", "awaiting"),
        ]
        app_ids = []
        for n, (idx, status, outcome) in enumerate(apps, 1):
            j = jobs[idx]
            day = (today - timedelta(days=n + 2)).date().isoformat()
            row = {
                "external_key": f"demo-application-{n}",
                "source_file": "demo-jobs.json",
                "date_applied_raw": day,
                "date_applied": day,
                "role": j["title"],
                "role_norm": j["title"].lower(),
                "employer": j["company"],
                "employer_norm": j["company"].lower(),
                "location_work_pattern": j["location"],
                "location_norm": j["location"].lower(),
                "work_mode": j["work_mode"],
                "salary_min": j["salary_min"],
                "salary_max": j["salary_max"],
                "salary_period": "year",
                "status_raw": status,
                "outcome_category": outcome,
                "notes": "Fictional application for demonstration.",
                "canonical_url": j["url"],
                "imported_at": now,
                "updated_at": now,
            }
            cols = ", ".join(row)
            marks = ", ".join("?" for _ in row)
            cur = conn.execute(f"INSERT INTO applications ({cols}) VALUES ({marks})", list(row.values()))
            app_ids.append(int(cur.lastrowid))

        for pos, job_idx in enumerate([0, 1, 2, 7]):
            paused = job_idx == 7
            conn.execute(
                """INSERT INTO apply_queue
                (job_id, status, pause_reason, stage, next_action, contact_started, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    ids[job_idx],
                    "paused" if paused else "queued",
                    "Employer made contact. Automation stopped." if paused else "",
                    "applied" if paused else "found",
                    "Reply to the employer yourself" if paused else "Review the role and prepare a draft CV",
                    1 if paused else 0,
                    now,
                    now,
                ),
            )

        j = jobs[7]
        conn.execute(
            """INSERT INTO contact_events
            (job_id, application_id, employer, employer_norm, role, direction, source, summary, occurred_at, created_at)
            VALUES (?, ?, ?, ?, ?, 'from_employer', 'demo', ?, ?, ?)""",
            (
                ids[7],
                app_ids[0],
                j["company"],
                j["company"].lower(),
                j["title"],
                "Fictional recruiter invited Alex Morgan to an interview.",
                now,
                now,
            ),
        )
        conn.execute(
            """INSERT INTO email_proposals
            (message_id, source, received_at, sender, subject, proposal_type, proposed_outcome,
             matched_application_id, matched_label, match_confidence, snippet, status, created_at)
             VALUES (?, 'eml', ?, ?, ?, 'Interview', 'interview', ?, ?, 0.98, ?, 'pending', ?)""",
            (
                "demo-message-1",
                now,
                "recruitment@taff-vale.example",
                "Interview invitation: IAM Analyst",
                app_ids[0],
                f"{j['title']} at {j['company']}",
                "Fictional email. Hello Alex, we would like to invite you to an interview next week.",
                now,
            ),
        )
        conn.execute(
            """INSERT INTO context_questions (question_key, question_text, job_id, status, created_at)
               VALUES ('demo-shift', 'Can you work one Saturday a month?', ?, 'open', ?)""",
            (ids[1], now),
        )
    print(f"Loaded {len(jobs)} fictional vacancies, {len(apps)} applications and a sample interview email.")


if __name__ == "__main__":
    seed()
