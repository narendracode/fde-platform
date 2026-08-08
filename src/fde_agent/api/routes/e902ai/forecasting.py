"""E902AI forecast-run endpoints — Phase 2 (design doc §7.1/§13): a
deterministic statistical baseline only. No LLM/agent involvement yet —
that's Phase 3. Every forecast line is computed synchronously in this
request (fast, pure math, no reason to defer to Celery — same "no Celery
needed at this data scale" reasoning Propguru used for its own Phase 1
sync, before the pipeline ever got AI-heavy)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from fde_agent.agent.e902ai_forecast_baseline import future_periods, generate_forecast_lines
from fde_agent.agent.e902ai_review_thresholds import classify_forecast_lines
from fde_agent.api.dependencies import verify_api_key
from fde_agent.db.models import (
    Agent,
    AgentRun,
    E902aiClientCompany,
    E902aiForecastLine,
    E902aiForecastRun,
    E902aiIntegrationProduct,
    E902aiIntegrationPromotion,
    E902aiIntegrationSalesHistory,
)
from fde_agent.db.session import get_session

router = APIRouter(prefix="/api/v1/e902ai", tags=["e902ai"])

DEFAULT_HORIZON_PERIODS = 6
MIN_HORIZON_PERIODS = 1
MAX_HORIZON_PERIODS = 24
SUPERVISOR_AGENT_NAME = "e902ai-demand-forecast-supervisor"


def _parse_uuid(value: str, field_name: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError:
        raise HTTPException(422, f"{field_name} must be a UUID") from None


def _run_out(r: E902aiForecastRun) -> dict[str, Any]:
    return {
        "id": str(r.id),
        "client_company_id": str(r.client_company_id),
        "period_start": r.period_start,
        "period_end": r.period_end,
        "horizon_periods": r.horizon_periods,
        "status": r.status,
        "baseline_method": r.baseline_method,
        "triggered_by": r.triggered_by,
        "total_lines": r.total_lines,
        "auto_approved_lines": r.auto_approved_lines,
        "exception_lines": r.exception_lines,
        "grader_flags": r.grader_flags,
        "verification_retries": r.verification_retries,
        "error": r.error,
        "created_at": r.created_at.isoformat() if r.created_at else None,
        "completed_at": r.completed_at.isoformat() if r.completed_at else None,
    }


class CreateForecastRunRequest(BaseModel):
    client_company_id: str
    horizon_periods: int = DEFAULT_HORIZON_PERIODS


@router.post("/forecast-runs")
async def create_forecast_run(
    payload: CreateForecastRunRequest,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Creates a forecast run and immediately computes its statistical
    baseline (Phase 2 — see module docstring). Blocks with a clear 422 if
    no sales history has been synced yet, rather than silently emitting an
    all-zero forecast — the same "never silently run against missing
    data" discipline as every readiness gate elsewhere in this platform."""
    cid = _parse_uuid(payload.client_company_id, "client_company_id")
    if not (MIN_HORIZON_PERIODS <= payload.horizon_periods <= MAX_HORIZON_PERIODS):
        raise HTTPException(
            422, f"horizon_periods must be between {MIN_HORIZON_PERIODS} and {MAX_HORIZON_PERIODS}"
        )

    company = (
        await session.execute(select(E902aiClientCompany).where(E902aiClientCompany.id == cid))
    ).scalar_one_or_none()
    if not company:
        raise HTTPException(404, "Client company not found")

    # Aggregate rows only (customer_code == "") — the key-account breakout
    # rows are additional attribution detail on top, not additive units
    # (design doc §11); summing both would double-count real volume.
    sales_rows = (
        await session.execute(
            select(
                E902aiIntegrationSalesHistory.sku_code,
                E902aiIntegrationSalesHistory.location_code,
                E902aiIntegrationSalesHistory.period,
                E902aiIntegrationSalesHistory.units_sold,
            ).where(
                E902aiIntegrationSalesHistory.client_company_id == cid,
                E902aiIntegrationSalesHistory.customer_code == "",
            )
        )
    ).all()
    if not sales_rows:
        raise HTTPException(
            422, "No sales history synced for this company yet — sync ERP data first"
        )

    products = (
        await session.execute(
            select(E902aiIntegrationProduct.sku_code, E902aiIntegrationProduct.category).where(
                E902aiIntegrationProduct.client_company_id == cid
            )
        )
    ).all()
    product_categories = {sku: category for sku, category in products}

    target_periods = future_periods(payload.horizon_periods)

    run = E902aiForecastRun(
        client_company_id=cid,
        period_start=target_periods[0],
        period_end=target_periods[-1],
        horizon_periods=payload.horizon_periods,
        status="pending",
        triggered_by="manual",
        baseline_method="seasonal_naive_moving_average",
    )
    session.add(run)
    await session.flush()

    try:
        sales_dicts = [
            {"sku_code": r[0], "location_code": r[1], "period": r[2], "units_sold": r[3] or 0.0}
            for r in sales_rows
        ]
        lines = generate_forecast_lines(sales_dicts, product_categories, target_periods)

        for line in lines:
            session.add(
                E902aiForecastLine(
                    forecast_run_id=run.id,
                    client_company_id=cid,
                    sku_code=line["sku_code"],
                    location_code=line["location_code"],
                    period=line["period"],
                    statistical_baseline_units=line["statistical_baseline_units"],
                    final_units=line["statistical_baseline_units"],
                    confidence=line["confidence"],
                    adjustment_reasoning=line["adjustment_reasoning"],
                    review_status="auto_approved",
                    source="system",
                )
            )

        run.total_lines = len(lines)
        run.auto_approved_lines = len(lines)
        run.exception_lines = 0
        run.status = "baseline_ready"
        run.completed_at = datetime.now(UTC)
    except Exception as exc:
        run.status = "failed"
        run.error = str(exc)

    await session.commit()
    return _run_out(run)


@router.get("/forecast-runs")
async def list_forecast_runs(
    client_company_id: str = Query(...),
    session: AsyncSession = Depends(get_session),
):
    cid = _parse_uuid(client_company_id, "client_company_id")
    rows = (
        (
            await session.execute(
                select(E902aiForecastRun)
                .where(E902aiForecastRun.client_company_id == cid)
                .order_by(desc(E902aiForecastRun.created_at))
            )
        )
        .scalars()
        .all()
    )
    return {"items": [_run_out(r) for r in rows]}


@router.get("/forecast-runs/{forecast_run_id}")
async def get_forecast_run(forecast_run_id: str, session: AsyncSession = Depends(get_session)):
    rid = _parse_uuid(forecast_run_id, "forecast_run_id")
    run = (
        await session.execute(select(E902aiForecastRun).where(E902aiForecastRun.id == rid))
    ).scalar_one_or_none()
    if not run:
        raise HTTPException(404, "Forecast run not found")
    return _run_out(run)


_RESOLVED_REVIEW_STATUSES = ("approved", "rejected", "adjusted")


@router.get("/forecast-runs/{forecast_run_id}/lines")
async def list_forecast_lines(
    forecast_run_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=500),
    sku_code: str | None = Query(None),
    review_status: str | None = Query(
        None,
        description="Filter by exact review_status (pending_review|auto_approved|approved|"
        "rejected|adjusted), or the special value 'resolved' meaning "
        "approved|rejected|adjusted (any line a human has explicitly decided on).",
    ),
    ai_adjusted: bool | None = Query(
        None,
        description="If true, only lines where ai_adjusted_units is set — i.e. either the "
        "Phase 3 seasonality/promotion pipeline or an analyst's AI refinement actually moved "
        "the number away from the statistical baseline. Independent of review_status: an "
        "AI-adjusted line can be auto_approved, pending_review, approved, rejected, or adjusted.",
    ),
    session: AsyncSession = Depends(get_session),
):
    rid = _parse_uuid(forecast_run_id, "forecast_run_id")
    stmt = select(E902aiForecastLine).where(E902aiForecastLine.forecast_run_id == rid)
    if sku_code:
        stmt = stmt.where(E902aiForecastLine.sku_code == sku_code)
    if review_status == "resolved":
        stmt = stmt.where(E902aiForecastLine.review_status.in_(_RESOLVED_REVIEW_STATUSES))
    elif review_status:
        stmt = stmt.where(E902aiForecastLine.review_status == review_status)
    if ai_adjusted:
        stmt = stmt.where(E902aiForecastLine.ai_adjusted_units.isnot(None))

    total = (await session.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
    stmt = (
        stmt.order_by(
            E902aiForecastLine.sku_code, E902aiForecastLine.location_code, E902aiForecastLine.period
        )
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    rows = (await session.execute(stmt)).scalars().all()

    return {
        "items": [
            {
                "sku_code": line.sku_code,
                "location_code": line.location_code,
                "period": line.period,
                "statistical_baseline_units": line.statistical_baseline_units,
                "ai_adjusted_units": line.ai_adjusted_units,
                "final_units": line.final_units,
                "confidence": line.confidence,
                "adjustment_reasoning": line.adjustment_reasoning,
                "review_status": line.review_status,
                "exception_reason": line.exception_reason,
                "source": line.source,
            }
            for line in rows
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size if page_size else 1,
    }


# ── Phase 3: AI adjustment pipeline ────────────────────────────────────────────


@router.post("/forecast-runs/{forecast_run_id}/execute")
async def execute_forecast_run(
    forecast_run_id: str,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Queues the AI adjustment pipeline (design doc §7.2) for a
    baseline-ready forecast run — same AgentRun-creation + Celery-dispatch
    shape as Propguru's trigger_evaluation, reusing the platform's
    supervisor/HITL/verification-loop mechanism completely unchanged."""
    rid = _parse_uuid(forecast_run_id, "forecast_run_id")
    run = (
        await session.execute(select(E902aiForecastRun).where(E902aiForecastRun.id == rid))
    ).scalar_one_or_none()
    if not run:
        raise HTTPException(404, "Forecast run not found")
    if run.status not in ("baseline_ready", "failed"):
        raise HTTPException(
            409,
            f"Forecast run is '{run.status}' — only baseline_ready or failed runs can be (re-)executed",
        )

    agent = (
        await session.execute(select(Agent).where(Agent.name == SUPERVISOR_AGENT_NAME))
    ).scalar_one_or_none()
    if not agent:
        raise HTTPException(
            404,
            f"Agent '{SUPERVISOR_AGENT_NAME}' not found. Register it first via "
            "POST /api/v1/agents/register, then activate it.",
        )
    if not agent.is_active:
        raise HTTPException(
            403, f"Agent '{SUPERVISOR_AGENT_NAME}' is not active. Activate it first."
        )

    in_progress = (
        await session.execute(
            select(AgentRun)
            .where(AgentRun.status.in_(["pending", "running"]))
            .where(AgentRun.input["extra_context"]["forecast_run_id"].astext == str(run.id))
            .limit(1)
        )
    ).scalar_one_or_none()
    if in_progress:
        raise HTTPException(409, "AI pipeline already running for this forecast run.")

    extra_context = {
        "forecast_run_id": str(run.id),
        "client_company_id": str(run.client_company_id),
    }

    agent_run = AgentRun(
        agent_id=agent.id,
        status="pending",
        input={
            "message": f"Adjust and finalize demand forecast run {run.id}",
            "extra_context": extra_context,
        },
    )
    session.add(agent_run)
    run.status = "running"
    run.agent_run_id = agent_run.id
    run.error = None
    await session.commit()
    await session.refresh(agent_run)

    try:
        from fde_agent.queue.tasks import run_agent_task

        run_agent_task.delay(
            run_id=str(agent_run.id),
            agent_name=SUPERVISOR_AGENT_NAME,
            user_message=f"Adjust and finalize demand forecast run {run.id}",
            extra_context=extra_context,
        )
    except Exception:
        pass

    return {
        "forecast_run_id": str(run.id),
        "agent_run_id": str(agent_run.id),
        "status": "queued",
        "message": "AI adjustment pipeline started — poll GET /forecast-runs/{id} for status.",
    }


class AdjustLineRequest(BaseModel):
    sku_code: str
    location_code: str
    period: str
    adjustment_pct: float
    reasoning: str
    agent_name: str = "agent"


@router.patch("/forecast-runs/{forecast_run_id}/lines/adjust")
async def adjust_forecast_line(
    forecast_run_id: str,
    payload: AdjustLineRequest,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Composable adjustment — used by e902ai-seasonality-analyst and
    e902ai-promotion-impact-analyst. adjustment_pct is relative to the
    line's CURRENT working value (statistical_baseline_units, or a prior
    adjustment already applied this run), so two workers calling this on
    the same line stack rather than overwrite each other."""
    rid = _parse_uuid(forecast_run_id, "forecast_run_id")
    line = (
        await session.execute(
            select(E902aiForecastLine).where(
                E902aiForecastLine.forecast_run_id == rid,
                E902aiForecastLine.sku_code == payload.sku_code,
                E902aiForecastLine.location_code == payload.location_code,
                E902aiForecastLine.period == payload.period,
            )
        )
    ).scalar_one_or_none()
    if not line:
        raise HTTPException(
            404,
            f"No forecast line for {payload.sku_code}/{payload.location_code}/{payload.period} in this run",
        )

    current = (
        line.ai_adjusted_units
        if line.ai_adjusted_units is not None
        else line.statistical_baseline_units
    )
    current = current or 0.0
    new_value = max(0.0, round(current * (1 + payload.adjustment_pct / 100.0), 1))

    line.ai_adjusted_units = new_value
    line.final_units = new_value
    line.source = "agent"
    note = f"{payload.agent_name}: {payload.adjustment_pct:+.1f}% — {payload.reasoning}"
    line.adjustment_reasoning = (
        f"{line.adjustment_reasoning}\n{note}" if line.adjustment_reasoning else note
    )
    await session.commit()

    return {
        "sku_code": line.sku_code,
        "location_code": line.location_code,
        "period": line.period,
        "statistical_baseline_units": line.statistical_baseline_units,
        "ai_adjusted_units": line.ai_adjusted_units,
    }


@router.post("/forecast-runs/{forecast_run_id}/evaluate-and-finalize")
async def evaluate_and_finalize_forecast_run(
    forecast_run_id: str,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Deterministic review-by-exception classification (design doc §7.3) —
    zero LLM calls. Idempotent/safe to call more than once (e.g. once by
    e902ai-exception-detector, again by e902ai-forecast-proposer as a
    belt-and-suspenders re-check, matching this project's established
    "don't purely trust agent turn order" discipline)."""
    rid = _parse_uuid(forecast_run_id, "forecast_run_id")
    run = (
        await session.execute(select(E902aiForecastRun).where(E902aiForecastRun.id == rid))
    ).scalar_one_or_none()
    if not run:
        raise HTTPException(404, "Forecast run not found")

    lines = (
        (
            await session.execute(
                select(E902aiForecastLine).where(E902aiForecastLine.forecast_run_id == rid)
            )
        )
        .scalars()
        .all()
    )

    promotions = (
        (
            await session.execute(
                select(E902aiIntegrationPromotion).where(
                    E902aiIntegrationPromotion.client_company_id == run.client_company_id
                )
            )
        )
        .scalars()
        .all()
    )
    promotion_dicts = [
        {
            "sku_code": p.sku_code,
            "start_date": p.start_date.isoformat(),
            "end_date": p.end_date.isoformat(),
        }
        for p in promotions
        if p.sku_code
    ]

    sales_rows = (
        await session.execute(
            select(
                E902aiIntegrationSalesHistory.sku_code, E902aiIntegrationSalesHistory.promo_flag
            ).where(E902aiIntegrationSalesHistory.client_company_id == run.client_company_id)
        )
    ).all()
    sales_dicts = [{"sku_code": r[0], "promo_flag": r[1]} for r in sales_rows]

    line_dicts = [
        {
            "sku_code": line.sku_code,
            "location_code": line.location_code,
            "period": line.period,
            "statistical_baseline_units": line.statistical_baseline_units,
            "ai_adjusted_units": line.ai_adjusted_units,
            "final_units": line.final_units,
            "confidence": line.confidence,
        }
        for line in lines
    ]
    classified = classify_forecast_lines(line_dicts, promotion_dicts, sales_dicts)
    classified_by_key = {(c["sku_code"], c["location_code"], c["period"]): c for c in classified}

    exception_count = 0
    auto_approved_count = 0
    exceptions_by_reason: dict[str, int] = {}
    for line in lines:
        c = classified_by_key[(line.sku_code, line.location_code, line.period)]
        line.final_units = c["final_units"]
        line.review_status = c["review_status"]
        line.exception_reason = c["exception_reason"]
        if c["review_status"] == "pending_review":
            exception_count += 1
            exceptions_by_reason[c["exception_reason"]] = (
                exceptions_by_reason.get(c["exception_reason"], 0) + 1
            )
        else:
            auto_approved_count += 1

    run.exception_lines = exception_count
    run.auto_approved_lines = auto_approved_count
    # A real bug caught live (not just reasoned about): without this, a run
    # with real exceptions stayed status="running" forever even after
    # e902ai_propose_forecast_lines successfully created its AgentAction —
    # nothing else in this pipeline ever moved status off "running", so the
    # code grader's _check_proposal_completed correctly kept failing
    # (PROPOSAL_INCOMPLETE) every retry, up to escalation. The 0-exception
    # path already transitions to "approved" via the /approve endpoint the
    # tool calls directly; this is the equivalent transition for the
    # has-exceptions path, set here (not in the tool) so it's correct
    # regardless of whether an agent's own turn order calls this endpoint
    # once (exception-detector) or twice (also from forecast-proposer).
    if exception_count > 0 and run.status not in ("approved", "rejected"):
        run.status = "review"
    await session.commit()

    return {
        "forecast_run_id": str(run.id),
        "total_lines": len(lines),
        "auto_approved_count": auto_approved_count,
        "exception_count": exception_count,
        "exceptions_by_reason": exceptions_by_reason,
        "exceptions": [
            {
                "sku_code": line.sku_code,
                "location_code": line.location_code,
                "period": line.period,
                "statistical_baseline_units": line.statistical_baseline_units,
                "final_units": line.final_units,
                "confidence": line.confidence,
                "exception_reason": line.exception_reason,
            }
            for line in lines
            if line.review_status == "pending_review"
        ],
    }


class GraderResultRequest(BaseModel):
    verification_retries: int
    grader_flags: list[str] = []


@router.post("/forecast-runs/{forecast_run_id}/grader-result")
async def save_grader_result(
    forecast_run_id: str,
    payload: GraderResultRequest,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Persists the code grader's verdict (called by e902ai_verifier.py from
    the Celery worker process) — best-effort, never blocks the pipeline."""
    rid = _parse_uuid(forecast_run_id, "forecast_run_id")
    run = (
        await session.execute(select(E902aiForecastRun).where(E902aiForecastRun.id == rid))
    ).scalar_one_or_none()
    if not run:
        raise HTTPException(404, "Forecast run not found")
    run.verification_retries = payload.verification_retries
    run.grader_flags = payload.grader_flags
    await session.commit()
    return {"status": "saved"}


@router.patch("/forecast-runs/{forecast_run_id}/approve")
async def approve_forecast_run(
    forecast_run_id: str,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """The `approval_action` replayed by the platform's generic
    `POST /api/v1/actions/{id}/approve` (design doc §8.4 — approving the
    batched HITL proposal means "the review session for this run's
    exceptions is complete", not "approve one number"). Bulk-approves
    every pending_review line in the run."""
    rid = _parse_uuid(forecast_run_id, "forecast_run_id")
    run = (
        await session.execute(select(E902aiForecastRun).where(E902aiForecastRun.id == rid))
    ).scalar_one_or_none()
    if not run:
        raise HTTPException(404, "Forecast run not found")

    lines = (
        (
            await session.execute(
                select(E902aiForecastLine).where(
                    E902aiForecastLine.forecast_run_id == rid,
                    E902aiForecastLine.review_status == "pending_review",
                )
            )
        )
        .scalars()
        .all()
    )
    now = datetime.now(UTC)
    for line in lines:
        line.review_status = "approved"
        line.reviewed_at = now

    run.status = "approved"
    await session.commit()
    return {"forecast_run_id": str(run.id), "status": run.status, "lines_approved": len(lines)}


@router.patch("/forecast-runs/{forecast_run_id}/reject")
async def reject_forecast_run(
    forecast_run_id: str,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """The `rejection_action` replayed by the platform's generic
    `POST /api/v1/actions/{id}/reject`. A rejected run is a terminal,
    audit-preserved marker (lines are left exactly as the AI proposed them)
    — generate a fresh forecast run to try again, same "cheap to
    regenerate" reasoning as Propguru's own reject-vs-delete choices."""
    rid = _parse_uuid(forecast_run_id, "forecast_run_id")
    run = (
        await session.execute(select(E902aiForecastRun).where(E902aiForecastRun.id == rid))
    ).scalar_one_or_none()
    if not run:
        raise HTTPException(404, "Forecast run not found")
    run.status = "rejected"
    await session.commit()
    return {"forecast_run_id": str(run.id), "status": run.status}


# ── Phase 4: per-line review + AI-assisted refinement ──────────────────────────


def _line_out(line: E902aiForecastLine) -> dict[str, Any]:
    return {
        "sku_code": line.sku_code,
        "location_code": line.location_code,
        "period": line.period,
        "statistical_baseline_units": line.statistical_baseline_units,
        "ai_adjusted_units": line.ai_adjusted_units,
        "final_units": line.final_units,
        "confidence": line.confidence,
        "adjustment_reasoning": line.adjustment_reasoning,
        "review_status": line.review_status,
        "exception_reason": line.exception_reason,
        "source": line.source,
        "reviewed_at": line.reviewed_at.isoformat() if line.reviewed_at else None,
    }


async def _get_line(
    session: AsyncSession, rid, sku_code: str, location_code: str, period: str
) -> E902aiForecastLine | None:
    return (
        await session.execute(
            select(E902aiForecastLine).where(
                E902aiForecastLine.forecast_run_id == rid,
                E902aiForecastLine.sku_code == sku_code,
                E902aiForecastLine.location_code == location_code,
                E902aiForecastLine.period == period,
            )
        )
    ).scalar_one_or_none()


async def _maybe_complete_run(session: AsyncSession, run: E902aiForecastRun) -> None:
    """If a run is in "review" and every line has now been individually
    resolved (approved/rejected/adjusted — none still pending_review),
    auto-transition it to "approved". Without this, a planner who resolves
    every exception line one at a time via /e902ai/review (rather than
    clicking the one batched Approve at /approvals) would leave the run
    stuck showing "review" forever — design doc §13 Phase 4's whole point
    is giving planners this per-line path as a real alternative to the
    bulk action, not a second, incomplete one.

    Deliberately does NOT dismiss the batched AgentAction created by
    e902ai_propose_forecast_lines — a documented, accepted trade-off (see
    design doc §13 Phase 4 implementation notes): the action may look
    stale/redundant at /approvals after this fires, but approving it there
    afterward is a harmless idempotent no-op (zero lines still
    pending_review to touch), not a correctness bug.
    """
    if run.status != "review":
        return
    remaining = (
        (
            await session.execute(
                select(E902aiForecastLine.id).where(
                    E902aiForecastLine.forecast_run_id == run.id,
                    E902aiForecastLine.review_status == "pending_review",
                )
            )
        )
        .scalars()
        .all()
    )
    if not remaining:
        run.status = "approved"


@router.get("/forecast-runs/{forecast_run_id}/lines/{sku_code}/{location_code}/{period}")
async def get_forecast_line(
    forecast_run_id: str,
    sku_code: str,
    location_code: str,
    period: str,
    session: AsyncSession = Depends(get_session),
):
    rid = _parse_uuid(forecast_run_id, "forecast_run_id")
    line = await _get_line(session, rid, sku_code, location_code, period)
    if not line:
        raise HTTPException(
            404, f"No forecast line for {sku_code}/{location_code}/{period} in this run"
        )
    return _line_out(line)


class ResolveLineRequest(BaseModel):
    decision: str  # "approve" | "reject"


@router.patch("/forecast-runs/{forecast_run_id}/lines/{sku_code}/{location_code}/{period}/resolve")
async def resolve_forecast_line(
    forecast_run_id: str,
    sku_code: str,
    location_code: str,
    period: str,
    payload: ResolveLineRequest,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Per-line analyst decision on an exception (design doc §13 Phase 4) —
    the alternative to bulk-approving everything at /approvals. "approve"
    keeps the AI's number as-is (source/value untouched, only the review
    decision is now the analyst's); "reject" reverts to the deterministic
    Phase 2 baseline, discarding whatever AI adjustment was proposed."""
    if payload.decision not in ("approve", "reject"):
        raise HTTPException(422, "decision must be 'approve' or 'reject'")

    rid = _parse_uuid(forecast_run_id, "forecast_run_id")
    line = await _get_line(session, rid, sku_code, location_code, period)
    if not line:
        raise HTTPException(
            404, f"No forecast line for {sku_code}/{location_code}/{period} in this run"
        )

    now = datetime.now(UTC)
    if payload.decision == "approve":
        line.review_status = "approved"
    else:
        line.final_units = line.statistical_baseline_units
        line.ai_adjusted_units = None
        line.review_status = "rejected"
        line.source = "system"
    line.reviewed_at = now

    run = (
        await session.execute(select(E902aiForecastRun).where(E902aiForecastRun.id == rid))
    ).scalar_one_or_none()
    if run:
        await _maybe_complete_run(session, run)

    await session.commit()
    return _line_out(line)


class RefineLineRequest(BaseModel):
    sku_code: str
    location_code: str
    period: str
    new_final_units: float
    reasoning: str


@router.patch("/forecast-runs/{forecast_run_id}/lines/refine")
async def refine_forecast_line(
    forecast_run_id: str,
    payload: RefineLineRequest,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Analyst-sourced absolute override — called by the
    e902ai_update_forecast_line tool (e902ai-forecast-refiner leaf agent,
    design doc §8.1) after interpreting a planner's natural-language
    instruction into a concrete number. review_status="adjusted" is
    distinct from "approved" specifically so the audit trail shows this
    line's FINAL VALUE was analyst-directed, not just analyst-endorsed."""
    if payload.new_final_units < 0:
        raise HTTPException(422, "new_final_units must not be negative")

    rid = _parse_uuid(forecast_run_id, "forecast_run_id")
    line = await _get_line(session, rid, payload.sku_code, payload.location_code, payload.period)
    if not line:
        raise HTTPException(
            404,
            f"No forecast line for {payload.sku_code}/{payload.location_code}/{payload.period} in this run",
        )

    line.ai_adjusted_units = payload.new_final_units
    line.final_units = payload.new_final_units
    line.review_status = "adjusted"
    line.source = "analyst"
    line.reviewed_at = datetime.now(UTC)
    note = f"Analyst refinement: {payload.reasoning}"
    line.adjustment_reasoning = (
        f"{line.adjustment_reasoning}\n{note}" if line.adjustment_reasoning else note
    )

    run = (
        await session.execute(select(E902aiForecastRun).where(E902aiForecastRun.id == rid))
    ).scalar_one_or_none()
    if run:
        await _maybe_complete_run(session, run)

    await session.commit()
    return _line_out(line)
