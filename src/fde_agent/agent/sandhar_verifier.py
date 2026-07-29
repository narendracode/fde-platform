"""Sandhar production-plan quality gate.

Phase 1 (only phase — no LLM-as-judge needed here) — Code Grader:
  Deterministic check that every requested shift ended the pipeline with an
  actual, reviewable plan: a plan header, at least one allocated plan-detail
  row, and a pending_review proposal in the HITL inbox.

Why this exists
----------------
The resource-allocator worker has to match operators to lines across every
shift/line/work-order combination in a single ReAct call. Under heavy fan-out
(3 shifts x 3 lines x ~20 WOs) the model can produce a plausible-looking text
summary ("Summary of Allocations and Alerts...") without actually calling
sandhar_allocate_line for any of it — the tool calls silently never happen,
the plan headers stay empty drafts, and nothing is ever proposed for review.
Nothing downstream catches this, so the pipeline reports "completed" even
though no plan exists. This grader closes that gap the same way
propguru_verifier.py closes it for the evaluation pipeline: check the actual
DB state, not the model's narration of it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import httpx

_log = logging.getLogger(__name__)


@dataclass
class GraderResult:
    passed: bool
    flags: list[str] = field(default_factory=list)
    feedback: str = ""
    missing_shifts: list[str] = field(default_factory=list)


def _http(base_url: str, api_key: str) -> httpx.Client:
    return httpx.Client(
        base_url=base_url.rstrip("/"),
        headers={"X-API-Key": api_key, "Content-Type": "application/json"},
        timeout=20.0,
    )


def extract_pipeline_ids(state: dict[str, Any]) -> dict[str, Any] | None:
    """Pull plan_date + ALL originally-requested shifts from the immutable pipeline context.

    Use this for a final, whole-plan check (e.g. after sandhar-plan-generator) — it
    reflects everything the user asked to generate, not just the most recent call.
    """
    ctx = state.get("pipeline_context") or {}
    plan_date = ctx.get("plan_date")
    if not plan_date:
        return None
    shifts_raw = ctx.get("shifts") or "A,B,C"
    shifts = [s.strip() for s in str(shifts_raw).split(",") if s.strip()]
    return {"plan_date": plan_date, "shifts": shifts}


def extract_call_scope_ids(state: dict[str, Any]) -> dict[str, Any] | None:
    """Pull plan_date + the shift(s) the JUST-COMPLETED worker call was actually asked to handle.

    The supervisor is instructed to call sandhar-resource-allocator once per shift, so
    each call's `next_context["shifts"]` should name a single shift. Checking only that
    scope (rather than every shift in the whole plan) avoids flagging shifts B/C as
    "missing" while shift A is still the only one that has been attempted so far.
    Falls back to the full pipeline shift list if next_context didn't carry one (e.g. the
    supervisor ignored the one-shift-at-a-time instruction and passed them all at once —
    the check still works, it just covers everything that call was actually asked to do).
    """
    pipeline_ctx = state.get("pipeline_context") or {}
    plan_date = pipeline_ctx.get("plan_date")
    if not plan_date:
        return None
    next_ctx = state.get("next_context") or {}
    shifts_raw = (
        next_ctx.get("shift_code")
        or next_ctx.get("shifts")
        or pipeline_ctx.get("shifts")
        or "A,B,C"
    )
    shifts = [s.strip() for s in str(shifts_raw).split(",") if s.strip()]
    return {"plan_date": plan_date, "shifts": shifts}


def run_sandhar_code_grader(
    ids: dict[str, Any], base_url: str, api_key: str, require_proposed: bool = True
) -> GraderResult:
    """Check that every requested shift has a real (and, optionally, proposed) plan.

    `require_proposed` must be False when this runs right after
    sandhar-resource-allocator — proposing only happens later, in
    sandhar-plan-generator, so checking for it at that stage would always fail.
    Use the default (True) for the final, whole-pipeline check after
    sandhar-plan-generator, where a missing proposal is a genuine failure.

    On infrastructure errors (API down), fail open (passed=True) so the
    pipeline is never blocked by a transient issue — matches the propguru
    grader's fail-open policy.
    """
    plan_date = ids["plan_date"]
    shifts: list[str] = ids["shifts"]

    try:
        with _http(base_url, api_key) as c:
            resp = c.get("/api/v1/sandhar/plan", params={"date": plan_date})
            resp.raise_for_status()
            plans = resp.json()
    except Exception as exc:
        _log.warning("sandhar_verifier: could not fetch plans for %s: %s", plan_date, exc)
        return GraderResult(passed=True, flags=["GRADER_DATA_ERROR"])

    by_shift = {p["shift_code"]: p for p in plans}

    issues: list[str] = []
    missing_shifts: list[str] = []

    for shift in shifts:
        entry = by_shift.get(shift)
        if not entry:
            issues.append(f"MISSING_HEADER: shift {shift} has no plan header at all")
            missing_shifts.append(shift)
            continue

        try:
            with _http(base_url, api_key) as c:
                detail_resp = c.get(f"/api/v1/sandhar/plan/{entry['id']}")
                detail_resp.raise_for_status()
                detail = detail_resp.json()
        except Exception as exc:
            _log.warning("sandhar_verifier: could not fetch plan detail %s: %s", entry["id"], exc)
            continue  # don't fail the shift over a transient fetch error

        if not detail.get("details"):
            issues.append(
                f"NO_ALLOCATIONS: shift {shift} (header {entry['id']}) has zero allocated lines — "
                "sandhar_allocate_line was never called for this shift"
            )
            missing_shifts.append(shift)
            continue

        if require_proposed and not entry.get("action_id"):
            issues.append(
                f"NOT_PROPOSED: shift {shift} (header {entry['id']}) has allocations but was never "
                "submitted for review — sandhar_propose_plan_for_review was never called"
            )
            missing_shifts.append(shift)

    if not issues:
        _log.info("sandhar_verifier: PASS — plan_date %s shifts=%s", plan_date, shifts)
        return GraderResult(passed=True)

    flag_codes = [i.split(":")[0] for i in issues]
    _log.info("sandhar_verifier: FAIL — plan_date %s flags=%s", plan_date, flag_codes)
    return GraderResult(
        passed=False,
        flags=flag_codes,
        feedback=_build_feedback(issues, plan_date, missing_shifts),
        missing_shifts=sorted(set(missing_shifts)),
    )


def _build_feedback(issues: list[str], plan_date: str, missing_shifts: list[str]) -> str:
    lines = [
        "[Plan Verifier Feedback]",
        f"The production plan for {plan_date} is incomplete. Issues found:\n",
    ]
    for issue in issues:
        lines.append(f"  • {issue}")
    lines.append("")
    lines.append(
        f"Re-run the allocation workflow ONLY for shift(s): {', '.join(missing_shifts)}. "
        "Do not repeat shifts that already have allocations. For each shift, for each ranked "
        "work order: call sandhar_find_qualified_operators, then sandhar_calculate_planned_qty, "
        "then sandhar_save_plan_header, then sandhar_allocate_line — you must actually call "
        "sandhar_allocate_line for every line you assign, not just describe it in your final answer."
    )
    return "\n".join(lines)


def build_retry_instruction(
    ids: dict[str, Any], grader_result: GraderResult
) -> tuple[str, dict[str, Any]]:
    """Build a scoped (next_instruction, next_context) pair targeting only the failed shifts.

    Returned context deliberately narrows `shifts` to just the missing ones so the retry
    call has a much smaller fan-out than the original attempt (this is itself part of the
    fix — the original failure mode is driven by too much work crammed into one ReAct call).
    """
    missing = grader_result.missing_shifts or ids["shifts"]
    instruction = (
        f"RETRY — the previous attempt did not produce a valid allocation for shift(s) "
        f"{', '.join(missing)} of the {ids['plan_date']} plan. {grader_result.feedback}"
    )
    # NOTE: must use `shift_code`, not `shifts` — `shifts` is already present in the
    # supervisor's immutable pipeline_context and would silently be dropped as an
    # attempted override (see _worker_node_fn in supervisor_agent.py).
    context = {"shift_code": ",".join(missing)}
    return instruction, context


def create_escalation_alerts(
    ids: dict[str, Any], grader_result: GraderResult, base_url: str, api_key: str
) -> None:
    """Best-effort: surface a visible, critical alert for every shift that never got a plan.

    This is the final safety net — even if retries are exhausted, the planner must see
    *something* on /sandhar/plan rather than a silently empty review screen.
    """
    plan_date = ids["plan_date"]
    for shift in grader_result.missing_shifts or ids["shifts"]:
        try:
            with _http(base_url, api_key) as c:
                c.post(
                    "/api/v1/sandhar/alerts",
                    json={
                        "alert_type": "production_delay",
                        "alert_message": (
                            f"Plan generation failed for shift {shift} on {plan_date} after "
                            "automatic retries. No production plan was created — regenerate "
                            "manually or check attendance/work-order data for this shift."
                        ),
                        "severity": "critical",
                        "plan_date": plan_date,
                        "shift_code": shift,
                    },
                )
        except Exception as exc:
            _log.warning("sandhar_verifier: could not create escalation alert: %s", exc)
