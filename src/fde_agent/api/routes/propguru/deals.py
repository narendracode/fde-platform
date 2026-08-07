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
from fde_agent.api.routes.propguru.evaluation import calculate_price, pre_evaluate
from fde_agent.api.routes.propguru.inventory import (
    evaluate_derive_agent_readiness,
    evaluate_inventory_readiness,
)
from fde_agent.api.routes.propguru.master import _parse_cp_id, get_or_create_cp_anchor
from fde_agent.config.settings import settings
from fde_agent.db.models import (
    Agent,
    AgentAction,
    AgentRun,
    PropguruChannelPartner,
    PropguruDeal,
    PropguruEvaluationCriteria,
    PropguruEvaluationReport,
    PropguruEvaluationScore,
    PropguruInventoryEnrichment,
    PropguruMarketComp,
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


async def _check_evaluation_readiness(
    session: AsyncSession, deal: PropguruDeal
) -> tuple[list[str], dict[str, Any] | None, PropguruProperty | None]:
    """Shared mandatory gate (design doc §32, extended 2026-08-08) used by
    BOTH the AI-pipeline trigger and the deterministic price-finalization
    endpoint below — every requirement here applies identically to both,
    since both ultimately call the same calculate_price and would produce
    the identical bad-input class of bug otherwise. Returns
    (missing_steps, enrichment_readiness_or_None, property_or_None)."""
    readiness: dict[str, Any] | None = None
    prop = (
        await session.execute(
            select(PropguruProperty).where(PropguruProperty.id == deal.property_id)
        )
    ).scalar_one_or_none()

    missing_steps: list[str] = []

    # carpet_area_sqft — found live 2026-08-08: a property missing this made
    # pre_evaluate's base_price silently compute as 0 (market_rate × 0), so
    # the pipeline "completed" but produced a meaningless ₹0 X/Y/Z with a
    # misleadingly high confidence. Block here, before any pricing runs.
    if prop and not prop.carpet_area_sqft:
        missing_steps.append(
            "property carpet_area_sqft (not set — base_price = market_rate × carpet_area_sqft "
            "would be ₹0; PATCH /properties/{property_id} with a real value first)"
        )

    # Market rate — added 2026-08-08. base_price = market_rate_per_sqft ×
    # carpet_area_sqft; an unverified comp is exactly the seed-time
    # PLACEHOLDER methodology (design doc §11 Phase 4 — sometimes literally
    # one unit's own asking price ÷ an assumed area) that produced a real,
    # live ~2.3x mispricing incident. Require a verified, diversely-sourced
    # comp for the property's locality before pricing proceeds.
    if prop and prop.locality:
        comp = (
            await session.execute(
                select(PropguruMarketComp).where(PropguruMarketComp.locality == prop.locality)
            )
        ).scalar_one_or_none()
        if not comp or not comp.verified:
            missing_steps.append(
                f"market rate for '{prop.locality}' (not yet researched from diverse sources — "
                "run 🔎 Research Market Rate first; an unverified placeholder rate is not "
                "reliable enough to price off)"
            )

    # Enrichment — only checkable for deals created from a synced inventory
    # (Phase 3); manually-created deals have no inventory to check enrichment
    # against, so `readiness` stays None and this part of the gate is a no-op
    # for them (the 6 derive-agent check below still applies to every deal).
    if prop and prop.source_inventory_id:
        enrich_count, most_recent_scraped_at = (
            await session.execute(
                select(
                    func.count(PropguruInventoryEnrichment.id),
                    func.max(PropguruInventoryEnrichment.scraped_at),
                ).where(
                    PropguruInventoryEnrichment.inventory_id == prop.source_inventory_id,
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
    existing_report = (
        await session.execute(
            select(PropguruEvaluationReport)
            .where(PropguruEvaluationReport.deal_id == deal.id)
            .where(PropguruEvaluationReport.status == "draft")
            .order_by(desc(PropguruEvaluationReport.created_at))
            .limit(1)
        )
    ).scalar_one_or_none()
    attempted_codes: set[str] = set()
    if existing_report:
        attempted_codes = set(
            (
                await session.execute(
                    select(PropguruEvaluationCriteria.criterion_code)
                    .join(
                        PropguruEvaluationScore,
                        PropguruEvaluationScore.criterion_id == PropguruEvaluationCriteria.id,
                    )
                    .where(PropguruEvaluationScore.report_id == existing_report.id)
                )
            )
            .scalars()
            .all()
        )
    derive_readiness = evaluate_derive_agent_readiness(attempted_codes)
    if not derive_readiness["ready"]:
        missing_steps.extend(derive_readiness["missing_agents"])

    return missing_steps, readiness, prop


@router.post("/deals/{deal_id}/evaluate")
async def trigger_evaluation(
    deal_id: str,
    req: TriggerEvaluationRequest,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Trigger the AI-pipeline evaluation for a deal.

    Superseded as the primary/default path by POST /finalize-price (2026-08-08
    — user request: price is an arithmetic calculation over already-derived
    criteria/BRE data, "should not be left for AI agent to do the
    evaluation"). Kept working, unmodified in what it computes, for anyone
    who still wants the AI-narrated version — both paths share the identical
    mandatory gate (_check_evaluation_readiness) and the identical
    calculate_price, so neither can silently drift out of sync with the other.
    """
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

    # Mandatory gate (design doc §32, extended 2026-08-08) — enrichment, a
    # verified market rate, and all 6 derive agents must each have been
    # attempted/resolved before AI evaluation is allowed to run, since
    # evaluation is now criteria/BRE-driven: a criterion with no real
    # supporting data is excluded from price entirely rather than defaulted,
    # so an evaluation run before these steps would silently price off very
    # little real data. This ALWAYS hard-blocks now (superseding the old
    # strict_readiness-gated, warn-only Phase 10 behavior) — decision 1 of
    # design doc §32: mandatory means a hard gate on the manual "Evaluate"
    # button, not an auto-trigger inside it (keeps the cost/latency decoupling
    # from design doc §5.1.1 intact).
    missing_steps, readiness, prop_for_readiness = await _check_evaluation_readiness(session, deal)

    if missing_steps:
        raise HTTPException(
            status_code=422,
            detail=(
                "Cannot run AI evaluation yet — every derive agent must be attempted at least "
                "once first (design doc §32), and the property needs a real carpet_area_sqft and "
                f"verified market rate. Missing: {', '.join(missing_steps)}. Use the ▶ Score / "
                "▶ Enrich / 🔎 Research buttons on the Inventory/Evaluation pages first."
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


def _build_deterministic_reasoning(
    deal: PropguruDeal,
    prop: PropguruProperty,
    report: PropguruEvaluationReport,
    price_result: dict[str, Any],
    comp: PropguruMarketComp | None,
) -> str:
    """Pure — plain-English summary of a purely arithmetic price calculation,
    no LLM involved (user request 2026-08-08: "the evaluation is arithmetic
    calculation... it should not be left for AI agent"). Every number is
    read directly from price_result (calculate_price's own persisted
    output), never recomputed — this function only formats, it doesn't
    calculate anything itself."""
    property_summary = (
        f"{prop.bedrooms}BHK, {prop.carpet_area_sqft} sqft, {prop.locality}, {prop.city}"
    )
    lines = [
        f"Deterministic price calculation for {deal.deal_code} ({property_summary}).",
        "",
    ]
    rate = report.market_rate_per_sqft
    area = prop.carpet_area_sqft
    if rate is not None and area is not None:
        source_note = f" — {comp.sources_consulted}" if comp and comp.sources_consulted else ""
        lines.append(
            f"Base price = ₹{rate:,.0f}/sqft × {area} sqft = ₹{price_result['base_price']:,.0f}."
        )
        if source_note:
            lines.append(f"Market rate source: {source_note.lstrip(' —')}.")
    area_note = (
        " (fallback: no exact area found — BHK-default estimate used, correctable via PATCH /properties)"
        if prop.carpet_area_source == "bhk_default"
        else ""
    )
    if area_note:
        lines.append(f"Carpet area{area_note}.")
    lines.append(
        f"Score factor: {price_result['score_factor'] * 100:.1f}% "
        f"({price_result['found_criteria']} of {price_result['total_criteria']} criteria had real "
        f"supporting data and contributed to the price; {price_result['excluded_criteria']} were "
        "genuinely attempted but excluded for lack of data — excluded criteria do NOT affect the "
        "price, they're not defaulted to a neutral score)."
    )
    if price_result.get("bre_rules_applied"):
        lines.append(
            "Business rule adjustments applied: "
            + "; ".join(price_result["bre_rules_applied"])
            + "."
        )
    else:
        lines.append("No business rule adjustments matched this property.")
    lines.append(
        f"Confidence: {price_result['confidence']} "
        f"({price_result['coverage_pct']}% of active criteria weight backed by real data)."
    )
    lines.append(
        f"Result — Floor (X): ₹{price_result['price_floor_x']:,.0f}, "
        f"Ceiling (Y): ₹{price_result['price_ceiling_y']:,.0f}, "
        f"Listing estimate (Z, a separate preliminary resale transaction, not a negotiation "
        f"buffer on X/Y): ₹{price_result['listing_price_z']:,.0f}."
    )
    lines.append(
        "See the ⓘ price breakdown on the Evaluation page for the full per-criterion and "
        "per-rule detail behind these numbers."
    )
    return "\n".join(lines)


@router.post("/deals/{deal_id}/finalize-price", status_code=201)
async def finalize_price(
    deal_id: str,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Deterministically compute and propose the evaluation price — no AI
    agent, no LLM call, no LangGraph pipeline at all (user request
    2026-08-08: once enrichment/derived scores/criteria/BRE data are ready,
    computing X/Y/Z is pure arithmetic over already-derived data — it
    "should not be left for AI agent to do the evaluation"). This is now
    the primary/default action on the Evaluation page, replacing "Run AI
    Evaluation". Shares the exact mandatory gate (_check_evaluation_readiness)
    and the exact calculate_price with POST /evaluate (still available,
    unmodified, for anyone who wants an LLM-narrated version) — both produce
    identical X/Y/Z for identical underlying data, never a second copy of
    the pricing formula (CLAUDE.md hard stop #3)."""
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

    missing_steps, readiness, prop = await _check_evaluation_readiness(session, deal)
    if missing_steps:
        raise HTTPException(
            status_code=422,
            detail=(
                "Cannot finalize price yet — every derive agent must be attempted at least once "
                "first (design doc §32), and the property needs a real carpet_area_sqft and "
                f"verified market rate. Missing: {', '.join(missing_steps)}. Use the ▶ Score / "
                "▶ Enrich / 🔎 Research buttons on the Inventory/Evaluation pages first."
            ),
        )
    if not prop:
        raise HTTPException(status_code=404, detail="Property not found for this deal")

    # Re-run pre_evaluate — idempotent (design doc §23: reuses the deal's
    # existing draft report, skips already-scored criteria) — this guarantees
    # report.base_price reflects the CURRENTLY verified market comp, in case
    # research happened after the report was first prepared.
    pre_data = await pre_evaluate(str(deal.id), session, "internal")
    report_id = pre_data["report_id"]

    price_result = await calculate_price(report_id, session, "internal")

    report = (
        await session.execute(
            select(PropguruEvaluationReport).where(
                PropguruEvaluationReport.id == uuid.UUID(report_id)
            )
        )
    ).scalar_one_or_none()
    comp = (
        await session.execute(
            select(PropguruMarketComp).where(PropguruMarketComp.locality == prop.locality)
        )
    ).scalar_one_or_none()

    reasoning = _build_deterministic_reasoning(deal, prop, report, price_result, comp)
    property_summary = (
        f"{prop.bedrooms}BHK, {prop.carpet_area_sqft} sqft, {prop.locality}, {prop.city}"
    )
    x_lakhs = (
        round(price_result["price_floor_x"] / 100_000, 2) if price_result["price_floor_x"] else 0
    )
    y_lakhs = (
        round(price_result["price_ceiling_y"] / 100_000, 2)
        if price_result["price_ceiling_y"]
        else 0
    )
    z_lakhs = (
        round(price_result["listing_price_z"] / 100_000, 2)
        if price_result["listing_price_z"]
        else 0
    )

    display_data = [
        {"label": "Property", "value": property_summary},
        {
            "label": "Score Factor",
            "value": f"{round(price_result['score_factor'] * 100, 1)}% ({price_result['confidence']} confidence)",
        },
        {"label": "Acquisition Floor (X)", "value": f"₹{x_lakhs} L"},
        {"label": "Acquisition Ceiling (Y)", "value": f"₹{y_lakhs} L"},
        {"label": "Resale Listing Estimate (Z)", "value": f"₹{z_lakhs} L"},
        {
            "label": "Criteria Coverage",
            "value": f"{price_result['found_criteria']}/{price_result['total_criteria']} criteria had "
            f"real data ({price_result['excluded_criteria']} excluded)",
        },
    ]

    action = AgentAction(
        agent_name="propguru-deterministic-pricer",
        agent_run_id=None,
        title=f"Property Evaluation — {deal.deal_code} ({property_summary})",
        summary=(
            f"Acquisition ₹{x_lakhs}L–₹{y_lakhs}L, resale est. ₹{z_lakhs}L — "
            f"confidence: {price_result['confidence']} — "
            f"{price_result['found_criteria']}/{price_result['total_criteria']} criteria had real data"
        ),
        reasoning=reasoning,
        confidence=price_result["confidence"],
        display_data=display_data,
        tags=[
            "propguru",
            "evaluation",
            "deterministic",
            f"{price_result['confidence']}_confidence",
        ],
        approval_action={
            "method": "PATCH",
            "url": f"/api/v1/propguru/evaluations/{report_id}/approve",
            "url_params": {"report_id": report_id},
            "body": {"approved_by": "analyst"},
        },
        status="pending_review",
    )
    session.add(action)

    report.status = "pending_review"
    deal.stage = "evaluation_pending"
    deal.updated_at = datetime.now(UTC)

    await session.commit()
    await session.refresh(action)

    return {
        "action_id": str(action.id),
        "deal_id": str(deal.id),
        "deal_code": deal.deal_code,
        "report_id": report_id,
        "price_floor_x": price_result["price_floor_x"],
        "price_ceiling_y": price_result["price_ceiling_y"],
        "listing_price_z": price_result["listing_price_z"],
        "confidence": price_result["confidence"],
        "found_criteria": price_result["found_criteria"],
        "excluded_criteria": price_result["excluded_criteria"],
        "bre_rules_applied": price_result.get("bre_rules_applied", []),
        "deterministic": True,
        "message": f"Price finalized deterministically for {deal.deal_code} — no AI agent involved.",
    }
