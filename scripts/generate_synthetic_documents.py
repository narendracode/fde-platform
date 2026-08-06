"""Generates synthetic floor-plan / society-plan / registry data (design doc
§54) — run ONCE, produces a stable local manifest the application then
reads every time it needs to populate propguru_unit_floor_plans /
propguru_society_layout_plans / propguru_registry_records for an
inventory, rather than inventing new random data on every sync.

WHY THIS EXISTS
Customer intelligence: 6 enrichment fields (balcony_facing_id,
exit_facing_id, last_registry_year, registry_maxima, registry_status_id,
sunlight_score) are unreliable/unavailable via web search — the real
sources are a unit's own floor plan document, the society's layout plan,
and a registry database. This POC only has ONE real sample of each
document type (scripts/synthetic_documents/samples/), so every unit's
"floor plan" and every society's "layout plan" reuse those same two real
images — what's genuinely synthetic and VARIED per unit/society is the
associated metadata (orientation hint, registry status/maxima/year) that
would, in a real deployment, come from the document's own content or a
real registry feed.

DETERMINISM
Every value is derived from a seeded hash of inventory_id/society_name —
re-running this script against the same inventory set always produces the
IDENTICAL manifest. This is deliberate (same principle as this project's
existing location_query_prefix/exact-match-url determinism work, §36/§50):
the manifest is meant to be committed/stable, not a fresh random draw each
time it's regenerated.

USAGE
  uv run python scripts/generate_synthetic_documents.py
Reads canonical rows from propguru_inventory.reference (must already be
synced — run POST /inventory/sync first). Writes
scripts/synthetic_documents/generated/manifest.json. Safe to re-run — it's
a full, deterministic regeneration, not an incremental append.
"""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from sqlalchemy import create_engine, select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from fde_agent.config.settings import settings  # noqa: E402
from fde_agent.db.models import PropguruInventoryReference  # noqa: E402

_OUTPUT_DIR = Path(__file__).resolve().parent / "synthetic_documents" / "generated"
_MANIFEST_PATH = _OUTPUT_DIR / "manifest.json"

_COMPASS_DIRECTIONS = [
    "North", "North-East", "East", "South-East",
    "South", "South-West", "West", "North-West",
]

# Weighted-ish by repetition, not a formal weighted-random draw — kept
# simple and fully deterministic (see _pick below).
_REGISTRY_STATUS_OPTIONS = [
    "Registered", "Registered", "Registered",
    "Not Registered", "Not Registered",
    "Pending",
]


def _stable_int(*parts: str) -> int:
    """Deterministic, seeded hash -> non-negative int. Same inputs always
    produce the same output, independent of Python's PYTHONHASHSEED
    (unlike the builtin hash()), so the manifest is reproducible run to run."""
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()
    return int(digest[:12], 16)


def _pick(options: list[str], *seed_parts: str) -> str:
    return options[_stable_int(*seed_parts) % len(options)]


def _generate_unit_entry(inventory_id: str, asking_price: float | None) -> dict:
    entry_direction = _pick(_COMPASS_DIRECTIONS, inventory_id, "entrance")
    balcony_corner = _pick(_COMPASS_DIRECTIONS, inventory_id, "balcony-corner")
    orientation_hint = (
        f"This unit's main entrance faces {entry_direction}. "
        f"The Master Bedroom (and its balcony) is positioned on the "
        f"{balcony_corner} side of the unit."
    )

    status = _pick(_REGISTRY_STATUS_OPTIONS, inventory_id, "registry-status")
    registry_entry: dict = {"status": status}
    if status == "Registered":
        # A registered unit has a real registered year/month and a maxima
        # (the registered transaction amount) — plausibly somewhat below
        # today's asking price (registries lag current market pricing).
        year = 2018 + (_stable_int(inventory_id, "registry-year") % 8)  # 2018-2025
        month = 1 + (_stable_int(inventory_id, "registry-month") % 12)
        factor = 0.55 + (_stable_int(inventory_id, "registry-factor") % 30) / 100.0  # 0.55-0.84
        registry_entry["last_registry_year"] = year
        registry_entry["last_registry_month"] = month
        registry_entry["registry_maxima"] = (
            round(asking_price * factor, -3) if asking_price else None
        )
    else:
        # Not Registered / Pending — no registry_maxima/year at all. This
        # is a real, valid state (design doc §54 — "certain columns will
        # not be applicable"), not missing data.
        registry_entry["last_registry_year"] = None
        registry_entry["last_registry_month"] = None
        registry_entry["registry_maxima"] = None

    return {"orientation_hint": orientation_hint, "registry": registry_entry}


def _generate_society_entry(society_name: str) -> dict:
    tower_hint = f"Site plan for {society_name} — evaluate the overall main entry/exit gate."
    return {"tower_hint": tower_hint}


def main() -> None:
    engine = create_engine(settings.database_url_sync, pool_pre_ping=True)
    with Session(engine) as session:
        rows = (
            session.execute(
                select(PropguruInventoryReference).where(
                    PropguruInventoryReference.is_canonical == True  # noqa: E712
                )
            )
            .scalars()
            .all()
        )

    if not rows:
        print(
            "No canonical inventory rows found in propguru_inventory.reference — "
            "run POST /api/v1/propguru/inventory/sync first, then re-run this script."
        )
        return

    per_inventory: dict[str, dict] = {}
    per_society: dict[str, dict] = {}
    for ref in rows:
        per_inventory[ref.inventory_id] = _generate_unit_entry(
            ref.inventory_id, ref.initial_customer_asking_price
        )
        if ref.society_name and ref.society_name not in per_society:
            entry = _generate_society_entry(ref.society_name)
            entry["micro_market_name"] = ref.micro_market_name
            entry["locality_name"] = ref.locality_name
            entry["city_name"] = ref.city_name
            per_society[ref.society_name] = entry

    manifest = {
        "generated_at": datetime.now(UTC).isoformat(),
        "sample_floor_plan_image": "unit_floor_plan.jpg",
        "sample_society_plan_image": "society_master_plan.jpg",
        "inventory_count": len(per_inventory),
        "society_count": len(per_society),
        "per_inventory": per_inventory,
        "per_society": per_society,
    }

    _OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    with open(_MANIFEST_PATH, "w") as f:
        json.dump(manifest, f, indent=2, sort_keys=True)

    print(
        f"Wrote {_MANIFEST_PATH} — {len(per_inventory)} inventories, "
        f"{len(per_society)} societies."
    )


if __name__ == "__main__":
    main()
