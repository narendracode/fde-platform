"""Propguru deal CRUD + stage transition endpoints."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from fde_agent.api.dependencies import verify_api_key
from fde_agent.api.routes.propguru.inventory import (
    evaluate_derive_agent_readiness,
    evaluate_inventory_readiness,
)
from fde_agent.api.routes.propguru.master import _parse_cp_id, get_or_create_cp_anchor
from fde_agent.config.settings import settings
from fde_agent.db.models import (
    Agent,
    AgentRun,
    PropguruChannelPartner,
    PropguruDeal,
    PropguruEvaluationCriteria,
    PropguruEvaluationReport,
    PropguruEvaluationScore,
    PropguruInventoryEnrichment,
    PropguruProperty,
)
from fde_agent.db.mysql_session import get_mysql_session
from fde_agent.db.session import get_session

router = APIRouter(prefix="/api/v1/propguru", tags=["propguru"])

VALID_STAGES = [
    "lead",
    "evaluation_pending",
    "evaluation_done",
    "agreement_signed",
    "listed",
    "sold",
    "lost",
]


# ── Serializers ────────────────────────────────────────────────────────────────


def _deal_out(
    d: PropguruDeal, prop: PropguruProperty | None = None, cp: PropguruChannelPartner | None = None
) -> dict[str, Any]:
    entry: dict = {
        "id": str(d.id),
        "deal_code": d.deal_code,
        "property_id": str(d.property_id) if d.property_id else None,
        "sourcing_cp_id": str(d.sourcing_cp_id) if d.sourcing_cp_id else None,
        "sourcing_cp_commission_pct": d.sourcing_cp_commission_pct,
        "stage": d.stage,
        "lead_source": d.lead_source,
        "notes": d.notes,
        "target_acquisition_price": d.target_acquisition_price,
        "final_sale_price": d.final_sale_price,
        "created_at": d.created_at.isoformat(),
        "updated_at": d.updated_at.isoformat(),
    }
    if prop:
        entry["property"] = {
            "property_code": prop.property_code,
            "locality": prop.locality,
            "city": prop.city,
            "property_type": prop.property_type,
            "bedrooms": prop.bedrooms,
            "carpet_area_sqft": prop.carpet_area_sqft,
            "built_up_area_sqft": prop.built_up_area_sqft,
            "bathrooms": prop.bathrooms,
            "floor_number": prop.floor_number,
            "total_floors": prop.total_floors,
            "building_age_years": prop.building_age_years,
            "facing": prop.facing,
            "address_line1": prop.address_line1,
            "pincode": prop.pincode,
            "latitude": prop.latitude,
            "longitude": prop.longitude,
            "geocode_precision": prop.geocode_precision,
            "builder": prop.builder,
            "source_inventory_id": prop.source_inventory_id,
        }
    if cp:
        entry["sourcing_cp"] = {
            "cp_code": cp.cp_code,
            "name": cp.name,
            "city": cp.city,
            "phone": cp.phone,
            "email": cp.email,
            "commission_pct": cp.commission_pct,
        }
    return entry


async def _enrich_deal(d: PropguruDeal, session: AsyncSession) -> dict[str, Any]:
    prop = None
    cp = None
    if d.property_id:
        prop = (
            await session.execute(
                select(PropguruProperty).where(PropguruProperty.id == d.property_id)
            )
        ).scalar_one_or_none()
    if d.sourcing_cp_id:
        cp = (
            await session.execute(
                select(PropguruChannelPartner).where(PropguruChannelPartner.id == d.sourcing_cp_id)
            )
        ).scalar_one_or_none()
    entry = _deal_out(d, prop, cp)

    # Lightweight report summary (2026-08-07) — so the Deals list can show
    # whether a deal has been prepared/evaluated without a separate page
    # visit. Most recent report regardless of status (draft/proposed/
    # approved/rejected) — the list just wants "is there something to look
    # at," the full report lives behind the Details link.
    report = (
        await session.execute(
            select(PropguruEvaluationReport)
            .where(PropguruEvaluationReport.deal_id == d.id)
            .order_by(desc(PropguruEvaluationReport.created_at))
            .limit(1)
        )
    ).scalar_one_or_none()
    if report:
        entry["report"] = {
            "id": str(report.id),
            "status": report.status,
            "base_price": report.base_price,
            "price_floor_x": report.price_floor_x,
            "price_ceiling_y": report.price_ceiling_y,
            "listing_price_z": report.listing_price_z,
            "confidence": report.confidence,
        }
    else:
        entry["report"] = None
    return entry


# ── Pydantic schemas ───────────────────────────────────────────────────────────


class CreateDeal(BaseModel):
    property_id: str
    sourcing_cp_id: str
    sourcing_cp_commission_pct: float | None = None
    stage: str = "lead"
    lead_source: str | None = "channel_partner"
    notes: str | None = None


class UpdateDealStage(BaseModel):
    stage: str
    notes: str | None = None


class TriggerEvaluationRequest(BaseModel):
    override_context: dict = {}


# ── List / Get ─────────────────────────────────────────────────────────────────


@router.get("/deals")
async def list_deals(
    stage: str | None = Query(None),
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    q = select(PropguruDeal).order_by(PropguruDeal.created_at.desc())
    if stage:
        q = q.where(PropguruDeal.stage == stage)
    rows = (await session.execute(q)).scalars().all()
    return [await _enrich_deal(d, session) for d in rows]


@router.get("/deals/{deal_id}")
async def get_deal(
    deal_id: str,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    try:
        uid = uuid.UUID(deal_id)
        deal = (
            await session.execute(select(PropguruDeal).where(PropguruDeal.id == uid))
        ).scalar_one_or_none()
    except ValueError:
        deal = (
            await session.execute(select(PropguruDeal).where(PropguruDeal.deal_code == deal_id))
        ).scalar_one_or_none()
    if not deal:
        raise HTTPException(status_code=404, detail=f"Deal '{deal_id}' not found")
    return await _enrich_deal(deal, session)


# ── Create ─────────────────────────────────────────────────────────────────────


@router.post("/deals", status_code=201)
async def create_deal(
    req: CreateDeal,
    session: AsyncSession = Depends(get_session),
    mysql_session: AsyncSession | None = Depends(get_mysql_session),
    _: str = Depends(verify_api_key),
):
    # Resolve property
    try:
        pid = uuid.UUID(req.property_id)
        prop = (
            await session.execute(select(PropguruProperty).where(PropguruProperty.id == pid))
        ).scalar_one_or_none()
    except ValueError:
        prop = (
            await session.execute(
                select(PropguruProperty).where(PropguruProperty.property_code == req.property_id)
            )
        ).scalar_one_or_none()
    if not prop:
        raise HTTPException(status_code=404, detail=f"Property '{req.property_id}' not found")

    # Resolve CP — first check for an existing local anchor (by Postgres UUID
    # or cp_code), then fall back to anchoring it live from MySQL (see
    # master.py's get_or_create_cp_anchor / the "live MySQL reads, no local
    # mirror" note there). This is the same anchor-on-first-reference pattern
    # create_deal_from_inventory uses for inventory-sourced deals.
    try:
        cpid = uuid.UUID(req.sourcing_cp_id)
        cp = (
            await session.execute(
                select(PropguruChannelPartner).where(PropguruChannelPartner.id == cpid)
            )
        ).scalar_one_or_none()
    except ValueError:
        cp = (
            await session.execute(
                select(PropguruChannelPartner).where(
                    PropguruChannelPartner.cp_code == req.sourcing_cp_id
                )
            )
        ).scalar_one_or_none()
        if not cp and mysql_session is not None:
            numeric_id = _parse_cp_id(req.sourcing_cp_id)
            if numeric_id is not None:
                cp = await get_or_create_cp_anchor(session, mysql_session, numeric_id)
    if not cp:
        raise HTTPException(
            status_code=404, detail=f"Channel Partner '{req.sourcing_cp_id}' not found"
        )

    if req.stage not in VALID_STAGES:
        raise HTTPException(
            status_code=400, detail=f"Invalid stage '{req.stage}'. Must be one of: {VALID_STAGES}"
        )

    # Auto-generate deal_code
    count_result = await session.execute(select(PropguruDeal))
    count = len(count_result.scalars().all())
    deal_code = f"DEAL-{count + 1:03d}"

    deal = PropguruDeal(
        deal_code=deal_code,
        property_id=prop.id,
        sourcing_cp_id=cp.id,
        sourcing_cp_commission_pct=req.sourcing_cp_commission_pct or cp.commission_pct,
        stage=req.stage,
        lead_source=req.lead_source,
        notes=req.notes,
    )
    session.add(deal)
    await session.commit()
    await session.refresh(deal)
    return await _enrich_deal(deal, session)


# ── Stage Transition ───────────────────────────────────────────────────────────


@router.patch("/deals/{deal_id}/stage")
async def update_deal_stage(
    deal_id: str,
    req: UpdateDealStage,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    try:
        uid = uuid.UUID(deal_id)
        deal = (
            await session.execute(select(PropguruDeal).where(PropguruDeal.id == uid))
        ).scalar_one_or_none()
    except ValueError:
        deal = (
            await session.execute(select(PropguruDeal).where(PropguruDeal.deal_code == deal_id))
        ).scalar_one_or_none()
    if not deal:
        raise HTTPException(status_code=404, detail=f"Deal '{deal_id}' not found")

    if req.stage not in VALID_STAGES:
        raise HTTPException(status_code=400, detail=f"Invalid stage '{req.stage}'")

    deal.stage = req.stage
    if req.notes:
        deal.notes = req.notes
    deal.updated_at = datetime.now(UTC)
    await session.commit()
    await session.refresh(deal)
    return await _enrich_deal(deal, session)


# ── Evaluation Trigger ─────────────────────────────────────────────────────────


@router.post("/deals/{deal_id}/evaluate")
async def trigger_evaluation(
    deal_id: str,
    req: TriggerEvaluationRequest,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Trigger the evaluation agent pipeline for a deal."""
    try:
        uid = uuid.UUID(deal_id)
        deal = (
            await session.execute(select(PropguruDeal).where(PropguruDeal.id == uid))
        ).scalar_one_or_none()
    except ValueError:
        deal = (
            await session.execute(select(PropguruDeal).where(PropguruDeal.deal_code == deal_id))
        ).scalar_one_or_none()
    if not deal:
        raise HTTPException(status_code=404, detail=f"Deal '{deal_id}' not found")

    if deal.stage not in ("lead", "evaluation_pending"):
        raise HTTPException(
            status_code=422,
            detail=f"Deal is in stage '{deal.stage}'. Only leads or evaluation_pending deals can be evaluated.",
        )

    # Mandatory gate (design doc §32) — enrichment + all 6 derive agents must
    # each have been attempted at least once before AI evaluation is allowed
    # to run, since evaluation is now criteria/BRE-driven: a criterion with no
    # real supporting data is excluded from price entirely rather than
    # defaulted, so an evaluation run before these steps would silently price
    # off very little real data. This ALWAYS hard-blocks now (superseding the
    # old strict_readiness-gated, warn-only Phase 10 behavior) — decision 1 of
    # design doc §32: mandatory means a hard gate on the manual "Evaluate"
    # button, not an auto-trigger inside it (keeps the cost/latency decoupling
    # from design doc §5.1.1 intact).
    readiness: dict[str, Any] | None = None
    prop_for_readiness = (
        await session.execute(
            select(PropguruProperty).where(PropguruProperty.id == deal.property_id)
        )
    ).scalar_one_or_none()

    missing_steps: list[str] = []

    # carpet_area_sqft — found live 2026-08-08: a property missing this made
    # pre_evaluate's base_price silently compute as 0 (market_rate × 0), so
    # the AI pipeline "completed" but produced a meaningless ₹0 X/Y/Z with a
    # misleadingly high confidence. Block here, before the (slow, costly) AI
    # pipeline even runs, rather than let calculate_price fail deep inside it.
    if prop_for_readiness and not prop_for_readiness.carpet_area_sqft:
        missing_steps.append(
            "property carpet_area_sqft (not set — base_price = market_rate × carpet_area_sqft "
            "would be ₹0; PATCH /properties/{property_id} with a real value first)"
        )

    # Enrichment — only checkable for deals created from a synced inventory
    # (Phase 3); manually-created deals have no inventory to check enrichment
    # against, so `readiness` stays None and this part of the gate is a no-op
    # for them (the 6 derive-agent check below still applies to every deal).
    if prop_for_readiness and prop_for_readiness.source_inventory_id:
        enrich_count, most_recent_scraped_at = (
            await session.execute(
                select(
                    func.count(PropguruInventoryEnrichment.id),
                    func.max(PropguruInventoryEnrichment.scraped_at),
                ).where(
                    PropguruInventoryEnrichment.inventory_id
                    == prop_for_readiness.source_inventory_id,
                    # found=True only (design doc §30) — a "searched, nothing
                    # there" attempt is real progress but must not count as
                    # readiness, or a re-run that finds nothing new would
                    # still misleadingly look "more ready" than before.
                    PropguruInventoryEnrichment.found == True,
                )
            )
        ).one()
        readiness = evaluate_inventory_readiness(enrich_count or 0, most_recent_scraped_at)
        if not readiness["ready"]:
            missing_steps.append(f"enrichment ({readiness['reason']})")

    # 6 derive agents — checked against the deal's existing draft report, if
    # any (deals created from inventory get a report automatically at
    # creation time as of 2026-08-07; a deal without one yet — e.g. a
    # manually-created deal — correctly means every derive agent is still
    # "never attempted").
    existing_report_for_gate = (
        await session.execute(
            select(PropguruEvaluationReport)
            .where(PropguruEvaluationReport.deal_id == deal.id)
            .where(PropguruEvaluationReport.status == "draft")
            .order_by(desc(PropguruEvaluationReport.created_at))
            .limit(1)
        )
    ).scalar_one_or_none()
    attempted_codes: set[str] = set()
    if existing_report_for_gate:
        attempted_codes = set(
            (
                await session.execute(
                    select(PropguruEvaluationCriteria.criterion_code)
                    .join(
                        PropguruEvaluationScore,
                        PropguruEvaluationScore.criterion_id == PropguruEvaluationCriteria.id,
                    )
                    .where(PropguruEvaluationScore.report_id == existing_report_for_gate.id)
                )
            )
            .scalars()
            .all()
        )
    derive_readiness = evaluate_derive_agent_readiness(attempted_codes)
    if not derive_readiness["ready"]:
        missing_steps.extend(derive_readiness["missing_agents"])

    if missing_steps:
        raise HTTPException(
            status_code=422,
            detail=(
                "Cannot run AI evaluation yet — every derive agent must be attempted at least "
                "once first (design doc §32), and the property needs a real carpet_area_sqft. "
                f"Missing: {', '.join(missing_steps)}. Use the ▶ Score / ▶ Enrich buttons on the "
                "Inventory/Evaluation pages first."
            ),
        )

    # Advance stage to evaluation_pending
    deal.stage = "evaluation_pending"
    deal.updated_at = datetime.now(UTC)

    # Lookup the supervisor agent
    agent_result = await session.execute(
        select(Agent).where(Agent.name == "propguru-evaluation-supervisor")
    )
    agent = agent_result.scalar_one_or_none()
    if not agent:
        raise HTTPException(
            status_code=404,
            detail="Agent 'propguru-evaluation-supervisor' not found. Seed it first via /api/v1/agents.",
        )
    if not agent.is_active:
        raise HTTPException(
            status_code=403,
            detail="Agent 'propguru-evaluation-supervisor' is not active. Activate it from the Agents dashboard.",
        )

    # Check no active run already exists for this deal
    in_progress = (
        await session.execute(
            select(AgentRun)
            .where(AgentRun.status.in_(["pending", "running"]))
            .where(AgentRun.input["extra_context"]["deal_id"].astext == str(deal.id))
            .limit(1)
        )
    ).scalar_one_or_none()
    if in_progress:
        raise HTTPException(
            status_code=409,
            detail=f"Evaluation already in progress for deal '{deal_id}'. Wait for it to complete.",
        )

    # Pre-evaluate: score all deterministic criteria and set base price before queuing
    pre_eval_url = f"{settings.api_base_url}/api/v1/propguru/deals/{deal.id}/pre-evaluate"
    headers = {"X-API-Key": settings.api_key, "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            pre_resp = await client.post(pre_eval_url, headers=headers)
        if pre_resp.status_code not in (200, 201):
            raise HTTPException(
                status_code=500,
                detail=f"Pre-evaluation failed: {pre_resp.text}",
            )
        pre_data = pre_resp.json()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Pre-evaluation error: {exc}") from exc

    extra_context = {
        "deal_id": str(deal.id),
        "deal_code": deal.deal_code,
        "report_id": pre_data["report_id"],
        "locality": pre_data.get("locality", ""),
        "city": pre_data.get("city", ""),
        "latitude": pre_data.get("latitude"),
        "longitude": pre_data.get("longitude"),
        "property_type": pre_data.get("property_type", ""),
        "property_summary": pre_data.get("property_summary", ""),
        "market_summary": pre_data.get("market_summary", {}),
    }

    run = AgentRun(
        agent_id=agent.id,
        status="pending",
        input={
            "message": f"Evaluate property deal {deal.deal_code}",
            "extra_context": extra_context,
        },
    )
    session.add(run)
    await session.commit()
    await session.refresh(run)

    try:
        from fde_agent.queue.tasks import run_agent_task

        run_agent_task.delay(
            run_id=str(run.id),
            agent_name="propguru-evaluation-supervisor",
            user_message=f"Evaluate property deal {deal.deal_code}",
            extra_context=extra_context,
        )
    except Exception:
        pass

    return {
        "run_id": str(run.id),
        "deal_id": str(deal.id),
        "deal_code": deal.deal_code,
        "report_id": pre_data["report_id"],
        "pre_scored_count": pre_data.get("pre_scored_count", 0),
        "status": "queued",
        "message": f"Evaluation pipeline started for {deal.deal_code} — {pre_data.get('pre_scored_count', 0)} criteria pre-scored",
        # Enrichment readiness (design doc §32/§10 Phase 10) — None if this
        # deal has no source inventory to check. Reaching this point at all
        # means the mandatory gate above already passed (enrichment ready,
        # all 6 derive agents attempted), so this is now informational only.
        "readiness": readiness,
    }
