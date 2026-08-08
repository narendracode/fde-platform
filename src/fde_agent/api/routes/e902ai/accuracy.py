"""E902AI forecast accuracy endpoints — Phase 5 (design doc §7.5/§13).

Simulating actuals and computing accuracy are both intentionally split out
of forecasting.py (already sizable after Phases 2-4) into their own
module, matching this project's established per-concern route-file split
(Propguru's master.py/deals.py/evaluation.py/simulation.py/inventory.py).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from fde_agent.agent.e902ai_forecast_accuracy import (
    compute_accuracy_metrics,
    generate_actuals,
    group_accuracy_records,
)
from fde_agent.api.dependencies import verify_api_key
from fde_agent.db.models import (
    E902aiForecastAccuracy,
    E902aiForecastLine,
    E902aiForecastRun,
    E902aiIntegrationProduct,
    E902aiIntegrationSalesHistory,
)
from fde_agent.db.session import get_session

router = APIRouter(prefix="/api/v1/e902ai", tags=["e902ai"])

_VALID_GROUP_BY = {"none", "sku", "category", "location", "forecast_run"}


def _parse_uuid(value: str, field_name: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError:
        raise HTTPException(422, f"{field_name} must be a UUID") from None


@router.post("/forecast-runs/{forecast_run_id}/simulate-actuals")
async def simulate_actuals(
    forecast_run_id: str,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Simulates real sales actuals "arriving" for this run's forecasted
    periods (design doc §7.5 — see e902ai_forecast_accuracy.py's module
    docstring for why this stands in for real time passing) and writes an
    E902aiForecastAccuracy row per line. Idempotent — re-running produces
    the identical actuals (deterministic) and upserts, never duplicates.
    Also backfills the generated actuals into e902ai_integration.
    sales_history itself, so a FUTURE forecast run's trailing-history
    window would naturally pick these periods up as real data, same as a
    real production system once time actually passes."""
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
    if not lines:
        raise HTTPException(422, "This forecast run has no lines yet")

    line_dicts = [
        {
            "id": line.id,
            "sku_code": line.sku_code,
            "location_code": line.location_code,
            "period": line.period,
            "statistical_baseline_units": line.statistical_baseline_units,
            "final_units": line.final_units,
        }
        for line in lines
    ]
    actuals = generate_actuals(line_dicts, str(run.client_company_id))

    for actual in actuals:
        # Accuracy row — upsert by forecast_line_id (unique).
        stmt = pg_insert(E902aiForecastAccuracy).values(
            client_company_id=run.client_company_id,
            forecast_line_id=actual["id"],
            actual_units=actual["actual_units"],
            computed_at=datetime.now(UTC),
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["forecast_line_id"],
            set_={"actual_units": actual["actual_units"], "computed_at": datetime.now(UTC)},
        )
        await session.execute(stmt)

        # Backfill into sales_history too — same natural key/upsert
        # discipline as Phase 1's ERP sync, so a future forecast run's
        # trailing window sees this as real history.
        history_stmt = pg_insert(E902aiIntegrationSalesHistory).values(
            client_company_id=run.client_company_id,
            sku_code=actual["sku_code"],
            location_code=actual["location_code"],
            customer_code="",
            period=actual["period"],
            units_sold=actual["actual_units"],
            net_revenue=None,
            list_price=None,
            promo_flag=False,
            source_system="synthetic_actuals",
        )
        history_stmt = history_stmt.on_conflict_do_update(
            index_elements=[
                "client_company_id",
                "sku_code",
                "location_code",
                "customer_code",
                "period",
            ],
            set_={"units_sold": actual["actual_units"], "source_system": "synthetic_actuals"},
        )
        await session.execute(history_stmt)

    await session.commit()
    return {"forecast_run_id": str(run.id), "actuals_recorded": len(actuals)}


@router.get("/accuracy")
async def get_accuracy(
    client_company_id: str = Query(...),
    forecast_run_id: str | None = Query(None),
    group_by: str = Query("none"),
    session: AsyncSession = Depends(get_session),
):
    """Forecast accuracy — MAPE/WAPE/bias/FVA (design doc §7.5), always
    computed fresh from persisted actual_units + the forecast line's own
    baseline/final values, never pre-materialized. `group_by=none` returns
    one company-wide summary; sku/location/forecast_run group by that
    column; category joins through e902ai_integration.product."""
    if group_by not in _VALID_GROUP_BY:
        raise HTTPException(422, f"group_by must be one of {sorted(_VALID_GROUP_BY)}")
    cid = _parse_uuid(client_company_id, "client_company_id")

    stmt = (
        select(E902aiForecastAccuracy, E902aiForecastLine)
        .join(E902aiForecastLine, E902aiForecastAccuracy.forecast_line_id == E902aiForecastLine.id)
        .where(E902aiForecastAccuracy.client_company_id == cid)
    )
    if forecast_run_id:
        rid = _parse_uuid(forecast_run_id, "forecast_run_id")
        stmt = stmt.where(E902aiForecastLine.forecast_run_id == rid)

    rows = (await session.execute(stmt)).all()

    category_by_sku: dict[str, str] = {}
    if group_by == "category" and rows:
        products = (
            await session.execute(
                select(E902aiIntegrationProduct.sku_code, E902aiIntegrationProduct.category).where(
                    E902aiIntegrationProduct.client_company_id == cid
                )
            )
        ).all()
        category_by_sku = {sku: (category or "Uncategorized") for sku, category in products}

    records: list[dict[str, Any]] = []
    for accuracy, line in rows:
        records.append(
            {
                "sku_code": line.sku_code,
                "location_code": line.location_code,
                "forecast_run_id": str(line.forecast_run_id),
                "category": category_by_sku.get(line.sku_code, "Uncategorized"),
                "statistical_baseline_units": line.statistical_baseline_units,
                "final_units": line.final_units,
                "actual_units": accuracy.actual_units,
            }
        )

    if group_by == "none":
        return {"group_by": group_by, "overall": compute_accuracy_metrics(records)}

    key_fn = {
        "sku": lambda r: r["sku_code"],
        "category": lambda r: r["category"],
        "location": lambda r: r["location_code"],
        "forecast_run": lambda r: r["forecast_run_id"],
    }[group_by]
    grouped = group_accuracy_records(records, key_fn)

    return {
        "group_by": group_by,
        "overall": compute_accuracy_metrics(records),
        "groups": [{"key": k, **v} for k, v in sorted(grouped.items())],
    }
