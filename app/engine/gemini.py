"""Optional Google Gemini API integration with structured JSON schemas, strict accuracy guardrails, caching, and daily budget."""

from __future__ import annotations

import hashlib
import json
import logging
import random
import re
import sqlite3
import threading
import time
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from datetime import UTC, datetime
from typing import Any

from app.config import Settings, get_settings, load_profile
from app.db import utc_now_iso
from app.engine.normalize import clean_generated_text

logger = logging.getLogger("jobhunt.gemini")

DEFAULT_DEEP_MODEL = "gemini-3.5-flash-lite"
DEFAULT_FAST_MODEL = "gemini-3.5-flash-lite"
DEFAULT_DEEP_FALLBACK_MODEL = "gemini-3.5-flash-lite"
OPTIONAL_UPGRADE_MODEL = "gemini-3.8-flash"
TRANSIENT_RETRY_SECONDS = 2.0
MAX_RETRY_DELAY_SECONDS = 40.0
BUSY_BACKOFF_SECONDS = (20.0, 60.0, 120.0)
DEFAULT_CV_TIME_BUDGET_SECONDS = 240.0
DEFAULT_CALL_TIMEOUT_SECONDS = 90
RATE_WINDOW_SECONDS = 60.0
DEFAULT_MAX_CALLS_PER_MINUTE = 10

_rate_lock = threading.Lock()
_rate_windows: dict[str, deque[float]] = defaultdict(deque)
_cv_tailor_waiters = 0

ALLOWED_VERDICTS: dict[str, str] = {
    "strong fit": "Strong fit",
    "good fit": "Good fit",
    "review": "Review",
    "low fit": "Low fit",
    "reject (red flag)": "Reject (red flag)",
    "reject": "Reject (red flag)",
}

SCORE_RESPONSE_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "fit_score": {"type": "integer", "minimum": 0, "maximum": 100},
        "verdict": {
            "type": "string",
            "enum": ["Strong fit", "Good fit", "Review", "Low fit", "Reject (red flag)"],
        },
        "red_flags": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "code": {"type": "string"},
                    "severity": {"type": "string", "enum": ["hard", "soft"]},
                    "label": {"type": "string"},
                    "evidence": {"type": "string"},
                },
                "required": ["severity", "label", "evidence"],
            },
        },
        "reasons": {
            "type": "array",
            "items": {"type": "string"},
        },
    },
    "required": ["fit_score", "verdict", "red_flags", "reasons"],
}

CV_TAILOR_RESPONSE_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "subtitle": {"type": "string"},
        "profile_summary": {"type": "string"},
        "suitability_statement": {"type": "string"},
        "interview_prep": {"type": "array", "items": {"type": "string"}},
        "achievements": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "fact_id": {"type": "string"},
                    "heading": {"type": "string"},
                    "body": {"type": "string"},
                    "justification": {"type": "string"},
                },
                "required": ["fact_id", "heading", "body"],
            },
        },
        "skills": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "fact_id": {"type": "string"},
                    "text": {"type": "string"},
                    "justification": {"type": "string"},
                },
                "required": ["fact_id", "text"],
            },
        },
        "experience_bullets": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "fact_id": {"type": "string"},
                    "text": {"type": "string"},
                },
                "required": ["fact_id", "text"],
            },
        },
    },
    "required": [
        "subtitle",
        "profile_summary",
        "suitability_statement",
        "interview_prep",
        "achievements",
        "skills",
        "experience_bullets",
    ],
}

JD_ANALYSIS_RESPONSE_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "strengths": {"type": "array", "items": {"type": "string"}},
        "gaps": {"type": "array", "items": {"type": "string"}},
        "hidden_red_flags": {"type": "array", "items": {"type": "string"}},
        "suggested_subtitle": {"type": "string"},
    },
    "required": ["summary", "strengths", "gaps", "hidden_red_flags", "suggested_subtitle"],
}


def _today_bucket() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


def get_daily_usage(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS cnt FROM gemini_cache WHERE day_bucket = ?",
        (_today_bucket(),),
    ).fetchone()
    return int(row["cnt"]) if row else 0


def reset_gemini_rate_limiter() -> None:
    """Clear in-memory per-minute call windows. Used by tests."""
    global _cv_tailor_waiters
    with _rate_lock:
        _rate_windows.clear()
        _cv_tailor_waiters = 0


def _max_calls_per_minute(settings: Settings) -> int:
    raw = getattr(settings, "gemini_max_calls_per_minute", DEFAULT_MAX_CALLS_PER_MINUTE)
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return DEFAULT_MAX_CALLS_PER_MINUTE


def _rate_limit_for_task(settings: Settings, task: str) -> int:
    """CV tailoring may use the full per-minute budget. Other tasks leave one slot free."""
    limit = _max_calls_per_minute(settings)
    if task == "cv_tailor" or limit <= 1:
        return limit
    return limit - 1


def _wait_for_rate_slot(model: str, task: str, settings: Settings) -> None:
    """Wait until this model is under the per-minute cap, giving CV tailoring priority."""
    global _cv_tailor_waiters
    is_cv = task == "cv_tailor"
    limit = _rate_limit_for_task(settings, task)
    if is_cv:
        with _rate_lock:
            _cv_tailor_waiters += 1
    try:
        while True:
            now = time.monotonic()
            wait_for = 0.05
            with _rate_lock:
                window = _rate_windows[model]
                while window and now - window[0] >= RATE_WINDOW_SECONDS:
                    window.popleft()
                cv_waiting = _cv_tailor_waiters > (1 if is_cv else 0)
                if (is_cv or not cv_waiting) and len(window) < limit:
                    window.append(now)
                    return
                if window:
                    wait_for = max(0.05, RATE_WINDOW_SECONDS - (now - window[0]) + 0.01)
            before = time.monotonic()
            time.sleep(wait_for)
            after = time.monotonic()
            if after <= before:
                # Tests may stub sleep. Do not spin if the clock did not move.
                with _rate_lock:
                    _rate_windows[model].append(time.monotonic())
                return
    finally:
        if is_cv:
            with _rate_lock:
                _cv_tailor_waiters = max(0, _cv_tailor_waiters - 1)


def _cache_key(task: str, model: str, payload: str) -> str:
    digest = hashlib.sha256(f"{task}|{model}|{payload}".encode()).hexdigest()
    return f"{task}:{digest[:32]}"


def _load_verified_context_excerpt(settings: Settings) -> str:
    """Load verified candidate context text from data/seed if present (read-only)."""
    ctx_path = settings.seed_dir / "candidate-context.txt"
    if not ctx_path.exists():
        return ""
    try:
        raw = ctx_path.read_text(encoding="utf-8")
        return clean_generated_text(raw[:3000])
    except OSError:
        return ""


def _accuracy_guardrail_block(profile: dict[str, Any], verified_context: str = "") -> str:
    never_claim = ", ".join(str(x) for x in profile.get("never_claim", []))
    keyword_only = ", ".join(str(x) for x in profile.get("keyword_only_skills", []))
    cand = profile.get("candidate", {})
    email_addr = str(cand.get("email") or "alex.morgan@example.com")
    block = (
        "STRICT ACCURACY RULES FOR ALEX MORGAN (UK, British English, ZERO em/en dashes):\n"
        "- Use only the skills and experience in the fictional candidate profile.\n"
        "- Employer: Severn Valley Logistics (fictional).\n"
        f"- Contact email: {email_addr}, website: https://alex-morgan.example, GitHub: https://alex-morgan.example/code.\n"
        f"- KEYWORD-ONLY (only in Key Skills list, NEVER in profile or experience bullets): {keyword_only}.\n"
        f"- STRICT NEVER-CLAIM LIST (NEVER claim these): {never_claim}.\n"
        "- Return strictly valid JSON only. Use British English and plain hyphens or 'to' (never U+2014 or U+2013)."
    )
    if verified_context:
        block += f"\n\nVERIFIED CANDIDATE CONTEXT EXCERPT:\n{verified_context}"
    return block


def _build_genai_client(api_key: str) -> Any:
    """Create a google-genai Client lazily (monkeypatchable in tests)."""
    from google import genai

    return genai.Client(api_key=api_key)


def _thinking_config_for_model(model: str) -> Any | None:
    """Keep structured JSON replies from spending the whole turn on hidden thinking.

    gemini-3.8-flash defaults to MEDIUM thinking and does not support MINIMAL.
    gemini-3.5-flash-lite defaults to MINIMAL, which is why the fast tasks kept working.
    """
    from google.genai import types

    name = (model or "").strip().lower()
    if "flash-lite" in name:
        level = "MINIMAL"
    elif name.startswith("gemini-3") or name.startswith("gemini-4"):
        level = "LOW"
    else:
        return None
    try:
        level_value = types.ThinkingLevel.LOW if level == "LOW" else types.ThinkingLevel.MINIMAL
        return types.ThinkingConfig(thinking_level=level_value, include_thoughts=False)
    except (TypeError, ValueError):
        return None


def _make_generate_config(
    response_json_schema: dict[str, Any] | None = None,
    *,
    model: str = "",
    include_thinking: bool = True,
) -> Any:
    """Build GenerateContentConfig with structured JSON schema, falling back to plain JSON MIME type."""
    from google.genai import types

    kwargs: dict[str, Any] = {
        "response_mime_type": "application/json",
        "temperature": 0.2,
        "max_output_tokens": 8192,
    }
    if include_thinking:
        thinking = _thinking_config_for_model(model)
        if thinking is not None:
            kwargs["thinking_config"] = thinking
    if response_json_schema is not None:
        kwargs["response_json_schema"] = response_json_schema
        try:
            return types.GenerateContentConfig(**kwargs)
        except (TypeError, ValueError):
            kwargs.pop("response_json_schema", None)
            kwargs["response_schema"] = response_json_schema
            try:
                return types.GenerateContentConfig(**kwargs)
            except (TypeError, ValueError):
                kwargs.pop("response_schema", None)
    try:
        return types.GenerateContentConfig(**kwargs)
    except (TypeError, ValueError):
        return types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.2,
        )


def _strip_json_payload(raw: str) -> str:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def extract_gemini_response_text(response: Any) -> str:
    """Read visible model text, including replies where .text is empty after thinking parts."""
    if response is None:
        return ""
    parsed = getattr(response, "parsed", None)
    if isinstance(parsed, dict):
        try:
            return json.dumps(parsed)
        except (TypeError, ValueError):
            pass
    direct = getattr(response, "text", None)
    if isinstance(direct, str) and direct.strip():
        return direct
    chunks: list[str] = []
    for candidate in getattr(response, "candidates", None) or []:
        content = getattr(candidate, "content", None)
        parts = getattr(content, "parts", None) or []
        for part in parts:
            if getattr(part, "thought", False):
                continue
            piece = getattr(part, "text", None)
            if isinstance(piece, str) and piece:
                chunks.append(piece)
    return "".join(chunks).strip()


def is_daily_quota_exhausted(message: str) -> bool:
    """True when Gemini says this model has used up its per-day free-tier quota."""
    low = (message or "").lower()
    if "resource_exhausted" not in low and "429" not in low:
        return False
    return any(
        marker in low
        for marker in (
            "perday",
            "per day",
            "per-day",
            "requestsperday",
            "generaterequestsperday",
            "quotaid",
        )
    ) and any(marker in low for marker in ("day", "daily", "perday", "requestsperday"))


def parse_retry_delay_seconds(message: str) -> float | None:
    text = message or ""
    match = re.search(r"retryDelay['\"]?\s*[:=]\s*['\"]?(\d+(?:\.\d+)?)s", text, flags=re.IGNORECASE)
    if match:
        return float(match.group(1))
    match = re.search(r"retry(?:Delay)? in (\d+(?:\.\d+)?)\s*s", text, flags=re.IGNORECASE)
    if match:
        return float(match.group(1))
    return None


def retry_wait_seconds(message: str, attempt: int) -> float:
    hinted = parse_retry_delay_seconds(message)
    backoff = TRANSIENT_RETRY_SECONDS * (2 ** max(0, attempt))
    wait = hinted if hinted is not None else backoff
    return max(0.0, min(MAX_RETRY_DELAY_SECONDS, wait))


def model_skipped_today(conn: sqlite3.Connection, model: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM gemini_model_skips WHERE model = ? AND day_bucket = ?",
        (model, _today_bucket()),
    ).fetchone()
    return row is not None


def skip_model_for_today(conn: sqlite3.Connection, model: str, reason: str) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO gemini_model_skips (model, day_bucket, reason, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (model, _today_bucket(), reason[:500], utc_now_iso()),
    )
    conn.commit()


def cv_model_sequence(settings: Settings) -> list[str]:
    primary = (settings.gemini_model_deep or DEFAULT_DEEP_MODEL).strip() or DEFAULT_DEEP_MODEL
    fallback = (getattr(settings, "gemini_model_deep_fallback", "") or DEFAULT_DEEP_FALLBACK_MODEL).strip()
    models = [primary]
    if fallback and fallback not in models:
        models.append(fallback)
    return models


def _call_timeout_seconds(settings: Settings) -> float:
    raw = getattr(settings, "gemini_call_timeout_seconds", DEFAULT_CALL_TIMEOUT_SECONDS)
    try:
        return max(5.0, float(raw))
    except (TypeError, ValueError):
        return float(DEFAULT_CALL_TIMEOUT_SECONDS)


def _generate_content_with_timeout(genai_client: Any, timeout: float, **kwargs: Any) -> Any:
    pool = ThreadPoolExecutor(max_workers=1)
    future = pool.submit(genai_client.models.generate_content, **kwargs)
    try:
        return future.result(timeout=timeout)
    except FuturesTimeout as exc:
        raise TimeoutError(f"Gemini call timed out after {timeout:.0f}s") from exc
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def is_busy_gemini_failure(message: str) -> bool:
    """503, UNAVAILABLE, high demand and connection timeouts, not quota 429s."""
    low = (message or "").lower()
    if is_daily_quota_exhausted(message):
        return False
    if "429" in low and "503" not in low and "unavailable" not in low:
        return False
    return any(
        marker in low
        for marker in (
            "503",
            "unavailable",
            "high demand",
            "timeout",
            "timed out",
            "connection reset",
            "connection aborted",
            "connect timeout",
        )
    )


def busy_backoff_seconds(attempt: int, message: str = "") -> float:
    base = BUSY_BACKOFF_SECONDS[min(max(0, attempt), len(BUSY_BACKOFF_SECONDS) - 1)]
    hinted = parse_retry_delay_seconds(message) or 0.0
    wait = max(base, hinted)
    jitter = random.uniform(0.0, min(5.0, wait * 0.1))
    return wait + jitter


def cv_time_budget_seconds(settings: Settings) -> float:
    raw = getattr(settings, "gemini_cv_time_budget_seconds", DEFAULT_CV_TIME_BUDGET_SECONDS)
    try:
        return max(30.0, float(raw))
    except (TypeError, ValueError):
        return DEFAULT_CV_TIME_BUDGET_SECONDS


def is_transient_gemini_failure(message: str) -> bool:
    low = (message or "").lower()
    return any(
        marker in low
        for marker in (
            "503",
            "429",
            "timeout",
            "timed out",
            "unavailable",
            "high demand",
            "resource exhausted",
            "rate limit",
        )
    )


def _record_gemini_failure(reasons: list[str] | None, message: str) -> None:
    logger.warning("%s", message)
    if reasons is not None:
        reasons.append(message)


def _call_gemini_json(
    conn: sqlite3.Connection,
    task: str,
    model: str,
    prompt: str,
    settings: Settings | None = None,
    *,
    response_json_schema: dict[str, Any] | None = None,
    client: Any | None = None,
    failure_reasons: list[str] | None = None,
) -> dict[str, Any] | None:
    """Invoke Gemini via google-genai if configured, respecting cache and daily budget.

    Failures return None, and every failure is logged and appended to failure_reasons.
    """
    s = settings or get_settings()
    model_name = (model or "").strip() or (DEFAULT_DEEP_MODEL if task == "cv_tailor" else DEFAULT_FAST_MODEL)
    if not s.gemini_api_key:
        _record_gemini_failure(failure_reasons, f"Gemini {task} skipped: GEMINI_API_KEY is not set.")
        return None
    if not model_name:
        _record_gemini_failure(failure_reasons, f"Gemini {task} skipped: model name is empty.")
        return None

    if model_skipped_today(conn, model_name):
        _record_gemini_failure(
            failure_reasons,
            f"Gemini {task} skipped: {model_name} hit its daily quota earlier today.",
        )
        return None

    key = _cache_key(task, model_name, prompt)
    cached = conn.execute(
        "SELECT response_json FROM gemini_cache WHERE cache_key = ?",
        (key,),
    ).fetchone()
    if cached is not None:
        try:
            data = json.loads(cached["response_json"])
            if isinstance(data, dict) and task == "cv_tailor" and not _cached_cv_draft_is_usable(data):
                conn.execute("DELETE FROM gemini_cache WHERE cache_key = ?", (key,))
                conn.commit()
            elif isinstance(data, dict):
                return data
            _record_gemini_failure(
                failure_reasons,
                f"Gemini {task} cache for {model_name} was not a JSON object.",
            )
        except json.JSONDecodeError as exc:
            _record_gemini_failure(
                failure_reasons,
                f"Gemini {task} cache for {model_name} could not be parsed: {exc}.",
            )

    usage = get_daily_usage(conn)
    if usage >= s.gemini_daily_budget:
        _record_gemini_failure(
            failure_reasons,
            f"Gemini {task} skipped: daily budget reached ({usage} of {s.gemini_daily_budget}).",
        )
        return None

    conn.commit()
    try:
        genai_client = client if client is not None else _build_genai_client(s.gemini_api_key)
        config = _make_generate_config(response_json_schema=response_json_schema, model=model_name)
        timeout = _call_timeout_seconds(s)
        try:
            _wait_for_rate_slot(model_name, task, s)
            response = _generate_content_with_timeout(
                genai_client,
                timeout,
                model=model_name,
                contents=prompt,
                config=config,
            )
        except TypeError:
            # Fallback if a simplified client or older SDK rejects schema or thinking config
            fallback_cfg = _make_generate_config(
                response_json_schema=None,
                model=model_name,
                include_thinking=False,
            )
            _wait_for_rate_slot(model_name, task, s)
            response = _generate_content_with_timeout(
                genai_client,
                timeout,
                model=model_name,
                contents=prompt,
                config=fallback_cfg,
            )
        except Exception as first_exc:
            if "thinking" not in str(first_exc).lower():
                raise
            # Retry once without thinking config in case the model rejected that field.
            logger.warning(
                "Gemini %s call to %s failed (%s: %s). Retrying without thinking config.",
                task,
                model_name,
                type(first_exc).__name__,
                first_exc,
            )
            retry_cfg = _make_generate_config(
                response_json_schema=response_json_schema,
                model=model_name,
                include_thinking=False,
            )
            _wait_for_rate_slot(model_name, task, s)
            response = _generate_content_with_timeout(
                genai_client,
                timeout,
                model=model_name,
                contents=prompt,
                config=retry_cfg,
            )
        raw_text = clean_generated_text(_strip_json_payload(extract_gemini_response_text(response)))
        if not raw_text:
            finish = ""
            candidates = getattr(response, "candidates", None) or []
            if candidates:
                finish = str(getattr(candidates[0], "finish_reason", "") or "")
            _record_gemini_failure(
                failure_reasons,
                f"Gemini {task} model {model_name} returned no usable text"
                + (f" (finish_reason={finish})" if finish else "")
                + ". Thinking models can leave response.text empty.",
            )
            return None
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            _record_gemini_failure(
                failure_reasons,
                f"Gemini {task} model {model_name} returned text that is not JSON: {exc}.",
            )
            return None
        if not isinstance(parsed, dict):
            _record_gemini_failure(
                failure_reasons,
                f"Gemini {task} model {model_name} returned JSON that is not an object.",
            )
            return None

        conn.execute(
            """
            INSERT OR REPLACE INTO gemini_cache (cache_key, model, created_at, day_bucket, response_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (key, model_name, utc_now_iso(), _today_bucket(), json.dumps(parsed)),
        )
        conn.commit()
        return parsed
    except Exception as exc:
        message = f"Gemini {task} model {model_name} failed: {type(exc).__name__}: {exc}"
        if is_daily_quota_exhausted(str(exc)):
            skip_model_for_today(conn, model_name, str(exc))
            message = f"Gemini {task} skipped: {model_name} hit its daily quota."
        _record_gemini_failure(failure_reasons, message)
        return None


def validate_gemini_score_payload(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Validate structured Gemini role-fit scoring JSON. Returns normalised dict or None if invalid."""
    if not isinstance(payload, dict):
        return None

    raw_score = payload.get("fit_score")
    if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
        return None
    fit_score = int(round(raw_score))
    if fit_score < 0 or fit_score > 100:
        return None

    raw_verdict = payload.get("verdict")
    if not isinstance(raw_verdict, str) or not raw_verdict.strip():
        return None
    verdict = ALLOWED_VERDICTS.get(raw_verdict.strip().lower())
    if verdict is None:
        return None

    raw_flags = payload.get("red_flags")
    if not isinstance(raw_flags, list):
        return None
    norm_flags: list[dict[str, str]] = []
    for idx, item in enumerate(raw_flags):
        if isinstance(item, str) and item.strip():
            norm_flags.append(
                {
                    "code": f"gemini_flag_{idx + 1}",
                    "severity": "soft",
                    "label": clean_generated_text(item.strip()),
                    "evidence": clean_generated_text(item.strip()),
                }
            )
        elif isinstance(item, dict):
            label = clean_generated_text(str(item.get("label") or "").strip())
            evidence = clean_generated_text(str(item.get("evidence") or label).strip())
            sev = str(item.get("severity") or "soft").strip().lower()
            if sev not in ("hard", "soft"):
                return None
            if not label:
                return None
            code = clean_generated_text(str(item.get("code") or f"gemini_flag_{idx + 1}").strip())
            norm_flags.append({"code": code, "severity": sev, "label": label, "evidence": evidence})
        else:
            return None

    raw_reasons = payload.get("reasons")
    if not isinstance(raw_reasons, list) or not raw_reasons:
        return None
    reasons: list[str] = []
    for r in raw_reasons:
        if not isinstance(r, str) or not r.strip():
            return None
        reasons.append(clean_generated_text(r.strip()))

    return {
        "fit_score": fit_score,
        "verdict": verdict,
        "red_flags": norm_flags,
        "reasons": reasons,
    }


def score_job_with_gemini(
    conn: sqlite3.Connection,
    job: dict[str, Any],
    settings: Settings | None = None,
    *,
    client: Any | None = None,
) -> dict[str, Any] | None:
    """Structured Gemini role-fit and red-flag scoring. Returns validated dict or None for fallback."""
    s = settings or get_settings()
    if not s.gemini_api_key:
        return None
    profile = load_profile(s)
    guardrails = _accuracy_guardrail_block(profile)
    prompt = (
        f"{guardrails}\n\n"
        "Score this UK job advert for Alex Morgan (mid-level IAM Analyst, Riverdale, "
        "target £32k to £60k perm or £320 to £500/day contract).\n"
        "Return strictly valid JSON matching:\n"
        '{"fit_score": 0-100, "verdict": "Strong fit|Good fit|Review|Low fit|Reject (red flag)", '
        '"red_flags": [{"code": str, "severity": "hard|soft", "label": str, "evidence": str}], '
        '"reasons": [str]}\n\n'
        f"Title: {job.get('title', '')}\n"
        f"Company: {job.get('company', '')}\n"
        f"Location: {job.get('location', '')}\n"
        f"Work mode: {job.get('work_mode', '')}\n"
        f"Salary: {job.get('salary_raw') or job.get('salary_min') or 'Not listed'}\n"
        f"Description:\n{str(job.get('description', ''))[:6000]}"
    )
    raw = _call_gemini_json(
        conn,
        "role_fit_score",
        s.gemini_model_fast,
        prompt,
        settings=s,
        response_json_schema=SCORE_RESPONSE_JSON_SCHEMA,
        client=client,
    )
    if raw is None:
        return None
    return validate_gemini_score_payload(raw)


def analyse_job_with_gemini(
    conn: sqlite3.Connection,
    job: dict[str, Any],
    settings: Settings | None = None,
    *,
    client: Any | None = None,
) -> dict[str, Any] | None:
    """Optional fast Gemini JD analysis. Returns structured JSON dict or None to fall back to deterministic."""
    s = settings or get_settings()
    if not s.gemini_api_key:
        return None
    profile = load_profile(s)
    guardrails = _accuracy_guardrail_block(profile)
    prompt = (
        f"{guardrails}\n\n"
        "Analyse this job advert for Alex Morgan and return JSON with keys:\n"
        '{"summary": str, "strengths": [str], "gaps": [str], "hidden_red_flags": [str], "suggested_subtitle": str}\n\n'
        f"Title: {job.get('title', '')}\n"
        f"Company: {job.get('company', '')}\n"
        f"Location: {job.get('location', '')}\n"
        f"Description:\n{str(job.get('description', ''))[:6000]}"
    )
    return _call_gemini_json(
        conn,
        "jd_analysis",
        s.gemini_model_fast,
        prompt,
        settings=s,
        response_json_schema=JD_ANALYSIS_RESPONSE_JSON_SCHEMA,
        client=client,
    )


def validate_cv_tailor_payload(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return a cleaned CV tailor payload, or None if required fields are missing."""
    if not isinstance(payload, dict):
        return None
    subtitle = clean_generated_text(str(payload.get("subtitle") or "").strip())
    profile_summary = clean_generated_text(str(payload.get("profile_summary") or "").strip())
    suitability = clean_generated_text(str(payload.get("suitability_statement") or "").strip())
    raw_prep = payload.get("interview_prep")
    prep: list[str] = []
    if isinstance(raw_prep, list):
        prep = [clean_generated_text(str(item).strip()) for item in raw_prep if str(item).strip()]
    elif isinstance(raw_prep, str) and raw_prep.strip():
        prep = [clean_generated_text(raw_prep.strip())]
    achievements = payload.get("achievements")
    skills = payload.get("skills")
    experience = payload.get("experience_bullets")
    if not subtitle or not profile_summary or not suitability:
        return None
    if not isinstance(achievements, list) or not isinstance(skills, list) or not isinstance(experience, list):
        return None
    return {
        "subtitle": subtitle,
        "profile_summary": profile_summary,
        "suitability_statement": suitability,
        "interview_prep": prep,
        "achievements": achievements,
        "skills": skills,
        "experience_bullets": experience,
    }


def draft_tailoring_with_gemini(
    conn: sqlite3.Connection,
    job: dict[str, Any],
    settings: Settings | None = None,
    *,
    client: Any | None = None,
    failure_reasons: list[str] | None = None,
    model: str | None = None,
    feedback: str = "",
) -> dict[str, Any] | None:
    """Optional deep Gemini draft for tailored CV summary, suitability statement, and interview prep."""
    s = settings or get_settings()
    if not s.gemini_api_key:
        _record_gemini_failure(failure_reasons, "Gemini CV tailor skipped: GEMINI_API_KEY is not set.")
        return None
    description = str(job.get("description") or "").strip()
    title = str(job.get("title") or "").strip()
    if not description:
        _record_gemini_failure(
            failure_reasons,
            "Gemini CV tailor skipped: this job has no saved description to tailor against.",
        )
        return None
    if not title:
        _record_gemini_failure(failure_reasons, "Gemini CV tailor skipped: this job has no title.")
        return None
    from app.exports.cv_facts import (
        CLEARANCE_SENTENCE,
        master_fact_catalogue_for_prompt,
        skills_prioritised_for_advert,
    )

    profile = load_profile(s)
    verified_ctx = _load_verified_context_excerpt(s)
    guardrails = _accuracy_guardrail_block(profile, verified_context=verified_ctx)
    model_name = (model or s.gemini_model_deep or DEFAULT_DEEP_MODEL).strip()
    feedback_block = (
        f"\n\nREPAIR FEEDBACK. Fix these problems in the next draft:\n{feedback.strip()}\n"
        if feedback.strip()
        else ""
    )
    prompt = (
        f"{guardrails}\n\n"
        "Create honest, tailored draft materials in British English for Alex Morgan (2-page A4 Layout C CV, "
        "contact email alex.morgan@example.com) for this role.\n"
        "Use the job title, employer and full description. Do not write a generic CV.\n"
        "The candidate pool is every achievement, skill and experience bullet in MASTER FACTS. "
        "Choose a subset ranked by relevance to THIS advert. Do not reuse a generic default set.\n"
        "Give a short justification for every achievement and skill pick.\n"
        "Prioritise skills that match the advert keywords, drawing from the full skill pool.\n"
        "Do not choose which jobs appear. Experience must cover every role: iam, access and apprentice.\n"
        "For every role, pick and order a role-relevant subset from that role's full bullet pool, "
        "then reword lightly in the advert's language. Do not copy the same IAM bullets word for word across roles.\n"
        "Use at least 2 bullets for access and apprentice, and 4 to 6 IAM bullets chosen by relevance. "
        "Do not include all 8 IAM Consultant bullets.\n"
        "Never print '(keyword familiarity)' or other internal qualifiers on the CV.\n"
        "Do not claim product and pricing data, pricing evaluation, Python-adjacent scripting, "
        "or resolving technical vulnerabilities.\n"
        "If the advert is a different domain such as AI safety or AI security, write a headline for that target role "
        "using true transferable experience. Do not default to IAM Specialist.\n"
        "Use only the responsibilities recorded in the candidate profile. "
        "Do not invent job titles.\n"
        "Use ONLY the master facts below. Do not add employers, tools, certifications, metrics or responsibilities.\n"
        "Keep the CV to exactly 2 pages: 4 achievements and 10 to 14 skill lines.\n"
        f"If you mention clearance, write exactly: '{CLEARANCE_SENTENCE}'. Never imply the clearance is current.\n"
        "Never print internal labels such as 'Authentication keywords:' or 'Governance keywords:'.\n"
        "Do not mention school leadership. "
        ""
        "MASTER FACTS:\n"
        f"{master_fact_catalogue_for_prompt()}\n"
        "Skills ranked for this advert, highest first: "
        f"{', '.join(skills_prioritised_for_advert(title + chr(10) + description))}.\n\n"
        "Return JSON with keys:\n"
        '{"subtitle": str, "profile_summary": str, "suitability_statement": str, "interview_prep": [str], '
        '"achievements": [{"fact_id": str, "heading": str, "body": str, "justification": str}], '
        '"skills": [{"fact_id": str, "text": str, "justification": str}], '
        '"experience_bullets": [{"fact_id": str, "text": str}]}\n\n'
        f"Title: {title}\n"
        f"Company: {job.get('company', '')}\n"
        f"Location: {job.get('location', '')}\n"
        f"Description:\n{description[:6000]}"
        f"{feedback_block}"
    )
    raw = _call_gemini_json(
        conn,
        "cv_tailor",
        model_name,
        prompt,
        settings=s,
        response_json_schema=CV_TAILOR_RESPONSE_JSON_SCHEMA,
        client=client,
        failure_reasons=failure_reasons,
    )
    if raw is None:
        if failure_reasons is not None and not failure_reasons:
            _record_gemini_failure(failure_reasons, "Gemini CV tailor returned no draft.")
        return None
    validated = validate_cv_tailor_payload(raw)
    if validated is None:
        _record_gemini_failure(
            failure_reasons,
            "Gemini CV tailor returned JSON that was missing subtitle, profile_summary, suitability_statement, achievements, skills or experience_bullets.",
        )
        return None
    validated["model"] = model_name
    return validated


def _cached_cv_draft_is_usable(payload: dict[str, Any]) -> bool:
    """A cached CV draft is reused only when it still passes the tailored section checks."""
    from app.exports.cv_facts import resolve_tailored_sections

    sections, _flags = resolve_tailored_sections(payload)
    return sections is not None and not sections.get("generic_selection")


def forget_cv_tailor_cache(conn: sqlite3.Connection) -> None:
    """Drop cached CV drafts after a failed Prepare CV so the next run regenerates."""
    conn.execute("DELETE FROM gemini_cache WHERE cache_key LIKE ?", ("cv_tailor:%",))
    conn.commit()


def draft_cv_with_model_fallback(
    conn: sqlite3.Connection,
    job: dict[str, Any],
    settings: Settings | None = None,
    *,
    client: Any | None = None,
    failure_reasons: list[str] | None = None,
    feedback: str = "",
    attempt_log: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Draft a CV with the configured primary model, then the fallback if needed."""
    s = settings or get_settings()
    reasons = failure_reasons if failure_reasons is not None else []

    def _attempt(model_name: str) -> dict[str, Any] | None:
        attempt_reasons: list[str] = []
        result = draft_tailoring_with_gemini(
            conn,
            job,
            settings=s,
            client=client,
            failure_reasons=attempt_reasons,
            model=model_name,
            feedback=feedback,
        )
        reasons.extend(attempt_reasons)
        if attempt_log is not None:
            last = attempt_reasons[-1] if attempt_reasons else ""
            attempt_log.append(
                {
                    "model": model_name,
                    "ok": bool(result),
                    "busy": (not result) and is_busy_gemini_failure(last),
                }
            )
        return result

    models = [name for name in cv_model_sequence(s) if not model_skipped_today(conn, name)]
    if not models:
        _record_gemini_failure(
            reasons, "Gemini CV tailor skipped: every configured CV model hit its daily quota."
        )
        return None

    last_error = ""
    started = time.monotonic()
    budget = cv_time_budget_seconds(s)
    for model_name in models:
        first = _attempt(model_name)
        if first:
            return first
        last_error = reasons[-1] if reasons else last_error
        if is_daily_quota_exhausted(last_error) or "daily quota" in last_error.lower():
            continue
        if is_busy_gemini_failure(last_error):
            busy_attempt = 0
            while busy_attempt < len(BUSY_BACKOFF_SECONDS):
                wait = busy_backoff_seconds(busy_attempt, last_error)
                if (time.monotonic() - started) + wait > budget:
                    break
                time.sleep(wait)
                retry = _attempt(model_name)
                if retry:
                    return retry
                last_error = reasons[-1] if reasons else last_error
                if is_daily_quota_exhausted(last_error) or "daily quota" in last_error.lower():
                    break
                if not is_busy_gemini_failure(last_error):
                    break
                busy_attempt += 1
            continue
        if is_transient_gemini_failure(last_error):
            time.sleep(retry_wait_seconds(last_error, 0))
            second = _attempt(model_name)
            if second:
                return second
            last_error = reasons[-1] if reasons else last_error
            if is_daily_quota_exhausted(last_error) or "daily quota" in last_error.lower():
                continue
        else:
            retry = _attempt(model_name)
            if retry:
                return retry
    return None


ACTION_SUGGEST_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "actions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "task": {"type": "string"},
                    "deadline": {"type": "string"},
                    "excerpt": {"type": "string"},
                    "link": {"type": "string"},
                },
                "required": ["task", "excerpt"],
            },
        }
    },
    "required": ["actions"],
}

SCREENING_DRAFT_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "answers": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "question": {"type": "string"},
                    "answer": {"type": "string"},
                },
                "required": ["question", "answer"],
            },
        }
    },
    "required": ["answers"],
}

INTERVIEW_NOTES_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "notes": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["notes"],
}


def suggest_actions_with_gemini(
    conn: sqlite3.Connection,
    *,
    employer: str,
    role: str,
    status_raw: str,
    notes: str,
    emails: list[dict[str, str]],
    settings: Settings | None = None,
    client: Any | None = None,
) -> list[dict[str, str]]:
    """Ask Gemini for reviewable action suggestions. Deadlines are kept only if the source states them."""
    s = settings or get_settings()
    if not s.gemini_api_key:
        return []
    email_text = "\n".join(
        f"Subject: {item.get('subject', '')}\n{item.get('snippet', '')}" for item in emails
    )
    source_text = f"{status_raw}\n{notes}\n{email_text}".strip()
    if not source_text:
        return []
    profile = load_profile(s)
    guardrails = _accuracy_guardrail_block(profile)
    prompt = (
        f"{guardrails}\n\n"
        "Read the tracker notes and saved mail for this application. "
        "Suggest only actions Alex still needs to do, such as a test or assessment. "
        "Do not invent a deadline. Leave deadline empty unless the source text states a date. "
        "Copy a short excerpt from the source. Return JSON:\n"
        '{"actions": [{"task": str, "deadline": str, "excerpt": str, "link": str}]}\n\n'
        f"Employer: {employer}\nRole: {role}\nStatus: {status_raw}\nNotes:\n{notes}\nMail:\n{email_text}"
    )
    raw = _call_gemini_json(
        conn,
        "action_suggest",
        s.gemini_model_fast,
        prompt,
        settings=s,
        response_json_schema=ACTION_SUGGEST_JSON_SCHEMA,
        client=client,
    )
    if not raw or not isinstance(raw.get("actions"), list):
        return []
    cleaned: list[dict[str, str]] = []
    for item in raw["actions"]:
        if not isinstance(item, dict):
            continue
        task = clean_generated_text(str(item.get("task") or "").strip())
        excerpt = clean_generated_text(str(item.get("excerpt") or "").strip())
        if not task or not excerpt:
            continue
        cleaned.append(
            {
                "task": task,
                "deadline": clean_generated_text(str(item.get("deadline") or "").strip()),
                "excerpt": excerpt[:400],
                "link": clean_generated_text(str(item.get("link") or "").strip()),
                "source_text": source_text,
            }
        )
    return cleaned


def draft_screening_answers_with_gemini(
    conn: sqlite3.Connection,
    job: dict[str, Any],
    questions: list[str],
    known_answers: dict[str, str],
    settings: Settings | None = None,
    client: Any | None = None,
) -> list[dict[str, str]] | None:
    s = settings or get_settings()
    if not s.gemini_api_key or not questions:
        return None
    profile = load_profile(s)
    verified_ctx = _load_verified_context_excerpt(s)
    guardrails = _accuracy_guardrail_block(profile, verified_context=verified_ctx)
    prompt = (
        f"{guardrails}\n\n"
        "Draft screening answers for Alex Morgan from his real experience only. "
        "If a fact is not known, say that Alex needs to answer it. Return JSON:\n"
        '{"answers": [{"question": str, "answer": str}]}\n\n'
        f"Known answers: {json.dumps(known_answers)}\n"
        f"Questions: {json.dumps(questions)}\n"
        f"Title: {job.get('title', '')}\nCompany: {job.get('company', '')}\n"
        f"Description:\n{str(job.get('description', ''))[:4000]}"
    )
    raw = _call_gemini_json(
        conn,
        "screening_draft",
        s.gemini_model_fast,
        prompt,
        settings=s,
        response_json_schema=SCREENING_DRAFT_JSON_SCHEMA,
        client=client,
    )
    if not raw or not isinstance(raw.get("answers"), list):
        return None
    answers: list[dict[str, str]] = []
    for item in raw["answers"]:
        if not isinstance(item, dict):
            continue
        question = clean_generated_text(str(item.get("question") or "").strip())
        answer = clean_generated_text(str(item.get("answer") or "").strip())
        if question and answer:
            answers.append({"question": question, "answer": answer})
    return answers or None


def draft_interview_notes_with_gemini(
    conn: sqlite3.Connection,
    job: dict[str, Any],
    settings: Settings | None = None,
    client: Any | None = None,
) -> list[str] | None:
    s = settings or get_settings()
    if not s.gemini_api_key:
        return None
    profile = load_profile(s)
    verified_ctx = _load_verified_context_excerpt(s)
    guardrails = _accuracy_guardrail_block(profile, verified_context=verified_ctx)
    prompt = (
        f"{guardrails}\n\n"
        "Draft short interview notes for Alex Morgan from the saved advert and his real experience only. "
        'Return JSON: {"notes": [str]}\n\n'
        f"Title: {job.get('title', '')}\nCompany: {job.get('company', '')}\n"
        f"Location: {job.get('location', '')}\nDescription:\n{str(job.get('description', ''))[:6000]}"
    )
    raw = _call_gemini_json(
        conn,
        "interview_notes",
        s.gemini_model_fast,
        prompt,
        settings=s,
        response_json_schema=INTERVIEW_NOTES_JSON_SCHEMA,
        client=client,
    )
    if not raw or not isinstance(raw.get("notes"), list):
        return None
    notes = [clean_generated_text(str(item).strip()) for item in raw["notes"] if str(item).strip()]
    return notes or None
