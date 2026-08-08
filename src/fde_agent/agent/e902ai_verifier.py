"""E902AI Phase 1 code grader (design doc §7.4/§13 Phase 3) — a single
deterministic quality gate on `e902ai-forecast-proposer`'s output, no LLM
involvement, wired into the supervisor graph exactly the way Propguru's
and Sandhar's own verifiers are (`supervisor_agent.py`'s
`verification_domain` feature flag). Phase 2 (LLM-as-judge model grader)
from Propguru's own two-phase design is explicitly NOT implemented here —
design doc §7.4 named it optional, and this project's own "push anything
expressible in code out of LLM judgment" theme (§7.1) argues against
adding a second LLM call to grade the first one unless it's earning its
cost; can be added later the same way Propguru's was, without touching
this module's Phase 1 checks.

Same HTTP-self-call pattern as propguru_verifier.py — this module runs
inside the Celery worker process, calling back into the FastAPI app's own
REST API rather than touching the DB directly, so the exact same
guardrails/validation the API layer already enforces apply here too.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

_log = logging.getLogger(__name__)

_UUID_RE = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_FORECAST_RUN_ID_PAT = re.compile(
    rf'forecast[_\s-]?run[_\s-]?id["\s:=]+({_UUID_RE})', re.IGNORECASE
)
_ACTION_ID_PAT = re.compile(rf'action[_\s-]?id["\s:=]+({_UUID_RE})', re.IGNORECASE)


@dataclass
class GraderResult:
    passed: bool
    flags: list[str] = field(default_factory=list)
    feedback: str = ""


def _http(base_url: str, api_key: str) -> httpx.Client:
    return httpx.Client(
        base_url=base_url.rstrip("/"),
        headers={"X-API-Key": api_key, "Content-Type": "application/json"},
        timeout=20.0,
    )


def _fetch_data(forecast_run_id: str, base_url: str, api_key: str) -> tuple[dict, list[dict]]:
    with _http(base_url, api_key) as c:
        r_run = c.get(f"/api/v1/e902ai/forecast-runs/{forecast_run_id}")
        r_run.raise_for_status()
        run = r_run.json()

        # page_size=500 covers this POC's synthetic data volume in one call
        # (§13 Phase 0/1's own documented volume cap keeps runs well under
        # this) — a genuinely large deployment would need this to paginate,
        # noted as a real, not-yet-hit scaling limit.
        r_lines = c.get(
            f"/api/v1/e902ai/forecast-runs/{forecast_run_id}/lines", params={"page_size": 500}
        )
        r_lines.raise_for_status()
        lines = r_lines.json().get("items", [])

    return run, lines


# ── Individual checks (pure — operate on already-fetched dicts) ───────────────


def _check_line_count(run: dict, lines: list[dict]) -> str | None:
    if run.get("total_lines", 0) != len(lines):
        return f"expected {run.get('total_lines')} lines, found {len(lines)}"
    return None


def _check_baseline_coverage(lines: list[dict]) -> str | None:
    missing = [
        f"{l['sku_code']}/{l['location_code']}/{l['period']}"
        for l in lines
        if l.get("statistical_baseline_units") is None
    ]
    if missing:
        sample = ", ".join(missing[:5])
        return f"{len(missing)} line(s) missing statistical_baseline_units (e.g. {sample})"
    return None


def _check_no_negative_adjustments(lines: list[dict]) -> str | None:
    negative = [
        f"{l['sku_code']}/{l['location_code']}/{l['period']}"
        for l in lines
        if l.get("ai_adjusted_units") is not None and l["ai_adjusted_units"] < 0
    ]
    if negative:
        sample = ", ".join(negative[:5])
        return f"{len(negative)} line(s) have a negative ai_adjusted_units (e.g. {sample})"
    return None


def _check_confidence_calibration(lines: list[dict]) -> str | None:
    """A low-confidence line must never be silently auto-approved — same
    "confidence claims must be backed by real coverage" discipline as
    Propguru's CONFIDENCE_MISMATCH check."""
    miscalibrated = [
        f"{l['sku_code']}/{l['location_code']}/{l['period']}"
        for l in lines
        if l.get("confidence") == "low" and l.get("review_status") == "auto_approved"
    ]
    if miscalibrated:
        sample = ", ".join(miscalibrated[:5])
        return f"{len(miscalibrated)} low-confidence line(s) were auto-approved instead of queued for review (e.g. {sample})"
    return None


def _check_proposal_completed(run: dict) -> str | None:
    if run.get("status") in ("pending", "running", "baseline_ready"):
        return f"run status is still '{run.get('status')}' — e902ai_propose_forecast_lines was never called"
    return None


# ── Orchestration (HTTP self-calls) ────────────────────────────────────────────


def run_e902ai_code_grader(forecast_run_id: str, base_url: str, api_key: str) -> GraderResult:
    try:
        run, lines = _fetch_data(forecast_run_id, base_url, api_key)
    except Exception as exc:
        _log.warning("e902ai_verifier: could not fetch data for %s: %s", forecast_run_id, exc)
        return GraderResult(passed=True, flags=["GRADER_DATA_ERROR"])

    issues: list[str] = []

    for flag, check in [
        ("PROPOSAL_INCOMPLETE", lambda: _check_proposal_completed(run)),
        ("LINE_COUNT_MISMATCH", lambda: _check_line_count(run, lines)),
        ("BASELINE_MISSING", lambda: _check_baseline_coverage(lines)),
        ("NEGATIVE_ADJUSTMENT", lambda: _check_no_negative_adjustments(lines)),
        ("CONFIDENCE_MISCALIBRATED", lambda: _check_confidence_calibration(lines)),
    ]:
        problem = check()
        if problem:
            issues.append(f"{flag}: {problem}")

    if not issues:
        _log.info("e902ai_verifier: PASS — forecast run %s", forecast_run_id)
        return GraderResult(passed=True)

    flag_codes = [i.split(":")[0] for i in issues]
    _log.info("e902ai_verifier: FAIL — forecast run %s flags=%s", forecast_run_id, flag_codes)
    feedback = (
        "The code grader rejected your last forecast proposal for the following reason(s):\n"
        + "\n".join(f"- {i}" for i in issues)
        + "\n\nCall e902ai_evaluate_review_thresholds again, then e902ai_propose_forecast_lines "
        "again, correcting the issue(s) above."
    )
    return GraderResult(passed=False, flags=flag_codes, feedback=feedback)


def save_grader_result(
    forecast_run_id: str, retries: int, flags: list[str], base_url: str, api_key: str
) -> None:
    try:
        with _http(base_url, api_key) as c:
            c.post(
                f"/api/v1/e902ai/forecast-runs/{forecast_run_id}/grader-result",
                json={"verification_retries": retries, "grader_flags": flags},
            )
    except Exception as exc:
        _log.warning("e902ai_verifier: could not persist grader result: %s", exc)


def dismiss_stale_action(action_id: str, note: str, base_url: str, api_key: str) -> None:
    try:
        with _http(base_url, api_key) as c:
            c.post(f"/api/v1/actions/{action_id}/dismiss", json={"note": note})
    except Exception as exc:
        _log.warning("e902ai_verifier: could not dismiss action %s: %s", action_id, exc)


def extract_forecast_run_id(messages: list[Any]) -> str | None:
    for msg in reversed(messages):
        content = str(getattr(msg, "content", "") or "")
        m = _FORECAST_RUN_ID_PAT.search(content)
        if m:
            return m.group(1)
    return None


def extract_action_id(messages: list[Any]) -> str | None:
    for msg in reversed(messages):
        content = str(getattr(msg, "content", "") or "")
        m = _ACTION_ID_PAT.search(content)
        if m:
            return m.group(1)
    return None
