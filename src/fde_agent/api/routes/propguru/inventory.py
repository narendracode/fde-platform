"""Propguru inventory mirror — MySQL (CRM, read-only) -> Postgres `propguru_inventory` schema.

Phase 1 of docs/propguru-inventory-evaluation-design.md §11. Deliberately minimal:
no duplicate resolution yet (§11 Phase 2), no deal/property linkage yet (Phase 3).
This module is the only place in the codebase that queries MySQL, and it only
ever SELECTs — see design doc §3.3 for why MySQL must stay strictly read-only,
and §9 for the PII risk that makes the column whitelist below non-negotiable.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from fde_agent.api.dependencies import verify_api_key
from fde_agent.db.models import PropguruInventoryReference, PropguruInventorySyncRun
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


@router.get("")
async def list_inventory(
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    result = await session.execute(
        select(PropguruInventoryReference).order_by(PropguruInventoryReference.synced_at.desc())
    )
    return [_reference_out(r) for r in result.scalars().all()]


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
