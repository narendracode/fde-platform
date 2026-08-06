"""Loads the pre-generated synthetic document/registry manifest (design doc
§54, scripts/generate_synthetic_documents.py) into Postgres + MinIO.

WHY THIS EXISTS
Customer intelligence: 6 enrichment fields need real documents (unit floor
plan, society layout plan) and a real registry database, not web search —
this POC substitutes deterministic synthetic data (generated ONCE, see
scripts/generate_synthetic_documents.py) for those real sources. This
module is what actually materializes that synthetic data into the
database, called from the inventory sync path ("used in application when
inventory is loaded in CRM" — the user's own words) — NOT regenerated on
every call, just read from the same stable manifest file every time.

Idempotent — checks for an existing row before creating one, so calling
this repeatedly (e.g. on every sync) is cheap after the first pass; only
genuinely new inventories/societies do any work.
"""

from __future__ import annotations

import asyncio
import functools
import json
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fde_agent.db.models import (
    PropguruInventoryReference,
    PropguruRegistryRecord,
    PropguruSocietyLayoutPlan,
    PropguruUnitFloorPlan,
)
from fde_agent.storage import object_store

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SAMPLES_DIR = _REPO_ROOT / "scripts" / "synthetic_documents" / "samples"
_MANIFEST_PATH = _REPO_ROOT / "scripts" / "synthetic_documents" / "generated" / "manifest.json"


@functools.lru_cache(maxsize=1)
def _load_manifest() -> dict[str, Any] | None:
    """Cached — the manifest is a static file for the lifetime of the
    process; re-reading it on every sync call would be wasted I/O. Returns
    None (not raise) if the generator script hasn't been run yet, so a
    missing manifest fails open exactly like every other optional data
    source in this codebase."""
    if not _MANIFEST_PATH.exists():
        return None
    with open(_MANIFEST_PATH) as f:
        return json.load(f)


def manifest_available() -> bool:
    return _load_manifest() is not None


async def ensure_documents_for_canonical_inventories(
    session: AsyncSession, refs: list[PropguruInventoryReference]
) -> dict[str, int]:
    """For every canonical inventory in `refs` that doesn't already have a
    registry record (the cheapest existence marker — floor plan + registry
    are always created together, see below), materializes its floor-plan
    document + registry record from the synthetic manifest, plus a
    society-layout-plan document for any new society encountered along the
    way. Fails open per-inventory (one bad row never blocks the rest) and
    entirely (a missing manifest or MinIO outage skips this whole step,
    same discipline as every other optional enrichment source in this
    pipeline)."""
    manifest = _load_manifest()
    if manifest is None:
        return {"floor_plans_created": 0, "society_plans_created": 0, "registry_records_created": 0}

    per_inventory = manifest.get("per_inventory", {})
    floor_plan_image = _SAMPLES_DIR / manifest["sample_floor_plan_image"]
    society_plan_image = _SAMPLES_DIR / manifest["sample_society_plan_image"]

    existing_registry_ids = set(
        (await session.execute(select(PropguruRegistryRecord.inventory_id))).scalars().all()
    )
    existing_society_names = set(
        (await session.execute(select(PropguruSocietyLayoutPlan.society_name))).scalars().all()
    )

    counts = {"floor_plans_created": 0, "society_plans_created": 0, "registry_records_created": 0}

    for ref in refs:
        if ref.inventory_id in existing_registry_ids:
            continue
        unit_entry = per_inventory.get(ref.inventory_id)
        if not unit_entry:
            continue  # inventory synced after the manifest was generated — see §54.6

        try:
            if floor_plan_image.exists():
                object_key = f"floor_plans/{ref.inventory_id}.jpg"
                await asyncio.to_thread(object_store.upload_file, str(floor_plan_image), object_key)
                session.add(
                    PropguruUnitFloorPlan(
                        inventory_id=ref.inventory_id,
                        document_key=object_key,
                        document_type="image",
                        orientation_hint=unit_entry.get("orientation_hint"),
                    )
                )
                counts["floor_plans_created"] += 1

            registry = unit_entry.get("registry") or {}
            session.add(
                PropguruRegistryRecord(
                    inventory_id=ref.inventory_id,
                    unit_number=ref.flat_number,
                    society_name=ref.society_name,
                    sector=ref.locality_name,
                    full_address=", ".join(
                        p
                        for p in (
                            ref.flat_number,
                            ref.society_name,
                            ref.locality_name,
                            ref.city_name,
                        )
                        if p
                    )
                    or None,
                    status=registry.get("status"),
                    registry_maxima=registry.get("registry_maxima"),
                    last_registry_year=registry.get("last_registry_year"),
                    last_registry_month=registry.get("last_registry_month"),
                    source="synthetic",
                )
            )
            counts["registry_records_created"] += 1

            if ref.society_name and ref.society_name not in existing_society_names:
                if society_plan_image.exists():
                    society_key = f"society_plans/{_safe_key(ref.society_name)}.jpg"
                    await asyncio.to_thread(
                        object_store.upload_file, str(society_plan_image), society_key
                    )
                    session.add(
                        PropguruSocietyLayoutPlan(
                            society_name=ref.society_name,
                            micro_market_name=ref.micro_market_name,
                            locality_name=ref.locality_name,
                            city_name=ref.city_name,
                            document_key=society_key,
                            document_type="image",
                        )
                    )
                    counts["society_plans_created"] += 1
                existing_society_names.add(ref.society_name)
        except Exception:
            # Fail-open per inventory — one bad row (a MinIO hiccup, a
            # malformed manifest entry) never blocks the rest of the sync.
            continue

    await session.commit()
    return counts


def _safe_key(name: str) -> str:
    return "".join(c if c.isalnum() else "-" for c in name).strip("-").lower() or "unknown"
