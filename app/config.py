"""Application configuration and YAML config loaders."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

BANNER_TEXT = "Demo with fictional data. Application submission is disabled."
USER_AGENT = "JobHuntCommandCentre/3.0 (private personal job search; read-only GET)"


def _resolve_path(value: str | None, default_rel: str) -> Path:
    if not value:
        return BASE_DIR / default_rel
    p = Path(value)
    return p if p.is_absolute() else (BASE_DIR / p)


def _resolve_optional_path(value: str | None) -> Path | None:
    if not value or not value.strip():
        return None
    p = Path(value.strip())
    return p if p.is_absolute() else (BASE_DIR / p)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes")


@dataclass(frozen=True)
class Settings:
    db_path: Path
    config_dir: Path
    seed_dir: Path
    exports_dir: Path
    applications_csv: Path | None
    host: str
    port: int
    scheduler_enabled: bool
    scheduler_timezone: str
    scheduler_hours: str
    followup_working_days: int
    chrome_path: str
    adzuna_app_id: str
    adzuna_app_key: str
    reed_api_key: str
    gemini_api_key: str
    gemini_model_fast: str
    gemini_model_deep: str
    gemini_model_deep_fallback: str
    gemini_daily_budget: int
    gemini_auto_score: bool
    gemini_max_calls_per_minute: int
    gemini_call_timeout_seconds: int
    gemini_cv_time_budget_seconds: int
    imap_host: str
    imap_port: int
    imap_user: str
    imap_password: str
    imap_folder: str
    imap_lookback_days: int = 90
    imap_max_messages: int = 400
    google_sheets_spreadsheet_id: str = ""
    google_oauth_credentials_path: Path = BASE_DIR / "data/google_oauth_credentials.json"
    google_oauth_token_path: Path = BASE_DIR / "data/google_token.json"
    google_service_account_path: Path | None = None
    google_sheets_allow_writeback: bool = False
    sheets_sync_scheduled: bool = True
    gmail_lookback_days: int = 30
    gmail_query: str = ""
    gmail_max_messages: int = 500
    gmail_sync_scheduled: bool = True
    ingest_api_token: str = ""
    auto_apply_enabled: bool = False
    auto_apply_reviewed: bool = False
    auto_apply_min_score: int = 70
    greenhouse_job_board_api_key: str = ""

    @property
    def profile_path(self) -> Path:
        return self.config_dir / "profile.yaml"

    @property
    def watchlist_path(self) -> Path:
        return self.config_dir / "watchlist.yaml"

    @property
    def scoring_path(self) -> Path:
        return self.config_dir / "scoring.yaml"

    @property
    def answers_path(self) -> Path:
        return self.config_dir / "answers.yaml"

    def submission_allowed(self) -> bool:
        # The public demo never submits applications, even if environment flags change.
        return False

    def google_credentials_status(self) -> dict[str, Any]:
        """Return safe non-secret Google auth configuration status."""
        has_sa = bool(self.google_service_account_path and self.google_service_account_path.exists())
        has_token = self.google_oauth_token_path.exists()
        has_oauth_client = self.google_oauth_credentials_path.exists()
        has_auth = has_sa or has_token
        if has_sa:
            mode = "service_account"
        elif has_token:
            mode = "oauth_token"
        elif has_oauth_client:
            mode = "oauth_credentials_awaiting_auth"
        else:
            mode = "unconfigured"
        return {
            "configured": has_auth,
            "mode": mode,
            "has_service_account": has_sa,
            "has_oauth_token": has_token,
            "has_oauth_credentials": has_oauth_client,
            "has_spreadsheet_id": bool(self.google_sheets_spreadsheet_id),
            "sheets_ready": bool(self.google_sheets_spreadsheet_id and has_auth),
            "gmail_ready": has_auth,
            "writeback_allowed": self.google_sheets_allow_writeback,
            "sheets_scheduled": self.sheets_sync_scheduled,
            "gmail_scheduled": self.gmail_sync_scheduled,
        }

    def integration_status(self) -> dict[str, dict[str, Any]]:
        """Return integration readiness without ever exposing secret values."""
        chrome_ok = bool(self.chrome_path and Path(self.chrome_path).exists())
        g_status = self.google_credentials_status()
        wb_text = (
            "write-back enabled (explicit human approval required)"
            if self.google_sheets_allow_writeback
            else "read-only mode"
        )
        return {
            "google_sheets": {
                "configured": bool(g_status["sheets_ready"]),
                "label": "Google Sheets tracker",
                "note": "Used to read your tracker. Sheet changes wait for your confirmation.",
            },
            "gmail_api": {
                "configured": bool(g_status["gmail_ready"]),
                "label": "Gmail",
                "note": "Reads mail only. The app does not send or change messages.",
            },
            "adzuna": {
                "configured": bool(self.adzuna_app_id and self.adzuna_app_key),
                "label": "Adzuna search",
                "note": (
                    "Adzuna search is connected."
                    if self.adzuna_app_id and self.adzuna_app_key
                    else "Skipped until the Adzuna keys are configured on the server."
                ),
            },
            "reed": {
                "configured": bool(self.reed_api_key),
                "label": "Reed search",
                "note": (
                    "Reed search is connected."
                    if self.reed_api_key
                    else "Skipped until the Reed key is configured on the server."
                ),
            },
            "gemini": {
                "configured": bool(self.gemini_api_key),
                "label": "CV and role help",
                "note": (
                    (
                        "Gemini is connected for CV tailoring and for actions you click. "
                        "Roles stay on the built-in rules unless you click AI score"
                        + (" or GEMINI_AUTO_SCORE is on." if self.gemini_auto_score else ".")
                    )
                    if self.gemini_api_key
                    else "Gemini is not connected. Roles are scored with the built-in rules."
                ),
            },
            "imap": {
                "configured": bool(self.imap_host and self.imap_user and self.imap_password),
                "label": "Work mailbox",
                "note": (
                    "Reads the work mailbox only. Messages are not marked as read, and nothing is sent."
                    if self.imap_host and self.imap_user and self.imap_password
                    else "The work mailbox is not connected. IMAP settings are needed on the server."
                ),
            },
            "pdf_engine": {
                "configured": chrome_ok,
                "label": "PDF downloads",
                "note": "Ready" if chrome_ok else "PDF downloads are unavailable. Page downloads still work.",
            },
            "auto_apply": {
                "configured": bool(self.auto_apply_enabled and self.auto_apply_reviewed),
                "label": "Automatic application submission",
                "note": (
                    "Switched on after review."
                    if self.auto_apply_enabled and self.auto_apply_reviewed
                    else "Applications are not sent automatically."
                ),
            },
        }


def get_settings() -> Settings:
    """Build settings dynamically from environment variables."""
    app_csv_env = os.getenv(
        "APPLICATIONS_CSV",
        "",
    ).strip()
    app_csv = Path(app_csv_env) if app_csv_env else None
    chrome_default = "/usr/bin/google-chrome"
    for candidate in (
        os.getenv("CHROME_PATH", "").strip(),
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
    ):
        if candidate and Path(candidate).exists():
            chrome_default = candidate
            break

    return Settings(
        db_path=_resolve_path(os.getenv("DB_PATH"), "data/jobhunt.db"),
        config_dir=_resolve_path(os.getenv("CONFIG_DIR"), "config"),
        seed_dir=_resolve_path(os.getenv("SEED_DIR"), "data/seed"),
        exports_dir=_resolve_path(os.getenv("EXPORTS_DIR"), "data/exports"),
        applications_csv=app_csv,
        host=os.getenv("HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", "8080")),
        scheduler_enabled=_env_bool("SCHEDULER_ENABLED", False),
        scheduler_timezone=os.getenv("SCHEDULER_TIMEZONE", "Europe/London"),
        scheduler_hours=os.getenv("SCHEDULER_HOURS", "8:15,13:15"),
        followup_working_days=int(os.getenv("FOLLOWUP_WORKING_DAYS", "6")),
        chrome_path=chrome_default,
        adzuna_app_id=os.getenv("ADZUNA_APP_ID", "").strip(),
        adzuna_app_key=os.getenv("ADZUNA_APP_KEY", "").strip(),
        reed_api_key=os.getenv("REED_API_KEY", "").strip(),
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_model_fast=os.getenv("GEMINI_MODEL_FAST", "gemini-3.5-flash-lite").strip()
        or "gemini-3.5-flash-lite",
        gemini_model_deep=os.getenv("GEMINI_MODEL_DEEP", "gemini-3.5-flash-lite").strip()
        or "gemini-3.5-flash-lite",
        gemini_model_deep_fallback=os.getenv("GEMINI_MODEL_DEEP_FALLBACK", "gemini-3.5-flash-lite").strip()
        or "gemini-3.5-flash-lite",
        gemini_daily_budget=int(os.getenv("GEMINI_DAILY_BUDGET", "30")),
        gemini_auto_score=_env_bool("GEMINI_AUTO_SCORE", False),
        gemini_max_calls_per_minute=max(1, int(os.getenv("GEMINI_MAX_CALLS_PER_MINUTE", "10"))),
        gemini_call_timeout_seconds=max(5, int(os.getenv("GEMINI_CALL_TIMEOUT_SECONDS", "90"))),
        gemini_cv_time_budget_seconds=max(30, int(os.getenv("GEMINI_CV_TIME_BUDGET_SECONDS", "240"))),
        imap_host=os.getenv("IMAP_HOST", "").strip(),
        imap_port=int(os.getenv("IMAP_PORT", "993")),
        imap_user=os.getenv("IMAP_USER", "").strip(),
        imap_password=os.getenv("IMAP_PASSWORD", "").strip(),
        imap_folder=os.getenv("IMAP_FOLDER", "INBOX").strip(),
        imap_lookback_days=max(1, int(os.getenv("IMAP_LOOKBACK_DAYS", "90"))),
        imap_max_messages=max(1, int(os.getenv("IMAP_MAX_MESSAGES", "400"))),
        google_sheets_spreadsheet_id=os.getenv("GOOGLE_SHEETS_SPREADSHEET_ID", "").strip(),
        google_oauth_credentials_path=_resolve_path(
            os.getenv("GOOGLE_OAUTH_CREDENTIALS_PATH"), "data/google_oauth_credentials.json"
        ),
        google_oauth_token_path=_resolve_path(os.getenv("GOOGLE_OAUTH_TOKEN_PATH"), "data/google_token.json"),
        google_service_account_path=_resolve_optional_path(os.getenv("GOOGLE_SERVICE_ACCOUNT_PATH")),
        google_sheets_allow_writeback=_env_bool("GOOGLE_SHEETS_ALLOW_WRITEBACK", False),
        sheets_sync_scheduled=_env_bool("SHEETS_SYNC_SCHEDULED", True),
        gmail_lookback_days=max(1, int(os.getenv("GMAIL_LOOKBACK_DAYS", "30"))),
        gmail_query=os.getenv("GMAIL_QUERY", "").strip(),
        gmail_max_messages=max(1, int(os.getenv("GMAIL_MAX_MESSAGES", "500"))),
        gmail_sync_scheduled=_env_bool("GMAIL_SYNC_SCHEDULED", True),
        ingest_api_token=os.getenv("INGEST_API_TOKEN", "").strip(),
        auto_apply_enabled=_env_bool("AUTO_APPLY_ENABLED", False),
        auto_apply_reviewed=_env_bool("AUTO_APPLY_REVIEWED", False),
        auto_apply_min_score=max(0, int(os.getenv("AUTO_APPLY_MIN_SCORE", "70"))),
        greenhouse_job_board_api_key=os.getenv("GREENHOUSE_JOB_BOARD_API_KEY", "").strip(),
    )


def load_yaml_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    return data if isinstance(data, dict) else {}


def save_yaml_file(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(data, sort_keys=False, allow_unicode=False, width=100)
    # Enforce zero U+2014 / U+2013 in saved config files
    text = text.replace("\u2014", " - ").replace("\u2013", "-")
    with path.open("w", encoding="utf-8") as fh:
        fh.write(text)


def load_profile(settings: Settings | None = None) -> dict[str, Any]:
    s = settings or get_settings()
    return load_yaml_file(s.profile_path)


def load_watchlist(settings: Settings | None = None) -> dict[str, Any]:
    s = settings or get_settings()
    return load_yaml_file(s.watchlist_path)


def load_scoring(settings: Settings | None = None) -> dict[str, Any]:
    s = settings or get_settings()
    return load_yaml_file(s.scoring_path)


def load_answers(settings: Settings | None = None) -> dict[str, Any]:
    s = settings or get_settings()
    return load_yaml_file(s.answers_path)
