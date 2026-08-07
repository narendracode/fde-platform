"""Propguru master data CRUD endpoints."""

from __future__ import annotations

import re
import uuid
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from fde_agent.agent.propguru_society_location import resolve_location, save_verified_location
from fde_agent.api.dependencies import verify_api_key
from fde_agent.api.routes.propguru.evaluation import _LOCATION_DISTANCE_CODES
from fde_agent.db.models import (
    PropguruBhkDefaultSize,
    PropguruBreRule,
    PropguruChannelPartner,
    PropguruCityScore,
    PropguruDeal,
    PropguruEvaluationCriteria,
    PropguruEvaluationReport,
    PropguruEvaluationScore,
    PropguruInventoryReference,
    PropguruLocalityScore,
    PropguruMarketComp,
    PropguruProperty,
)
from fde_agent.db.mysql_session import get_mysql_session
from fde_agent.db.session import get_session

router = APIRouter(prefix="/api/v1/propguru", tags=["propguru"])

# Evaluation criteria are business-owned rubric rows, expected to grow/shrink
# over time as new scoring dimensions are added (design doc §26). New
# categories/scoring types are deliberately NOT free-text: several other
# modules key off these exact strings (propguru_verifier.OPTIONAL_CATEGORIES,
# evaluation.py's category-grouping list, rules.html's category badges/labels,
# calculate_price's normalize() switch) and silently mis-render or
# mis-normalize on an unrecognized value rather than erroring — see the
# "reputation" category-grouping bug fixed 2026-07-31 for a concrete example
# of what happens when one of those lists drifts. Adding a genuinely new
# category/scoring type requires updating those call sites too, not just
# inserting a row here.
VALID_CRITERIA_CATEGORIES = {"amenity", "location", "property", "society", "vastu", "reputation"}
VALID_SCORING_TYPES = {"boolean", "scale_1_5", "proximity_km"}


def _validate_criterion_category(category: str) -> None:
    if category not in VALID_CRITERIA_CATEGORIES:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown category '{category}'. Must be one of: "
            f"{sorted(VALID_CRITERIA_CATEGORIES)}. A genuinely new category needs code changes "
            f"beyond this row (grouping/verifier/frontend all key off the known set) — see "
            f"CLAUDE.md.",
        )


def _validate_criterion_scoring_type(scoring_type: str) -> None:
    if scoring_type not in VALID_SCORING_TYPES:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown scoring_type '{scoring_type}'. Must be one of: "
            f"{sorted(VALID_SCORING_TYPES)}.",
        )


def _normalize_criterion_code(code: str) -> str:
    return code.strip().upper()


def _next_sort_order(existing_sort_orders: list[int | None]) -> int:
    """Pure — picks the next sort_order so a new criterion lands at the end of the table."""
    present = [o for o in existing_sort_orders if o is not None]
    return (max(present) + 1) if present else 0


_CODE_SUFFIX_RE = re.compile(r"^(\d+)$")


def _next_sequential_code(existing_codes: list[str], prefix: str, width: int = 3) -> str:
    """Pure — auto-assigns the next "<PREFIX>-NNN" code (criteria/BRE rules both use this
    convention). Only codes matching "<prefix>-<digits>" exactly count toward the max; a
    hand-entered non-standard code (e.g. an old test row) is ignored rather than breaking
    the sequence or crashing on a non-numeric suffix."""
    max_n = 0
    lead = f"{prefix}-"
    for code in existing_codes:
        if not code.startswith(lead):
            continue
        m = _CODE_SUFFIX_RE.match(code[len(lead) :])
        if m:
            max_n = max(max_n, int(m.group(1)))
    return f"{prefix}-{max_n + 1:0{width}d}"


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
        "geocode_precision": p.geocode_precision,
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
        "verified": c.verified,
        "sources_consulted": c.sources_consulted,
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
    # Manual geocoding correction (proximity-accuracy fix) — an analyst who
    # has independently confirmed the real location (e.g. by checking the
    # society's address on a map directly) can enter it here rather than
    # waiting on an automated geocoder, which for India-specific
    # micro-addressing (builder-assigned "Sector 63A"-style designations
    # that often aren't real OSM/Google administrative boundaries) can
    # legitimately have no better-than-city-level match available.
    latitude: float | None = None
    longitude: float | None = None


class CreateCriterion(BaseModel):
    # Auto-assigned server-side (next "CRIT-NNN") when omitted — the UI never
    # sends this; kept optional (not removed) so a scripted/API caller can
    # still request a specific code if it genuinely needs one.
    criterion_code: str | None = None
    name: str
    category: str
    scoring_type: str
    weight: float
    description: str | None = None
    is_active: bool = True
    sort_order: int | None = None


class UpdateCriterion(BaseModel):
    # criterion_code and scoring_type are deliberately not editable here — same
    # immutable-after-creation discipline as BreRule.scope (see UpdateBreRule).
    # Changing scoring_type on a criterion with existing historical scores would
    # silently invalidate those scores' meaning (e.g. a boolean 0/1 re-read as a
    # scale_1_5 value) without any code path noticing. Delete and recreate
    # instead if a criterion's scoring type was genuinely wrong.
    name: str | None = None
    category: str | None = None
    weight: float | None = None
    description: str | None = None
    is_active: bool | None = None


class CreateBreRule(BaseModel):
    # Auto-assigned server-side (next "BRE-NNN") when omitted — same pattern
    # as CreateCriterion.criterion_code above.
    rule_code: str | None = None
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


async def _resolve_criterion(
    session: AsyncSession, criterion_id: str
) -> PropguruEvaluationCriteria | None:
    try:
        uid = uuid.UUID(criterion_id)
        return (
            await session.execute(
                select(PropguruEvaluationCriteria).where(PropguruEvaluationCriteria.id == uid)
            )
        ).scalar_one_or_none()
    except ValueError:
        return (
            await session.execute(
                select(PropguruEvaluationCriteria).where(
                    PropguruEvaluationCriteria.criterion_code == criterion_id
                )
            )
        ).scalar_one_or_none()


@router.post("/evaluation-criteria", status_code=201)
async def create_criterion(
    req: CreateCriterion,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Add a new evaluation criterion (design doc §26 — the rubric is expected to
    grow as the business evolves). Flows into calculate_price's weighted score_factor
    and pre_evaluate/propguru-scorer's coverage exactly like every seeded criterion —
    no other code change is needed to have a new criterion actually count."""
    if req.criterion_code:
        code = _normalize_criterion_code(req.criterion_code)
    else:
        existing_codes = (
            (await session.execute(select(PropguruEvaluationCriteria.criterion_code)))
            .scalars()
            .all()
        )
        code = _next_sequential_code(list(existing_codes), "CRIT")
    _validate_criterion_category(req.category)
    _validate_criterion_scoring_type(req.scoring_type)
    if req.weight <= 0:
        raise HTTPException(status_code=422, detail="weight must be greater than 0")

    existing = (
        await session.execute(
            select(PropguruEvaluationCriteria).where(
                PropguruEvaluationCriteria.criterion_code == code
            )
        )
    ).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=409, detail=f"Criterion '{code}' already exists")

    sort_order = req.sort_order
    if sort_order is None:
        existing_orders = (
            (
                await session.execute(
                    select(PropguruEvaluationCriteria.sort_order).where(
                        PropguruEvaluationCriteria.category == req.category
                    )
                )
            )
            .scalars()
            .all()
        )
        sort_order = _next_sort_order(list(existing_orders))

    crit = PropguruEvaluationCriteria(
        criterion_code=code,
        name=req.name,
        category=req.category,
        scoring_type=req.scoring_type,
        weight=req.weight,
        description=req.description,
        is_active=req.is_active,
        sort_order=sort_order,
    )
    session.add(crit)
    await session.commit()
    await session.refresh(crit)
    return _criteria_out(crit)


@router.put("/evaluation-criteria/{criterion_id}")
async def update_criterion(
    criterion_id: str,
    req: UpdateCriterion,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    crit = await _resolve_criterion(session, criterion_id)
    if not crit:
        raise HTTPException(status_code=404, detail=f"Criterion '{criterion_id}' not found")
    updates = req.model_dump(exclude_none=True)
    if "category" in updates:
        _validate_criterion_category(updates["category"])
    if "weight" in updates and updates["weight"] <= 0:
        raise HTTPException(status_code=422, detail="weight must be greater than 0")
    for field, value in updates.items():
        setattr(crit, field, value)
    await session.commit()
    await session.refresh(crit)
    return _criteria_out(crit)


@router.delete("/evaluation-criteria/{criterion_id}")
async def delete_criterion(
    criterion_id: str,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Hard-delete a criterion — only when nothing references it.

    Guarded, not open-ended: any historical `propguru_evaluation_scores` row
    still pointing at this criterion blocks the delete (409), pointing the
    caller at deactivating instead (`is_active=false`, already fully respected
    by pre_evaluate/calculate_price/the code grader/propguru_get_criteria —
    the safe, non-destructive way to "remove" a criterion from future
    evaluations while preserving every past report's audit trail). This
    mirrors the project's existing restraint elsewhere (BRE rule audit rows,
    immutable AgentActions) rather than introducing a new cascade-delete.
    """
    crit = await _resolve_criterion(session, criterion_id)
    if not crit:
        raise HTTPException(status_code=404, detail=f"Criterion '{criterion_id}' not found")

    score_count = (
        await session.execute(
            select(func.count(PropguruEvaluationScore.id)).where(
                PropguruEvaluationScore.criterion_id == crit.id
            )
        )
    ).scalar_one()
    if score_count > 0:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Cannot delete '{crit.criterion_code}' — {score_count} historical score(s) "
                f"still reference it across one or more evaluation reports. Deactivate it "
                f"instead (is_active=false) to remove it from future evaluations without "
                f"losing that history."
            ),
        )

    referencing_rules = (
        (
            await session.execute(
                select(PropguruBreRule.rule_code).where(
                    PropguruBreRule.scope == f"score:{crit.criterion_code}"
                )
            )
        )
        .scalars()
        .all()
    )

    code = crit.criterion_code
    await session.delete(crit)
    await session.commit()

    warning = None
    if referencing_rules:
        warning = (
            f"BRE rule(s) {', '.join(referencing_rules)} were scoped to this criterion's score "
            f"and will no longer fire — review/remove them on the BRE Rules tab if they're no "
            f"longer meaningful."
        )
    return {"deleted": True, "criterion_code": code, "warning": warning}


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
    if req.rule_code:
        code = req.rule_code.strip().upper()
        existing = (
            await session.execute(select(PropguruBreRule).where(PropguruBreRule.rule_code == code))
        ).scalar_one_or_none()
        if existing:
            raise HTTPException(status_code=409, detail=f"Rule code '{code}' already exists")
    else:
        existing_codes = (await session.execute(select(PropguruBreRule.rule_code))).scalars().all()
        code = _next_sequential_code(list(existing_codes), "BRE")

    rule = PropguruBreRule(**{**req.model_dump(exclude={"rule_code"}), "rule_code": code})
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


async def _clear_stale_location_scores(session: AsyncSession, prop: PropguruProperty) -> int:
    """Shared by update_property (a manual lat/lon correction) and
    regeocode_property (an automated re-derive) — either way, once a
    property's coordinates change, every existing agent-sourced
    LOCATION-criterion score across every evaluation report for its deals
    was computed against the OLD (possibly wrong) origin and is now stale.
    Deletes them so the next pre-evaluate/"Evaluate" run re-derives them
    against the corrected point. Never touches a
    source="analyst" row — an analyst's own manual score override is a
    deliberate decision, not something a coordinate change should silently
    discard."""
    deal_ids = (
        (await session.execute(select(PropguruDeal.id).where(PropguruDeal.property_id == prop.id)))
        .scalars()
        .all()
    )
    if not deal_ids:
        return 0
    report_ids = (
        (
            await session.execute(
                select(PropguruEvaluationReport.id).where(
                    PropguruEvaluationReport.deal_id.in_(deal_ids)
                )
            )
        )
        .scalars()
        .all()
    )
    if not report_ids:
        return 0
    location_criterion_ids = (
        (
            await session.execute(
                select(PropguruEvaluationCriteria.id).where(
                    PropguruEvaluationCriteria.criterion_code.in_(_LOCATION_DISTANCE_CODES)
                )
            )
        )
        .scalars()
        .all()
    )
    stale_scores = (
        (
            await session.execute(
                select(PropguruEvaluationScore).where(
                    PropguruEvaluationScore.report_id.in_(report_ids),
                    PropguruEvaluationScore.criterion_id.in_(location_criterion_ids),
                    PropguruEvaluationScore.source == "agent",
                )
            )
        )
        .scalars()
        .all()
    )
    for row in stale_scores:
        await session.delete(row)
    return len(stale_scores)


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
    updates = req.model_dump(exclude_none=True)
    for field, value in updates.items():
        setattr(prop, field, value)
    cleared_scores = 0
    propagated_count = 0
    if "latitude" in updates or "longitude" in updates:
        # An analyst-entered coordinate is real ground truth, not an
        # approximation — never shown with the "approximate" caveat
        # (pre_evaluate's precision_note logic treats "manual" the same as
        # "society", its own highest-trust level).
        prop.geocode_precision = "manual"
        cleared_scores = await _clear_stale_location_scores(session, prop)

        # Production-accuracy fix — a manual correction is real, verified
        # ground truth for the WHOLE society this unit belongs to, not just
        # this one property. Save it to the verified-location cache and
        # immediately propagate it to every OTHER existing property in the
        # same society (via the shared source_inventory_id -> society_name
        # link), so a single correction fixes every current deal/property
        # tied to that society, not just the one being edited — and every
        # FUTURE property promoted from that society's inventory will pick
        # it up automatically via resolve_location's cache check.
        if prop.source_inventory_id:
            ref = (
                await session.execute(
                    select(PropguruInventoryReference).where(
                        PropguruInventoryReference.inventory_id == prop.source_inventory_id
                    )
                )
            ).scalar_one_or_none()
            if ref and ref.society_name:
                await save_verified_location(
                    session,
                    ref.society_name,
                    prop.latitude,
                    prop.longitude,
                    micro_market_name=ref.micro_market_name,
                    locality_name=ref.locality_name,
                    city_name=ref.city_name,
                    verified_by="analyst",
                )
                sibling_inventory_ids = (
                    (
                        await session.execute(
                            select(PropguruInventoryReference.inventory_id).where(
                                PropguruInventoryReference.society_name == ref.society_name
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                if sibling_inventory_ids:
                    siblings = (
                        (
                            await session.execute(
                                select(PropguruProperty).where(
                                    PropguruProperty.source_inventory_id.in_(sibling_inventory_ids),
                                    PropguruProperty.id != prop.id,
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    for sib in siblings:
                        sib.latitude = prop.latitude
                        sib.longitude = prop.longitude
                        sib.geocode_precision = "verified"
                        cleared_scores += await _clear_stale_location_scores(session, sib)
                    propagated_count = len(siblings)
    await session.commit()
    await session.refresh(prop)
    result = _property_out(prop)
    if cleared_scores:
        result["stale_location_scores_cleared"] = cleared_scores
    if propagated_count:
        result["propagated_to_other_properties"] = propagated_count
    return result


@router.post("/properties/{property_id}/regeocode")
async def regeocode_property(
    property_id: str,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Force a fresh geocode for this property, even if it already has
    coordinates — unlike pre_evaluate's self-healing retry (design doc §39),
    which only fires when latitude/longitude are still null, this is for
    CORRECTING a coordinate that turned out to be wrong (proximity-accuracy
    fix — confirmed live: a property's geocoded point looked wrong on a map
    even though the destination POI and distance math were independently
    verified correct). Re-derives via the same geocode_with_fallback cascade
    used at intake, now with the plausibility-validation fix applied — a
    property whose only previous geocode was a validation-rejected
    wrong-sector match will legitimately fall back to a coarser (but
    honest) precision level, or to no coordinates at all if nothing passes
    validation, rather than keep silently returning a confidently-wrong
    sector-level point.

    Once coordinates change, every existing agent-sourced LOCATION-criterion
    score (found=true or false) across every evaluation report for this
    property's deals is stale and is cleared here, so the next "Prepare for
    Evaluation"/"Evaluate" click re-derives them against the corrected
    origin point. An analyst override (source="analyst") is left untouched.
    """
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

    old_lat, old_lon = prop.latitude, prop.longitude

    # Prefer the linked inventory's own resolved society/micro-market/
    # locality/city fields when available (the same, richer input set used
    # at intake, design doc §39) — falls back to the property's own
    # locality/city columns for a manually-created property with no
    # source_inventory_id.
    society_name = micro_market_name = locality_name = None
    city_name = prop.city
    if prop.source_inventory_id:
        ref = (
            await session.execute(
                select(PropguruInventoryReference).where(
                    PropguruInventoryReference.inventory_id == prop.source_inventory_id
                )
            )
        ).scalar_one_or_none()
        if ref:
            society_name = ref.society_name
            micro_market_name = ref.micro_market_name
            locality_name = ref.locality_name
            city_name = ref.city_name or prop.city
    if not locality_name:
        locality_name = prop.locality

    coords, precision = await resolve_location(
        session, society_name, micro_market_name, locality_name, city_name
    )

    cleared_scores = 0
    if coords:
        prop.latitude, prop.longitude = coords
        prop.geocode_precision = precision
        cleared_scores = await _clear_stale_location_scores(session, prop)

    await session.commit()
    await session.refresh(prop)
    return {
        "property_id": str(prop.id),
        "old_coordinates": {"latitude": old_lat, "longitude": old_lon},
        "new_coordinates": {"latitude": prop.latitude, "longitude": prop.longitude},
        "precision": precision,
        "changed": coords is not None and (old_lat, old_lon) != coords,
        "stale_location_scores_cleared": cleared_scores,
        "message": (
            f"Re-geocoded at {precision}-level precision — {cleared_scores} stale LOCATION "
            "score(s) cleared, will be re-derived on the next Prepare/Evaluate."
            if coords
            else "No plausible geocode found for this property's address at any precision "
            "level — coordinates left unchanged. Consider PATCH /properties/{property_id} "
            "with manually-verified latitude/longitude instead."
        ),
    }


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


class SaveResearchedMarketComp(BaseModel):
    locality: str
    property_type: str = "apartment"
    avg_price_per_sqft: float
    min_price_per_sqft: float | None = None
    max_price_per_sqft: float | None = None
    price_trend_6m_pct: float | None = None
    # Required, not optional — the whole point of this endpoint vs. the
    # seed-time placeholder methodology is a documented, diverse trail of
    # what was actually consulted (design doc / user request 2026-08-08).
    sources_consulted: str = Field(..., max_length=2000)
    data_source: str = Field("web research (diverse sources)", max_length=100)


@router.post("/market-comps/research", status_code=201)
async def save_researched_market_comp(
    req: SaveResearchedMarketComp,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Upsert a market comp from the propguru-market-analyst research agent
    (or an equivalent, equally-diligent manual entry) — sets verified=true,
    distinct from the seed-time placeholder methodology (design doc §11
    Phase 4) that produced a real, live ₹0→then-₹9.29Cr mispricing incident
    (2026-08-08, Amoda 2/OWNER2403): that methodology could derive a
    locality's "market rate" from a single sample property's own asking
    price divided by an assumed area, with no diversity of sources and no
    way to tell a placeholder from a real rate. This endpoint is deliberately
    the only way (besides a manual analyst PATCH) to mark a comp verified —
    the deterministic price-finalization gate requires this before pricing
    off it. Upserts by (locality, property_type) since a locality has at
    most one active comp per property type."""
    existing = (
        await session.execute(
            select(PropguruMarketComp).where(
                PropguruMarketComp.locality == req.locality,
                PropguruMarketComp.property_type == req.property_type,
            )
        )
    ).scalar_one_or_none()
    fields = {
        "avg_price_per_sqft": req.avg_price_per_sqft,
        "min_price_per_sqft": req.min_price_per_sqft,
        "max_price_per_sqft": req.max_price_per_sqft,
        "price_trend_6m_pct": req.price_trend_6m_pct,
        "data_source": req.data_source,
        "sources_consulted": req.sources_consulted,
        "verified": True,
        "as_of_date": date.today(),
    }
    if existing:
        for field, value in fields.items():
            setattr(existing, field, value)
        row = existing
    else:
        row = PropguruMarketComp(locality=req.locality, property_type=req.property_type, **fields)
        session.add(row)
    await session.commit()
    await session.refresh(row)
    return _comp_out(row)


class UpdateMarketComp(BaseModel):
    avg_price_per_sqft: float | None = None
    min_price_per_sqft: float | None = None
    max_price_per_sqft: float | None = None
    price_trend_6m_pct: float | None = None
    transaction_count_6m: int | None = None
    # matches PropguruMarketComp.data_source's String(100) column — without
    # this, an over-length value hits a raw DB StringDataRightTruncationError
    # (a 500), caught live 2026-08-08 while correcting the exact market comp
    # this whole fix is about.
    data_source: str | None = Field(None, max_length=100)
    # An analyst manually correcting a comp with real evidence is exactly as
    # trustworthy as the research agent — both set verified=true so the
    # deterministic price-finalization gate accepts it.
    verified: bool | None = None
    sources_consulted: str | None = None


@router.patch("/market-comps/{comp_id}")
async def update_market_comp(
    comp_id: str,
    req: UpdateMarketComp,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Correct a market comp — most of this table is seed-time-estimated
    placeholder data (design doc §11 Phase 4: 'estimated from
    propguru_inventory mirror', not real market data), and for a locality
    with only one sample property it can be a badly distorted echo of that
    same property's own asking price (found live 2026-08-08 — see the
    PRICE_ANCHOR_MISMATCH grader check in propguru_verifier.py). This is the
    correction endpoint every other master-data table already has (criteria
    weights, BRE rules, city/locality scores) — market comps were the one
    table with GET but no write path (design doc §22.2)."""
    try:
        cid = uuid.UUID(comp_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid comp_id")
    comp = (
        await session.execute(select(PropguruMarketComp).where(PropguruMarketComp.id == cid))
    ).scalar_one_or_none()
    if not comp:
        raise HTTPException(status_code=404, detail=f"Market comp '{comp_id}' not found")
    for field, value in req.model_dump(exclude_none=True).items():
        setattr(comp, field, value)
    await session.commit()
    await session.refresh(comp)
    return _comp_out(comp)


# ── BHK default carpet-area fallback sizes ─────────────────────────────────────
# Added 2026-08-08 — the exact fallback table that would have prevented the
# Amoda 2/OWNER2403 incident (a property with no carpet_area_sqft at all
# produced a silent ₹0 base_price). 9 rows, one per BHK config, seeded via
# /simulation/seed; Ops-editable here, same pattern as city/locality scores.


def _bhk_default_out(b: PropguruBhkDefaultSize) -> dict[str, Any]:
    return {
        "id": str(b.id),
        "bhk_value": b.bhk_value,
        "bhk_label": b.bhk_label,
        "default_carpet_sqft": b.default_carpet_sqft,
        "notes": b.notes,
        "updated_at": b.updated_at.isoformat(),
    }


@router.get("/bhk-default-sizes")
async def list_bhk_default_sizes(
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    rows = (
        (
            await session.execute(
                select(PropguruBhkDefaultSize).order_by(PropguruBhkDefaultSize.bhk_value)
            )
        )
        .scalars()
        .all()
    )
    return [_bhk_default_out(b) for b in rows]


class UpdateBhkDefaultSize(BaseModel):
    default_carpet_sqft: float | None = None
    notes: str | None = None


@router.put("/bhk-default-sizes/{bhk_id}")
async def update_bhk_default_size(
    bhk_id: str,
    req: UpdateBhkDefaultSize,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Correct a BHK's default fallback carpet area. Only affects FUTURE
    fallback lookups (a new deal created from an inventory with no known
    area) — never retroactively changes an already-set property's
    carpet_area_sqft, exactly like every other master-data correction in
    this system."""
    try:
        uid = uuid.UUID(bhk_id)
        row = (
            await session.execute(
                select(PropguruBhkDefaultSize).where(PropguruBhkDefaultSize.id == uid)
            )
        ).scalar_one_or_none()
    except ValueError:
        try:
            bhk_value = float(bhk_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid bhk_id — use a UUID or bhk_value")
        row = (
            await session.execute(
                select(PropguruBhkDefaultSize).where(PropguruBhkDefaultSize.bhk_value == bhk_value)
            )
        ).scalar_one_or_none()
    if not row:
        raise HTTPException(status_code=404, detail=f"BHK default size '{bhk_id}' not found")
    for field, value in req.model_dump(exclude_none=True).items():
        setattr(row, field, value)
    await session.commit()
    await session.refresh(row)
    return _bhk_default_out(row)


# Deal list moved to deals.py (Phase 2)
