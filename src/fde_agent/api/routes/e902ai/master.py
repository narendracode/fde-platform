"""E902AI master data — read endpoints for client companies, users, and
the simulated ERP/CRM mirror (products, locations, customers, sales
history, promotions, sync-run audit log, holiday calendar).

No agent/forecast logic here — this module exists purely so the Master
Data page (design doc §11) can display what a sync produced and prove
tenant scoping actually holds. Every list endpoint requires
`client_company_id` explicitly (see design doc §13's Phase 0/1
implementation note on why this isn't yet the tenant-scoped-by-auth
boundary Section 9.1 describes for eventual planner-facing pages).
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from fde_agent.db.models import (
    E902aiClientCompany,
    E902aiHolidayCalendar,
    E902aiIntegrationCustomer,
    E902aiIntegrationLocation,
    E902aiIntegrationProduct,
    E902aiIntegrationPromotion,
    E902aiIntegrationSalesHistory,
    E902aiIntegrationSyncRun,
    E902aiUser,
)
from fde_agent.db.session import get_session

router = APIRouter(prefix="/api/v1/e902ai", tags=["e902ai"])


def _parse_company_id(client_company_id: str) -> uuid.UUID:
    try:
        return uuid.UUID(client_company_id)
    except ValueError:
        raise HTTPException(422, "client_company_id must be a UUID") from None


@router.get("/client-companies")
async def list_client_companies(session: AsyncSession = Depends(get_session)):
    rows = (
        (await session.execute(select(E902aiClientCompany).order_by(E902aiClientCompany.name)))
        .scalars()
        .all()
    )
    out = []
    for c in rows:
        user_count = len(
            (await session.execute(select(E902aiUser).where(E902aiUser.client_company_id == c.id)))
            .scalars()
            .all()
        )
        out.append(
            {
                "id": str(c.id),
                "name": c.name,
                "industry_vertical": c.industry_vertical,
                "primary_contact_email": c.primary_contact_email,
                "timezone": c.timezone,
                "forecast_granularity": c.forecast_granularity,
                "api_key": c.api_key,
                "is_active": c.is_active,
                "user_count": user_count,
            }
        )
    return {"items": out}


@router.get("/client-companies/{client_company_id}")
async def get_client_company(client_company_id: str, session: AsyncSession = Depends(get_session)):
    cid = _parse_company_id(client_company_id)
    company = (
        await session.execute(select(E902aiClientCompany).where(E902aiClientCompany.id == cid))
    ).scalar_one_or_none()
    if not company:
        raise HTTPException(404, "Client company not found")
    users = (
        (await session.execute(select(E902aiUser).where(E902aiUser.client_company_id == cid)))
        .scalars()
        .all()
    )
    return {
        "id": str(company.id),
        "name": company.name,
        "industry_vertical": company.industry_vertical,
        "primary_contact_email": company.primary_contact_email,
        "timezone": company.timezone,
        "forecast_granularity": company.forecast_granularity,
        "api_key": company.api_key,
        "is_active": company.is_active,
        "users": [
            {"id": str(u.id), "name": u.name, "email": u.email, "role": u.role} for u in users
        ],
    }


@router.get("/products")
async def list_products(
    client_company_id: str = Query(...),
    limit: int = Query(50, ge=1, le=500),
    session: AsyncSession = Depends(get_session),
):
    cid = _parse_company_id(client_company_id)
    rows = (
        (
            await session.execute(
                select(E902aiIntegrationProduct)
                .where(E902aiIntegrationProduct.client_company_id == cid)
                .order_by(E902aiIntegrationProduct.sku_code)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return {
        "items": [
            {
                "sku_code": p.sku_code,
                "sku_name": p.sku_name,
                "category": p.category,
                "subcategory": p.subcategory,
                "brand": p.brand,
                "unit_of_measure": p.unit_of_measure,
                "case_pack_size": p.case_pack_size,
                "launch_date": p.launch_date.isoformat() if p.launch_date else None,
                "discontinuation_date": p.discontinuation_date.isoformat()
                if p.discontinuation_date
                else None,
                "source_system": p.source_system,
                "synced_at": p.synced_at.isoformat() if p.synced_at else None,
            }
            for p in rows
        ],
        "total": len(rows),
    }


@router.get("/locations")
async def list_locations(
    client_company_id: str = Query(...),
    session: AsyncSession = Depends(get_session),
):
    cid = _parse_company_id(client_company_id)
    rows = (
        (
            await session.execute(
                select(E902aiIntegrationLocation)
                .where(E902aiIntegrationLocation.client_company_id == cid)
                .order_by(E902aiIntegrationLocation.location_code)
            )
        )
        .scalars()
        .all()
    )
    return {
        "items": [
            {
                "location_code": location.location_code,
                "location_name": location.location_name,
                "location_type": location.location_type,
                "region": location.region,
                "country": location.country,
                "source_system": location.source_system,
                "synced_at": location.synced_at.isoformat() if location.synced_at else None,
            }
            for location in rows
        ]
    }


@router.get("/customers")
async def list_customers(
    client_company_id: str = Query(...),
    session: AsyncSession = Depends(get_session),
):
    cid = _parse_company_id(client_company_id)
    rows = (
        (
            await session.execute(
                select(E902aiIntegrationCustomer)
                .where(E902aiIntegrationCustomer.client_company_id == cid)
                .order_by(E902aiIntegrationCustomer.customer_code)
            )
        )
        .scalars()
        .all()
    )
    return {
        "items": [
            {
                "customer_code": c.customer_code,
                "customer_name": c.customer_name,
                "channel": c.channel,
                "sales_org": c.sales_org,
                "region": c.region,
                "source_system": c.source_system,
                "synced_at": c.synced_at.isoformat() if c.synced_at else None,
            }
            for c in rows
        ]
    }


@router.get("/sales-history")
async def list_sales_history(
    client_company_id: str = Query(...),
    sku_code: str | None = Query(None),
    location_code: str | None = Query(None),
    limit: int = Query(50, ge=1, le=2000),
    session: AsyncSession = Depends(get_session),
):
    cid = _parse_company_id(client_company_id)
    stmt = select(E902aiIntegrationSalesHistory).where(
        E902aiIntegrationSalesHistory.client_company_id == cid
    )
    if sku_code:
        stmt = stmt.where(E902aiIntegrationSalesHistory.sku_code == sku_code)
    if location_code:
        stmt = stmt.where(E902aiIntegrationSalesHistory.location_code == location_code)
    rows = (
        (
            await session.execute(
                stmt.order_by(desc(E902aiIntegrationSalesHistory.period)).limit(limit)
            )
        )
        .scalars()
        .all()
    )
    total = (
        (
            await session.execute(
                select(E902aiIntegrationSalesHistory.id).where(
                    E902aiIntegrationSalesHistory.client_company_id == cid
                )
            )
        )
        .scalars()
        .all()
    )
    return {
        "items": [
            {
                "sku_code": h.sku_code,
                "location_code": h.location_code,
                "customer_code": h.customer_code or None,
                "period": h.period,
                "units_sold": h.units_sold,
                "net_revenue": h.net_revenue,
                "list_price": h.list_price,
                "promo_flag": h.promo_flag,
            }
            for h in rows
        ],
        "total_rows": len(total),
    }


@router.get("/promotions")
async def list_promotions(
    client_company_id: str = Query(...),
    session: AsyncSession = Depends(get_session),
):
    cid = _parse_company_id(client_company_id)
    rows = (
        (
            await session.execute(
                select(E902aiIntegrationPromotion)
                .where(E902aiIntegrationPromotion.client_company_id == cid)
                .order_by(E902aiIntegrationPromotion.start_date)
            )
        )
        .scalars()
        .all()
    )
    return {
        "items": [
            {
                "sku_code": p.sku_code,
                "category": p.category,
                "location_code": p.location_code,
                "start_date": p.start_date.isoformat(),
                "end_date": p.end_date.isoformat(),
                "promo_type": p.promo_type,
                "discount_pct": p.discount_pct,
            }
            for p in rows
        ]
    }


@router.get("/holiday-calendar")
async def list_holiday_calendar(
    client_company_id: str = Query(...),
    session: AsyncSession = Depends(get_session),
):
    cid = _parse_company_id(client_company_id)
    rows = (
        (
            await session.execute(
                select(E902aiHolidayCalendar)
                .where(E902aiHolidayCalendar.client_company_id == cid)
                .order_by(E902aiHolidayCalendar.holiday_date)
            )
        )
        .scalars()
        .all()
    )
    return {
        "items": [
            {
                "country": h.country,
                "holiday_date": h.holiday_date.isoformat(),
                "holiday_name": h.holiday_name,
                "demand_impact_hint": h.demand_impact_hint,
            }
            for h in rows
        ]
    }


@router.get("/integrations/sync-runs")
async def list_sync_runs(
    client_company_id: str = Query(...),
    limit: int = Query(20, ge=1, le=100),
    session: AsyncSession = Depends(get_session),
):
    cid = _parse_company_id(client_company_id)
    rows = (
        (
            await session.execute(
                select(E902aiIntegrationSyncRun)
                .where(E902aiIntegrationSyncRun.client_company_id == cid)
                .order_by(desc(E902aiIntegrationSyncRun.started_at))
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return {
        "items": [
            {
                "id": str(r.id),
                "source_system": r.source_system,
                "started_at": r.started_at.isoformat() if r.started_at else None,
                "completed_at": r.completed_at.isoformat() if r.completed_at else None,
                "rows_seen": r.rows_seen,
                "rows_upserted": r.rows_upserted,
                "rows_failed": r.rows_failed,
                "error": r.error,
                "triggered_by": r.triggered_by,
            }
            for r in rows
        ]
    }


@router.get("/integrations/readiness")
async def integration_readiness(
    client_company_id: str = Query(...),
    session: AsyncSession = Depends(get_session),
):
    """Pure read of current counts — the design doc §8.5 readiness gate
    (minimum sales-history depth, etc.) is a Phase 2+ concern once forecast
    runs exist; this endpoint only reports what's synced so far."""
    cid = _parse_company_id(client_company_id)
    product_count = len(
        (
            await session.execute(
                select(E902aiIntegrationProduct.id).where(
                    E902aiIntegrationProduct.client_company_id == cid
                )
            )
        )
        .scalars()
        .all()
    )
    location_count = len(
        (
            await session.execute(
                select(E902aiIntegrationLocation.id).where(
                    E902aiIntegrationLocation.client_company_id == cid
                )
            )
        )
        .scalars()
        .all()
    )
    customer_count = len(
        (
            await session.execute(
                select(E902aiIntegrationCustomer.id).where(
                    E902aiIntegrationCustomer.client_company_id == cid
                )
            )
        )
        .scalars()
        .all()
    )
    sales_history_count = len(
        (
            await session.execute(
                select(E902aiIntegrationSalesHistory.id).where(
                    E902aiIntegrationSalesHistory.client_company_id == cid
                )
            )
        )
        .scalars()
        .all()
    )
    return {
        "product_count": product_count,
        "location_count": location_count,
        "customer_count": customer_count,
        "sales_history_row_count": sales_history_count,
        "erp_synced": product_count > 0 and location_count > 0,
        "crm_synced": customer_count > 0,
    }
