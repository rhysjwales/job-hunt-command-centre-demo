"""Track tests, assessments, and other actions Alex must complete."""

from __future__ import annotations

import re
import sqlite3
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from app.db import utc_now_iso

UK = ZoneInfo("Europe/London")
OPEN_STATUSES = ("open",)
SUGGESTED_STATUSES = ("suggested",)
ACTIVE_STATUSES = ("open", "suggested")
HISTORY_STATUSES = ("done", "not_needed")
CLOSED_OUTCOMES = frozenset({"rejected", "withdrawn", "closed"})
FEW_DAYS = 3
GROUP_ORDER = (
    ("overdue", "Overdue"),
    ("today", "Due today"),
    ("soon", "Due in the next few days"),
    ("later", "Due later"),
    ("none", "No deadline recorded"),
)

_ACTION_HINT = re.compile(
    r"\b("
    r"personality assessment|numerical test|judgement test|judgment test|"
    r"verbal test|work strengths(?: test)?|online assessment|online test|"
    r"psychometric|assessment|quiz|screening questions|screening details"
    r")\b",
    re.I,
)
_NAMED_TASK = re.compile(
    r"("
    r"Civil Service\s+(?:Numerical|Judgement|Judgment|Verbal|Work Strengths)\s+Tests?"
    r"|Rembrandt(?:\s+Personality)?\s+Assessment"
    r"|(?:Numerical|Judgement|Judgment|Verbal|Work Strengths)\s+Tests?"
    r"|[A-Z][\w'’-]+(?:\s+[A-Z][\w'’-]+){0,3}\s+Personality Assessment"
    r"|online assessment"
    r"|online test"
    r")",
    re.I,
)
_COMPLETE_SUBJECT = re.compile(
    r"(?:action required:\s*)?(complete your\s+.+)$",
    re.I,
)
_URL = re.compile(r"https?://[^\s<>\"']+", re.I)
_DEADLINE_CUE = re.compile(
    r"\b(?:due(?:\s+by|\s+on)?|deadline\s*(?:is|:|of)|complete(?:d)?\s+by|must be completed by|"
    r"by\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)|by\s+(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday))\b",
    re.I,
)
_NO_DEADLINE = re.compile(r"\bno deadline\b", re.I)
_ISO_DATE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})(?:[ T](\d{1,2}:\d{2})(?::\d{2})?)?\b")
_UK_DATE = re.compile(
    r"\b(\d{1,2})\s+"
    r"(January|February|March|April|May|June|July|August|September|October|November|December|"
    r"Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)"
    r"\s+(20\d{2})\b",
    re.I,
)
_TIME = re.compile(
    r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b|\b([01]?\d|2[0-3]):([0-5]\d)\b",
    re.I,
)
_MONTHS = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sep": 9,
    "sept": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}


def _norm_task(task: str) -> str:
    text = re.sub(r"\s+", " ", task.strip().lower())
    text = re.sub(r"^(complete your|complete the|complete)\s+", "", text)
    return text.replace(" personality ", " ")


def _clean_link(value: str) -> str:
    text = (value or "").strip()
    if not text:
        return ""
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    return text


def _clean_deadline(value: str) -> str:
    text = (value or "").strip().replace(" ", "T")
    if not text:
        return ""
    if re.fullmatch(r"20\d{2}-\d{2}-\d{2}", text):
        return text
    match = re.fullmatch(r"(20\d{2}-\d{2}-\d{2})T(\d{2}:\d{2})(?::\d{2})?", text)
    if match:
        return f"{match.group(1)}T{match.group(2)}"
    return ""


def parse_deadline_date(value: str) -> str:
    text = (value or "").strip()
    if not text:
        return ""
    if re.fullmatch(r"20\d{2}-\d{2}-\d{2}", text):
        try:
            parsed = datetime.fromisoformat(text).replace(tzinfo=UK)
        except ValueError:
            return ""
        return parsed.strftime("%Y-%m-%d")
    match = re.fullmatch(r"(\d{1,2})[/\-.](\d{1,2})[/\-.](20\d{2})", text)
    if not match:
        return ""
    day = int(match.group(1))
    month = int(match.group(2))
    year = int(match.group(3))
    try:
        parsed = datetime(year, month, day, tzinfo=UK)
    except ValueError:
        return ""
    return parsed.strftime("%Y-%m-%d")


def combine_deadline(date_value: str, time_value: str) -> str:
    day = parse_deadline_date(date_value)
    clock = (time_value or "").strip()
    if not day:
        return ""
    if clock:
        return _clean_deadline(f"{day}T{clock}")
    return _clean_deadline(day)


def deadline_from_form(date_value: str, time_value: str) -> tuple[str, str]:
    raw_date = (date_value or "").strip()
    raw_time = (time_value or "").strip()
    if not raw_date:
        if raw_time:
            return "", "Add the deadline date as well as the time."
        return "", ""
    day = parse_deadline_date(raw_date)
    if not day:
        return "", "Use a date like 11/01/2027."
    if raw_time and not re.fullmatch(r"\d{2}:\d{2}", raw_time):
        return "", "Use a time like 12:00."
    return combine_deadline(day, raw_time), ""


def _row_to_action(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    item = dict(row)
    item["deadline"] = str(item.get("deadline") or "")
    item["link"] = str(item.get("link") or "")
    item["task"] = str(item.get("task") or "")
    item["status"] = str(item.get("status") or "")
    item["source"] = str(item.get("source") or "")
    item["source_excerpt"] = str(item.get("source_excerpt") or "")
    item["snoozed_until"] = str(item.get("snoozed_until") or "")
    item["employer_norm"] = str(item.get("employer_norm") or "")
    item["role_norm"] = str(item.get("role_norm") or "")
    return item


def uk_today(now: datetime | None = None) -> date:
    current = now or datetime.now(UK)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UK)
    return current.astimezone(UK).date()


def _parse_deadline(value: str) -> datetime | None:
    text = (value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UK)
    return parsed.astimezone(UK)


def deadline_group(deadline: str, now: datetime | None = None) -> str:
    parsed = _parse_deadline(deadline)
    if parsed is None:
        return "none"
    current = now or datetime.now(UK)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UK)
    current = current.astimezone(UK)
    today = current.date()
    due_day = parsed.date()
    has_time = "T" in (deadline or "")
    if has_time and parsed < current:
        return "overdue"
    if due_day < today:
        return "overdue"
    if due_day == today:
        return "today"
    if due_day <= today + timedelta(days=FEW_DAYS):
        return "soon"
    return "later"


def group_label(group: str) -> str:
    return dict(GROUP_ORDER).get(group, "No deadline recorded")


def wake_snoozed_actions(conn: sqlite3.Connection, today: date | None = None) -> None:
    day = (today or uk_today()).isoformat()
    conn.execute(
        """
        UPDATE application_actions
        SET status = 'open', snoozed_until = '', updated_at = ?
        WHERE status = 'snoozed' AND snoozed_until != '' AND snoozed_until <= ?
        """,
        (utc_now_iso(), day),
    )


def sibling_application_ids(conn: sqlite3.Connection, application_id: int) -> list[int]:
    row = conn.execute(
        "SELECT employer, employer_norm, role, role_norm, reference FROM applications WHERE id = ?",
        (application_id,),
    ).fetchone()
    if row is None:
        return [application_id]
    employer_norm = str(row["employer_norm"] or "").strip()
    role_norm = str(row["role_norm"] or "").strip()
    ids: list[int] = []
    if employer_norm and role_norm:
        ids = [
            int(r["id"])
            for r in conn.execute(
                """
                SELECT id FROM applications
                WHERE employer_norm = ? AND role_norm = ?
                ORDER BY id
                """,
                (employer_norm, role_norm),
            ).fetchall()
        ]
    if _is_sample_operations_role(
        str(row["employer"] or ""), str(row["role"] or ""), str(row["reference"] or "")
    ):
        for other in conn.execute("SELECT id, employer, role, reference FROM applications").fetchall():
            if _is_sample_operations_role(
                str(other["employer"] or ""), str(other["role"] or ""), str(other["reference"] or "")
            ):
                ids.append(int(other["id"]))
    unique = sorted(set(ids or [application_id]))
    return unique


def _existing_tasks(conn: sqlite3.Connection, application_id: int) -> set[str]:
    ids = sibling_application_ids(conn, application_id)
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"SELECT task FROM application_actions WHERE application_id IN ({placeholders})",
        ids,
    ).fetchall()
    return {_norm_task(str(r["task"])) for r in rows}


def _already_tracked(task: str, existing: set[str]) -> bool:
    key = _norm_task(task)
    if key in existing:
        return True
    return any(key in other or other in key for other in existing if other)


def _insert_action(
    conn: sqlite3.Connection,
    *,
    application_id: int,
    task: str,
    deadline: str = "",
    link: str = "",
    status: str = "open",
    source: str = "manual",
    source_excerpt: str = "",
) -> int:
    now = utc_now_iso()
    cur = conn.execute(
        """
        INSERT INTO application_actions (
            application_id, task, deadline, link, status, source, source_excerpt,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            application_id,
            task.strip(),
            _clean_deadline(deadline),
            _clean_link(link),
            status,
            source,
            source_excerpt.strip()[:400],
            now,
            now,
        ),
    )
    return int(cur.lastrowid or 0)


def create_action(
    conn: sqlite3.Connection,
    application_id: int,
    task: str,
    deadline: str = "",
    link: str = "",
) -> dict[str, Any]:
    row = conn.execute("SELECT id FROM applications WHERE id = ?", (application_id,)).fetchone()
    if row is None:
        return {"ok": False, "message": "Application not found."}
    cleaned_task = re.sub(r"\s+", " ", (task or "").strip())
    if not cleaned_task:
        return {"ok": False, "message": "Add the task that needs doing."}
    cleaned_link = (link or "").strip()
    if cleaned_link and not _clean_link(cleaned_link):
        return {"ok": False, "message": "Use a full link starting with https://."}
    if deadline and not _clean_deadline(deadline):
        return {"ok": False, "message": "Use a date like 11/01/2027."}
    action_id = _insert_action(
        conn,
        application_id=application_id,
        task=cleaned_task,
        deadline=deadline,
        link=cleaned_link,
        status="open",
        source="manual",
    )
    return {"ok": True, "id": action_id, "message": "Action saved."}


def _matching_family_action_ids(conn: sqlite3.Connection, action_id: int) -> list[int]:
    row = conn.execute(
        """
        SELECT aa.id, aa.task, aa.application_id
        FROM application_actions aa
        WHERE aa.id = ?
        """,
        (action_id,),
    ).fetchone()
    if row is None:
        return []
    ids = sibling_application_ids(conn, int(row["application_id"]))
    placeholders = ",".join("?" for _ in ids)
    matches = conn.execute(
        f"""
        SELECT id, task FROM application_actions
        WHERE application_id IN ({placeholders})
          AND status IN ('open', 'suggested', 'snoozed')
        """,
        ids,
    ).fetchall()
    task_key = _norm_task(str(row["task"] or ""))
    found = [int(row["id"])]
    for match in matches:
        other = _norm_task(str(match["task"] or ""))
        if int(match["id"]) == action_id:
            continue
        if other == task_key or task_key in other or other in task_key:
            found.append(int(match["id"]))
    return found


def _set_status(conn: sqlite3.Connection, action_id: int, status: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM application_actions WHERE id = ?", (action_id,)).fetchone()
    if row is None:
        return {"ok": False, "message": "Action not found."}
    now = utc_now_iso()
    done_at = now if status in ("done", "not_needed") else row["done_at"]
    for match_id in _matching_family_action_ids(conn, action_id):
        conn.execute(
            """
            UPDATE application_actions
            SET status = ?, updated_at = ?, done_at = ?
            WHERE id = ?
            """,
            (status, now, done_at, match_id),
        )
    return {"ok": True, "application_id": int(row["application_id"]), "message": "Saved."}


def confirm_action(
    conn: sqlite3.Connection,
    action_id: int,
    task: str = "",
    deadline: str = "",
    link: str = "",
) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM application_actions WHERE id = ?", (action_id,)).fetchone()
    if row is None:
        return {"ok": False, "message": "Action not found."}
    if str(row["status"]) != "suggested":
        return {"ok": False, "message": "That action is already recorded."}
    cleaned_task = re.sub(r"\s+", " ", (task or str(row["task"])).strip())
    if not cleaned_task:
        return {"ok": False, "message": "Add the task that needs doing."}
    cleaned_link = (link or "").strip()
    if cleaned_link and not _clean_link(cleaned_link):
        return {"ok": False, "message": "Use a full link starting with https://."}
    if (deadline or "").strip() and not _clean_deadline(deadline):
        return {"ok": False, "message": "Use a date like 11/01/2027."}
    cleaned_deadline = _clean_deadline(deadline)
    now = utc_now_iso()
    conn.execute(
        """
        UPDATE application_actions
        SET task = ?, deadline = ?, link = ?, status = 'open', updated_at = ?
        WHERE id = ?
        """,
        (cleaned_task, cleaned_deadline, _clean_link(cleaned_link), now, action_id),
    )
    return {"ok": True, "application_id": int(row["application_id"]), "message": "Action confirmed."}


def mark_action_done(conn: sqlite3.Connection, action_id: int) -> dict[str, Any]:
    return _set_status(conn, action_id, "done")


def dismiss_action(conn: sqlite3.Connection, action_id: int) -> dict[str, Any]:
    return _set_status(conn, action_id, "dismissed")


def mark_action_not_needed(conn: sqlite3.Connection, action_id: int) -> dict[str, Any]:
    result = _set_status(conn, action_id, "not_needed")
    if result.get("ok"):
        result["message"] = "Marked as not needed."
    return result


def snooze_action(conn: sqlite3.Connection, action_id: int, days: int = 1) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM application_actions WHERE id = ?", (action_id,)).fetchone()
    if row is None:
        return {"ok": False, "message": "Action not found."}
    until = (uk_today() + timedelta(days=max(1, days))).isoformat()
    now = utc_now_iso()
    for match_id in _matching_family_action_ids(conn, action_id):
        conn.execute(
            """
            UPDATE application_actions
            SET status = 'snoozed', snoozed_until = ?, updated_at = ?
            WHERE id = ?
            """,
            (until, now, match_id),
        )
    return {
        "ok": True,
        "application_id": int(row["application_id"]),
        "message": "Snoozed until tomorrow.",
    }


def list_actions(
    conn: sqlite3.Connection,
    *,
    statuses: tuple[str, ...] = ACTIVE_STATUSES,
    application_id: int | None = None,
) -> list[dict[str, Any]]:
    wanted = tuple(statuses)
    query_statuses = list(wanted)
    # Expired snoozes are shown as open on read, so page loads do not need to write.
    if "open" in wanted and "snoozed" not in query_statuses:
        query_statuses.append("snoozed")
    clauses = [f"aa.status IN ({','.join('?' for _ in query_statuses)})"]
    params: list[Any] = list(query_statuses)
    if application_id is not None:
        clauses.append("aa.application_id = ?")
        params.append(application_id)
    rows = conn.execute(
        f"""
        SELECT aa.*, a.role, a.employer, a.employer_norm, a.role_norm, a.outcome_category
        FROM application_actions aa
        JOIN applications a ON a.id = aa.application_id
        WHERE {" AND ".join(clauses)}
        ORDER BY
            CASE WHEN aa.deadline = '' THEN 1 ELSE 0 END,
            aa.deadline ASC,
            aa.id DESC
        """,
        params,
    ).fetchall()
    today = uk_today().isoformat()
    items = []
    for row in rows:
        item = _row_to_action(row)
        until = str(item.get("snoozed_until") or "")
        expired = item["status"] == "snoozed" and until != "" and until <= today
        display_status = "open" if expired else str(item["status"])
        if display_status not in wanted:
            continue
        item["status"] = display_status
        items.append(item)
    if application_id is None:
        items = dedupe_duplicate_actions(items)
    for item in items:
        item["group"] = deadline_group(str(item.get("deadline") or ""))
        item["group_label"] = group_label(str(item["group"]))
        item["urgency"] = item["group"] in ("overdue", "today", "soon")
    return items


def dedupe_duplicate_actions(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, str, str]] = set()
    kept: list[dict[str, Any]] = []
    for item in items:
        employer = str(item.get("employer_norm") or item.get("employer") or "").strip().lower()
        role = str(item.get("role_norm") or item.get("role") or "").strip().lower()
        key = (employer, role, _norm_task(str(item.get("task") or "")))
        if employer and role and key in seen:
            continue
        seen.add(key)
        kept.append(item)
    return kept


def list_family_actions(
    conn: sqlite3.Connection,
    application_id: int,
    statuses: tuple[str, ...],
) -> list[dict[str, Any]]:
    ids = sibling_application_ids(conn, application_id)
    items: list[dict[str, Any]] = []
    for app_id in ids:
        items.extend(list_actions(conn, statuses=statuses, application_id=app_id))
    return dedupe_duplicate_actions(items)


def grouped_open_actions(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    buckets: dict[str, list[dict[str, Any]]] = {key: [] for key, _label in GROUP_ORDER}
    for item in items:
        buckets.setdefault(str(item.get("group") or "none"), []).append(item)
    groups = []
    for key, label in GROUP_ORDER:
        if buckets.get(key):
            groups.append({"key": key, "label": label, "rows": buckets[key]})
    return groups


def action_flags_by_application(conn: sqlite3.Connection) -> dict[int, str]:
    flags: dict[int, str] = {}
    for row in conn.execute(
        """
        SELECT application_id, status
        FROM application_actions
        WHERE status IN ('open', 'suggested', 'snoozed')
        """
    ).fetchall():
        app_id = int(row["application_id"])
        status = str(row["status"])
        label = "Needs action" if status in ("open", "snoozed") else "Check this"
        for sibling_id in sibling_application_ids(conn, app_id):
            current = flags.get(sibling_id, "")
            if label == "Needs action" or not current:
                flags[sibling_id] = label
    return flags


def attach_action_flags(conn: sqlite3.Connection, applications: list[dict[str, Any]]) -> None:
    flags = action_flags_by_application(conn)
    for item in applications:
        item["action_flag"] = flags.get(int(item["id"]), "")


def _date_in_text(text: str) -> tuple[str, int, int] | None:
    iso = _ISO_DATE.search(text)
    uk = _UK_DATE.search(text)
    chosen: tuple[int, str, int, int] | None = None
    if iso:
        chosen = (iso.start(), iso.group(1), iso.start(), iso.end())
        if iso.group(2):
            return (f"{iso.group(1)}T{iso.group(2)}", iso.start(), iso.end())
    if uk:
        month = _MONTHS.get(uk.group(2).lower())
        if month:
            day = f"{uk.group(3)}-{month:02d}-{int(uk.group(1)):02d}"
            if chosen is None or uk.start() < chosen[0]:
                chosen = (uk.start(), day, uk.start(), uk.end())
    if chosen is None:
        return None
    return (chosen[1], chosen[2], chosen[3])


def _with_nearby_time(day: str, text: str) -> str:
    if "T" in day:
        return day
    time_match = _TIME.search(text)
    if not time_match:
        return day
    if time_match.group(3):
        hour = int(time_match.group(1))
        minute = int(time_match.group(2) or 0)
        suffix = time_match.group(3).lower()
        if suffix == "pm" and hour < 12:
            hour += 12
        if suffix == "am" and hour == 12:
            hour = 0
        return f"{day}T{hour:02d}:{minute:02d}"
    return f"{day}T{int(time_match.group(4)):02d}:{time_match.group(5)}"


def _extract_deadline(text: str) -> str:
    if not text or _NO_DEADLINE.search(text) or not _DEADLINE_CUE.search(text):
        return ""
    for cue in _DEADLINE_CUE.finditer(text):
        after = text[cue.end() : cue.end() + 140]
        found = _date_in_text(after)
        if found is None:
            continue
        day, start, end = found
        nearby = after[max(0, start - 24) : end + 24]
        return _with_nearby_time(day, nearby if _TIME.search(nearby) else after[: end + 24])
    return ""


_UNCLEAR_LINK = re.compile(
    r"/(thanks|thank-you|thankyou|confirmation|confirm|received|application-received)(/|$|\?)|"
    r"(thank.?you|application.?received|confirmation)",
    re.I,
)
_ASSESSMENT_LINK = re.compile(
    r"(assess|test|quiz|survey|personality|rembrandt|cubiks|saville|shl|criteria|talent)",
    re.I,
)


def _extract_link(text: str) -> str:
    hay = text or ""
    chosen = ""
    for match in _URL.finditer(hay):
        url = _clean_link(match.group(0).rstrip(").,;"))
        if not url or _UNCLEAR_LINK.search(url):
            continue
        window = hay[max(0, match.start() - 80) : match.end() + 40]
        if _ASSESSMENT_LINK.search(url) or _ASSESSMENT_LINK.search(window):
            return url
        if not chosen:
            chosen = ""
    return chosen


def _clean_task_label(task: str) -> str:
    text = re.sub(r"\s+", " ", (task or "").strip())
    return text[:1].upper() + text[1:] if text else ""


def _tasks_from_text(subject: str, body: str) -> list[str]:
    subject_clean = re.sub(r"\s+", " ", (subject or "").strip())
    hay = f"{subject_clean}\n{body}"
    found: list[str] = []
    complete = _COMPLETE_SUBJECT.search(subject_clean)
    if complete and _ACTION_HINT.search(subject_clean):
        found.append(complete.group(1).strip(" ."))
    for match in _NAMED_TASK.finditer(hay):
        found.append(_clean_task_label(match.group(1)))
    if re.search(r"\bscreening questions\b", hay, re.I) and not _screening_questions_settled(hay):
        found.append("Answer the screening questions")
    if re.search(r"\bscreening details requested\b|\breply asked for\b", hay, re.I):
        found.append("Send the screening details")
    unique: list[str] = []
    for task in found:
        if not task:
            continue
        if _already_tracked(task, {_norm_task(existing) for existing in unique}):
            continue
        unique.append(task)
    if unique:
        return [
            task
            for task in unique
            if not _task_already_completed(task, hay) and not _job_description_only(task, hay)
        ]
    hint = _ACTION_HINT.search(hay)
    if hint and _explicit_candidate_action(hay):
        label = hint.group(1).strip().capitalize()
        if not _task_already_completed(label, hay) and not _job_description_only(label, hay):
            return [label]
    return []


def _task_keys(task: str) -> set[str]:
    key = _norm_task(task)
    keys = {key} if key else set()
    for short in (
        "verbal test",
        "numerical test",
        "judgement test",
        "judgment test",
        "work strengths test",
        "work strengths",
        "online test",
        "online tests",
        "online assessment",
    ):
        if short in key or key in short:
            keys.add(short)
    return keys


def _screening_questions_settled(hay: str) -> bool:
    text = hay or ""
    if re.search(r"\bno screening questions\b", text, re.I):
        return True
    if re.search(r"\buntil answered\b", text, re.I):
        return False
    return bool(re.search(r"screening questions answered|questions answered|answered truthfully", text, re.I))


def _explicit_candidate_action(hay: str) -> bool:
    return bool(
        re.search(
            r"\b(invited to|invitation to|action required|assessment requested|complete your|must be completed|please complete|please submit)\b",
            hay or "",
            re.I,
        )
    )


def _job_description_only(task: str, hay: str) -> bool:
    key = _norm_task(task)
    if key not in {"assessment", "online test", "online assessment"}:
        return False
    if _explicit_candidate_action(hay):
        return False
    return (
        bool(
            re.search(r"supplier security assessment|job description|the role|coordinates ", hay or "", re.I)
        )
        or key == "assessment"
    )


def _task_already_completed(task: str, hay: str) -> bool:
    if _norm_task(task) == "answer the screening questions" and _screening_questions_settled(hay):
        return True
    keys = _task_keys(task)
    if not keys:
        return False
    for sentence in re.split(r"[.\n]", hay or ""):
        lowered = sentence.lower()
        normed = _norm_task(sentence)
        if not any(key in normed or key in lowered for key in keys):
            continue
        if re.search(r"\b(not required|not needed|banked score)\b", lowered):
            return True
        if re.search(r"\bcompleted by\b", lowered) and not re.search(
            r"\b(was completed|were completed|test completed|tests completed|completed the|completed on)\b",
            lowered,
        ):
            continue
        if re.search(
            r"\b(was completed|were completed|already completed|completed the|completed on|finished on|have completed|tests completed|test completed|already answered|questions answered|details sent|already replied)\b",
            lowered,
        ):
            return True
        if re.search(
            r"\b(part two submitted|part 2 submitted|application submitted)\b", lowered
        ) and re.search(
            r"\b(verbal test|online test|work strengths)\b",
            hay or "",
            re.I,
        ):
            return True
    return False


def _civil_service_task_name(task: str, hay: str) -> str:
    lowered = (hay or "").lower()
    if "civil service" not in lowered and "hse" not in lowered and "civil service" not in lowered:
        return task
    key = _norm_task(task)
    if key in {"numerical test", "civil service numerical test"}:
        return "Civil Service Numerical Test"
    if key in {
        "judgement test",
        "judgment test",
        "civil service judgement test",
        "civil service judgment test",
    }:
        return "Civil Service Judgement Test"
    return task


def _task_from_text(subject: str, body: str) -> str:
    tasks = _tasks_from_text(subject, body)
    return tasks[0] if tasks else ""


def _maybe_suggest(
    conn: sqlite3.Connection,
    application_id: int,
    *,
    subject: str,
    body: str,
    source: str,
    employer: str = "",
) -> None:
    hay = f"{subject}\n{body}".strip()
    if not hay or not _ACTION_HINT.search(hay):
        return
    if re.search(r"\binterview booked\b", hay, re.I) and not _ACTION_HINT.search(hay):
        return
    excerpt = subject.strip() if _ACTION_HINT.search(subject or "") else (body.strip() or subject.strip())
    deadline = _extract_deadline(hay)
    link = _extract_link(hay)
    existing = _existing_tasks(conn, application_id)
    for task in _tasks_from_text(subject, body):
        task = _civil_service_task_name(task, f"{employer}\n{hay}")
        if _already_tracked(task, existing) or _task_already_completed(task, hay):
            continue
        _insert_action(
            conn,
            application_id=application_id,
            task=task,
            deadline=deadline,
            link=link,
            status="open",
            source=source,
            source_excerpt=excerpt[:400],
        )
        existing.add(_norm_task(task))


def _deadline_stated_in_source(deadline: str, source_text: str) -> str:
    """Keep a deadline only when the source text actually states that date."""
    stated = _extract_deadline(source_text)
    if not deadline:
        return stated
    cleaned = _clean_deadline(deadline)
    if not cleaned:
        return stated
    if stated and stated[:10] == cleaned[:10]:
        return stated
    day = cleaned[:10]
    if day and day in (source_text or ""):
        return cleaned
    try:
        parsed = datetime.fromisoformat(day)
        pretty = parsed.strftime("%-d %B %Y")
        pretty_alt = parsed.strftime("%d/%m/%Y")
        if pretty.lower() in (source_text or "").lower() or pretty_alt in (source_text or ""):
            return cleaned
    except ValueError:
        return ""
    return ""


def _suggest_with_gemini(
    conn: sqlite3.Connection,
    application_id: int,
    *,
    employer: str,
    role: str,
    status_raw: str,
    notes: str,
    emails: list[dict[str, str]],
) -> None:
    from app.engine.gemini import suggest_actions_with_gemini

    suggestions = suggest_actions_with_gemini(
        conn,
        employer=employer,
        role=role,
        status_raw=status_raw,
        notes=notes,
        emails=emails,
    )
    if not suggestions:
        return
    existing = _existing_tasks(conn, application_id)
    hay = f"{status_raw}\n{notes}\n" + "\n".join(
        f"{e.get('subject', '')}\n{e.get('snippet', '')}" for e in emails
    )
    for item in suggestions:
        task = item["task"]
        if _already_tracked(task, existing) or _task_already_completed(task, hay):
            continue
        excerpt = item.get("excerpt") or ""
        if excerpt and excerpt.lower() not in hay.lower() and excerpt[:40].lower() not in hay.lower():
            excerpt = (notes or status_raw or excerpt)[:400]
        deadline = _deadline_stated_in_source(str(item.get("deadline") or ""), hay)
        link = _extract_link(hay)
        _insert_action(
            conn,
            application_id=application_id,
            task=task,
            deadline=deadline,
            link=link,
            status="suggested",
            source="gemini",
            source_excerpt=excerpt[:400],
        )
        existing.add(_norm_task(task))


def suggest_gemini_actions_for_application(conn: sqlite3.Connection, application_id: int) -> int:
    """Ask Gemini for action suggestions for one application after an explicit click."""
    app = conn.execute(
        "SELECT id, notes, status_raw, employer, role FROM applications WHERE id = ?",
        (application_id,),
    ).fetchone()
    if app is None:
        return 0
    emails = conn.execute(
        """
        SELECT subject, snippet
        FROM email_proposals
        WHERE matched_application_id = ?
        ORDER BY id DESC
        """,
        (application_id,),
    ).fetchall()
    before = int(conn.execute("SELECT COUNT(*) FROM application_actions").fetchone()[0])
    _suggest_with_gemini(
        conn,
        application_id,
        employer=str(app["employer"] or ""),
        role=str(app["role"] or ""),
        status_raw=str(app["status_raw"] or ""),
        notes=str(app["notes"] or ""),
        emails=[{"subject": str(e["subject"] or ""), "snippet": str(e["snippet"] or "")} for e in emails],
    )
    after = int(conn.execute("SELECT COUNT(*) FROM application_actions").fetchone()[0])
    return after - before


def refresh_action_suggestions(
    conn: sqlite3.Connection,
    application_id: int | None = None,
    *,
    use_gemini: bool = False,
) -> int:
    """Create actions from tracker Status and Notes, saved email, then known HSE tests if still missing."""
    wake_snoozed_actions(conn)
    clear_unclear_suggested_links(conn)
    surface_note_actions(conn)
    before = int(conn.execute("SELECT COUNT(*) FROM application_actions").fetchone()[0])
    clauses = ["outcome_category NOT IN ('rejected', 'withdrawn', 'closed')"]
    params: list[Any] = []
    if application_id is not None:
        clauses.append("id = ?")
        params.append(application_id)
    apps = conn.execute(
        f"SELECT id, notes, status_raw, employer, role FROM applications WHERE {' AND '.join(clauses)}",
        params,
    ).fetchall()
    for app in apps:
        app_id = int(app["id"])
        notes = str(app["notes"] or "")
        status_raw = str(app["status_raw"] or "")
        emails = conn.execute(
            """
            SELECT subject, snippet
            FROM email_proposals
            WHERE matched_application_id = ?
            ORDER BY id DESC
            """,
            (app_id,),
        ).fetchall()
        for email in emails:
            _maybe_suggest(
                conn,
                app_id,
                subject=str(email["subject"] or ""),
                body=str(email["snippet"] or ""),
                source="email",
            )
        _maybe_suggest(
            conn,
            app_id,
            subject=status_raw,
            body=notes,
            source="tracker",
            employer=str(app["employer"] or ""),
        )
        if use_gemini:
            _suggest_with_gemini(
                conn,
                app_id,
                employer=str(app["employer"] or ""),
                role=str(app["role"] or ""),
                status_raw=status_raw,
                notes=notes,
                emails=[
                    {"subject": str(e["subject"] or ""), "snippet": str(e["snippet"] or "")} for e in emails
                ],
            )
    reconcile_auto_actions(conn)
    ensure_known_sample_actions(conn)
    after = int(conn.execute("SELECT COUNT(*) FROM application_actions").fetchone()[0])
    return after - before


def reconcile_auto_actions(conn: sqlite3.Connection) -> None:
    rows = conn.execute(
        """
        SELECT aa.id, aa.application_id, aa.task, aa.deadline, aa.source, a.status_raw, a.notes, a.employer
        FROM application_actions aa
        JOIN applications a ON a.id = aa.application_id
        WHERE aa.status IN ('open', 'suggested')
          AND aa.source IN ('tracker', 'notes', 'email', 'known')
        """
    ).fetchall()
    for row in rows:
        hay = f"{row['status_raw'] or ''}\n{row['notes'] or ''}"
        if str(row["source"] or "") == "email":
            emails = conn.execute(
                "SELECT subject, snippet FROM email_proposals WHERE matched_application_id = ?",
                (int(row["application_id"]),),
            ).fetchall()
            hay = (
                hay
                + "\n"
                + "\n".join(f"{email['subject'] or ''}\n{email['snippet'] or ''}" for email in emails)
            )
        task = str(row["task"] or "")
        source = str(row["source"] or "")
        if source == "known":
            if _task_already_completed(task, hay):
                conn.execute(
                    "UPDATE application_actions SET status = 'not_needed', updated_at = ? WHERE id = ?",
                    (utc_now_iso(), int(row["id"])),
                )
            continue
        supported = [
            _civil_service_task_name(item, f"{row['employer'] or ''}\n{hay}")
            for item in _tasks_from_text("", hay)
        ]
        if not any(
            _norm_task(task) == _norm_task(item)
            or _norm_task(task) in _norm_task(item)
            or _norm_task(item) in _norm_task(task)
            for item in supported
        ):
            conn.execute("DELETE FROM application_actions WHERE id = ?", (int(row["id"]),))
            continue
        deadline = _extract_deadline(hay)
        if deadline and deadline != str(row["deadline"] or ""):
            conn.execute(
                "UPDATE application_actions SET deadline = ?, updated_at = ? WHERE id = ?",
                (deadline, utc_now_iso(), int(row["id"])),
            )


def surface_note_actions(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        UPDATE application_actions
        SET status = 'open', updated_at = ?
        WHERE status = 'suggested' AND source IN ('notes', 'email', 'tracker')
        """,
        (utc_now_iso(),),
    )


def _is_sample_operations_role(employer: str, role: str, _reference: str = "") -> bool:
    return False


def ensure_known_sample_actions(conn: sqlite3.Connection) -> None:
    return None


def clear_unclear_suggested_links(conn: sqlite3.Connection) -> None:
    rows = conn.execute(
        """
        SELECT id, link FROM application_actions
        WHERE status IN ('suggested', 'open')
          AND source IN ('notes', 'email', 'tracker')
          AND link != ''
        """
    ).fetchall()
    for row in rows:
        link = str(row["link"] or "")
        if _UNCLEAR_LINK.search(link) or not _ASSESSMENT_LINK.search(link):
            conn.execute(
                "UPDATE application_actions SET link = '', updated_at = ? WHERE id = ?",
                (utc_now_iso(), int(row["id"])),
            )


def action_calendar_ics(item: dict[str, Any]) -> str:
    deadline = str(item.get("deadline") or "")
    parsed = _parse_deadline(deadline)
    if parsed is None:
        return ""
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    title = f"{item.get('task') or 'Action'}: {item.get('role') or 'Application'}"
    uid = f"action-{item.get('id')}@job-hunt-command-centre"
    if "T" in deadline:
        start = parsed.strftime("%Y%m%dT%H%M%S")
        end = (parsed + timedelta(hours=1)).strftime("%Y%m%dT%H%M%S")
        when = f"DTSTART;TZID=Europe/London:{start}\nDTEND;TZID=Europe/London:{end}"
    else:
        start = parsed.strftime("%Y%m%d")
        end = (parsed.date() + timedelta(days=1)).strftime("%Y%m%d")
        when = f"DTSTART;VALUE=DATE:{start}\nDTEND;VALUE=DATE:{end}"
    description = str(item.get("link") or item.get("source_excerpt") or "")
    return (
        "BEGIN:VCALENDAR\n"
        "VERSION:2.0\n"
        "PRODID:-//Job Hunt Command Centre//EN\n"
        "CALSCALE:GREGORIAN\n"
        "BEGIN:VEVENT\n"
        f"UID:{uid}\n"
        f"DTSTAMP:{stamp}\n"
        f"{when}\n"
        f"SUMMARY:{title}\n"
        f"DESCRIPTION:{description}\n"
        "END:VEVENT\n"
        "END:VCALENDAR\n"
    )
