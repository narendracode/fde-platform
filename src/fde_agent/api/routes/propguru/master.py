"""Propguru master data CRUD endpoints."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from fde_agent.api.dependencies import verify_api_key
from fde_agent.db.models import (
    PropguruBreRule,
    PropguruChannelPartner,
    PropguruCityScore,
    PropguruEvaluationCriteria,
    PropguruLocalityScore,
    PropguruMarketComp,
    PropguruProperty,
)
from fde_agent.db.mysql_session import get_mysql_session
from fde_agent.db.session import get_session

router = APIRouter(prefix="/api/v1/propguru", tags=["propguru"])


# ── Serializers ────────────────────────────────────────────────────────────────


def _cp_out(c: PropguruChannelPartner) -> dict[str, Any]:
    return {
        "id": str(c.id),
        "cp_code": c.cp_code,
        "name": c.name,
        "cp_type": c.cp_type,
        "phone": c.phone,
        "email": c.email,
        "city": c.city,
        "status": c.status,
        "commission_pct": c.commission_pct,
        "created_at": c.created_at.isoformat(),
        "updated_at": c.updated_at.isoformat(),
    }


# ── Channel partners: live MySQL reads, no local mirror ─────────────────────────
# Unlike inventories, channel_partners is pure read-only reference data — no
# Propguru-side write ever accumulates "about" a specific CP (no enrichment,
# no derived scores, nothing with a lifecycle tied to a CP). So there's no
# sync/mirror table for it (contrast propguru_inventory.reference): every
# listing/lookup queries MySQL live, through a strict column whitelist.
#
# Whitelisted: business_name, first/last name (individual CPs have no
# business_name — see sample data), mobile_number, email_id, and city (via a
# join to the non-PII `cities` lookup table). A channel partner's entire
# purpose in this CRM is being a known, contactable business counterparty
# Propguru's own ops team already deals with directly — different in kind
# from the `customers` (homebuyer) PII this codebase has otherwise never
# touched. Still NEVER selected: pan_number, bank_account_name/number,
# bank_name, ifsc_code, upi_id, permanent/current address + pincode,
# is_kyc_verified, business_registration_number, app_user_id, or any RM
# linkage — the same financial/compliance-grade PII bar already applied to
# the inventories whitelist.
_CP_SELECT = """
    SELECT
        cp.basepeoplemodel_ptr_id AS cp_id, cp.structure, cp.business_name,
        cp.first_name, cp.last_name, cp.mobile_number, cp.email_id,
        cp.activated, city.name AS city_name
    FROM channel_partners cp
    LEFT JOIN cities city ON city.id = cp.current_address_city_id
"""


def _cp_code_for(cp_id: int) -> str:
    return f"CP-{cp_id}"


def _cp_name_for(row: dict[str, Any]) -> str:
    if row.get("business_name"):
        return row["business_name"]
    full = " ".join(p for p in (row.get("first_name"), row.get("last_name")) if p)
    return full or f"CP #{row['cp_id']}"


def _cp_row_out(row: dict[str, Any], role: str | None) -> dict[str, Any]:
    """Serialize one whitelisted MySQL channel_partners row + its derived role.

    commission_pct is always None — MySQL has no equivalent field, same
    documented gap as bedrooms/carpet_area on inventory-sourced properties.
    """
    return {
        "id": None,
        "cp_code": _cp_code_for(row["cp_id"]),
        "name": _cp_name_for(row),
        "cp_type": role or "sourcing",
        "phone": str(row["mobile_number"]) if row.get("mobile_number") else None,
        "email": row.get("email_id"),
        "city": row.get("city_name"),
        "status": "active" if row.get("activated") else "inactive",
        "commission_pct": None,
        "source": "crm",
    }


def _cp_roles_from_inventory_rows(sourcing_ids: set[int], selling_ids: set[int]) -> dict[int, str]:
    """Pure: derive cp_id -> 'sourcing'|'distribution'|'both' from which side(s)
    of inventories.{sourcing,selling}_channel_partner_id a CP appears on.
    MySQL has no direct 'CP type' column — this is the closest real signal,
    matching PropguruChannelPartner.cp_type's existing sourcing/distribution/
    both vocabulary."""
    roles: dict[int, str] = {}
    for cid in sourcing_ids | selling_ids:
        if cid in sourcing_ids and cid in selling_ids:
            roles[cid] = "both"
        elif cid in sourcing_ids:
            roles[cid] = "sourcing"
        else:
            roles[cid] = "distribution"
    return roles


async def _cp_roles(mysql_session: AsyncSession) -> dict[int, str]:
    sourcing_ids = set(
        (
            await mysql_session.execute(
                text(
                    "SELECT DISTINCT sourcing_channel_partner_id FROM inventories "
                    "WHERE sourcing_channel_partner_id IS NOT NULL"
                )
            )
        )
        .scalars()
        .all()
    )
    selling_ids = set(
        (
            await mysql_session.execute(
                text(
                    "SELECT DISTINCT selling_channel_partner_id FROM inventories "
                    "WHERE selling_channel_partner_id IS NOT NULL"
                )
            )
        )
        .scalars()
        .all()
    )
    return _cp_roles_from_inventory_rows(sourcing_ids, selling_ids)


async def list_channel_partners_live(
    mysql_session: AsyncSession, cp_type: str | None = None, status: str | None = None
) -> list[dict[str, Any]]:
    rows = (await mysql_session.execute(text(_CP_SELECT))).mappings().all()
    roles = await _cp_roles(mysql_session)
    out = [_cp_row_out(dict(r), roles.get(r["cp_id"])) for r in rows]
    if cp_type:
        out = [c for c in out if c["cp_type"] == cp_type]
    if status:
        out = [c for c in out if c["status"] == status]
    return sorted(out, key=lambda c: c["cp_code"])


def _parse_cp_id(cp_code_or_id: str) -> int | None:
    """Extract the numeric MySQL id from a 'CP-<id>' code, or a bare id string."""
    raw = cp_code_or_id[3:] if cp_code_or_id.upper().startswith("CP-") else cp_code_or_id
    try:
        return int(raw)
    except ValueError:
        return None


async def get_channel_partner_live(
    mysql_session: AsyncSession, cp_id: int
) -> dict[str, Any] | None:
    row = (
        (
            await mysql_session.execute(
                text(_CP_SELECT + " WHERE cp.basepeoplemodel_ptr_id = :cp_id"), {"cp_id": cp_id}
            )
        )
        .mappings()
        .first()
    )
    if not row:
        return None
    roles = await _cp_roles(mysql_session)
    return _cp_row_out(dict(row), roles.get(cp_id))


async def get_or_create_cp_anchor(
    pg_session: AsyncSession, mysql_session: AsyncSession, cp_id: int
) -> PropguruChannelPartner | None:
    """Return the stable Postgres row propguru_deals.sourcing_cp_id can FK
    against, creating it on first reference to this MySQL CP.

    This is NOT a general-purpose CP mirror — propguru_channel_partners exists
    only because a Postgres FK needs a local row to point at. A CP's *display*
    data is always read live (list_channel_partners_live /
    get_channel_partner_live); the anchor is a one-time snapshot taken at
    first-reference time and is not refreshed on subsequent MySQL changes
    (PUT /channel-partners/{id} remains available to correct a stale anchor
    by hand if one drifts from the live CRM record)."""
    code = _cp_code_for(cp_id)
    existing = (
        await pg_session.execute(
            select(PropguruChannelPartner).where(PropguruChannelPartner.cp_code == code)
        )
    ).scalar_one_or_none()
    if existing:
        return existing
    live = await get_channel_partner_live(mysql_session, cp_id)
    if not live:
        return None
    cp = PropguruChannelPartner(
        cp_code=code,
        name=live["name"],
        cp_type=live["cp_type"],
        phone=live["phone"],
        email=live["email"],
        city=live["city"],
        status=live["status"],
        commission_pct=None,
    )
    pg_session.add(cp)
    await pg_session.flush()
    return cp


def _criteria_out(c: PropguruEvaluationCriteria) -> dict[str, Any]:
    return {
        "id": str(c.id),
        "criterion_code": c.criterion_code,
        "name": c.name,
        "category": c.category,
        "weight": c.weight,
        "scoring_type": c.scoring_type,
        "description": c.description,
        "is_active": c.is_active,
        "sort_order": c.sort_order,
        "created_at": c.created_at.isoformat(),
    }


def _property_out(p: PropguruProperty) -> dict[str, Any]:
    return {
        "id": str(p.id),
        "property_code": p.property_code,
        "address_line1": p.address_line1,
        "city": p.city,
        "locality": p.locality,
        "pincode": p.pincode,
        "property_type": p.property_type,
        "carpet_area_sqft": p.carpet_area_sqft,
        "built_up_area_sqft": p.built_up_area_sqft,
        "bedrooms": p.bedrooms,
        "bathrooms": p.bathrooms,
        "floor_number": p.floor_number,
        "total_floors": p.total_floors,
        "building_age_years": p.building_age_years,
        "facing": p.facing,
        "latitude": p.latitude,
        "longitude": p.longitude,
        "builder": p.builder,
        "created_at": p.created_at.isoformat(),
        "updated_at": p.updated_at.isoformat(),
    }


def _comp_out(c: PropguruMarketComp) -> dict[str, Any]:
    return {
        "id": str(c.id),
        "locality": c.locality,
        "property_type": c.property_type,
        "avg_price_per_sqft": c.avg_price_per_sqft,
        "min_price_per_sqft": c.min_price_per_sqft,
        "max_price_per_sqft": c.max_price_per_sqft,
        "price_trend_6m_pct": c.price_trend_6m_pct,
        "transaction_count_6m": c.transaction_count_6m,
        "data_source": c.data_source,
        "as_of_date": c.as_of_date.isoformat() if c.as_of_date else None,
        "created_at": c.created_at.isoformat(),
    }


def _city_score_out(c: PropguruCityScore) -> dict[str, Any]:
    return {
        "id": str(c.id),
        "city_name": c.city_name,
        "city_score": c.city_score,
        "weather_score": c.weather_score,
        "notes": c.notes,
        "created_at": c.created_at.isoformat(),
        "updated_at": c.updated_at.isoformat(),
    }


def _locality_score_out(l: PropguruLocalityScore) -> dict[str, Any]:
    return {
        "id": str(l.id),
        "locality_name": l.locality_name,
        "city_name": l.city_name,
        "locality_score": l.locality_score,
        "pet_friendly_index": l.pet_friendly_index,
        "notes": l.notes,
        "created_at": l.created_at.isoformat(),
        "updated_at": l.updated_at.isoformat(),
    }


def _bre_rule_out(r: PropguruBreRule) -> dict[str, Any]:
    return {
        "id": str(r.id),
        "rule_code": r.rule_code,
        "name": r.name,
        "description": r.description,
        "scope": r.scope,
        "condition_field": r.condition_field,
        "condition_operator": r.condition_operator,
        "condition_value": r.condition_value,
        "effect_type": r.effect_type,
        "effect_value": r.effect_value,
        "effect_confidence": r.effect_confidence,
        "priority": r.priority,
        "is_active": r.is_active,
        "created_at": r.created_at.isoformat(),
        "updated_at": r.updated_at.isoformat(),
    }


# ── Pydantic schemas ───────────────────────────────────────────────────────────


class UpdateChannelPartner(BaseModel):
    name: str | None = None
    cp_type: str | None = None
    phone: str | None = None
    email: str | None = None
    city: str | None = None
    status: str | None = None
    commission_pct: float | None = None


class UpdateProperty(BaseModel):
    address_line1: str | None = None
    city: str | None = None
    locality: str | None = None
    pincode: str | None = None
    property_type: str | None = None
    carpet_area_sqft: float | None = None
    built_up_area_sqft: float | None = None
    bedrooms: int | None = None
    bathrooms: int | None = None
    floor_number: int | None = None
    total_floors: int | None = None
    building_age_years: int | None = None
    facing: str | None = None
    builder: str | None = None


class UpdateCriterion(BaseModel):
    weight: float | None = None
    description: str | None = None
    is_active: bool | None = None


class CreateBreRule(BaseModel):
    rule_code: str
    name: str
    description: str | None = None
    scope: str  # price_x | price_y | price_z | confidence | score:<CRITERION_CODE>
    condition_field: str
    condition_operator: str  # eq|neq|lt|lte|gt|gte|is_true|is_false|is_null|is_not_null
    condition_value: str | None = None
    effect_type: str  # pct | absolute | set_confidence
    effect_value: float | None = None
    effect_confidence: str | None = None
    priority: int = 100


class UpdateBreRule(BaseModel):
    name: str | None = None
    description: str | None = None
    condition_field: str | None = None
    condition_operator: str | None = None
    condition_value: str | None = None
    effect_type: str | None = None
    effect_value: float | None = None
    effect_confidence: str | None = None
    priority: int | None = None
    is_active: bool | None = None


class CreateCityScore(BaseModel):
    city_name: str
    city_score: float | None = None
    weather_score: float | None = None
    notes: str | None = None


class UpdateCityScore(BaseModel):
    city_score: float | None = None
    weather_score: float | None = None
    notes: str | None = None


class CreateLocalityScore(BaseModel):
    locality_name: str
    city_name: str | None = None
    locality_score: float | None = None
    pet_friendly_index: float | None = None
    notes: str | None = None


class UpdateLocalityScore(BaseModel):
    locality_score: float | None = None
    pet_friendly_index: float | None = None
    notes: str | None = None


# ── Channel Partner endpoints ──────────────────────────────────────────────────


@router.get("/channel-partners")
async def list_channel_partners(
    cp_type: str | None = Query(None),
    status: str | None = Query(None),
    mysql_session: AsyncSession = Depends(get_mysql_session),
    _: str = Depends(verify_api_key),
):
    """Live from MySQL `channel_partners` — no local mirror (see the module
    note above list_channel_partners_live). Always reflects the current CRM
    state; there is no 'run seed first' dependency for this list anymore.

    Unlike the explicit "Sync from CRM" button (inventory.py), this is hit
    passively on every Master Data / New Deal page load, so a MySQL outage
    surfaces as a clear 503 here rather than an unhandled 500 — matching
    NFR-034's "surface a clear error rather than silently producing incorrect
    results," applied to the CP directory the same way it's already applied
    to model-provider availability."""
    try:
        return await list_channel_partners_live(mysql_session, cp_type=cp_type, status=status)
    except Exception as exc:
        raise HTTPException(
            status_code=503, detail=f"Channel partner directory unavailable (MySQL): {exc}"
        ) from exc


@router.get("/channel-partners/{cp_id}")
async def get_channel_partner(
    cp_id: str,
    mysql_session: AsyncSession = Depends(get_mysql_session),
    _: str = Depends(verify_api_key),
):
    numeric_id = _parse_cp_id(cp_id)
    if numeric_id is None:
        raise HTTPException(status_code=404, detail=f"Channel partner '{cp_id}' not found")
    try:
        live = await get_channel_partner_live(mysql_session, numeric_id)
    except Exception as exc:
        raise HTTPException(
            status_code=503, detail=f"Channel partner directory unavailable (MySQL): {exc}"
        ) from exc
    if not live:
        raise HTTPException(status_code=404, detail=f"Channel partner '{cp_id}' not found")
    return live


# POST /channel-partners (create) was removed: channel partners are now a live
# view of MySQL's read-only channel_partners table (see the module note
# above), so there's nothing meaningful to "create" locally with an arbitrary
# cp_code — new anchor rows are only ever created implicitly, by
# get_or_create_cp_anchor, when a deal actually references a real MySQL CP.
# PUT below is kept: it edits an existing anchor row directly, which is still
# useful for an analyst to correct a deal's snapshotted CP info by hand.


@router.put("/channel-partners/{cp_id}")
async def update_channel_partner(
    cp_id: str,
    req: UpdateChannelPartner,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    try:
        uid = uuid.UUID(cp_id)
        cp = (
            await session.execute(
                select(PropguruChannelPartner).where(PropguruChannelPartner.id == uid)
            )
        ).scalar_one_or_none()
    except ValueError:
        cp = (
            await session.execute(
                select(PropguruChannelPartner).where(PropguruChannelPartner.cp_code == cp_id)
            )
        ).scalar_one_or_none()
    if not cp:
        raise HTTPException(status_code=404, detail=f"Channel partner '{cp_id}' not found")
    for field, value in req.model_dump(exclude_none=True).items():
        setattr(cp, field, value)
    await session.commit()
    await session.refresh(cp)
    return _cp_out(cp)


# ── Evaluation Criteria endpoints ──────────────────────────────────────────────


@router.get("/evaluation-criteria")
async def list_evaluation_criteria(
    category: str | None = Query(None),
    is_active: bool | None = Query(None),
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    q = select(PropguruEvaluationCriteria).order_by(
        PropguruEvaluationCriteria.sort_order, PropguruEvaluationCriteria.criterion_code
    )
    if category:
        q = q.where(PropguruEvaluationCriteria.category == category)
    if is_active is not None:
        q = q.where(PropguruEvaluationCriteria.is_active == is_active)
    rows = (await session.execute(q)).scalars().all()
    return [_criteria_out(c) for c in rows]


@router.put("/evaluation-criteria/{criterion_id}")
async def update_criterion(
    criterion_id: str,
    req: UpdateCriterion,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    try:
        uid = uuid.UUID(criterion_id)
        crit = (
            await session.execute(
                select(PropguruEvaluationCriteria).where(PropguruEvaluationCriteria.id == uid)
            )
        ).scalar_one_or_none()
    except ValueError:
        crit = (
            await session.execute(
                select(PropguruEvaluationCriteria).where(
                    PropguruEvaluationCriteria.criterion_code == criterion_id
                )
            )
        ).scalar_one_or_none()
    if not crit:
        raise HTTPException(status_code=404, detail=f"Criterion '{criterion_id}' not found")
    for field, value in req.model_dump(exclude_none=True).items():
        setattr(crit, field, value)
    await session.commit()
    await session.refresh(crit)
    return _criteria_out(crit)


# ── BRE Rules endpoints (Phase 6, design doc §6) ───────────────────────────────
# "Minimal rule management (direct DB rows or a simple API is enough for a POC
# — a full Ops UI can follow once rule volume justifies it)." — §11 Phase 6 ships line.


@router.get("/bre-rules")
async def list_bre_rules(
    scope: str | None = Query(None),
    is_active: bool | None = Query(None),
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    q = select(PropguruBreRule).order_by(PropguruBreRule.priority, PropguruBreRule.rule_code)
    if scope:
        q = q.where(PropguruBreRule.scope == scope)
    if is_active is not None:
        q = q.where(PropguruBreRule.is_active == is_active)
    rows = (await session.execute(q)).scalars().all()
    return [_bre_rule_out(r) for r in rows]


@router.post("/bre-rules", status_code=201)
async def create_bre_rule(
    req: CreateBreRule,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    existing = (
        await session.execute(
            select(PropguruBreRule).where(PropguruBreRule.rule_code == req.rule_code)
        )
    ).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=409, detail=f"Rule code '{req.rule_code}' already exists")
    rule = PropguruBreRule(**req.model_dump())
    session.add(rule)
    await session.commit()
    await session.refresh(rule)
    return _bre_rule_out(rule)


@router.put("/bre-rules/{rule_id}")
async def update_bre_rule(
    rule_id: str,
    req: UpdateBreRule,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    try:
        uid = uuid.UUID(rule_id)
        rule = (
            await session.execute(select(PropguruBreRule).where(PropguruBreRule.id == uid))
        ).scalar_one_or_none()
    except ValueError:
        rule = (
            await session.execute(
                select(PropguruBreRule).where(PropguruBreRule.rule_code == rule_id)
            )
        ).scalar_one_or_none()
    if not rule:
        raise HTTPException(status_code=404, detail=f"BRE rule '{rule_id}' not found")
    for field, value in req.model_dump(exclude_none=True).items():
        setattr(rule, field, value)
    await session.commit()
    await session.refresh(rule)
    return _bre_rule_out(rule)


# ── City / Locality Score endpoints (Phase 9, design doc §5.3/§9/§12.5) ────────
# Area-grain, Ops-managed reference master data — same minimal-CRUD spirit as
# BRE Rules above (§11 Phase 6's "a simple API is enough for a POC"). These
# don't vary per deal within the same city/locality, so they're edited here
# directly rather than re-derived by an agent per evaluation (§5.3).


@router.get("/city-scores")
async def list_city_scores(
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    rows = (
        (await session.execute(select(PropguruCityScore).order_by(PropguruCityScore.city_name)))
        .scalars()
        .all()
    )
    return [_city_score_out(c) for c in rows]


@router.post("/city-scores", status_code=201)
async def create_city_score(
    req: CreateCityScore,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    existing = (
        await session.execute(
            select(PropguruCityScore).where(PropguruCityScore.city_name == req.city_name)
        )
    ).scalar_one_or_none()
    if existing:
        raise HTTPException(
            status_code=409, detail=f"City '{req.city_name}' already has a score row"
        )
    row = PropguruCityScore(**req.model_dump())
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return _city_score_out(row)


@router.put("/city-scores/{city_id}")
async def update_city_score(
    city_id: str,
    req: UpdateCityScore,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    try:
        uid = uuid.UUID(city_id)
        row = (
            await session.execute(select(PropguruCityScore).where(PropguruCityScore.id == uid))
        ).scalar_one_or_none()
    except ValueError:
        row = (
            await session.execute(
                select(PropguruCityScore).where(PropguruCityScore.city_name == city_id)
            )
        ).scalar_one_or_none()
    if not row:
        raise HTTPException(status_code=404, detail=f"City score '{city_id}' not found")
    for field, value in req.model_dump(exclude_none=True).items():
        setattr(row, field, value)
    await session.commit()
    await session.refresh(row)
    return _city_score_out(row)


@router.get("/locality-scores")
async def list_locality_scores(
    city_name: str | None = Query(None),
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    q = select(PropguruLocalityScore).order_by(
        PropguruLocalityScore.city_name, PropguruLocalityScore.locality_name
    )
    if city_name:
        q = q.where(PropguruLocalityScore.city_name == city_name)
    rows = (await session.execute(q)).scalars().all()
    return [_locality_score_out(r) for r in rows]


@router.post("/locality-scores", status_code=201)
async def create_locality_score(
    req: CreateLocalityScore,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    existing = (
        await session.execute(
            select(PropguruLocalityScore).where(
                PropguruLocalityScore.locality_name == req.locality_name,
                PropguruLocalityScore.city_name == req.city_name,
            )
        )
    ).scalar_one_or_none()
    if existing:
        raise HTTPException(
            status_code=409,
            detail=f"Locality '{req.locality_name}' ({req.city_name}) already has a score row",
        )
    row = PropguruLocalityScore(**req.model_dump())
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return _locality_score_out(row)


@router.put("/locality-scores/{locality_id}")
async def update_locality_score(
    locality_id: str,
    req: UpdateLocalityScore,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    try:
        uid = uuid.UUID(locality_id)
        row = (
            await session.execute(
                select(PropguruLocalityScore).where(PropguruLocalityScore.id == uid)
            )
        ).scalar_one_or_none()
    except ValueError:
        raise HTTPException(
            status_code=404,
            detail=f"Locality score '{locality_id}' not found — use the row's UUID id, not a name",
        )
    if not row:
        raise HTTPException(status_code=404, detail=f"Locality score '{locality_id}' not found")
    for field, value in req.model_dump(exclude_none=True).items():
        setattr(row, field, value)
    await session.commit()
    await session.refresh(row)
    return _locality_score_out(row)


# ── Property endpoints ─────────────────────────────────────────────────────────


@router.get("/properties")
async def list_properties(
    city: str | None = Query(None),
    property_type: str | None = Query(None),
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    q = select(PropguruProperty).order_by(PropguruProperty.property_code)
    if city:
        q = q.where(PropguruProperty.city == city)
    if property_type:
        q = q.where(PropguruProperty.property_type == property_type)
    rows = (await session.execute(q)).scalars().all()
    return [_property_out(p) for p in rows]


@router.get("/properties/{property_id}")
async def get_property(
    property_id: str,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    try:
        uid = uuid.UUID(property_id)
        prop = (
            await session.execute(select(PropguruProperty).where(PropguruProperty.id == uid))
        ).scalar_one_or_none()
    except ValueError:
        prop = (
            await session.execute(
                select(PropguruProperty).where(PropguruProperty.property_code == property_id)
            )
        ).scalar_one_or_none()
    if not prop:
        raise HTTPException(status_code=404, detail=f"Property '{property_id}' not found")
    return _property_out(prop)


@router.patch("/properties/{property_id}")
async def update_property(
    property_id: str,
    req: UpdateProperty,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    try:
        uid = uuid.UUID(property_id)
        prop = (
            await session.execute(select(PropguruProperty).where(PropguruProperty.id == uid))
        ).scalar_one_or_none()
    except ValueError:
        prop = (
            await session.execute(
                select(PropguruProperty).where(PropguruProperty.property_code == property_id)
            )
        ).scalar_one_or_none()
    if not prop:
        raise HTTPException(status_code=404, detail=f"Property '{property_id}' not found")
    for field, value in req.model_dump(exclude_none=True).items():
        setattr(prop, field, value)
    await session.commit()
    await session.refresh(prop)
    return _property_out(prop)


# ── Market Comp endpoints ──────────────────────────────────────────────────────


@router.get("/market-comps")
async def list_market_comps(
    locality: str | None = Query(None),
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    q = select(PropguruMarketComp).order_by(PropguruMarketComp.locality)
    if locality:
        q = q.where(PropguruMarketComp.locality.ilike(f"%{locality}%"))
    rows = (await session.execute(q)).scalars().all()
    return [_comp_out(c) for c in rows]


# Deal list moved to deals.py (Phase 2)
