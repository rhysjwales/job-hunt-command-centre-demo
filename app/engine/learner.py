"""Self-improving feedback analytics and proposal engine (explicit 1-click approval only)."""

from __future__ import annotations

import copy
import json
import re
import sqlite3
from dataclasses import asdict, dataclass
from typing import Any

from app.config import Settings, get_settings, load_scoring, save_yaml_file
from app.db import utc_now_iso
from app.engine.normalize import clean_generated_text


@dataclass
class BucketStats:
    bucket: str
    applications: int
    interviews: int
    offers: int
    rejected: int
    awaiting: int
    no_response: int
    interview_rate: float
    rejection_rate: float
    response_rate: float


@dataclass
class WeightProposal:
    proposal_key: str
    category: str  # role_family_weights | source_board_weights | keyword_weights | search_query
    target: str
    current_value: Any
    proposed_value: Any
    sample_size: int
    interview_rate: float
    rejection_rate: float
    reason: str


def _salary_band_for_row(row: sqlite3.Row) -> str:
    smin = row["salary_min"]
    smax = row["salary_max"]
    period = row["salary_period"] or "unknown"
    ref = smax if smax is not None else smin
    if ref is None:
        return "not_listed"
    if period == "day":
        return "contract_day"
    if period == "hour":
        return "contract_hourly"
    if ref >= 40000:
        return "40k_plus"
    if ref >= 30000:
        return "30k_to_40k"
    if ref >= 25000:
        return "25k_to_30k"
    return "under_25k"


def _work_mode_bucket(row: sqlite3.Row) -> str:
    wm = row["work_mode"] or "unknown"
    loc = (row["location_work_pattern"] or "").lower()
    if wm == "remote" or "remote" in loc:
        return "remote"
    if "bristol" in loc:
        return "bristol_hybrid" if wm != "onsite" else "bristol_onsite"
    if any(
        k in loc
        for k in (
            "cardiff",
            "riverdale",
            "wales",
            "pontypridd",
            "pencoed",
            "talbot green",
            "newport",
            "swansea",
        )
    ):
        return "south_wales_hybrid" if wm != "onsite" else "south_wales_onsite"
    if wm == "hybrid":
        return "other_hybrid"
    if wm == "onsite":
        return "other_onsite"
    return "unknown"


KEYWORD_CLUSTERS: dict[str, tuple[str, ...]] = {
    "sailpoint_iga": ("sailpoint", "identityiq", "identitynow", "identity governance", "iga"),
    "iam_access": (
        "iam",
        "identity and access",
        "identity access",
        "access governance",
        "privileged access",
        "pam",
        "identity consultant",
        "identity analyst",
        "identity engineer",
    ),
    "access_admin": (
        "access admin",
        "access administration",
        "user access",
        "active directory",
        "entra id",
        "rbac",
        "joiner",
    ),
    "cyber_security_gov": (
        "cyber security",
        "cybersecurity",
        "information security",
        "infosec",
        "security governance",
        "security auditor",
        "cyber audit",
        "cyber assurance",
        "information assurance",
        "grc",
    ),
    "ai_governance": (
        "ai governance",
        "ai auditor",
        "ai safety",
        "ai risk",
        "ai trainer",
        "applied ai",
        "artificial intelligence",
    ),
    "business_analyst": ("business analyst", "systems analyst", "functional analyst", "process analyst"),
    "app_support": (
        "application support",
        "2nd line",
        "second line",
        "service desk",
        "servicedesk",
        "it support",
        "support analyst",
        "support specialist",
        "support technician",
        "technical support",
        "product support",
    ),
    "project_pmo": (
        "project support",
        "project officer",
        "project administrator",
        "project coordinator",
        "pmo",
    ),
    "it_trainer_coach": ("it trainer", "technical trainer", "data analytics coach", "training"),
}

_CLUSTER_PATTERNS: dict[str, re.Pattern[str]] = {
    name: re.compile(
        r"\b(?:" + "|".join(re.escape(t) for t in terms) + r")\b",
        flags=re.I,
    )
    for name, terms in KEYWORD_CLUSTERS.items()
}


def _compute_bucket_stats(groups: dict[str, list[sqlite3.Row]]) -> list[BucketStats]:
    out: list[BucketStats] = []
    for name, rows in groups.items():
        n = len(rows)
        if n == 0:
            continue
        interviews = sum(1 for r in rows if r["outcome_category"] in ("interview", "in_progress", "offer"))
        offers = sum(1 for r in rows if r["outcome_category"] == "offer")
        rejected = sum(1 for r in rows if r["outcome_category"] == "rejected")
        awaiting = sum(1 for r in rows if r["outcome_category"] == "awaiting")
        no_resp = sum(1 for r in rows if r["outcome_category"] == "no_response")
        responded = interviews + rejected
        out.append(
            BucketStats(
                bucket=name,
                applications=n,
                interviews=interviews,
                offers=offers,
                rejected=rejected,
                awaiting=awaiting,
                no_response=no_resp,
                interview_rate=round(100.0 * interviews / n, 1),
                rejection_rate=round(100.0 * rejected / n, 1),
                response_rate=round(100.0 * responded / n, 1),
            )
        )
    out.sort(key=lambda b: (-b.interviews, -b.applications, b.bucket))
    return out


def compute_analytics(
    conn: sqlite3.Connection,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Compute conversion analytics across role family, source board, salary band, work mode, and keyword clusters."""
    rows = conn.execute("SELECT * FROM applications").fetchall()
    total = len(rows)

    outcome_counts: dict[str, int] = {}
    by_family: dict[str, list[sqlite3.Row]] = {}
    by_board: dict[str, list[sqlite3.Row]] = {}
    by_salary: dict[str, list[sqlite3.Row]] = {}
    by_work_mode: dict[str, list[sqlite3.Row]] = {}
    by_cluster: dict[str, list[sqlite3.Row]] = {k: [] for k in KEYWORD_CLUSTERS}

    for r in rows:
        cat = r["outcome_category"] or "awaiting"
        outcome_counts[cat] = outcome_counts.get(cat, 0) + 1
        by_family.setdefault(r["role_family"] or "other", []).append(r)
        by_board.setdefault(r["source_board"] or "other", []).append(r)
        by_salary.setdefault(_salary_band_for_row(r), []).append(r)
        by_work_mode.setdefault(_work_mode_bucket(r), []).append(r)

        role_text = str(r["role"] or "")
        for cname, pat in _CLUSTER_PATTERNS.items():
            if pat.search(role_text):
                by_cluster[cname].append(r)

    family_stats = _compute_bucket_stats(by_family)
    board_stats = _compute_bucket_stats(by_board)
    salary_stats = _compute_bucket_stats(by_salary)
    work_mode_stats = _compute_bucket_stats(by_work_mode)
    cluster_stats = _compute_bucket_stats({k: v for k, v in by_cluster.items() if v})

    total_interviews = sum(1 for r in rows if r["outcome_category"] in ("interview", "in_progress", "offer"))
    total_rejected = outcome_counts.get("rejected", 0)
    overall_interview_rate = round(100.0 * total_interviews / total, 1) if total else 0.0
    overall_rejection_rate = round(100.0 * total_rejected / total, 1) if total else 0.0
    overall_response_rate = round(100.0 * (total_interviews + total_rejected) / total, 1) if total else 0.0

    proposals = generate_weight_proposals(
        conn=conn,
        total_apps=total,
        total_interviews=total_interviews,
        family_stats=family_stats,
        board_stats=board_stats,
        cluster_stats=cluster_stats,
        settings=settings,
    )

    audit_rows = conn.execute("SELECT * FROM learning_audit ORDER BY id DESC LIMIT 25").fetchall()

    return {
        "total_applications": total,
        "outcome_counts": outcome_counts,
        "overall_interview_rate": overall_interview_rate,
        "overall_rejection_rate": overall_rejection_rate,
        "overall_response_rate": overall_response_rate,
        "by_role_family": [asdict(b) for b in family_stats],
        "by_source_board": [asdict(b) for b in board_stats],
        "by_salary_band": [asdict(b) for b in salary_stats],
        "by_work_mode": [asdict(b) for b in work_mode_stats],
        "by_keyword_cluster": [asdict(b) for b in cluster_stats],
        "proposals": [asdict(p) for p in proposals],
        "audit_log": [dict(a) for a in audit_rows],
    }


def _smoothed_rate(successes: int, trials: int, prior_rate: float, prior_strength: float = 5.0) -> float:
    return (successes + prior_strength * prior_rate) / (trials + prior_strength)


def generate_weight_proposals(
    conn: sqlite3.Connection,
    total_apps: int,
    total_interviews: int,
    family_stats: list[BucketStats],
    board_stats: list[BucketStats],
    cluster_stats: list[BucketStats],
    settings: Settings | None = None,
    min_sample: int = 15,
) -> list[WeightProposal]:
    """Generate smoothed scoring weight and search query proposals. Never auto-applied."""
    if total_apps < min_sample:
        return []

    cfg = load_scoring(settings)
    prior_interview = total_interviews / max(total_apps, 1)

    # Filter out proposals already applied or dismissed. Matching is by stable target
    # (category + target), not the exact key: weight proposal keys embed the current
    # value, so after applying, the next step (e.g. 24 -> 27 becomes 27 -> 30) would
    # otherwise reappear straight away.
    handled = {
        proposal_target_id(str(r["proposal_key"]))
        for r in conn.execute("SELECT proposal_key FROM learning_audit").fetchall()
    }

    proposals: list[WeightProposal] = []

    # 1. Role family weight proposals
    fam_weights: dict[str, int] = cfg.get("role_family_weights", {})
    for st in family_stats:
        if st.applications < min_sample or st.bucket not in fam_weights:
            continue
        cur = int(fam_weights[st.bucket])
        smoothed = _smoothed_rate(st.interviews, st.applications, prior_interview)
        if st.interviews >= 1 and smoothed > prior_interview * 1.25:
            proposed = min(30, cur + 3)
            if proposed != cur:
                pkey = f"role_family:{st.bucket}:{cur}->{proposed}"
                if proposal_target_id(pkey) not in handled:
                    proposals.append(
                        WeightProposal(
                            proposal_key=pkey,
                            category="role_family_weights",
                            target=st.bucket,
                            current_value=cur,
                            proposed_value=proposed,
                            sample_size=st.applications,
                            interview_rate=st.interview_rate,
                            rejection_rate=st.rejection_rate,
                            reason=clean_generated_text(
                                f"{st.bucket.replace('_', ' ').title()} roles led to interviews in {st.interviews} of {st.applications} applications ({st.interview_rate}%), which is higher than your overall rate. Consider raising this score weight from {cur} to {proposed}."
                            ),
                        )
                    )
        elif (
            st.interviews == 0
            and st.applications >= 5
            and (st.rejection_rate >= 20.0 or (st.rejected + st.no_response) >= 4)
        ):
            proposed = max(-10, cur - 3)
            if proposed != cur:
                pkey = f"role_family:{st.bucket}:{cur}->{proposed}"
                if proposal_target_id(pkey) not in handled:
                    proposals.append(
                        WeightProposal(
                            proposal_key=pkey,
                            category="role_family_weights",
                            target=st.bucket,
                            current_value=cur,
                            proposed_value=proposed,
                            sample_size=st.applications,
                            interview_rate=st.interview_rate,
                            rejection_rate=st.rejection_rate,
                            reason=clean_generated_text(
                                f"{st.bucket.replace('_', ' ').title()} roles have no interviews across {st.applications} applications ({st.rejection_rate}% rejected, {st.no_response} with no response). Consider lowering this score weight from {cur} to {proposed}."
                            ),
                        )
                    )

    # 2. Source board weight proposals
    board_weights: dict[str, int] = cfg.get("source_board_weights", {})
    for st in board_stats:
        if st.applications < min_sample:
            continue
        cur = int(board_weights.get(st.bucket, 0))
        smoothed = _smoothed_rate(st.interviews, st.applications, prior_interview)
        if st.interviews >= 1 and smoothed > prior_interview * 1.3:
            proposed = min(6, cur + 2)
            if proposed != cur:
                pkey = f"source_board:{st.bucket}:{cur}->{proposed}"
                if proposal_target_id(pkey) not in handled:
                    proposals.append(
                        WeightProposal(
                            proposal_key=pkey,
                            category="source_board_weights",
                            target=st.bucket,
                            current_value=cur,
                            proposed_value=proposed,
                            sample_size=st.applications,
                            interview_rate=st.interview_rate,
                            rejection_rate=st.rejection_rate,
                            reason=clean_generated_text(
                                f"{st.bucket.replace('_', ' ').title()} produced interviews in {st.interviews} of {st.applications} applications ({st.interview_rate}%). Consider raising this board weight from {cur} to {proposed}."
                            ),
                        )
                    )
        elif (
            st.interviews == 0
            and st.applications >= 6
            and (st.rejection_rate >= 20.0 or (st.rejected + st.no_response) >= 4)
        ):
            proposed = max(-4, cur - 2)
            if proposed != cur:
                pkey = f"source_board:{st.bucket}:{cur}->{proposed}"
                if proposal_target_id(pkey) not in handled:
                    proposals.append(
                        WeightProposal(
                            proposal_key=pkey,
                            category="source_board_weights",
                            target=st.bucket,
                            current_value=cur,
                            proposed_value=proposed,
                            sample_size=st.applications,
                            interview_rate=st.interview_rate,
                            rejection_rate=st.rejection_rate,
                            reason=clean_generated_text(
                                f"{st.bucket.replace('_', ' ').title()} has no interviews across {st.applications} applications ({st.rejection_rate}% rejected, {st.no_response} with no response). Consider lowering this board weight from {cur} to {proposed}."
                            ),
                        )
                    )

    # 3. Search query boost / deprioritise proposals from keyword clusters
    boosted = set(cfg.get("boosted_queries", []))
    deprioritised = set(cfg.get("deprioritised_queries", []))
    for st in cluster_stats:
        if st.applications < min_sample:
            continue
        query_name = st.bucket.replace("_", " ")
        smoothed = _smoothed_rate(st.interviews, st.applications, prior_interview)
        if st.interviews >= 2 and smoothed > prior_interview * 1.2 and query_name not in boosted:
            pkey = f"boost_query:{st.bucket}"
            if proposal_target_id(pkey) not in handled:
                proposals.append(
                    WeightProposal(
                        proposal_key=pkey,
                        category="boosted_queries",
                        target=query_name,
                        current_value="standard",
                        proposed_value="boosted",
                        sample_size=st.applications,
                        interview_rate=st.interview_rate,
                        rejection_rate=st.rejection_rate,
                        reason=clean_generated_text(
                            f"Searches about {query_name} led to interviews in {st.interviews} of {st.applications} applications ({st.interview_rate}%). Consider boosting this search."
                        ),
                    )
                )
        elif (
            st.interviews == 0
            and st.applications >= 6
            and (st.rejection_rate >= 20.0 or (st.rejected + st.no_response) >= 4)
            and query_name not in deprioritised
        ):
            pkey = f"deprioritise_query:{st.bucket}"
            if proposal_target_id(pkey) not in handled:
                proposals.append(
                    WeightProposal(
                        proposal_key=pkey,
                        category="deprioritised_queries",
                        target=query_name,
                        current_value="standard",
                        proposed_value="deprioritised",
                        sample_size=st.applications,
                        interview_rate=st.interview_rate,
                        rejection_rate=st.rejection_rate,
                        reason=clean_generated_text(
                            f"Searches about {query_name} have no interviews and {st.rejection_rate}% rejection ({st.no_response} with no response) across {st.applications} applications. Consider deprioritising this search."
                        ),
                    )
                )

    return proposals


def proposal_target_id(proposal_key: str) -> str:
    """Stable identity of a proposal's target, ignoring the current and proposed values."""
    parts = proposal_key.split(":")
    if len(parts) >= 2 and parts[0] in ("role_family", "source_board", "keyword"):
        return f"{parts[0]}:{parts[1]}"
    return proposal_key


def apply_or_dismiss_proposal(
    conn: sqlite3.Connection,
    proposal_key: str,
    action: str,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Explicitly apply or dismiss a learning proposal, writing to config/scoring.yaml and learning_audit."""
    s = settings or get_settings()
    analytics = compute_analytics(conn, settings=s)
    match = next((p for p in analytics["proposals"] if p["proposal_key"] == proposal_key), None)
    if match is None:
        return {"ok": False, "message": "Proposal not found or already resolved."}

    cfg = load_scoring(s)
    before = copy.deepcopy(cfg)
    after = copy.deepcopy(cfg)

    cat = match["category"]
    target = match["target"]
    proposed = match["proposed_value"]

    if action == "apply":
        if cat in ("role_family_weights", "source_board_weights", "keyword_weights"):
            after.setdefault(cat, {})[target] = int(proposed)
        elif cat == "boosted_queries":
            lst = list(after.get("boosted_queries", []))
            if target not in lst:
                lst.append(target)
            after["boosted_queries"] = lst
        elif cat == "deprioritised_queries":
            lst = list(after.get("deprioritised_queries", []))
            if target not in lst:
                lst.append(target)
            after["deprioritised_queries"] = lst
        save_yaml_file(s.scoring_path, after)

    summary = clean_generated_text(f"{cat}: {target} ({match['current_value']} -> {proposed})")
    conn.execute(
        """
        INSERT INTO learning_audit (
            created_at, proposal_key, proposal_summary, action, before_json, after_json, reason
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            utc_now_iso(),
            proposal_key,
            summary,
            action,
            json.dumps(before.get(cat, {})),
            json.dumps(after.get(cat, {})),
            match["reason"],
        ),
    )
    verb = "Applied and dismissed" if action == "apply" else "Dismissed"
    return {"ok": True, "message": f"{verb} 1 suggestion: {summary}", "proposal": match}


def apply_all_proposals(conn: sqlite3.Connection, settings: Settings | None = None) -> dict[str, Any]:
    """Apply every pending scoring proposal (explicit click only), then dismiss each one."""
    s = settings or get_settings()
    pending = list(compute_analytics(conn, settings=s)["proposals"])
    applied: list[str] = []
    for p in pending:
        res = apply_or_dismiss_proposal(conn, proposal_key=str(p["proposal_key"]), action="apply", settings=s)
        if res.get("ok"):
            applied.append(str(p["proposal_key"]))
    n = len(applied)
    if n == 0:
        msg = "No pending suggestions to apply."
    else:
        msg = f"Applied and dismissed {n} suggestion{'s' if n != 1 else ''}."
    return {"ok": True, "applied": n, "proposal_keys": applied, "message": msg}
