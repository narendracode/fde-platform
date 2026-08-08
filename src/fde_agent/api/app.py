"""FastAPI application — agent platform REST API."""

import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from fde_agent.api.routes import (
    actions,
    agents,
    approvals,
    dashboard,
    health,
    orders,
    outreach,
    pages,
    runs,
    stores_pages,
)
from fde_agent.api.routes import settings as settings_router
from fde_agent.api.routes import stores as stores_api
from fde_agent.api.routes.e902ai import (
    accuracy as e902ai_accuracy,
)
from fde_agent.api.routes.e902ai import (
    forecasting as e902ai_forecasting,
)
from fde_agent.api.routes.e902ai import (
    master as e902ai_master,
)
from fde_agent.api.routes.e902ai import (
    pages as e902ai_pages,
)
from fde_agent.api.routes.e902ai import (
    simulation as e902ai_simulation,
)
from fde_agent.api.routes.propguru import (
    deals as propguru_deals,
)
from fde_agent.api.routes.propguru import (
    evaluation as propguru_evaluation,
)
from fde_agent.api.routes.propguru import (
    inventory as propguru_inventory,
)
from fde_agent.api.routes.propguru import (
    master as propguru_master,
)
from fde_agent.api.routes.propguru import pages as propguru_pages
from fde_agent.api.routes.propguru import (
    simulation as propguru_simulation,
)
from fde_agent.api.routes.sandhar import (
    alerts as sandhar_alerts,
)
from fde_agent.api.routes.sandhar import (
    attendance as sandhar_attendance,
)
from fde_agent.api.routes.sandhar import (
    constraints as sandhar_constraints,
)
from fde_agent.api.routes.sandhar import (
    execution as sandhar_execution,
)
from fde_agent.api.routes.sandhar import (
    kpi as sandhar_kpi,
)
from fde_agent.api.routes.sandhar import (
    master as sandhar_master,
)
from fde_agent.api.routes.sandhar import pages as sandhar_pages
from fde_agent.api.routes.sandhar import (
    planning as sandhar_planning,
)
from fde_agent.api.routes.sandhar import (
    simulation as sandhar_simulation,
)
from fde_agent.api.routes.sandhar import (
    skills as sandhar_skills,
)
from fde_agent.api.routes.sandhar import (
    workorders as sandhar_workorders,
)
from fde_agent.config.settings import settings

logging.basicConfig(level=settings.log_level.upper())

app = FastAPI(
    title="Agent Platform",
    description="Central API for deploying, running, and auditing AI agents.",
    version="0.1.0",
    docs_url="/docs",
    redoc_url="/redoc",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # tighten in production
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health.router)
app.include_router(agents.router)
app.include_router(runs.router)
app.include_router(orders.router)
app.include_router(settings_router.router)
app.include_router(actions.router)
app.include_router(outreach.router)
app.include_router(pages.router)
app.include_router(dashboard.router)
app.include_router(approvals.router)

# ── Sandhar Production Planning ──────────────────────────────────────────────
app.include_router(sandhar_master.router)
app.include_router(sandhar_skills.router)
app.include_router(sandhar_attendance.router)
app.include_router(sandhar_workorders.router)
app.include_router(sandhar_constraints.router)
app.include_router(sandhar_planning.router)
app.include_router(sandhar_execution.router)
app.include_router(sandhar_alerts.router)
app.include_router(sandhar_kpi.router)
app.include_router(sandhar_simulation.router)
app.include_router(sandhar_pages.router)

# ── Propguru Property Evaluation ─────────────────────────────────────────────
app.include_router(propguru_master.router)
app.include_router(propguru_deals.router)
app.include_router(propguru_evaluation.router)
app.include_router(propguru_simulation.router)
app.include_router(propguru_inventory.router)
app.include_router(propguru_pages.router)

# ── E902AI (SeekAlfred.ai) Demand Forecasting ────────────────────────────────
app.include_router(e902ai_master.router)
app.include_router(e902ai_simulation.router)
app.include_router(e902ai_forecasting.router)
app.include_router(e902ai_accuracy.router)
app.include_router(e902ai_pages.router)

# ── Platform Memory / Stores ─────────────────────────────────────────────────
app.include_router(stores_api.router)
app.include_router(stores_pages.router)


@app.on_event("startup")
async def on_startup():
    from fde_agent.telemetry import (
        instrument_fastapi,
        instrument_redis,
        setup_otel,
    )

    setup_otel()
    instrument_fastapi(app)
    instrument_redis()
    logging.info("Fundly Agent API started")
