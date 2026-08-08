"""E902AI UI page routes."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from fde_agent.api._templates import templates
from fde_agent.config.settings import settings

router = APIRouter(tags=["e902ai-ui"])


@router.get("/e902ai", response_class=HTMLResponse)
async def e902ai_dashboard(request: Request):
    return templates.TemplateResponse(
        request,
        "e902ai/dashboard.html",
        {
            "api_key": settings.api_key,
            "active_page": "e902ai_dashboard",
        },
    )


@router.get("/e902ai/master", response_class=HTMLResponse)
async def e902ai_master(request: Request):
    return templates.TemplateResponse(
        request,
        "e902ai/master.html",
        {
            "api_key": settings.api_key,
            "active_page": "e902ai_master",
        },
    )


@router.get("/e902ai/forecast", response_class=HTMLResponse)
async def e902ai_forecast(request: Request):
    return templates.TemplateResponse(
        request,
        "e902ai/forecast.html",
        {
            "api_key": settings.api_key,
            "active_page": "e902ai_forecast",
        },
    )


@router.get("/e902ai/review", response_class=HTMLResponse)
async def e902ai_review(request: Request):
    return templates.TemplateResponse(
        request,
        "e902ai/review.html",
        {
            "api_key": settings.api_key,
            "active_page": "e902ai_review",
        },
    )


@router.get("/e902ai/accuracy", response_class=HTMLResponse)
async def e902ai_accuracy(request: Request):
    return templates.TemplateResponse(
        request,
        "e902ai/accuracy.html",
        {
            "api_key": settings.api_key,
            "active_page": "e902ai_accuracy",
        },
    )
