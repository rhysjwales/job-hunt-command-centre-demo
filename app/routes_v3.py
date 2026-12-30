"""v3.0 routes: Job Search hub, bot ingest API, Kanban board, weekly reports and Jobcentre extras."""

from __future__ import annotations

import asyncio
import hmac
import json
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from app.config import BANNER_TEXT, get_settings
from app.db import db_read_session, db_session
from app.display import register_display_filters
from app.engine.actions import action_flags_by_application
from app.engine.ats_boards import (
    BREADTH_CHOICES,
    add_ats_board,
    delete_ats_board,
    import_ats_boards_csv,
    list_ats_boards,
    pull_ats_boards,
    set_board_enabled,
)
from app.engine.broad_search import (
    BREADTH_MODES,
    DEFAULT_BREADTH,
    LOCATIONS,
    PRESET_CHIPS,
    broad_board_links,
    launcher_config,
    location_choice,
    normalise_mode,
)
from app.engine.insights import compute_insights
from app.engine.kanban import STAGES, build_kanban, move_card
from app.engine.locations import LOCATION_SCOPE_CHOICES, normalise_location_scope
from app.engine.search_hub import (
    FEED_BREADTH_CHOICES,
    PUBLIC_FEEDS,
    TAILNET_BASE_URL,
    board_links,
    build_search_prompt,
    delete_saved_search,
    ingest_leads,
    leads_from_payload,
    list_saved_searches,
    parse_pasted_leads,
    pull_public_feeds,
    recent_import_runs,
    save_search,
    seed_default_searches,
    tracker_context,
)
from app.exports.jobcentre import generate_jobcentre_report
from app.exports.reports import (
    attach_jobcentre_extras,
    build_weekly_report_data,
    generate_weekly_report_files,
    jobcentre_activity_csv,
    jobcentre_activity_log,
    weekly_report_html,
    weekly_report_markdown,
)

APP_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(APP_DIR / "templates"))
register_display_filters(templates.env)
router = APIRouter()


def _ctx(request: Request, active_nav: str, **extra: Any) -> dict[str, Any]:
    return {"request": request, "active_nav": active_nav, "banner_text": BANNER_TEXT, **extra}


def _parse_int(value: str | None) -> int | None:
    if value is None or not str(value).strip():
        return None
    try:
        return int(str(value).strip())
    except ValueError:
        return None


def _parse_date(value: str | None) -> date | None:
    if not value or not value.strip():
        return None
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None


def _check_ingest_auth(request: Request) -> None:
    token = get_settings().ingest_api_token
    if not token:
        return
    header = request.headers.get("authorization", "")
    supplied = (
        header[7:].strip()
        if header.lower().startswith("bearer ")
        else request.headers.get("x-ingest-token", "")
    )
    if not supplied or not hmac.compare_digest(supplied, token):
        raise HTTPException(status_code=401, detail="Missing or invalid ingest bearer token.")


# ==================== JOB SEARCH HUB ====================


def _ats_context() -> dict[str, Any]:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        boards = list_ats_boards(conn)
    return {
        "ats_boards": boards,
        "ats_enabled_count": sum(1 for b in boards if b["enabled"] and b["pullable"]),
    }


def _truthy(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _search_page(
    request: Request,
    focus: str = "",
    output_format: str = "json",
    max_results: int = 15,
    msg: str = "",
    import_result: dict[str, Any] | None = None,
    ats_result: dict[str, Any] | None = None,
    breadth: str = "",
) -> HTMLResponse:
    settings = get_settings()
    fmt = "markdown" if output_format == "markdown" else "json"
    max_results = max(1, min(int(max_results or 15), 50))
    with db_session(settings.db_path) as conn:
        seed_default_searches(conn)
        searches = list_saved_searches(conn)
        for s in searches:
            s["links"] = board_links(
                str(s["keywords"]), str(s["location"]), s["salary_min"], bool(s["remote_only"])
            )
        prompt_grok = build_search_prompt(conn, "grok", fmt, focus, max_results, settings)
        prompt_gemini = build_search_prompt(conn, "gemini", fmt, focus, max_results, settings)
        context = tracker_context(conn)
        runs = recent_import_runs(conn)
    mode = normalise_mode(breadth) if breadth else DEFAULT_BREADTH
    launcher_links = broad_board_links(
        next(m["keywords"] for m in BREADTH_MODES if m["id"] == mode), "uk_remote", mode=mode
    )
    return templates.TemplateResponse(
        request,
        "search.html",
        _ctx(
            request,
            "search",
            searches=searches,
            prompt_grok=prompt_grok,
            prompt_gemini=prompt_gemini,
            context=context,
            focus=focus,
            output_format=fmt,
            max_results=max_results,
            recent_runs=runs,
            ingest_token_set=bool(settings.ingest_api_token),
            tailnet_url=TAILNET_BASE_URL,
            import_result=import_result,
            flash_msg=msg,
            ats_result=ats_result,
            breadth_modes=BREADTH_MODES,
            launcher_mode=mode,
            launcher_locations=LOCATIONS,
            launcher_chips=PRESET_CHIPS,
            launcher_links=launcher_links,
            launcher_config_json=json.dumps(launcher_config()),
            ats_breadth_choices=BREADTH_CHOICES,
            location_scope_choices=LOCATION_SCOPE_CHOICES,
            feed_breadth_choices=FEED_BREADTH_CHOICES,
            public_feeds=PUBLIC_FEEDS,
            **_ats_context(),
        ),
    )


@router.get("/search", response_class=HTMLResponse)
def search_page(
    request: Request,
    focus: str = Query(default=""),
    output_format: str = Query(default="json"),
    max_results: int = Query(default=15),
    msg: str = Query(default=""),
) -> HTMLResponse:
    return _search_page(request, focus, output_format, max_results, msg)


@router.post("/search/import-paste", response_class=HTMLResponse)
def search_import_paste(
    request: Request,
    pasted_text: str = Form(default=""),
    source: str = Form(default="manual-paste"),
) -> HTMLResponse:
    settings = get_settings()
    leads, fmt = parse_pasted_leads(pasted_text)
    with db_session(settings.db_path) as conn:
        result = ingest_leads(conn, leads, source=source, channel="paste", settings=settings)
    result["format"] = fmt.replace("_", " ")
    return _search_page(request, import_result=result)


@router.post("/api/search/import-paste")
async def api_search_import_paste(request: Request) -> JSONResponse:
    """Smart paste importer API: accepts JSON {text, source} or a raw text body."""
    _check_ingest_auth(request)
    settings = get_settings()
    raw = (await request.body()).decode("utf-8", errors="replace")
    text = raw
    source = "paste"
    try:
        body = json.loads(raw) if raw.strip() else {}
        if isinstance(body, dict) and isinstance(body.get("text"), str):
            text = body["text"]
            source = str(body.get("source") or "paste")
    except json.JSONDecodeError:
        pass
    leads, fmt = parse_pasted_leads(text)
    with db_session(settings.db_path) as conn:
        result = ingest_leads(conn, leads, source=source, channel="paste_api", settings=settings)
    result["format"] = fmt
    return JSONResponse(result)


@router.post("/api/jobs/ingest")
async def api_jobs_ingest(request: Request) -> JSONResponse:
    """Bot ingest API for an external assistant, Gemini chats or scripts. Local writes only."""
    _check_ingest_auth(request)
    settings = get_settings()
    raw = await request.body()
    try:
        payload = json.loads(raw.decode("utf-8")) if raw else None
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON body: {exc}") from exc
    if payload is None:
        raise HTTPException(
            status_code=400, detail="Empty body. Send a job object, a list, or {jobs: [...]}."
        )
    leads, source = leads_from_payload(payload)
    with db_session(settings.db_path) as conn:
        result = ingest_leads(conn, leads, source=source, channel="api_ingest", settings=settings)
    result["token_protected"] = bool(settings.ingest_api_token)
    return JSONResponse(result)


@router.post("/search/saved")
def search_saved_add(
    name: str = Form(...),
    keywords: str = Form(default=""),
    location: str = Form(default=""),
    salary_min: str = Form(default=""),
    remote_only: str = Form(default=""),
) -> RedirectResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        save_search(
            conn, name, keywords.strip() or "jobs", location, _parse_int(salary_min), bool(remote_only)
        )
    return RedirectResponse(f"/search?msg={quote_plus('Saved search added.')}#boards", status_code=303)


@router.post("/search/launcher/save")
def search_launcher_save(
    name: str = Form(default=""),
    keywords: str = Form(default=""),
    location_id: str = Form(default="uk_remote"),
    custom_location: str = Form(default=""),
    remote_only: str = Form(default=""),
    drop_salary: str = Form(default=""),
    breadth: str = Form(default=DEFAULT_BREADTH),
) -> RedirectResponse:
    """Save the current Quick Broad Search launcher settings as a saved search profile (SQLite only)."""
    settings = get_settings()
    custom = custom_location.strip()
    loc = location_choice(location_id)
    if custom:
        loc_text = custom
        remote = _truthy(remote_only) if remote_only else "remote" in custom.lower()
    else:
        loc_text = str(loc["location"])
        remote = _truthy(remote_only) if remote_only else bool(loc["remote"])
    mode = normalise_mode(breadth)
    salary = None if (_truthy(drop_salary) or mode == "wide_open") else 30000
    kw = keywords.strip() or "jobs"
    label = name.strip() or f"{kw} ({custom or loc['label']})"
    with db_session(settings.db_path) as conn:
        save_search(conn, label[:120], kw, loc_text, salary, remote)
    return RedirectResponse(
        f"/search?msg={quote_plus('Saved launcher search as a search profile.')}#boards", status_code=303
    )


@router.post("/search/saved/{search_id}")
def search_saved_update(
    search_id: int,
    name: str = Form(...),
    keywords: str = Form(...),
    location: str = Form(default=""),
    salary_min: str = Form(default=""),
    remote_only: str = Form(default=""),
) -> RedirectResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        save_search(
            conn, name, keywords, location, _parse_int(salary_min), bool(remote_only), search_id=search_id
        )
    return RedirectResponse(f"/search?msg={quote_plus('Saved search updated.')}#boards", status_code=303)


@router.post("/search/saved/{search_id}/delete")
def search_saved_delete(search_id: int) -> RedirectResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        delete_saved_search(conn, search_id)
    return RedirectResponse(f"/search?msg={quote_plus('Saved search deleted.')}#boards", status_code=303)


def _feed_options(data: dict[str, Any], feeds_present: bool) -> tuple[str, str, list[str] | None]:
    breadth = str(data.get("breadth") or "").strip() or "broad"
    scope_raw = data.get("location_scope")
    if scope_raw in (None, "") and str(data.get("location_filter", "")) == "0":
        scope_raw = "anywhere"
    scope = normalise_location_scope(str(scope_raw) if scope_raw not in (None, "") else None)
    feeds: list[str] | None = None
    if feeds_present:
        raw = data.get("feeds")
        if isinstance(raw, list):
            feeds = [str(x) for x in raw]
        elif raw:
            feeds = [x.strip() for x in str(raw).split(",") if x.strip()]
        else:
            feeds = []
    return breadth, scope, feeds


@router.post("/search/pull-feeds", response_class=HTMLResponse)
async def search_pull_feeds(request: Request) -> HTMLResponse:
    settings = get_settings()
    raw_form = await request.form()
    form: dict[str, Any] = {k: str(v) for k, v in raw_form.items()}
    multi = raw_form.getlist("feeds")
    if multi:
        form["feeds"] = [str(x) for x in multi]
    breadth, scope, feeds = _feed_options(form, "feeds_present" in form)

    def _pull() -> dict[str, Any]:
        with db_session(settings.db_path) as conn:
            return pull_public_feeds(
                conn, settings=settings, breadth=breadth, location_scope=scope, feeds=feeds
            )

    result = await asyncio.to_thread(_pull)
    result["format"] = "public feeds"
    return _search_page(request, import_result=result)


@router.post("/api/feeds/pull")
async def api_feeds_pull(request: Request) -> JSONResponse:
    """Pull public feeds. Optional breadth (focused, broad, wide_open), location_scope and feeds list."""
    _check_ingest_auth(request)
    settings = get_settings()
    data = await _json_or_form(request)
    breadth, scope, feeds = _feed_options(data, "feeds" in data)

    def _pull() -> dict[str, Any]:
        with db_session(settings.db_path) as conn:
            return pull_public_feeds(
                conn, settings=settings, breadth=breadth, location_scope=scope, feeds=feeds
            )

    return JSONResponse(await asyncio.to_thread(_pull))


# ==================== COMPANY ATS BOARDS ====================


def _redirect_ats(message: str) -> RedirectResponse:
    return RedirectResponse(f"/search?msg={quote_plus(message)}#ats-boards", status_code=303)


async def _csv_text_from_request(request: Request) -> str:
    """Read CSV text from a multipart upload (csv_file or file), a form field (csv_text) or a raw body."""
    ctype = request.headers.get("content-type", "").lower()
    if ctype.startswith("multipart/form-data") or ctype.startswith("application/x-www-form-urlencoded"):
        form = await request.form()
        for key in ("csv_file", "file"):
            up = form.get(key)
            if not isinstance(up, str) and up is not None:
                data = await up.read()
                if data:
                    return data.decode("utf-8-sig", errors="replace")
        text = form.get("csv_text") or form.get("csv") or ""
        return str(text)
    raw = (await request.body()).decode("utf-8-sig", errors="replace")
    if ctype.startswith("application/json"):
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            return raw
        if isinstance(body, dict):
            return str(body.get("csv") or body.get("csv_text") or body.get("text") or "")
    return raw


async def _json_or_form(request: Request) -> dict[str, Any]:
    ctype = request.headers.get("content-type", "").lower()
    if ctype.startswith("multipart/form-data") or ctype.startswith("application/x-www-form-urlencoded"):
        return dict(await request.form())
    raw = await request.body()
    if not raw:
        return {}
    try:
        body = json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON body: {exc}") from exc
    return body if isinstance(body, dict) else {}


def _pull_options(data: dict[str, Any]) -> tuple[list[int] | None, bool, bool, str, str | None]:
    ids: list[int] | None = None
    raw_ids = data.get("board_ids")
    if isinstance(raw_ids, list):
        ids = [int(i) for i in raw_ids if str(i).strip().isdigit()]
    elif data.get("board_id") not in (None, ""):
        ids = [int(str(data["board_id"]))]
    pull_all_roles = _truthy(str(data.get("pull_all_roles", "")) or None)
    breadth_raw = str(data.get("breadth") or "").strip()
    kw = data.get("keyword_filter")
    if breadth_raw:
        breadth = breadth_raw
        keyword_filter = breadth_raw not in ("wide_open", "wide", "all")
    elif pull_all_roles or (kw is not None and not _truthy(str(kw))):
        breadth, keyword_filter = "wide_open", False
    elif kw is not None:
        breadth, keyword_filter = "focused", True
    else:
        breadth, keyword_filter = "broad", True
    if pull_all_roles:
        breadth, keyword_filter = "wide_open", False
    scope_raw = str(data.get("location_scope") or "").strip()
    loc = data.get("location_filter")
    location_filter = True if loc is None else _truthy(str(loc))
    scope: str | None = scope_raw or None
    if scope_raw == "anywhere":
        location_filter = False
    if not location_filter:
        scope = "anywhere"
    return ids or None, keyword_filter, location_filter, breadth, scope


def _run_pull(
    ids: list[int] | None,
    keyword_filter: bool,
    location_filter: bool,
    breadth: str = "broad",
    location_scope: str | None = None,
) -> dict[str, Any]:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        return pull_ats_boards(
            conn,
            board_ids=ids,
            keyword_filter=keyword_filter,
            location_filter=location_filter,
            settings=settings,
            breadth=breadth,
            location_scope=location_scope,
        )


async def _run_pull_async(
    ids: list[int] | None,
    keyword_filter: bool,
    location_filter: bool,
    breadth: str = "broad",
    location_scope: str | None = None,
) -> dict[str, Any]:
    return await asyncio.to_thread(_run_pull, ids, keyword_filter, location_filter, breadth, location_scope)


@router.post("/search/ats-boards/add")
def search_ats_board_add(
    url: str = Form(default=""),
    company: str = Form(default=""),
    ats_type: str = Form(default=""),
    board_slug: str = Form(default=""),
) -> RedirectResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        res = add_ats_board(
            conn, company=company, url=url, ats_type=ats_type, board_slug=board_slug, tags="manual"
        )
    return _redirect_ats(str(res["message"]))


@router.post("/search/ats-boards/{board_id}/toggle")
def search_ats_board_toggle(board_id: int) -> RedirectResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        res = set_board_enabled(conn, board_id)
    return _redirect_ats(str(res["message"]))


@router.post("/search/ats-boards/{board_id}/delete")
def search_ats_board_delete(board_id: int) -> RedirectResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        res = delete_ats_board(conn, board_id)
    return _redirect_ats(str(res["message"]))


@router.get("/search/ats-boards/pull")
def search_ats_boards_pull_get() -> RedirectResponse:
    return RedirectResponse("/search#ats-boards", status_code=303)


@router.post("/search/ats-boards/pull", response_class=HTMLResponse)
async def search_ats_boards_pull(request: Request) -> HTMLResponse:
    form = await request.form()
    data: dict[str, Any] = {k: str(v) for k, v in form.items()}
    ids, kw, loc, breadth, scope = _pull_options(data)
    result = await _run_pull_async(ids, kw, loc, breadth, scope)
    return _search_page(request, ats_result=result)


@router.post("/search/ats-boards/{board_id}/pull", response_class=HTMLResponse)
async def search_ats_board_pull_one(request: Request, board_id: int) -> HTMLResponse:
    form = await request.form()
    data: dict[str, Any] = {k: str(v) for k, v in form.items()}
    data["board_id"] = str(board_id)
    ids, kw, loc, breadth, scope = _pull_options(data)
    result = await _run_pull_async([board_id], kw, loc, breadth, scope)
    return _search_page(request, ats_result=result)


@router.post("/search/ats-boards/import-csv", response_class=HTMLResponse)
async def search_ats_boards_import_csv(request: Request) -> HTMLResponse:
    settings = get_settings()
    text = await _csv_text_from_request(request)
    with db_session(settings.db_path) as conn:
        res = import_ats_boards_csv(conn, text, source_label="csv-import")
    return _search_page(request, ats_result={"import": res, "message": res["message"]})


@router.get("/api/ats-boards")
def api_ats_boards_list() -> JSONResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        boards = list_ats_boards(conn)
    return JSONResponse({"ok": True, "count": len(boards), "boards": boards})


@router.post("/api/ats-boards")
async def api_ats_boards_add(request: Request) -> JSONResponse:
    _check_ingest_auth(request)
    settings = get_settings()
    data = await _json_or_form(request)
    with db_session(settings.db_path) as conn:
        res = add_ats_board(
            conn,
            company=str(data.get("company") or data.get("name") or ""),
            url=str(data.get("url") or data.get("board_url") or ""),
            ats_type=str(data.get("ats_type") or data.get("ats") or ""),
            board_slug=str(data.get("board_slug") or data.get("slug") or ""),
            tags=str(data.get("tags") or "api"),
            notes=str(data.get("notes") or ""),
        )
    return JSONResponse(res, status_code=200 if res["ok"] else 400)


@router.post("/api/ats-boards/pull")
async def api_ats_boards_pull(request: Request) -> JSONResponse:
    """Pull one board (board_id) or all enabled boards. Optional breadth (focused, broad default, wide_open), location_scope, keyword_filter, location_filter, pull_all_roles."""
    _check_ingest_auth(request)
    data = await _json_or_form(request)
    ids, kw, loc, breadth, scope = _pull_options(data)
    return JSONResponse(await _run_pull_async(ids, kw, loc, breadth, scope))


@router.post("/api/ats-boards/import-csv")
async def api_ats_boards_import_csv(request: Request) -> JSONResponse:
    """Import a company careers directory CSV (multipart file, raw CSV body or JSON {csv: ...})."""
    _check_ingest_auth(request)
    settings = get_settings()
    text = await _csv_text_from_request(request)
    with db_session(settings.db_path) as conn:
        res = import_ats_boards_csv(conn, text, source_label="csv-import")
    return JSONResponse(res, status_code=200 if res["ok"] else 400)


# ==================== KANBAN ====================


@router.get("/kanban", response_class=HTMLResponse)
def kanban_page(
    request: Request,
    q: str = Query(default=""),
    min_fit: str = Query(default=""),
    hide_closed: str = Query(default=""),
    show_closed: str = Query(default=""),
    msg: str = Query(default=""),
) -> HTMLResponse:
    settings = get_settings()
    fit = _parse_int(min_fit) or 0
    hide = show_closed != "1" and hide_closed != "0"
    with db_read_session(settings.db_path) as conn:
        board = build_kanban(conn, q=q, min_fit=fit, hide_closed=hide)
        flags = action_flags_by_application(conn)
        for col in board.get("columns") or []:
            for card in col.get("cards") or []:
                if card.get("kind") == "application":
                    card["action_flag"] = flags.get(int(card["id"]), "")
    return templates.TemplateResponse(
        request,
        "kanban.html",
        _ctx(
            request,
            "kanban",
            board=board,
            stages=STAGES,
            q=q,
            min_fit=fit,
            hide_closed=hide,
            flash_msg=msg,
        ),
    )


def _do_move(kind: str, card_id: int, to_stage: str) -> dict[str, Any]:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        try:
            return move_card(conn, kind, card_id, to_stage)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/api/kanban/move")
async def api_kanban_move(request: Request) -> JSONResponse:
    try:
        body = json.loads((await request.body()).decode("utf-8") or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Expected a JSON object")
    card_id = _parse_int(str(body.get("id", "")))
    if card_id is None:
        raise HTTPException(status_code=400, detail="Missing card id")
    return JSONResponse(_do_move(str(body.get("kind", "")), card_id, str(body.get("to_stage", ""))))


@router.post("/kanban/move")
def kanban_move_form(
    kind: str = Form(...),
    id: int = Form(...),
    to_stage: str = Form(...),
) -> RedirectResponse:
    try:
        result = _do_move(kind, id, to_stage)
    except HTTPException as exc:
        return RedirectResponse(f"/kanban?msg={quote_plus(str(exc.detail))}", status_code=303)
    return RedirectResponse(f"/kanban?msg={quote_plus(str(result['message']))}", status_code=303)


# ==================== REPORTS ====================


def _weekly_files(week_ending: str) -> dict[str, Any]:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        return generate_weekly_report_files(conn, _parse_date(week_ending), settings)


@router.get("/reports", response_class=RedirectResponse)
def reports_index() -> RedirectResponse:
    return RedirectResponse("/reports/weekly", status_code=307)


@router.get("/reports/weekly", response_class=HTMLResponse)
def weekly_report_page(
    request: Request,
    week_ending: str = Query(default=""),
    msg: str = Query(default=""),
) -> HTMLResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        data = build_weekly_report_data(conn, _parse_date(week_ending))
    return templates.TemplateResponse(
        request,
        "reports_weekly.html",
        _ctx(
            request,
            "exports",
            data=data,
            markdown=weekly_report_markdown(data),
            pdf_note="",
            flash_msg=msg,
        ),
    )


@router.get("/reports/weekly/preview", response_class=HTMLResponse)
def weekly_report_preview(week_ending: str = Query(default="")) -> HTMLResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        data = build_weekly_report_data(conn, _parse_date(week_ending))
    return HTMLResponse(weekly_report_html(data))


@router.get("/reports/weekly.md")
def weekly_report_md(week_ending: str = Query(default="")) -> Response:
    res = _weekly_files(week_ending)
    data = res["data"]
    return Response(
        content=weekly_report_markdown(data).encode("utf-8"),
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="weekly-report-{data["start"]}-to-{data["end"]}.md"'
        },
    )


@router.get("/reports/weekly.pdf")
def weekly_report_pdf(week_ending: str = Query(default="")) -> Response:
    res = _weekly_files(week_ending)
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        row = conn.execute(
            "SELECT html_path, pdf_path FROM exports_log WHERE id = ?", (res["export_id"],)
        ).fetchone()
    if res["pdf_ok"] and row is not None and row["pdf_path"] and Path(str(row["pdf_path"])).exists():
        p = Path(str(row["pdf_path"]))
        return FileResponse(path=str(p), filename=p.name, media_type="application/pdf")
    # Graceful fallback: serve the print-ready A4 HTML if headless Chrome is unavailable
    if row is not None and row["html_path"] and Path(str(row["html_path"])).exists():
        return HTMLResponse(Path(str(row["html_path"])).read_text(encoding="utf-8"))
    raise HTTPException(status_code=500, detail="Weekly report could not be generated.")


@router.get("/reports/jobcentre.csv")
def jobcentre_csv_download(
    from_date: str = Query(default=""),
    to_date: str = Query(default=""),
) -> Response:
    settings = get_settings()
    start = _parse_date(from_date) or date.fromordinal(date.today().toordinal() - 7)
    end = _parse_date(to_date) or date.today()
    with db_session(settings.db_path) as conn:
        events = jobcentre_activity_log(conn, start.isoformat(), end.isoformat())
    return Response(
        content=jobcentre_activity_csv(events).encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="jobcentre-activity-{start.isoformat()}-to-{end.isoformat()}.csv"'
        },
    )


def register_jobcentre_v3(app: Any) -> None:
    """Replace the v2 Jobcentre export route with a date-range aware version (from_date/to_date aliases)."""
    app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", "") != "/exports/jobcentre"]

    @app.post("/exports/jobcentre")
    def create_jobcentre_export_v3(
        since_date: str = Form(default=""),
        until_date: str = Form(default=""),
        from_date: str = Form(default=""),
        to_date: str = Form(default=""),
    ) -> RedirectResponse:
        settings = get_settings()
        start = (from_date or since_date).strip()
        if _parse_date(start) is None:
            raise HTTPException(status_code=400, detail="A valid from date is required.")
        end = (to_date or until_date).strip() or date.today().isoformat()
        if _parse_date(end) is None:
            raise HTTPException(status_code=400, detail="Invalid to date.")
        with db_session(settings.db_path) as conn:
            res = generate_jobcentre_report(conn, since_date=start, until_date=end, settings=settings)
            extras = attach_jobcentre_extras(conn, int(res["export_id"]), start, end, settings)
        status = "PDF ready" if res["pdf_ok"] else res["pdf_message"]
        msg = (
            f"Jobcentre report generated for {start} to {end} ({res['summary']['applications_submitted']} applications, "
            f"{extras['activity_count']} activity log entries, CSV ready). {status}"
        )
        return RedirectResponse(f"/exports?msg={quote_plus(msg)}", status_code=303)


__all__ = ["compute_insights", "register_jobcentre_v3", "router"]
