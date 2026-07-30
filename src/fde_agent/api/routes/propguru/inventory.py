"""Propguru inventory mirror — MySQL (CRM, read-only) -> Postgres `propguru_inventory` schema.

Phases 1-3 and 7 of docs/propguru-inventory-evaluation-design.md §11: syncs the
raw mirror (Phase 1), resolves duplicate submissions of the same unit to a
single canonical row (Phase 2, §3.5), promotes canonical inventories into
deals (Phase 3, §5.1), and records scraped/enriched field values (Phase 7,
§5.2). This module is the only place in the codebase that queries MySQL, and
it only ever SELECTs — see design doc §3.3 for why MySQL must stay strictly
read-only, and §9 for the PII risk that makes the column whitelist below
non-negotiable.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from fde_agent.agent.propguru_geo import geocode_address
from fde_agent.api.dependencies import verify_api_key
from fde_agent.db.models import (
    PropguruDeal,
    PropguruInventoryEnrichment,
    PropguruInventoryReference,
    PropguruInventorySyncRun,
    PropguruProperty,
)
from fde_agent.db.mysql_session import get_mysql_session
from fde_agent.db.session import get_session

router = APIRouter(prefix="/api/v1/propguru/inventory", tags=["propguru-inventory"])

# Whitelisted SELECT — `inventories` + the minimal locality/builder lookup chain
# (inventory_societies -> localities -> micro_markets -> cities) only. NEVER join
# customers, channel_partners financials, or any other table — that's where the
# real PII (PAN, bank details, mobile numbers) lives in this MySQL dump.
_INVENTORY_SELECT = """
    SELECT
        i.inventory_id, i.inventory_name, i.inventory_description, i.flat_number,
        i.floor_number, i.total_floor, i.initial_customer_asking_price,
        i.poc_type_id, pt.name AS poc_type_name,
        i.society_name_id, soc.name AS society_name, soc.builder AS builder,
        soc.age AS society_age_years, soc.acres_99_listing_url AS acres_99_listing_url,
        i.society_tower_id,
        loc.name AS locality_name, mm.name AS micro_market_name, city.name AS city_name,
        i.inventory_status_id, st.display_name AS inventory_status_name,
        i.is_duplicate, i.valuation_blocked_reason, i.updated_at AS mysql_updated_at
    FROM inventories i
    LEFT JOIN inventory_poc_types pt ON pt.id = i.poc_type_id
    LEFT JOIN inventory_societies soc ON soc.id = i.society_name_id
    LEFT JOIN localities loc ON loc.id = soc.locality_id
    LEFT JOIN micro_markets mm ON mm.id = loc.micro_market_id
    LEFT JOIN cities city ON city.id = mm.city_id
    LEFT JOIN inventory_status_types st ON st.id = i.inventory_status_id
"""
_INVENTORY_QUERY_ALL = text(_INVENTORY_SELECT)
_INVENTORY_QUERY_ONE = text(_INVENTORY_SELECT + " WHERE i.inventory_id = :inventory_id")


class SyncRequest(BaseModel):
    inventory_id: str | None = None  # sync a single record; omit to sync everything


def _sync_run_out(run: PropguruInventorySyncRun) -> dict[str, Any]:
    return {
        "id": str(run.id),
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "completed_at": run.completed_at.isoformat() if run.completed_at else None,
        "rows_seen": run.rows_seen,
        "rows_upserted": run.rows_upserted,
        "rows_failed": run.rows_failed,
        "error": run.error,
        "triggered_by": run.triggered_by,
    }


def _reference_out(r: PropguruInventoryReference) -> dict[str, Any]:
    return {
        "id": str(r.id),
        "inventory_id": r.inventory_id,
        "inventory_name": r.inventory_name,
        "inventory_description": r.inventory_description,
        "flat_number": r.flat_number,
        "floor_number": r.floor_number,
        "total_floor": r.total_floor,
        "initial_customer_asking_price": r.initial_customer_asking_price,
        "poc_type_name": r.poc_type_name,
        "society_name": r.society_name,
        "builder": r.builder,
        "society_age_years": r.society_age_years,
        "acres_99_listing_url": r.acres_99_listing_url,
        "society_tower_id": r.society_tower_id,
        "locality_name": r.locality_name,
        "micro_market_name": r.micro_market_name,
        "city_name": r.city_name,
        "inventory_status_name": r.inventory_status_name,
        "is_duplicate": r.is_duplicate,
        "valuation_blocked_reason": r.valuation_blocked_reason,
        "duplicate_group_key": r.duplicate_group_key,
        "is_canonical": r.is_canonical,
        "canonical_inventory_id": r.canonical_inventory_id,
        "canonical_selection_reason": r.canonical_selection_reason,
        "canonical_selected_at": r.canonical_selected_at.isoformat()
        if r.canonical_selected_at
        else None,
        "mysql_updated_at": r.mysql_updated_at.isoformat() if r.mysql_updated_at else None,
        "synced_at": r.synced_at.isoformat() if r.synced_at else None,
        "sync_status": r.sync_status,
    }


def _row_to_values(row: Any) -> dict[str, Any]:
    price = row["initial_customer_asking_price"]
    return dict(
        inventory_id=row["inventory_id"],
        inventory_name=row["inventory_name"],
        inventory_description=row["inventory_description"],
        flat_number=row["flat_number"],
        floor_number=row["floor_number"],
        total_floor=row["total_floor"],
        initial_customer_asking_price=float(price) if price is not None else None,
        poc_type_id=row["poc_type_id"],
        poc_type_name=row["poc_type_name"],
        society_name_id=row["society_name_id"],
        society_name=row["society_name"],
        builder=row["builder"],
        society_age_years=row["society_age_years"],
        acres_99_listing_url=row["acres_99_listing_url"],
        society_tower_id=row["society_tower_id"],
        locality_name=row["locality_name"],
        micro_market_name=row["micro_market_name"],
        city_name=row["city_name"],
        inventory_status_id=row["inventory_status_id"],
        inventory_status_name=row["inventory_status_name"],
        is_duplicate=bool(row["is_duplicate"]),
        valuation_blocked_reason=row["valuation_blocked_reason"],
        mysql_updated_at=row["mysql_updated_at"],
        synced_at=datetime.now(UTC),
        sync_status="synced",
    )


# ── Duplicate resolution (Phase 2, design doc §3.5) ─────────────────────────────
# Same physical unit can be submitted by multiple channel partners as separate
# inventory_ids. Exactly one per unit is "canonical" and eligible for promotion
# into a deal (Phase 3) — everything below is deterministic, not an LLM call,
# so the outcome is reproducible and auditable.

# Mandatory fields (design doc §4) — "accurate details" is operationalized as
# having all of these non-null/non-empty, not a fuzzy judgment call.
_MANDATORY_FIELDS = (
    "inventory_name",
    "inventory_description",
    "flat_number",
    "floor_number",
    "initial_customer_asking_price",
    "poc_type_id",
    "society_name_id",
    "society_tower_id",
)


def _group_key(r: PropguruInventoryReference) -> str:
    """Natural key for 'same physical unit' — society + tower + flat number."""
    flat = (r.flat_number or "").strip().lower()
    return f"soc{r.society_name_id}:tower{r.society_tower_id}:flat{flat}"


def _mandatory_fields_missing(r: PropguruInventoryReference) -> list[str]:
    missing = [f for f in _MANDATORY_FIELDS if getattr(r, f) in (None, "")]
    if r.valuation_blocked_reason:
        missing.append("valuation_blocked_reason (valuation blocked)")
    return missing


def _compute_canonical_assignments(rows: list[PropguruInventoryReference]) -> None:
    """Group `rows` by unit and mutate each row's duplicate_group_key /
    is_canonical / canonical_inventory_id / canonical_selection_reason in place.

    Pure function — no DB access, no I/O — so it's testable directly against
    plain constructed model instances (see tests/test_propguru_inventory.py).
    Deliberately recomputes every group on every call (idempotent); Phase 2
    does not yet freeze already-promoted groups, since propguru_deals has no
    source_inventory_id link to check against until Phase 3 exists.
    """
    now = datetime.now(UTC)
    groups: dict[str, list[PropguruInventoryReference]] = {}
    for r in rows:
        groups.setdefault(_group_key(r), []).append(r)

    for key, members in groups.items():
        for r in members:
            r.duplicate_group_key = key
            r.canonical_selected_at = now

        if len(members) == 1:
            solo = members[0]
            solo.is_canonical = True
            solo.canonical_inventory_id = None
            solo.canonical_selection_reason = "Only submission for this unit — no duplicates found."
            continue

        candidates = [r for r in members if not _mandatory_fields_missing(r)]
        excluded = [
            f"{r.inventory_id} (missing {', '.join(_mandatory_fields_missing(r))})"
            for r in members
            if _mandatory_fields_missing(r)
        ]

        if not candidates:
            reason = (
                f"No candidate passed the mandatory-field completeness check among "
                f"{len(members)} submissions for this unit — none promotable."
            )
            for r in members:
                r.is_canonical = False
                r.canonical_inventory_id = None
                r.canonical_selection_reason = reason
            continue

        winner = min(candidates, key=lambda r: r.initial_customer_asking_price)
        price_label = (
            f"₹{winner.initial_customer_asking_price / 100000:.1f}L"
            if winner.initial_customer_asking_price is not None
            else "unknown price"
        )
        reason = (
            f"lowest asking price {price_label} among {len(candidates)} valid candidate(s) "
            f"of {len(members)} submissions for this unit"
        )
        if excluded:
            reason += f" — excluded for incomplete data: {'; '.join(excluded)}"

        for r in members:
            r.is_canonical = r is winner
            r.canonical_inventory_id = None if r is winner else winner.inventory_id
            r.canonical_selection_reason = reason


async def _run_sync(
    pg_session: AsyncSession,
    mysql_session: AsyncSession,
    inventory_id: str | None,
    triggered_by: str,
) -> PropguruInventorySyncRun:
    run = PropguruInventorySyncRun(triggered_by=triggered_by, started_at=datetime.now(UTC))
    pg_session.add(run)
    await pg_session.flush()

    try:
        query = _INVENTORY_QUERY_ONE if inventory_id else _INVENTORY_QUERY_ALL
        params = {"inventory_id": inventory_id} if inventory_id else {}
        result = await mysql_session.execute(query, params)
        rows = result.mappings().all()
        run.rows_seen = len(rows)

        for row in rows:
            try:
                values = _row_to_values(row)
                stmt = pg_insert(PropguruInventoryReference).values(**values)
                stmt = stmt.on_conflict_do_update(
                    index_elements=["inventory_id"],
                    set_={k: v for k, v in values.items() if k != "inventory_id"},
                )
                # Isolate each row in a savepoint so one bad row can't poison the
                # rest of the batch (rolls back to here, not the whole session).
                async with pg_session.begin_nested():
                    await pg_session.execute(stmt)
                run.rows_upserted += 1
            except Exception:
                run.rows_failed += 1

    except Exception as exc:
        run.error = str(exc)

    # Recompute duplicate resolution across ALL synced rows (not just this
    # batch) — a duplicate sibling may have been synced in an earlier run.
    try:
        all_rows = (await pg_session.execute(select(PropguruInventoryReference))).scalars().all()
        _compute_canonical_assignments(list(all_rows))
    except Exception as exc:
        run.error = (run.error + "; " if run.error else "") + f"canonicalization failed: {exc}"

    run.completed_at = datetime.now(UTC)
    await pg_session.commit()
    return run


@router.post("/sync")
async def sync_inventory(
    req: SyncRequest = SyncRequest(),
    pg_session: AsyncSession = Depends(get_session),
    mysql_session: AsyncSession = Depends(get_mysql_session),
    _: str = Depends(verify_api_key),
):
    """Manually trigger a read-only sync from MySQL `inventories` into
    `propguru_inventory.reference`. Manual-only for now — Celery-scheduled
    automation is Phase 10 (design doc §11)."""
    triggered_by = "single_inventory" if req.inventory_id else "manual"
    run = await _run_sync(pg_session, mysql_session, req.inventory_id, triggered_by)
    return _sync_run_out(run)


# ── Inventory -> deal/property intake (Phase 3, design doc §11) ────────────────
# Deterministic field mapping, not an LLM agent — no judgment is required to
# copy known inventory fields onto the domain schema, consistent with the
# platform's existing trend of replacing agent workers with plain code wherever
# the task is fully structured (see pre_evaluate). Deliberately does NOT create
# an evaluation report here — that still happens lazily via the existing
# pre-evaluate endpoint when an analyst clicks "Evaluate", exactly as for any
# other deal; creating one at intake time would be premature.


def _property_code_for(inventory_id: str) -> str:
    return f"PROP-{inventory_id}"


def _deal_code_for(inventory_id: str) -> str:
    return f"DEAL-{inventory_id}"


def _address_line1_for(ref: PropguruInventoryReference) -> str:
    parts = [p for p in (ref.flat_number, ref.society_name) if p]
    return ", ".join(parts) if parts else (ref.inventory_name or ref.inventory_id)


@router.post("/{inventory_id}/create-deal")
async def create_deal_from_inventory(
    inventory_id: str,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Promote a canonical inventory record into a propguru_properties +
    propguru_deals row. Idempotent — calling again for the same inventory_id
    returns the existing property/deal instead of creating duplicates. Only
    the canonical submission for a unit (§3.5) may be promoted."""
    ref = (
        await session.execute(
            select(PropguruInventoryReference).where(
                PropguruInventoryReference.inventory_id == inventory_id
            )
        )
    ).scalar_one_or_none()
    if not ref:
        raise HTTPException(
            status_code=404, detail=f"Inventory '{inventory_id}' not found in the synced mirror"
        )

    if not ref.is_canonical:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Inventory '{inventory_id}' is not the canonical submission for its unit — "
                f"only the canonical row can be promoted to a deal. "
                f"Canonical: {ref.canonical_inventory_id or 'none (see canonical_selection_reason)'}."
            ),
        )

    existing_property = (
        await session.execute(
            select(PropguruProperty).where(PropguruProperty.source_inventory_id == inventory_id)
        )
    ).scalar_one_or_none()
    if existing_property:
        existing_deal = (
            await session.execute(
                select(PropguruDeal).where(PropguruDeal.property_id == existing_property.id)
            )
        ).scalar_one_or_none()
        return {
            "already_existed": True,
            "property_id": str(existing_property.id),
            "deal_id": str(existing_deal.id) if existing_deal else None,
            "deal_code": existing_deal.deal_code if existing_deal else None,
        }

    # Geocode once, at intake (Phase 8, design doc §5.3/§9.3) — cheap (~1-2s,
    # one Nominatim call) and cached on the property forever. Fail-open: a
    # geocoding miss never blocks deal creation, latitude/longitude just stay
    # None (matching how every other optional field here degrades).
    lat, lon = None, None
    geocode_query = ", ".join(
        p for p in (ref.society_name, ref.locality_name, ref.city_name, "India") if p
    )
    if geocode_query:
        try:
            coords = await geocode_address(geocode_query)
            if coords:
                lat, lon = coords
        except Exception:
            pass  # never let a geocoding failure block deal creation

    prop = PropguruProperty(
        property_code=_property_code_for(inventory_id),
        address_line1=_address_line1_for(ref),
        city=ref.city_name,
        locality=ref.locality_name,
        # inventories are unit/flat records — no independent_house signal exists
        # in the mandatory field set yet, so "apartment" is the safe default.
        property_type="apartment",
        floor_number=ref.floor_number,
        total_floors=ref.total_floor,
        building_age_years=ref.society_age_years,
        builder=ref.builder,
        latitude=lat,
        longitude=lon,
        source_inventory_id=inventory_id,
    )
    session.add(prop)
    await session.flush()

    deal = PropguruDeal(
        deal_code=_deal_code_for(inventory_id),
        property_id=prop.id,
        stage="lead",
        lead_source="propguru_inventory_sync",
        notes=f"Auto-created from canonical inventory {inventory_id} ({ref.inventory_name or 'unnamed'}).",
    )
    session.add(deal)
    await session.commit()
    await session.refresh(prop)
    await session.refresh(deal)

    return {
        "already_existed": False,
        "property_id": str(prop.id),
        "deal_id": str(deal.id),
        "deal_code": deal.deal_code,
    }


@router.get("")
async def list_inventory(
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    result = await session.execute(
        select(PropguruInventoryReference).order_by(PropguruInventoryReference.synced_at.desc())
    )
    refs = result.scalars().all()

    # Look up already-created deals so the UI can offer "View Deal" instead of
    # "Create Deal" (Phase 3) — avoids accidentally promoting the same
    # inventory into a second deal.
    prop_result = await session.execute(
        select(PropguruProperty).where(PropguruProperty.source_inventory_id.isnot(None))
    )
    props_by_inventory_id = {p.source_inventory_id: p for p in prop_result.scalars().all()}
    deals_by_property_id: dict[Any, PropguruDeal] = {}
    if props_by_inventory_id:
        deal_result = await session.execute(
            select(PropguruDeal).where(
                PropguruDeal.property_id.in_([p.id for p in props_by_inventory_id.values()])
            )
        )
        deals_by_property_id = {d.property_id: d for d in deal_result.scalars().all()}

    # Enrichment progress per inventory (Phase 7) — powers the "N fields found"
    # indicator on the Inventory list without a separate call per row.
    enrichment_counts_result = await session.execute(
        select(PropguruInventoryEnrichment.inventory_id, func.count()).group_by(
            PropguruInventoryEnrichment.inventory_id
        )
    )
    enrichment_counts = dict(enrichment_counts_result.all())

    out = []
    for r in refs:
        item = _reference_out(r)
        prop = props_by_inventory_id.get(r.inventory_id)
        deal = deals_by_property_id.get(prop.id) if prop else None
        item["linked_deal_id"] = str(deal.id) if deal else None
        item["linked_deal_code"] = deal.deal_code if deal else None
        item["enrichment_count"] = enrichment_counts.get(r.inventory_id, 0)
        out.append(item)
    return out


@router.get("/sync-runs")
async def list_sync_runs(
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    result = await session.execute(
        select(PropguruInventorySyncRun)
        .order_by(PropguruInventorySyncRun.started_at.desc())
        .limit(20)
    )
    return [_sync_run_out(r) for r in result.scalars().all()]


# ── Enrichment (Phase 7, design doc §5.2 / §11) ─────────────────────────────────
# Fields the enrichment agent looks for — see agents/configs/propguru-enrichment-scraper.yaml.
# Deliberately excludes anything already populated by the Phase 1 mirror
# (sunlight_score, total_floor are real MySQL columns) except as a gap-filler
# when those happen to be null.


def _enrichment_out(e: PropguruInventoryEnrichment) -> dict[str, Any]:
    return {
        "id": str(e.id),
        "inventory_id": e.inventory_id,
        "field_name": e.field_name,
        "value": e.value,
        "confidence": e.confidence,
        "source_url": e.source_url,
        "source_type": e.source_type,
        "scraped_at": e.scraped_at.isoformat() if e.scraped_at else None,
        "verified_by_analyst": e.verified_by_analyst,
        "verified_at": e.verified_at.isoformat() if e.verified_at else None,
    }


class SaveEnrichmentRequest(BaseModel):
    field_name: str
    value: str | None = None
    confidence: float | None = None
    source_url: str | None = None
    source_type: str = "web_search"


class VerifyEnrichmentRequest(BaseModel):
    value: str | None = None  # optional correction — if omitted, verifies the scraped value as-is


@router.get("/{inventory_id}")
async def get_inventory_detail(
    inventory_id: str,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Single inventory record: mandatory/mirrored fields + current enrichment
    state, in one call — what propguru_get_inventory_details (the enrichment
    agent's tool) reads."""
    ref = (
        await session.execute(
            select(PropguruInventoryReference).where(
                PropguruInventoryReference.inventory_id == inventory_id
            )
        )
    ).scalar_one_or_none()
    if not ref:
        raise HTTPException(
            status_code=404, detail=f"Inventory '{inventory_id}' not found in the synced mirror"
        )

    enrichment_rows = (
        (
            await session.execute(
                select(PropguruInventoryEnrichment).where(
                    PropguruInventoryEnrichment.inventory_id == inventory_id
                )
            )
        )
        .scalars()
        .all()
    )
    result = _reference_out(ref)
    result["enrichment"] = {e.field_name: _enrichment_out(e) for e in enrichment_rows}
    return result


@router.get("/{inventory_id}/enrichment")
async def list_inventory_enrichment(
    inventory_id: str,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    rows = (
        (
            await session.execute(
                select(PropguruInventoryEnrichment).where(
                    PropguruInventoryEnrichment.inventory_id == inventory_id
                )
            )
        )
        .scalars()
        .all()
    )
    return [_enrichment_out(r) for r in rows]


@router.post("/{inventory_id}/enrichment")
async def save_inventory_enrichment(
    inventory_id: str,
    req: SaveEnrichmentRequest,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Upsert one scraped field. Never written to `reference` — always here,
    keyed by field, so a scrape is always distinguishable from a real MySQL
    value (§5.2). An analyst-verified field is protected from being silently
    overwritten by a later scrape — same discipline as source='analyst' scores
    elsewhere in this app."""
    ref = (
        await session.execute(
            select(PropguruInventoryReference).where(
                PropguruInventoryReference.inventory_id == inventory_id
            )
        )
    ).scalar_one_or_none()
    if not ref:
        raise HTTPException(
            status_code=404, detail=f"Inventory '{inventory_id}' not found in the synced mirror"
        )

    existing = (
        await session.execute(
            select(PropguruInventoryEnrichment).where(
                PropguruInventoryEnrichment.inventory_id == inventory_id,
                PropguruInventoryEnrichment.field_name == req.field_name,
            )
        )
    ).scalar_one_or_none()

    if existing and existing.verified_by_analyst:
        return _enrichment_out(existing)  # protected — no-op

    now = datetime.now(UTC)
    if existing:
        existing.value = req.value
        existing.confidence = req.confidence
        existing.source_url = req.source_url
        existing.source_type = req.source_type
        existing.scraped_at = now
        row = existing
    else:
        row = PropguruInventoryEnrichment(
            inventory_id=inventory_id,
            field_name=req.field_name,
            value=req.value,
            confidence=req.confidence,
            source_url=req.source_url,
            source_type=req.source_type,
            scraped_at=now,
        )
        session.add(row)
    await session.commit()
    await session.refresh(row)
    return _enrichment_out(row)


@router.patch("/{inventory_id}/enrichment/{field_name}/verify")
async def verify_inventory_enrichment(
    inventory_id: str,
    field_name: str,
    req: VerifyEnrichmentRequest,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Analyst confirms (or corrects) a scraped field. Once verified, the
    field is protected from being overwritten by a future scrape."""
    row = (
        await session.execute(
            select(PropguruInventoryEnrichment).where(
                PropguruInventoryEnrichment.inventory_id == inventory_id,
                PropguruInventoryEnrichment.field_name == field_name,
            )
        )
    ).scalar_one_or_none()
    if not row:
        raise HTTPException(
            status_code=404,
            detail=f"No enrichment field '{field_name}' found for inventory '{inventory_id}'",
        )
    if req.value is not None:
        row.value = req.value
    row.verified_by_analyst = True
    row.verified_at = datetime.now(UTC)
    await session.commit()
    await session.refresh(row)
    return _enrichment_out(row)
