"""E902AI simulation control endpoints (demo mode only).

Simulates the "connect existing business systems" step of the customer's
described onboarding journey (design doc §5.1/§11) — there is no real SAP/
Oracle EBS/Salesforce reachable in this environment (same situation
Propguru was in before its seeded MySQL mirror), so each button on
`/e902ai/master` deterministically generates and upserts ERP/CRM-shaped
synthetic rows directly into the `e902ai_integration` tables, exactly as a
real nightly extract would. See docs/e902ai-demand-forecasting-design.md
§11 for the full design rationale (determinism, idempotency, tenant
isolation) — the short version: every generated value is derived from a
seeded hash of (client_company_id, entity index), never `random`, and
every insert is an upsert keyed on the table's natural key, so re-clicking
a sync button is always safe.
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import UTC, date, datetime
from math import pi, sin
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from fde_agent.api.dependencies import verify_api_key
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

_VALID_SOURCE_SYSTEMS = {"sap_erp", "salesforce_crm"}

# ── Deterministic generation helpers (same pattern as
#    scripts/generate_synthetic_documents.py — seeded sha256, never random,
#    so re-syncing the same company always regenerates the identical data) ──


def _stable_int(*parts: str) -> int:
    digest = hashlib.sha256("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()
    return int(digest[:12], 16)


def _pick(options: list, *seed_parts: str):
    return options[_stable_int(*seed_parts) % len(options)]


# ── Demo client companies (design doc §11.2 — two, deliberately, so
#    tenant isolation is something the Master Data page can visibly prove) ──

_DEMO_COMPANIES = [
    {
        "name": "Northfield Foods Ltd",
        "industry_vertical": "FMCG - Food & Beverage",
        "primary_contact_email": "ops@northfieldfoods.example",
        "timezone": "America/Chicago",
        "country": "United States",
    },
    {
        "name": "Everclean Home Care",
        "industry_vertical": "FMCG - Household & Personal Care",
        "primary_contact_email": "planning@evercleanhc.example",
        "timezone": "Europe/London",
        "country": "United Kingdom",
    },
]

_DEMO_USERS = [
    {"name": "Priya Nair", "role": "demand_planner"},
    {"name": "Marcus Webb", "role": "ops_lead"},
    {"name": "Dana Ferreira", "role": "company_admin"},
]

_CATEGORY_SKUS: dict[str, list[str]] = {
    "Beverages": ["Sparkling Water", "Cold Brew Coffee", "Energy Drink", "Fruit Juice", "Iced Tea"],
    "Snacks": ["Potato Chips", "Trail Mix", "Granola Bar", "Pretzels", "Popcorn"],
    "Personal Care": ["Shampoo", "Body Wash", "Toothpaste", "Deodorant", "Hand Soap"],
    "Household Cleaning": ["Dish Soap", "Surface Spray", "Laundry Detergent", "Glass Cleaner"],
    "Breakfast Foods": ["Cereal", "Oatmeal", "Pancake Mix", "Granola"],
}
_BRANDS = ["Aurora", "Everline", "Norton & Co.", "Brightwell", "Cascade Home", "Marlowe"]
_CASE_PACKS = [6, 12, 24]
_UOM = ["EA", "CASE"]

_LOCATION_TYPES = ["plant", "distribution_center", "distribution_center", "manufacturing_partner"]
_REGIONS = ["North", "South", "East", "West", "Central"]

_CHANNELS = ["direct", "distributor", "modern_trade", "ecommerce"]
_SALES_ORGS = ["Retail Division", "Wholesale Division", "Export Division"]

_PROMO_TYPES = ["price_discount", "display", "bundle"]

# company.timezone is the only geography hint stored on E902aiClientCompany
# (no dedicated country column) — map the demo companies' own timezones
# back to a real country name for location/holiday generation, rather than
# deriving one incorrectly from the timezone string itself (e.g.
# "America/Chicago".split("/")[-1] would wrongly produce "Chicago").
_COUNTRY_BY_TIMEZONE = {
    "America/Chicago": "United States",
    "Europe/London": "United Kingdom",
}


def _country_from_timezone(tz: str) -> str:
    return _COUNTRY_BY_TIMEZONE.get(tz, "United States")


def _generate_products(client_company_id: str, count: int = 30) -> list[dict[str, Any]]:
    categories = list(_CATEGORY_SKUS.keys())
    today = date.today()
    out = []
    for i in range(count):
        category = _pick(categories, client_company_id, "product", str(i), "category")
        subcat = _pick(_CATEGORY_SKUS[category], client_company_id, "product", str(i), "subcat")
        brand = _pick(_BRANDS, client_company_id, "product", str(i), "brand")
        launch_offset_months = _stable_int(client_company_id, "product", str(i), "launch") % 48
        # A handful of genuinely new SKUs (launched within the trailing 2
        # months) — the "no full seasonal cycle of history yet" scenario
        # design doc §7.1/§8.5 explicitly names, not an edge case left
        # undesigned.
        if i % 11 == 0:
            launch_offset_months = _stable_int(client_company_id, "product", str(i), "recent") % 2
        launch_date = date(today.year, today.month, 1)
        month_index = launch_date.month - 1 - launch_offset_months
        launch_date = date(
            launch_date.year + month_index // 12,
            (month_index % 12) + 1,
            1,
        )
        discontinued = i == count - 1  # exactly one discontinued SKU, for realism
        out.append(
            {
                "client_company_id": client_company_id,
                "sku_code": f"SKU-{i + 1:04d}",
                "sku_name": f"{brand} {subcat} {_pick(['Original', 'Classic', 'Family Pack', 'Value Size'], client_company_id, str(i))}",
                "category": category,
                "subcategory": subcat,
                "brand": brand,
                "unit_of_measure": _pick(_UOM, client_company_id, "product", str(i), "uom"),
                "case_pack_size": _pick(_CASE_PACKS, client_company_id, "product", str(i), "pack"),
                "launch_date": launch_date,
                "discontinuation_date": today if discontinued else None,
                "source_system": "sap_erp",
            }
        )
    return out


def _generate_locations(
    client_company_id: str, country: str, count: int = 6
) -> list[dict[str, Any]]:
    out = []
    for i in range(count):
        loc_type = _pick(_LOCATION_TYPES, client_company_id, "location", str(i), "type")
        region = _pick(_REGIONS, client_company_id, "location", str(i), "region")
        out.append(
            {
                "client_company_id": client_company_id,
                "location_code": f"LOC-{i + 1:03d}",
                "location_name": f"{region} {loc_type.replace('_', ' ').title()}",
                "location_type": loc_type,
                "region": region,
                "country": country,
                "source_system": "sap_erp",
            }
        )
    return out


def _generate_customers(
    client_company_id: str, region_pool: list[str], count: int = 8
) -> list[dict[str, Any]]:
    out = []
    for i in range(count):
        channel = _pick(_CHANNELS, client_company_id, "customer", str(i), "channel")
        region = (
            _pick(region_pool, client_company_id, "customer", str(i), "region")
            if region_pool
            else None
        )
        out.append(
            {
                "client_company_id": client_company_id,
                "customer_code": f"CUST-{i + 1:03d}",
                "customer_name": f"{_pick(['Meridian', 'Beacon', 'Harborline', 'Crestview', 'Union', 'Parkside', 'Redwood', 'Northgate'], client_company_id, str(i))} {channel.replace('_', ' ').title()}",
                "channel": channel,
                "sales_org": _pick(_SALES_ORGS, client_company_id, "customer", str(i), "org"),
                "region": region,
                "source_system": "salesforce_crm",
            }
        )
    return out


def _trailing_months(n: int) -> list[str]:
    """Last n months as 'YYYY-MM' strings, oldest first. Monthly grain
    regardless of a company's configured forecast_granularity — a
    deliberate volume-control simplification (design doc §13 Phase 0/1
    implementation notes)."""
    today = date.today()
    months = []
    for offset in range(n - 1, -1, -1):
        idx = today.month - 1 - offset
        y = today.year + idx // 12
        m = (idx % 12) + 1
        months.append(f"{y:04d}-{m:02d}")
    return months


def _generate_promotions(
    client_company_id: str, products: list[dict], months: list[str]
) -> list[dict[str, Any]]:
    out = []
    promo_products = [p for p in products if p["discontinuation_date"] is None][:12]
    for i, product in enumerate(promo_products[::3]):  # every 3rd -> ~4 promos
        period = _pick(months[-9:], client_company_id, "promo", str(i), "period")
        y, m = int(period[:4]), int(period[5:7])
        promo_type = _pick(_PROMO_TYPES, client_company_id, "promo", str(i), "type")
        out.append(
            {
                "client_company_id": client_company_id,
                "sku_code": product["sku_code"],
                "category": None,
                "location_code": None,
                "start_date": date(y, m, 1),
                "end_date": date(y, m, 28),
                "promo_type": promo_type,
                "discount_pct": 10.0 + (_stable_int(client_company_id, "promo", str(i), "pct") % 21)
                if promo_type == "price_discount"
                else None,
                "source_system": "sap_erp",
            }
        )
    return out


def _generate_sales_history(
    client_company_id: str,
    products: list[dict],
    locations: list[dict],
    customers: list[dict],
    promotions: list[dict],
) -> list[dict[str, Any]]:
    months = _trailing_months(24)
    promo_periods_by_sku: dict[str, set[str]] = {}
    for promo in promotions:
        sku = promo["sku_code"]
        for period in months:
            y, m = int(period[:4]), int(period[5:7])
            if promo["start_date"] <= date(y, m, 1) <= promo["end_date"]:
                promo_periods_by_sku.setdefault(sku, set()).add(period)

    out: list[dict[str, Any]] = []
    active_products = [p for p in products if p["discontinuation_date"] is None]

    for p_idx, product in enumerate(active_products):
        sku = product["sku_code"]
        launch_month = f"{product['launch_date'].year:04d}-{product['launch_date'].month:02d}"
        base_volume = 150 + (_stable_int(client_company_id, sku, "base_volume") % 850)
        list_price = round(2.0 + (_stable_int(client_company_id, sku, "price") % 1800) / 100.0, 2)
        seasonal_phase = _stable_int(client_company_id, sku, "phase") % 12
        trend_pct = (_stable_int(client_company_id, sku, "trend") % 21 - 10) / 1000.0  # ±1%/month

        # 2-3 "home" locations per SKU (not sold everywhere) — keeps row
        # counts in the low thousands rather than a full cross product.
        home_count = 2 + (_stable_int(client_company_id, sku, "home_count") % 2)
        home_locations = sorted(
            {
                _pick(locations, client_company_id, sku, "home", str(k))["location_code"]
                for k in range(home_count)
            }
        )

        for loc_code in home_locations:
            for m_idx, period in enumerate(months):
                if period < launch_month:
                    continue  # SKU didn't exist yet this period
                seasonal = 1.0 + 0.3 * sin(2 * pi * (m_idx + seasonal_phase) / 12)
                trend = 1.0 + trend_pct * m_idx
                noise = (
                    0.9
                    + (_stable_int(client_company_id, sku, loc_code, period, "noise") % 21) / 100.0
                )
                is_promo = period in promo_periods_by_sku.get(sku, set())
                promo_lift = 1.25 if is_promo else 1.0
                units = max(0.0, round(base_volume * seasonal * trend * noise * promo_lift, 1))
                effective_price = round(list_price * (0.85 if is_promo else 1.0), 2)
                out.append(
                    {
                        "client_company_id": client_company_id,
                        "sku_code": sku,
                        "location_code": loc_code,
                        "customer_code": "",
                        "period": period,
                        "units_sold": units,
                        "net_revenue": round(units * effective_price, 2),
                        "list_price": list_price,
                        "promo_flag": is_promo,
                        "source_system": "sap_erp",
                    }
                )

        # Key-account detail for a small subset of SKUs (top 3 by index) x
        # 1 specific customer x trailing 6 months — exercises customer_code
        # without exploding total volume (design doc §13 implementation note).
        if p_idx < 3 and customers and home_locations:
            key_customer = customers[
                _stable_int(client_company_id, sku, "key_cust") % len(customers)
            ]
            for period in months[-6:]:
                if period < launch_month:
                    continue
                units = round(base_volume * 0.15, 1)
                out.append(
                    {
                        "client_company_id": client_company_id,
                        "sku_code": sku,
                        "location_code": home_locations[0],
                        "customer_code": key_customer["customer_code"],
                        "period": period,
                        "units_sold": units,
                        "net_revenue": round(units * list_price, 2),
                        "list_price": list_price,
                        "promo_flag": period in promo_periods_by_sku.get(sku, set()),
                        "source_system": "sap_erp",
                    }
                )
    return out


_HOLIDAY_TEMPLATES = [
    ("New Year's Day", 1, 1, "suppress"),
    ("Spring Promotion Week", 3, 15, "surge"),
    ("Summer Peak", 7, 4, "surge"),
    ("Back to School", 9, 1, "surge"),
    ("Year-End Holidays", 12, 24, "surge"),
]


def _generate_holiday_calendar(client_company_id: str, country: str) -> list[dict[str, Any]]:
    today = date.today()
    out = []
    for name, month, day, hint in _HOLIDAY_TEMPLATES:
        out.append(
            {
                "client_company_id": client_company_id,
                "country": country,
                "holiday_date": date(today.year, month, day),
                "holiday_name": name,
                "demand_impact_hint": hint,
            }
        )
    return out


# ── Endpoints ─────────────────────────────────────────────────────────────


class SeedCompaniesResponse(BaseModel):
    companies: list[dict[str, Any]]


@router.post("/simulation/seed-companies", response_model=SeedCompaniesResponse)
async def seed_demo_client_companies(
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Idempotent — creates the 2 demo client companies (+ users + a small
    holiday calendar) if they don't already exist by name; returns all of
    them either way. See design doc §11.2 for why 2, not 1."""
    created = []
    for demo in _DEMO_COMPANIES:
        existing = (
            await session.execute(
                select(E902aiClientCompany).where(E902aiClientCompany.name == demo["name"])
            )
        ).scalar_one_or_none()
        if existing:
            created.append(existing)
            continue

        company = E902aiClientCompany(
            name=demo["name"],
            industry_vertical=demo["industry_vertical"],
            primary_contact_email=demo["primary_contact_email"],
            timezone=demo["timezone"],
            api_key=secrets.token_hex(24),
        )
        session.add(company)
        await session.flush()

        for u in _DEMO_USERS:
            session.add(
                E902aiUser(
                    client_company_id=company.id,
                    name=u["name"],
                    email=f"{u['name'].lower().replace(' ', '.')}@{demo['name'].lower().split()[0]}.example",
                    role=u["role"],
                )
            )

        for h in _generate_holiday_calendar(str(company.id), demo["country"]):
            session.add(E902aiHolidayCalendar(**h))

        created.append(company)

    await session.commit()
    return SeedCompaniesResponse(
        companies=[
            {
                "id": str(c.id),
                "name": c.name,
                "industry_vertical": c.industry_vertical,
                "api_key": c.api_key,
            }
            for c in created
        ]
    )


class SyncRequest(BaseModel):
    client_company_id: str
    source_system: str


@router.post("/integrations/sync")
async def sync_integration(
    payload: SyncRequest,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Simulates one ERP or CRM sync for a client company — generates
    deterministic synthetic rows and upserts them (design doc §11.1/§11.2).
    Safe to call repeatedly; regenerates the identical dataset and only
    updates `synced_at`."""
    if payload.source_system not in _VALID_SOURCE_SYSTEMS:
        raise HTTPException(422, f"source_system must be one of {sorted(_VALID_SOURCE_SYSTEMS)}")

    company = (
        await session.execute(
            select(E902aiClientCompany).where(E902aiClientCompany.id == payload.client_company_id)
        )
    ).scalar_one_or_none()
    if not company:
        raise HTTPException(404, "Client company not found")

    run = E902aiIntegrationSyncRun(
        client_company_id=company.id,
        source_system=payload.source_system,
        started_at=datetime.now(UTC),
        triggered_by="manual",
    )
    session.add(run)
    await session.flush()

    ccid = str(company.id)

    async def _upsert_all(model, rows: list[dict[str, Any]], conflict_cols: list[str]):
        for row in rows:
            stmt = pg_insert(model).values(**row)
            stmt = stmt.on_conflict_do_update(
                index_elements=conflict_cols,
                set_={k: v for k, v in row.items() if k not in conflict_cols},
            )
            async with session.begin_nested():
                await session.execute(stmt)
            run.rows_upserted += 1

    try:
        if payload.source_system == "sap_erp":
            products = _generate_products(ccid)
            locations = _generate_locations(ccid, country=_country_from_timezone(company.timezone))
            months = _trailing_months(24)
            promotions = _generate_promotions(ccid, products, months)
            customers_for_sales = (
                (
                    await session.execute(
                        select(E902aiIntegrationCustomer).where(
                            E902aiIntegrationCustomer.client_company_id == company.id
                        )
                    )
                )
                .scalars()
                .all()
            )
            customer_dicts = [{"customer_code": c.customer_code} for c in customers_for_sales]
            sales_history = _generate_sales_history(
                ccid, products, locations, customer_dicts, promotions
            )

            run.rows_seen = len(products) + len(locations) + len(promotions) + len(sales_history)
            await _upsert_all(E902aiIntegrationProduct, products, ["client_company_id", "sku_code"])
            await _upsert_all(
                E902aiIntegrationLocation, locations, ["client_company_id", "location_code"]
            )
            # Promotions and sales_history are upserted below.
        elif payload.source_system == "salesforce_crm":
            customers = _generate_customers(ccid, region_pool=_REGIONS)
            run.rows_seen = len(customers)
            await _upsert_all(
                E902aiIntegrationCustomer, customers, ["client_company_id", "customer_code"]
            )

        # Promotions have no natural unique key declared on the table (a
        # SKU can legitimately run more than one promo type across the
        # window) — delete-and-reinsert this company's promotion rows each
        # sync instead of upserting, same "recomputed fresh, not appended"
        # discipline as Propguru's BRE rule audit trail.
        if payload.source_system == "sap_erp":
            await session.execute(
                delete(E902aiIntegrationPromotion).where(
                    E902aiIntegrationPromotion.client_company_id == company.id
                )
            )
            for row in promotions:
                session.add(E902aiIntegrationPromotion(**row))
            run.rows_upserted += len(promotions)

            # sales_history's declared unique key is safe to upsert against.
            for row in sales_history:
                stmt = pg_insert(E902aiIntegrationSalesHistory).values(**row)
                stmt = stmt.on_conflict_do_update(
                    index_elements=[
                        "client_company_id",
                        "sku_code",
                        "location_code",
                        "customer_code",
                        "period",
                    ],
                    set_={
                        k: v
                        for k, v in row.items()
                        if k
                        not in (
                            "client_company_id",
                            "sku_code",
                            "location_code",
                            "customer_code",
                            "period",
                        )
                    },
                )
                async with session.begin_nested():
                    await session.execute(stmt)
            run.rows_upserted += len(sales_history)

        run.completed_at = datetime.now(UTC)
    except Exception as exc:
        run.error = str(exc)
        run.rows_failed = run.rows_seen - run.rows_upserted

    await session.commit()
    return {
        "sync_run_id": str(run.id),
        "source_system": run.source_system,
        "rows_seen": run.rows_seen,
        "rows_upserted": run.rows_upserted,
        "rows_failed": run.rows_failed,
        "error": run.error,
    }


@router.post("/simulation/reset")
async def reset_e902ai_demo_data(
    full: bool = Query(False),
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Design doc §13 Phase 6 / §11.5. Default: wipes only forecast/review
    state (`e902ai_forecast_accuracy`/`.._line`/`.._run`) — client
    companies, users, holiday calendar, and the synced ERP/CRM mirror are
    all left untouched, so a demo/test cycle can clear forecast history and
    immediately re-run "Generate Baseline Forecast" without re-seeding or
    re-syncing anything. `?full=true` additionally wipes client companies/
    users/holiday calendar AND the entire `e902ai_integration` mirror — a
    full clean slate back to nothing, the original Phase 1 reset behavior.

    This is a DELIBERATE departure from Propguru's literal precedent
    (mirror untouched by default, authored domain data always wiped) —
    see design doc §13 Phase 6 implementation notes for why: unlike
    Propguru's deals/properties, E902AI's client_company is the TENANT
    ROOT everything else (including the mirror) is keyed to. Wiping it by
    default while preserving the mirror would leave the mirror orphaned
    and permanently unreachable (no company left to scope a read to) —
    the opposite of what a "clean, working reset" should do. Keeping
    company/user/mirror together as one unit (touched only by `full=true`)
    is what actually avoids orphaned data here.

    Deletion order matters — `e902ai_forecast_line` has real FK
    constraints to both `e902ai_forecast_run` and (nullable) `e902ai_user`;
    `e902ai_forecast_accuracy` has one to `e902ai_forecast_line`. A prior
    version of this endpoint predates the forecast tables entirely and
    never deleted them at all — silently left orphaned forecast rows
    behind on every reset once Phase 3+ started producing them, AND would
    have hit a live FK violation deleting `e902ai_user` had any forecast
    line ever had `reviewed_by` set. Fixed here, not just extended."""
    statements = [
        text("DELETE FROM e902ai_forecast_accuracy"),
        text("DELETE FROM e902ai_forecast_line"),
        text("DELETE FROM e902ai_forecast_run"),
    ]
    if full:
        statements += [
            text("DELETE FROM e902ai_integration.sales_history"),
            text("DELETE FROM e902ai_integration.promotion"),
            text("DELETE FROM e902ai_integration.sync_run"),
            text("DELETE FROM e902ai_integration.customer"),
            text("DELETE FROM e902ai_integration.location"),
            text("DELETE FROM e902ai_integration.product"),
            text("DELETE FROM e902ai_holiday_calendar"),
            text("DELETE FROM e902ai_user"),
            text("DELETE FROM e902ai_client_company"),
        ]
    for stmt in statements:
        await session.execute(stmt)
    await session.commit()
    return {"status": "reset", "full": full}
