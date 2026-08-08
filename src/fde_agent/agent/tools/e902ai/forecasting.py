"""E902AI Phase 3/4 tools — seasonality/promotion adjustment, review-by-
exception classification, the final HITL proposal (design doc §8.3), and
(Phase 4) single-line read/refine for the standalone e902ai-forecast-
refiner leaf agent — same shape as propguru_get_report_scores/
propguru_update_score's leaf-agent tool pair.

Same pattern as every other domain's tools in this codebase: plain HTTP
calls back into the platform's own REST API (never direct DB access) —
these run inside the LangGraph agent loop, itself inside the Celery
worker process, so this is the same self-call discipline
propguru_verifier.py/e902ai_verifier.py use from the graph-node side.
"""

from __future__ import annotations

import json
import os

import httpx
from langchain_core.tools import tool

_BASE_URL = os.getenv("API_BASE_URL", "http://localhost:8000")
_API_KEY = os.getenv("API_KEY", "dev-secret-key-change-in-prod")
_HEADERS = {"X-API-Key": _API_KEY, "Content-Type": "application/json"}


def _client() -> httpx.Client:
    return httpx.Client(base_url=_BASE_URL, headers=_HEADERS, timeout=30.0)


@tool
def e902ai_get_forecast_run_scope(forecast_run_id: str) -> str:
    """Fetch a forecast run's full scope: run metadata plus every forecast
    line (sku_code, location_code, period, statistical_baseline_units,
    ai_adjusted_units, confidence, adjustment_reasoning). Call this FIRST
    to see what exists and what might need a seasonal/promotional
    adjustment.

    Args:
        forecast_run_id: UUID of the forecast run
    """
    with _client() as c:
        r_run = c.get(f"/api/v1/e902ai/forecast-runs/{forecast_run_id}")
        if r_run.status_code != 200:
            return json.dumps({"error": f"forecast run not found: {r_run.text}"})
        run = r_run.json()

        r_lines = c.get(
            f"/api/v1/e902ai/forecast-runs/{forecast_run_id}/lines", params={"page_size": 500}
        )
        lines = r_lines.json().get("items", []) if r_lines.status_code == 200 else []

    return json.dumps({"run": run, "lines": lines})


@tool
def e902ai_get_sales_history(client_company_id: str, sku_code: str, location_code: str = "") -> str:
    """Historical monthly sales for a SKU (optionally scoped to one
    location) — use this to judge seasonal patterns or to estimate a
    promotional lift by comparing promo_flag=true periods against
    promo_flag=false periods.

    Args:
        client_company_id: UUID of the client company
        sku_code: the SKU to look up
        location_code: optional — restrict to one location
    """
    params = {"client_company_id": client_company_id, "sku_code": sku_code, "limit": 200}
    if location_code:
        params["location_code"] = location_code
    with _client() as c:
        r = c.get("/api/v1/e902ai/sales-history", params=params)
        if r.status_code != 200:
            return json.dumps({"error": r.text})
        return json.dumps(r.json().get("items", []))


@tool
def e902ai_get_holiday_calendar(client_company_id: str) -> str:
    """Ops-managed holiday calendar for this company — each entry has a
    demand_impact_hint (surge/suppress/neutral) reflecting known
    prior-year experience for that date.

    Args:
        client_company_id: UUID of the client company
    """
    with _client() as c:
        r = c.get(
            "/api/v1/e902ai/holiday-calendar", params={"client_company_id": client_company_id}
        )
        if r.status_code != 200:
            return json.dumps({"error": r.text})
        return json.dumps(r.json().get("items", []))


@tool
def e902ai_get_promotion_calendar(client_company_id: str) -> str:
    """Planned/historical promotions for this company (SKU, date range,
    promo_type, discount_pct) — use to estimate a promotional lift for
    forecast periods that overlap an active promotion.

    Args:
        client_company_id: UUID of the client company
    """
    with _client() as c:
        r = c.get("/api/v1/e902ai/promotions", params={"client_company_id": client_company_id})
        if r.status_code != 200:
            return json.dumps({"error": r.text})
        return json.dumps(r.json().get("items", []))


@tool
def e902ai_save_forecast_adjustment(
    forecast_run_id: str,
    sku_code: str,
    location_code: str,
    period: str,
    adjustment_pct: float,
    reasoning: str,
) -> str:
    """Adjust a forecast line's working value by adjustment_pct percent,
    RELATIVE TO ITS CURRENT VALUE (the statistical baseline, or a prior
    adjustment already applied to this line this run) — e.g. 15.0 means
    +15%, -10.0 means -10%. Composable: if you and another analyst both
    adjust the same line, both adjustments stack rather than one
    overwriting the other. Always explain your reasoning.

    Args:
        forecast_run_id: UUID of the forecast run
        sku_code: the SKU this adjustment applies to
        location_code: the location this adjustment applies to
        period: the period this adjustment applies to, e.g. "2026-12"
        adjustment_pct: percent change relative to the current value (can be negative)
        reasoning: why you're making this adjustment
    """
    payload = {
        "sku_code": sku_code,
        "location_code": location_code,
        "period": period,
        "adjustment_pct": adjustment_pct,
        "reasoning": reasoning,
        "agent_name": "agent",
    }
    with _client() as c:
        r = c.patch(f"/api/v1/e902ai/forecast-runs/{forecast_run_id}/lines/adjust", json=payload)
        if r.status_code != 200:
            return json.dumps({"error": r.text})
        return json.dumps(r.json())


@tool
def e902ai_evaluate_review_thresholds(forecast_run_id: str) -> str:
    """Deterministically classifies every line in this run as auto-approved
    or needing human review (large deviation from baseline, low
    confidence, or an active promotion with no historical comp to base a
    lift estimate on). Call this ONCE, after all seasonal/promotional
    adjustments are done, before e902ai_propose_forecast_lines. Returns a
    summary of how many lines fall into each category.

    Args:
        forecast_run_id: UUID of the forecast run
    """
    with _client() as c:
        r = c.post(f"/api/v1/e902ai/forecast-runs/{forecast_run_id}/evaluate-and-finalize")
        if r.status_code != 200:
            return json.dumps({"error": r.text})
        data = r.json()
        return json.dumps(
            {
                "total_lines": data["total_lines"],
                "auto_approved_count": data["auto_approved_count"],
                "exception_count": data["exception_count"],
                "exceptions_by_reason": data["exceptions_by_reason"],
            }
        )


@tool
def e902ai_propose_forecast_lines(
    forecast_run_id: str,
    client_company_id: str,
    summary: str,
    reasoning: str = "",
) -> str:
    """Finalizes this forecast run for analyst review. If e902ai_evaluate_
    review_thresholds found any lines needing review, this creates ONE
    batched HITL proposal (visible at /approvals) covering all of them —
    approving it resolves the whole review session, not one line at a
    time. If zero lines need review, the run is marked approved
    immediately since nothing needs a human decision this cycle. Call this
    LAST, exactly once, after you're done adjusting and evaluating.

    Args:
        forecast_run_id: UUID of the forecast run
        client_company_id: UUID of the client company
        summary: one-line summary of what this run's AI pass did
        reasoning: fuller explanation of the seasonal/promotional adjustments made
    """
    with _client() as c:
        # Idempotent, deterministic — safe to call again even if
        # e902ai-exception-detector already ran it this turn (this
        # project's established "don't purely trust agent turn order"
        # discipline, e.g. design doc §30/§34/§50 for other domains).
        finalize_resp = c.post(
            f"/api/v1/e902ai/forecast-runs/{forecast_run_id}/evaluate-and-finalize"
        )
        if finalize_resp.status_code != 200:
            return json.dumps({"error": finalize_resp.text})
        finalize_data = finalize_resp.json()

        exception_count = finalize_data["exception_count"]
        if exception_count == 0:
            approve_resp = c.patch(f"/api/v1/e902ai/forecast-runs/{forecast_run_id}/approve")
            if approve_resp.status_code != 200:
                return json.dumps({"error": f"Failed to auto-approve run: {approve_resp.text}"})
            return json.dumps(
                {
                    "success": True,
                    "action_created": False,
                    "message": f"{summary} — 0 lines needed review, forecast run approved automatically.",
                }
            )

        exceptions = finalize_data["exceptions"]
        by_reason: dict[str, list[dict]] = {}
        for exc_line in exceptions:
            by_reason.setdefault(exc_line["exception_reason"], []).append(exc_line)

        display_data = [
            {"label": "Total lines", "value": str(finalize_data["total_lines"])},
            {"label": "Auto-approved", "value": str(finalize_data["auto_approved_count"])},
            {"label": "Needs review", "value": str(exception_count)},
        ]
        for reason, group in by_reason.items():
            sample = ", ".join(
                f"{e['sku_code']}/{e['location_code']}/{e['period']}" for e in group[:5]
            )
            more = f" (+{len(group) - 5} more)" if len(group) > 5 else ""
            display_data.append(
                {"label": reason, "value": f"{len(group)} line(s) — {sample}{more}"}
            )

        payload = {
            "agent_name": "e902ai-forecast-proposer",
            "title": f"Demand Forecast Review — {exception_count} line(s) need attention",
            "summary": summary,
            "reasoning": reasoning or summary,
            "confidence": "medium",
            "display_data": display_data,
            "tags": ["e902ai", "forecast_run"] + list(by_reason.keys()),
            "approval_action": {
                "method": "PATCH",
                "url": f"/api/v1/e902ai/forecast-runs/{forecast_run_id}/approve",
                "url_params": {},
                "body": {},
            },
            "rejection_action": {
                "method": "PATCH",
                "url": f"/api/v1/e902ai/forecast-runs/{forecast_run_id}/reject",
                "url_params": {},
                "body": {},
            },
        }
        resp = c.post("/api/v1/actions", json=payload)
        if resp.status_code not in (200, 201):
            return json.dumps({"error": f"Failed to create HITL action: {resp.text}"})
        action_data = resp.json()

        return json.dumps(
            {
                "success": True,
                "action_created": True,
                "action_id": action_data.get("id"),
                "forecast_run_id": forecast_run_id,
                "exception_count": exception_count,
                "message": f"{summary} — {exception_count} line(s) proposed for analyst review at /approvals",
            }
        )


@tool
def e902ai_get_forecast_line(
    forecast_run_id: str, sku_code: str, location_code: str, period: str
) -> str:
    """Fetch one forecast line's full current detail — statistical baseline,
    any existing AI adjustment, confidence, and why it was flagged for
    review (if it was). Call this FIRST, before refining, so your new value
    is grounded in the real current numbers, not guessed.

    Args:
        forecast_run_id: UUID of the forecast run
        sku_code: the SKU
        location_code: the location
        period: the period, e.g. "2026-12"
    """
    with _client() as c:
        r = c.get(
            f"/api/v1/e902ai/forecast-runs/{forecast_run_id}/lines/{sku_code}/{location_code}/{period}"
        )
        if r.status_code != 200:
            return json.dumps({"error": r.text})
        return json.dumps(r.json())


@tool
def e902ai_update_forecast_line(
    forecast_run_id: str,
    sku_code: str,
    location_code: str,
    period: str,
    new_final_units: float,
    reasoning: str,
) -> str:
    """Set this forecast line's final value to a specific analyst-directed
    number, resolving it out of the review queue. Use this after
    e902ai_get_forecast_line and after interpreting the planner's
    instruction into a CONCRETE number yourself (e.g. "increase by 20%"
    against a current value of 500 means new_final_units=600 — do the
    arithmetic before calling this, don't pass a percentage here).

    Args:
        forecast_run_id: UUID of the forecast run
        sku_code: the SKU
        location_code: the location
        period: the period, e.g. "2026-12"
        new_final_units: the concrete final unit count the planner wants (must be >= 0)
        reasoning: the planner's own stated rationale for this change
    """
    payload = {
        "sku_code": sku_code,
        "location_code": location_code,
        "period": period,
        "new_final_units": new_final_units,
        "reasoning": reasoning,
    }
    with _client() as c:
        r = c.patch(f"/api/v1/e902ai/forecast-runs/{forecast_run_id}/lines/refine", json=payload)
        if r.status_code != 200:
            return json.dumps({"error": r.text})
        return json.dumps(r.json())
