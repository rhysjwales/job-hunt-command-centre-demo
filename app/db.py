"""SQLite database management with WAL mode and FTS5 full-text search."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from app.config import Settings, get_settings

BUSY_TIMEOUT_MS = 30_000
READ_RETRY_ATTEMPTS = 6

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS applications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    external_key TEXT NOT NULL UNIQUE,
    source_file TEXT NOT NULL,
    hunt_number TEXT NOT NULL DEFAULT '',
    date_applied_raw TEXT NOT NULL DEFAULT '',
    date_applied TEXT,
    date_uncertain INTEGER NOT NULL DEFAULT 0,
    role TEXT NOT NULL,
    role_norm TEXT NOT NULL DEFAULT '',
    employer TEXT NOT NULL,
    employer_norm TEXT NOT NULL DEFAULT '',
    location_work_pattern TEXT NOT NULL DEFAULT '',
    location_norm TEXT NOT NULL DEFAULT '',
    work_mode TEXT NOT NULL DEFAULT 'unknown',
    type_pay_raw TEXT NOT NULL DEFAULT '',
    employment_type TEXT NOT NULL DEFAULT 'unknown',
    salary_min REAL,
    salary_max REAL,
    salary_period TEXT NOT NULL DEFAULT 'unknown',
    salary_currency TEXT NOT NULL DEFAULT 'GBP',
    ir35_status TEXT NOT NULL DEFAULT '',
    applied_via_raw TEXT NOT NULL DEFAULT '',
    source_board TEXT NOT NULL DEFAULT 'other',
    reference TEXT NOT NULL DEFAULT '',
    status_raw TEXT NOT NULL DEFAULT '',
    outcome_category TEXT NOT NULL DEFAULT 'awaiting',
    outcome_date TEXT,
    role_family TEXT NOT NULL DEFAULT 'other',
    notes TEXT NOT NULL DEFAULT '',
    canonical_url TEXT NOT NULL DEFAULT '',
    followed_up_at TEXT,
    imported_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_applications_outcome ON applications(outcome_category);
CREATE INDEX IF NOT EXISTS idx_applications_date ON applications(date_applied);
CREATE INDEX IF NOT EXISTS idx_applications_family ON applications(role_family);
CREATE INDEX IF NOT EXISTS idx_applications_board ON applications(source_board);
CREATE INDEX IF NOT EXISTS idx_applications_ref ON applications(reference);

CREATE TABLE IF NOT EXISTS tracker_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    external_key TEXT NOT NULL UNIQUE,
    list_type TEXT NOT NULL,
    hunt_number TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL,
    role_norm TEXT NOT NULL DEFAULT '',
    employer TEXT NOT NULL,
    employer_norm TEXT NOT NULL DEFAULT '',
    location_work_pattern TEXT NOT NULL DEFAULT '',
    location_norm TEXT NOT NULL DEFAULT '',
    type_pay_raw TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    date_found TEXT,
    closing_date TEXT NOT NULL DEFAULT '',
    priority TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    canonical_url TEXT NOT NULL DEFAULT '',
    status_raw TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    imported_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tracker_items_type ON tracker_items(list_type);
CREATE INDEX IF NOT EXISTS idx_tracker_items_url ON tracker_items(canonical_url);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    source_job_id TEXT NOT NULL,
    url TEXT NOT NULL,
    canonical_url TEXT NOT NULL DEFAULT '',
    resolved_url TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    title_norm TEXT NOT NULL DEFAULT '',
    company TEXT NOT NULL,
    company_norm TEXT NOT NULL DEFAULT '',
    location TEXT NOT NULL DEFAULT '',
    location_norm TEXT NOT NULL DEFAULT '',
    work_mode TEXT NOT NULL DEFAULT 'unknown',
    salary_min REAL,
    salary_max REAL,
    salary_period TEXT NOT NULL DEFAULT 'unknown',
    salary_currency TEXT NOT NULL DEFAULT 'GBP',
    salary_estimated INTEGER NOT NULL DEFAULT 0,
    salary_raw TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    posted_date TEXT,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    liveness_status TEXT NOT NULL DEFAULT 'unknown',
    liveness_reason TEXT NOT NULL DEFAULT '',
    liveness_checked_at TEXT,
    dedupe_status TEXT NOT NULL DEFAULT 'new',
    dedupe_match_type TEXT NOT NULL DEFAULT '',
    dedupe_match_id INTEGER,
    dedupe_match_label TEXT NOT NULL DEFAULT '',
    dedupe_similarity REAL NOT NULL DEFAULT 0.0,
    dedupe_override INTEGER NOT NULL DEFAULT 0,
    user_status TEXT NOT NULL DEFAULT 'inbox',
    fit_score INTEGER NOT NULL DEFAULT 0,
    recommendation TEXT NOT NULL DEFAULT 'Review',
    role_family TEXT NOT NULL DEFAULT 'other',
    reasons_json TEXT NOT NULL DEFAULT '[]',
    red_flags_json TEXT NOT NULL DEFAULT '[]',
    matched_keywords_json TEXT NOT NULL DEFAULT '[]',
    missing_keywords_json TEXT NOT NULL DEFAULT '[]',
    gemini_json TEXT,
    scoring_method TEXT NOT NULL DEFAULT 'deterministic',
    scored_at TEXT,
    UNIQUE(source, source_job_id)
);

CREATE INDEX IF NOT EXISTS idx_jobs_score ON jobs(fit_score DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_dedupe ON jobs(dedupe_status, dedupe_override);
CREATE INDEX IF NOT EXISTS idx_jobs_rec ON jobs(recommendation);
CREATE INDEX IF NOT EXISTS idx_jobs_canonical ON jobs(canonical_url);
CREATE INDEX IF NOT EXISTS idx_jobs_user_status ON jobs(user_status);

CREATE TABLE IF NOT EXISTS collector_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    collector TEXT NOT NULL,
    board_label TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    fetched_count INTEGER NOT NULL DEFAULT 0,
    kept_count INTEGER NOT NULL DEFAULT 0,
    dropped_non_uk INTEGER NOT NULL DEFAULT 0,
    dropped_title_filter INTEGER NOT NULL DEFAULT 0,
    new_count INTEGER NOT NULL DEFAULT 0,
    updated_count INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS email_proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL UNIQUE,
    gmail_message_id TEXT NOT NULL DEFAULT '',
    gmail_thread_id TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'eml',
    is_unread INTEGER NOT NULL DEFAULT 0,
    received_at TEXT NOT NULL DEFAULT '',
    sender TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL DEFAULT '',
    proposal_type TEXT NOT NULL,
    proposed_outcome TEXT NOT NULL DEFAULT '',
    matched_application_id INTEGER,
    matched_label TEXT NOT NULL DEFAULT '',
    match_confidence REAL NOT NULL DEFAULT 0.0,
    extracted_jobs_count INTEGER NOT NULL DEFAULT 0,
    snippet TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    FOREIGN KEY(matched_application_id) REFERENCES applications(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_email_proposals_status ON email_proposals(status);

CREATE TABLE IF NOT EXISTS sheet_sync_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    per_tab_counts_json TEXT NOT NULL DEFAULT '{}',
    message TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS sheet_summary (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT '',
    synced_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sheet_row_index (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tab TEXT NOT NULL,
    row_number INTEGER NOT NULL,
    application_id INTEGER,
    tracker_item_id INTEGER,
    hunt_number TEXT NOT NULL DEFAULT '',
    synced_at TEXT NOT NULL,
    UNIQUE(tab, row_number),
    FOREIGN KEY(application_id) REFERENCES applications(id) ON DELETE SET NULL,
    FOREIGN KEY(tracker_item_id) REFERENCES tracker_items(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_sheet_row_index_app ON sheet_row_index(application_id);
CREATE INDEX IF NOT EXISTS idx_sheet_row_index_tracker ON sheet_row_index(tracker_item_id);

CREATE TABLE IF NOT EXISTS sheet_writeback_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    application_id INTEGER,
    target_tab TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    result_message TEXT NOT NULL DEFAULT '',
    FOREIGN KEY(application_id) REFERENCES applications(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_sheet_writeback_status ON sheet_writeback_queue(status);

CREATE TABLE IF NOT EXISTS learning_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    proposal_key TEXT NOT NULL,
    proposal_summary TEXT NOT NULL,
    action TEXT NOT NULL,
    before_json TEXT NOT NULL,
    after_json TEXT NOT NULL,
    reason TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS gemini_cache (
    cache_key TEXT PRIMARY KEY,
    model TEXT NOT NULL,
    created_at TEXT NOT NULL,
    day_bucket TEXT NOT NULL,
    response_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_gemini_cache_day ON gemini_cache(day_bucket);

CREATE TABLE IF NOT EXISTS gemini_model_skips (
    model TEXT NOT NULL,
    day_bucket TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (model, day_bucket)
);

CREATE TABLE IF NOT EXISTS exports_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    export_type TEXT NOT NULL,
    job_id INTEGER,
    title TEXT NOT NULL,
    html_path TEXT NOT NULL DEFAULT '',
    pdf_path TEXT NOT NULL DEFAULT '',
    meta_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

-- FTS5 virtual tables for fast search
CREATE VIRTUAL TABLE IF NOT EXISTS jobs_fts USING fts5(
    title,
    company,
    location,
    description,
    content='jobs',
    content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS jobs_ai AFTER INSERT ON jobs BEGIN
    INSERT INTO jobs_fts(rowid, title, company, location, description)
    VALUES (new.id, new.title, new.company, new.location, new.description);
END;

CREATE TRIGGER IF NOT EXISTS jobs_ad AFTER DELETE ON jobs BEGIN
    INSERT INTO jobs_fts(jobs_fts, rowid, title, company, location, description)
    VALUES ('delete', old.id, old.title, old.company, old.location, old.description);
END;

CREATE TRIGGER IF NOT EXISTS jobs_au AFTER UPDATE ON jobs BEGIN
    INSERT INTO jobs_fts(jobs_fts, rowid, title, company, location, description)
    VALUES ('delete', old.id, old.title, old.company, old.location, old.description);
    INSERT INTO jobs_fts(rowid, title, company, location, description)
    VALUES (new.id, new.title, new.company, new.location, new.description);
END;

CREATE VIRTUAL TABLE IF NOT EXISTS applications_fts USING fts5(
    role,
    employer,
    location_work_pattern,
    reference,
    status_raw,
    notes,
    content='applications',
    content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS applications_ai AFTER INSERT ON applications BEGIN
    INSERT INTO applications_fts(rowid, role, employer, location_work_pattern, reference, status_raw, notes)
    VALUES (new.id, new.role, new.employer, new.location_work_pattern, new.reference, new.status_raw, new.notes);
END;

CREATE TRIGGER IF NOT EXISTS applications_ad AFTER DELETE ON applications BEGIN
    INSERT INTO applications_fts(applications_fts, rowid, role, employer, location_work_pattern, reference, status_raw, notes)
    VALUES ('delete', old.id, old.role, old.employer, old.location_work_pattern, old.reference, old.status_raw, old.notes);
END;

CREATE TRIGGER IF NOT EXISTS applications_au AFTER UPDATE ON applications BEGIN
    INSERT INTO applications_fts(applications_fts, rowid, role, employer, location_work_pattern, reference, status_raw, notes)
    VALUES ('delete', old.id, old.role, old.employer, old.location_work_pattern, old.reference, old.status_raw, old.notes);
    INSERT INTO applications_fts(rowid, role, employer, location_work_pattern, reference, status_raw, notes)
    VALUES (new.id, new.role, new.employer, new.location_work_pattern, new.reference, new.status_raw, new.notes);
END;
"""


V3_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS saved_searches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    keywords TEXT NOT NULL,
    location TEXT NOT NULL DEFAULT '',
    salary_min INTEGER,
    remote_only INTEGER NOT NULL DEFAULT 0,
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS search_import_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    received_count INTEGER NOT NULL DEFAULT 0,
    inserted_count INTEGER NOT NULL DEFAULT 0,
    duplicate_count INTEGER NOT NULL DEFAULT 0,
    invalid_count INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '',
    details_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
);
"""


def utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def is_locked_error(exc: BaseException) -> bool:
    return isinstance(exc, sqlite3.OperationalError) and "locked" in str(exc).lower()


def get_connection(db_path: Path | None = None) -> sqlite3.Connection:
    path = db_path or get_settings().db_path
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=BUSY_TIMEOUT_MS / 1000)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS};")
    # journal_mode=WAL is persistent, but changing it needs an exclusive lock.
    # Only set it when the database is not already in WAL mode.
    mode_row = conn.execute("PRAGMA journal_mode;").fetchone()
    mode = str(mode_row[0] if mode_row is not None else "").lower()
    if mode != "wal":
        conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def release_write(conn: sqlite3.Connection) -> None:
    """Commit the current write so later network waits do not keep the database locked."""
    conn.commit()


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(r["name"]) for r in rows}


ATS_BOARDS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ats_boards (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company TEXT NOT NULL,
    ats_type TEXT NOT NULL CHECK (ats_type IN ('ashby', 'greenhouse', 'lever', 'custom')),
    board_slug TEXT NOT NULL,
    board_url TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    tags TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    last_pulled_at TEXT,
    last_status TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_ats_boards_type_slug ON ats_boards(ats_type, board_slug COLLATE NOCASE);
"""

JOB_DRAFTS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS job_drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    content_json TEXT NOT NULL DEFAULT '{}',
    draft_label TEXT NOT NULL DEFAULT 'DRAFT for Alex to review',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(job_id, kind),
    FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_job_drafts_job ON job_drafts(job_id);
"""

AUTOMATION_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS pipeline_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    trigger TEXT NOT NULL DEFAULT 'scheduled',
    stages_json TEXT NOT NULL DEFAULT '{}',
    message TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS apply_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'queued',
    pause_reason TEXT NOT NULL DEFAULT '',
    apply_path TEXT NOT NULL DEFAULT '',
    cv_export_id INTEGER,
    cv_html_path TEXT NOT NULL DEFAULT '',
    cv_pdf_path TEXT NOT NULL DEFAULT '',
    answers_json TEXT NOT NULL DEFAULT '{}',
    questions_json TEXT NOT NULL DEFAULT '[]',
    payload_json TEXT NOT NULL DEFAULT '{}',
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    prepared_at TEXT,
    submitted_at TEXT,
    stage TEXT NOT NULL DEFAULT 'found',
    next_action TEXT NOT NULL DEFAULT '',
    confirmation_text TEXT NOT NULL DEFAULT '',
    confirmation_source TEXT NOT NULL DEFAULT '',
    cv_used TEXT NOT NULL DEFAULT '',
    contact_started INTEGER NOT NULL DEFAULT 0,
    applied_at TEXT,
    FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_apply_queue_status ON apply_queue(status);

CREATE TABLE IF NOT EXISTS context_questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    question_key TEXT NOT NULL,
    question_text TEXT NOT NULL,
    job_id INTEGER,
    status TEXT NOT NULL DEFAULT 'open',
    answer_text TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    UNIQUE(question_key, job_id)
);

CREATE INDEX IF NOT EXISTS idx_context_questions_status ON context_questions(status);

CREATE TABLE IF NOT EXISTS contact_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER,
    application_id INTEGER,
    employer TEXT NOT NULL DEFAULT '',
    employer_norm TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    occurred_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_contact_events_employer ON contact_events(employer_norm);
CREATE INDEX IF NOT EXISTS idx_contact_events_job ON contact_events(job_id);
"""

ACTIONS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS application_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id INTEGER NOT NULL,
    task TEXT NOT NULL,
    deadline TEXT NOT NULL DEFAULT '',
    link TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    source TEXT NOT NULL DEFAULT 'manual',
    source_excerpt TEXT NOT NULL DEFAULT '',
    snoozed_until TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    done_at TEXT,
    FOREIGN KEY(application_id) REFERENCES applications(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_application_actions_app ON application_actions(application_id);
CREATE INDEX IF NOT EXISTS idx_application_actions_status ON application_actions(status);
"""


def _run_additive_migrations(conn: sqlite3.Connection) -> None:
    """Apply strictly additive column/index migrations to existing SQLite databases."""
    ep_cols = _table_columns(conn, "email_proposals")
    if "gmail_message_id" not in ep_cols:
        conn.execute("ALTER TABLE email_proposals ADD COLUMN gmail_message_id TEXT NOT NULL DEFAULT ''")
    if "gmail_thread_id" not in ep_cols:
        conn.execute("ALTER TABLE email_proposals ADD COLUMN gmail_thread_id TEXT NOT NULL DEFAULT ''")
    if "source" not in ep_cols:
        conn.execute("ALTER TABLE email_proposals ADD COLUMN source TEXT NOT NULL DEFAULT 'eml'")
    if "is_unread" not in ep_cols:
        conn.execute("ALTER TABLE email_proposals ADD COLUMN is_unread INTEGER NOT NULL DEFAULT 0")

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_email_proposals_gmail_msg ON email_proposals(gmail_message_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_email_proposals_gmail_thread ON email_proposals(gmail_thread_id)"
    )

    jobs_cols = _table_columns(conn, "jobs")
    if "scoring_method" not in jobs_cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN scoring_method TEXT NOT NULL DEFAULT 'deterministic'")
    if "score_fingerprint" not in jobs_cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN score_fingerprint TEXT NOT NULL DEFAULT ''")

    # v3.0.0: Kanban stage override for tracker list items and collected jobs
    # (applications use it only for moves back to Shortlist or Not Applying).
    if "kanban_stage" not in _table_columns(conn, "tracker_items"):
        conn.execute("ALTER TABLE tracker_items ADD COLUMN kanban_stage TEXT NOT NULL DEFAULT ''")
    if "kanban_stage" not in _table_columns(conn, "jobs"):
        conn.execute("ALTER TABLE jobs ADD COLUMN kanban_stage TEXT NOT NULL DEFAULT ''")
    if "kanban_stage" not in _table_columns(conn, "applications"):
        conn.execute("ALTER TABLE applications ADD COLUMN kanban_stage TEXT NOT NULL DEFAULT ''")
    if "followup_archived_at" not in _table_columns(conn, "applications"):
        conn.execute("ALTER TABLE applications ADD COLUMN followup_archived_at TEXT")
    if "cv_filename" not in _table_columns(conn, "applications"):
        conn.execute("ALTER TABLE applications ADD COLUMN cv_filename TEXT NOT NULL DEFAULT ''")
    if "job_id" not in _table_columns(conn, "applications"):
        conn.execute("ALTER TABLE applications ADD COLUMN job_id INTEGER")
    if "legacy_generic_cv" not in _table_columns(conn, "applications"):
        conn.execute("ALTER TABLE applications ADD COLUMN legacy_generic_cv INTEGER NOT NULL DEFAULT 0")
    if "cv_path" not in _table_columns(conn, "applications"):
        conn.execute("ALTER TABLE applications ADD COLUMN cv_path TEXT NOT NULL DEFAULT ''")
    if "cv_page_count" not in _table_columns(conn, "applications"):
        conn.execute("ALTER TABLE applications ADD COLUMN cv_page_count INTEGER")
    if "cv_status" not in _table_columns(conn, "jobs"):
        conn.execute("ALTER TABLE jobs ADD COLUMN cv_status TEXT NOT NULL DEFAULT ''")
    if "cv_needed_reason" not in _table_columns(conn, "jobs"):
        conn.execute("ALTER TABLE jobs ADD COLUMN cv_needed_reason TEXT NOT NULL DEFAULT ''")
    if "tailored_cv_filename" not in _table_columns(conn, "jobs"):
        conn.execute("ALTER TABLE jobs ADD COLUMN tailored_cv_filename TEXT NOT NULL DEFAULT ''")
    if "tailored_cv_path" not in _table_columns(conn, "jobs"):
        conn.execute("ALTER TABLE jobs ADD COLUMN tailored_cv_path TEXT NOT NULL DEFAULT ''")
    if "tailored_export_id" not in _table_columns(conn, "jobs"):
        conn.execute("ALTER TABLE jobs ADD COLUMN tailored_export_id INTEGER")
    if "last_cv_error" not in _table_columns(conn, "jobs"):
        conn.execute("ALTER TABLE jobs ADD COLUMN last_cv_error TEXT NOT NULL DEFAULT ''")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS gemini_model_skips (
            model TEXT NOT NULL,
            day_bucket TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            PRIMARY KEY (model, day_bucket)
        )
        """
    )
    conn.executescript(ACTIONS_SCHEMA_SQL)
    action_cols = _table_columns(conn, "application_actions")
    if "snoozed_until" not in action_cols:
        conn.execute("ALTER TABLE application_actions ADD COLUMN snoozed_until TEXT NOT NULL DEFAULT ''")
    conn.executescript(V3_SCHEMA_SQL)
    conn.executescript(ATS_BOARDS_SCHEMA_SQL)
    conn.executescript(AUTOMATION_SCHEMA_SQL)
    conn.executescript(JOB_DRAFTS_SCHEMA_SQL)
    queue_cols = _table_columns(conn, "apply_queue")
    for col, decl in (
        ("stage", "TEXT NOT NULL DEFAULT 'found'"),
        ("next_action", "TEXT NOT NULL DEFAULT ''"),
        ("confirmation_text", "TEXT NOT NULL DEFAULT ''"),
        ("confirmation_source", "TEXT NOT NULL DEFAULT ''"),
        ("cv_used", "TEXT NOT NULL DEFAULT ''"),
        ("contact_started", "INTEGER NOT NULL DEFAULT 0"),
        ("applied_at", "TEXT"),
    ):
        if col not in queue_cols:
            conn.execute(f"ALTER TABLE apply_queue ADD COLUMN {col} {decl}")
    # Funnel analytics: lightweight status transition history, filled automatically by triggers.
    from app.engine.funnel import ensure_status_history

    ensure_status_history(conn)
    # Company ATS boards (Ashby and Greenhouse): seed the fictional example boards.
    from app.engine.ats_boards import seed_ats_boards

    seed_ats_boards(conn)
    from app.engine.ats_boards import seed_directory_boards

    seed_directory_boards(conn)


def init_db(settings: Settings | None = None, db_path: Path | None = None) -> Path:
    path = db_path or (settings.db_path if settings else get_settings().db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = get_connection(path)
    try:
        conn.executescript(SCHEMA_SQL)
        _run_additive_migrations(conn)
        conn.commit()
    finally:
        conn.close()
    return path


@contextmanager
def db_session(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    conn = get_connection(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@contextmanager
def db_read_session(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    """Open a read-only session. Page loads use this so they never need a write lock."""
    last_exc: sqlite3.OperationalError | None = None
    conn: sqlite3.Connection | None = None
    for attempt in range(READ_RETRY_ATTEMPTS):
        try:
            conn = get_connection(db_path)
            conn.execute("PRAGMA query_only = ON;")
            conn.execute("SELECT 1").fetchone()
            break
        except sqlite3.OperationalError as exc:
            if conn is not None:
                conn.close()
                conn = None
            last_exc = exc
            if not is_locked_error(exc) or attempt == READ_RETRY_ATTEMPTS - 1:
                raise
            time.sleep(0.15 * (attempt + 1))
    if conn is None:
        if last_exc is not None:
            raise last_exc
        raise sqlite3.OperationalError("Could not open the database for reading.")
    try:
        yield conn
    finally:
        conn.close()


def build_fts_query(raw_query: str) -> str:
    """Convert user text into a safe FTS5 prefix query."""
    tokens = []
    for part in raw_query.replace('"', " ").replace("'", " ").split():
        cleaned = "".join(ch for ch in part if ch.isalnum() or ch in ("_", "-"))
        if cleaned:
            tokens.append(f'"{cleaned}"*')
    return " AND ".join(tokens)
