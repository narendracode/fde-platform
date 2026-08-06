"""Resolves balcony_facing_id / exit_facing_id / sunlight_score /
registry_status_id / registry_maxima / last_registry_year from the
document/registry sources (design doc §54) — called as a pre-pass inside
run_enrichment_fields_task (a sync Celery context), BEFORE grounding/
web-search, per direct customer intelligence: these 6 fields are
fundamentally unreliable to find via web search, in most cases simply
unavailable online at all. The real sources are the unit's own floor plan
document (balcony facing, sunlight direction), the society's layout plan
document (exit facing), and a registry database (the other 3).

Every result returned here is fed by the caller through the EXACT SAME
save_inventory_enrichment guardrail chain any other source uses — this
module only resolves candidate facts, never writes to the database or
claims a fact it can't ground in real stored data.

Vision extraction (floor plan -> balcony facing/sunlight, society plan ->
exit facing) runs AT MOST ONCE per document — the result is cached
directly on the propguru_unit_floor_plans/propguru_society_layout_plans
row (extracted_at set), so a re-enrichment run reuses the cached
extraction instead of re-paying for an LLM vision call every time.
"""

from __future__ import annotations

import tempfile
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from fde_agent.agent import propguru_document_vision
from fde_agent.db.models import (
    PropguruRegistryRecord,
    PropguruSocietyLayoutPlan,
    PropguruUnitFloorPlan,
)
from fde_agent.storage import object_store

_REGISTRY_FIELDS = {"registry_status_id", "registry_maxima", "last_registry_year"}
_FLOOR_PLAN_FIELDS = {"balcony_facing_id", "sunlight_score"}


def _format_money(value: float) -> str:
    """Pure — matches this codebase's existing ₹L/₹Cr convention (e.g. the
    JS fmt() helper in evaluation.html), just in Python for a server-side
    formatted value."""
    if value >= 1_00_00_000:
        return f"₹{value / 1_00_00_000:.2f} Cr"
    return f"₹{value / 1_00_000:.2f} L"


def resolve_document_and_registry_fields(
    session: Session,
    inventory_id: str,
    society_name: str | None,
    requested_fields: list[str],
) -> dict[str, dict[str, Any]]:
    """Returns {field_name: {value, confidence, source_url, source_title,
    source_excerpt, source_type, found}} for whichever of `requested_fields`
    this module could resolve (found=true) OR conclusively determine don't
    apply (found=false, with a clear reason) — a field with no
    document/registry row at all for this inventory is simply omitted,
    leaving it for the caller's normal ATTEMPT fallback (grounding/web
    search) to still have a shot, since "no document on file" is different
    from "checked the document/registry and it doesn't say.\""""
    requested = set(requested_fields)
    results: dict[str, dict[str, Any]] = {}

    wanted_registry = _REGISTRY_FIELDS & requested
    if wanted_registry:
        results.update(_resolve_registry_fields(session, inventory_id, wanted_registry))

    wanted_floor_plan = _FLOOR_PLAN_FIELDS & requested
    if wanted_floor_plan:
        results.update(_resolve_floor_plan_fields(session, inventory_id, wanted_floor_plan))

    if "exit_facing_id" in requested:
        result = _resolve_society_plan_field(session, society_name)
        if result:
            results["exit_facing_id"] = result

    return results


def _resolve_registry_fields(
    session: Session, inventory_id: str, wanted: set[str]
) -> dict[str, dict[str, Any]]:
    record = session.execute(
        select(PropguruRegistryRecord).where(PropguruRegistryRecord.inventory_id == inventory_id)
    ).scalar_one_or_none()
    if not record:
        return {}

    source = {
        "source_url": None,
        "source_title": f"Registry database record for unit {record.unit_number or inventory_id}",
        "source_excerpt": None,
        "source_type": "registry_database",
    }
    out: dict[str, dict[str, Any]] = {}

    if "registry_status_id" in wanted:
        if record.status:
            out["registry_status_id"] = {
                "value": record.status,
                "confidence": 1.0,
                "found": True,
                **source,
            }
        else:
            out["registry_status_id"] = {
                "value": None,
                "confidence": None,
                "found": False,
                "notes": "Registry record exists but has no status recorded.",
                **source,
            }

    # A unit conclusively confirmed Not Registered/Pending genuinely has no
    # registry_maxima/last_registry_year — that's a real "not applicable"
    # state (design doc §54's own note), not missing data, so this is
    # correctly reported as found=false (checked, doesn't apply) rather
    # than silently omitted (which would let a wasted web-search attempt
    # happen for a fact that provably doesn't exist).
    if "registry_maxima" in wanted:
        if record.registry_maxima:
            out["registry_maxima"] = {
                "value": _format_money(record.registry_maxima),
                "confidence": 1.0,
                "found": True,
                **source,
            }
        else:
            out["registry_maxima"] = {
                "value": None,
                "confidence": None,
                "found": False,
                "notes": f"Registry status is {record.status or 'unknown'!r} — no registry maxima applies.",
                **source,
            }

    if "last_registry_year" in wanted:
        if record.last_registry_year:
            out["last_registry_year"] = {
                "value": str(record.last_registry_year),
                "confidence": 1.0,
                "found": True,
                **source,
            }
        else:
            out["last_registry_year"] = {
                "value": None,
                "confidence": None,
                "found": False,
                "notes": f"Registry status is {record.status or 'unknown'!r} — no registration year applies.",
                **source,
            }

    return out


def _run_floor_plan_extraction(session: Session, row: PropguruUnitFloorPlan) -> None:
    """Runs vision extraction ONCE and caches the result on `row` — mutates
    and commits, does not return anything (the caller re-reads the row's
    now-populated fields)."""
    facts: dict[str, dict] = {}
    try:
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
            object_store.download_to_temp(row.document_key, tmp.name)
            facts = propguru_document_vision.extract_unit_floor_plan_facts(
                tmp.name, row.orientation_hint or ""
            )
    except Exception as exc:  # noqa: BLE001 — cache the failure, don't crash the pipeline
        facts = {}
        row.extraction_notes = f"Extraction failed: {exc}"

    balcony = facts.get("balcony_facing_id")
    sunlight = facts.get("sunlight_score")
    row.extracted_balcony_facing = balcony["value"] if balcony else None
    row.extracted_sunlight_direction = sunlight["value"] if sunlight else None
    row.extraction_confidence = (balcony or sunlight or {}).get("confidence")
    notes = [
        f"{name}: {entry['notes']}"
        for name, entry in (("balcony_facing_id", balcony), ("sunlight_score", sunlight))
        if entry and entry.get("notes")
    ]
    if notes:
        row.extraction_notes = " | ".join(notes)
    row.extracted_at = datetime.now(UTC)
    session.commit()


def _resolve_floor_plan_fields(
    session: Session, inventory_id: str, wanted: set[str]
) -> dict[str, dict[str, Any]]:
    row = session.execute(
        select(PropguruUnitFloorPlan).where(PropguruUnitFloorPlan.inventory_id == inventory_id)
    ).scalar_one_or_none()
    if not row:
        return {}

    if row.extracted_at is None:
        _run_floor_plan_extraction(session, row)

    source = {
        "source_url": None,
        "source_title": f"Unit floor plan document (unit {inventory_id})",
        "source_excerpt": row.extraction_notes,
        "source_type": "floor_plan_vision",
    }
    out: dict[str, dict[str, Any]] = {}
    if "balcony_facing_id" in wanted:
        if row.extracted_balcony_facing:
            out["balcony_facing_id"] = {
                "value": row.extracted_balcony_facing,
                "confidence": row.extraction_confidence,
                "found": True,
                **source,
            }
        else:
            out["balcony_facing_id"] = {
                "value": None,
                "confidence": None,
                "found": False,
                "notes": "Floor plan document exists but orientation context was insufficient to determine an absolute facing.",
                **source,
            }
    if "sunlight_score" in wanted:
        if row.extracted_sunlight_direction:
            out["sunlight_score"] = {
                "value": row.extracted_sunlight_direction,
                "confidence": row.extraction_confidence,
                "found": True,
                **source,
            }
        else:
            out["sunlight_score"] = {
                "value": None,
                "confidence": None,
                "found": False,
                "notes": "Floor plan document exists but orientation context was insufficient to determine sunlight direction.",
                **source,
            }
    return out


def _resolve_society_plan_field(
    session: Session, society_name: str | None
) -> dict[str, Any] | None:
    if not society_name:
        return None
    row = session.execute(
        select(PropguruSocietyLayoutPlan).where(
            PropguruSocietyLayoutPlan.society_name == society_name
        )
    ).scalar_one_or_none()
    if not row:
        return None

    if row.extracted_at is None:
        try:
            with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
                object_store.download_to_temp(row.document_key, tmp.name)
                facts = propguru_document_vision.extract_society_layout_plan_facts(
                    tmp.name, society_name
                )
        except Exception as exc:  # noqa: BLE001
            facts = {}
            row.extraction_notes = f"Extraction failed: {exc}"
        entry = facts.get("exit_facing_id")
        row.extracted_exit_facing = entry["value"] if entry else None
        row.extraction_confidence = entry["confidence"] if entry else None
        if entry and entry.get("notes"):
            row.extraction_notes = entry["notes"]
        row.extracted_at = datetime.now(UTC)
        session.commit()

    source = {
        "source_url": None,
        "source_title": f"Society layout plan document ({society_name})",
        "source_excerpt": row.extraction_notes,
        "source_type": "society_plan_vision",
    }
    if row.extracted_exit_facing:
        return {
            "value": row.extracted_exit_facing,
            "confidence": row.extraction_confidence,
            "found": True,
            **source,
        }
    return {
        "value": None,
        "confidence": None,
        "found": False,
        "notes": "Society layout plan document exists but no clear exit-facing direction could be determined.",
        **source,
    }
