"""Propguru simulation control endpoints (demo mode only)."""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Path
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from fde_agent.api.dependencies import verify_api_key
from fde_agent.api.routes.propguru.inventory import _run_sync
from fde_agent.db.models import (
    PropguruBhkDefaultSize,
    PropguruBreRule,
    PropguruCityScore,
    PropguruDeal,
    PropguruEvaluationCriteria,
    PropguruInventoryReference,
    PropguruLocalityScore,
    PropguruMarketComp,
    PropguruProperty,
)
from fde_agent.db.mysql_session import get_mysql_session
from fde_agent.db.session import get_session

router = APIRouter(prefix="/api/v1/propguru", tags=["propguru"])

# ── Seed constants ─────────────────────────────────────────────────────────────

# Channel partners are no longer hand-authored here — they're read live from
# MySQL's `channel_partners` table (see master.py's "live MySQL reads, no
# local mirror" note) and anchored into propguru_channel_partners on demand,
# the same way create_deal_from_inventory links a deal to its real sourcing
# CP. Seeding no longer bulk-inserts CP rows at all — see _seed_master_data.

_CRITERIA = [
    # Amenities (10)
    {
        "criterion_code": "CRIT-001",
        "name": "Swimming Pool",
        "category": "amenity",
        "weight": 6.0,
        "scoring_type": "boolean",
        "description": "Dedicated swimming pool within the residential complex.",
        "sort_order": 1,
    },
    {
        "criterion_code": "CRIT-002",
        "name": "Clubhouse",
        "category": "amenity",
        "weight": 5.0,
        "scoring_type": "boolean",
        "description": "Clubhouse facility with indoor amenities.",
        "sort_order": 2,
    },
    {
        "criterion_code": "CRIT-003",
        "name": "Gymnasium",
        "category": "amenity",
        "weight": 5.0,
        "scoring_type": "boolean",
        "description": "Well-equipped gymnasium within the complex.",
        "sort_order": 3,
    },
    {
        "criterion_code": "CRIT-004",
        "name": "Children's Playground",
        "category": "amenity",
        "weight": 4.0,
        "scoring_type": "boolean",
        "description": "Dedicated children's play area.",
        "sort_order": 4,
    },
    {
        "criterion_code": "CRIT-005",
        "name": "Jogging / Cycling Track",
        "category": "amenity",
        "weight": 3.0,
        "scoring_type": "boolean",
        "description": "Jogging or cycling track within the complex.",
        "sort_order": 5,
    },
    {
        "criterion_code": "CRIT-006",
        "name": "Indoor Games Room",
        "category": "amenity",
        "weight": 2.0,
        "scoring_type": "boolean",
        "description": "Indoor games room (table tennis, billiards, etc.).",
        "sort_order": 6,
    },
    {
        "criterion_code": "CRIT-007",
        "name": "Tennis / Badminton Court",
        "category": "amenity",
        "weight": 3.0,
        "scoring_type": "boolean",
        "description": "Outdoor or indoor sports court.",
        "sort_order": 7,
    },
    {
        "criterion_code": "CRIT-008",
        "name": "Landscaped Garden",
        "category": "amenity",
        "weight": 4.0,
        "scoring_type": "boolean",
        "description": "Maintained landscaped garden or green zone.",
        "sort_order": 8,
    },
    {
        "criterion_code": "CRIT-009",
        "name": "Multipurpose Hall",
        "category": "amenity",
        "weight": 2.0,
        "scoring_type": "boolean",
        "description": "Hall available for events, meetings, and gatherings.",
        "sort_order": 9,
    },
    {
        "criterion_code": "CRIT-010",
        "name": "Rooftop / Terrace Access",
        "category": "amenity",
        "weight": 3.0,
        "scoring_type": "boolean",
        "description": "Usable rooftop or terrace common area.",
        "sort_order": 10,
    },
    # Location (10)
    {
        "criterion_code": "CRIT-011",
        "name": "Proximity — Metro / Railway Station",
        "category": "location",
        "weight": 8.0,
        "scoring_type": "proximity_km",
        "description": "Walking/driving distance to nearest metro or railway station. Score: <0.5km=5, 0.5-1km=4, 1-2km=3, 2-4km=2, >4km=1.",
        "sort_order": 11,
    },
    {
        "criterion_code": "CRIT-012",
        "name": "Proximity — Highway / Expressway",
        "category": "location",
        "weight": 5.0,
        "scoring_type": "proximity_km",
        "description": "Distance to major highway or expressway. Score: <1km=5, 1-3km=4, 3-5km=3, 5-10km=2, >10km=1.",
        "sort_order": 12,
    },
    {
        "criterion_code": "CRIT-013",
        "name": "Proximity — Airport",
        "category": "location",
        "weight": 5.0,
        "scoring_type": "proximity_km",
        "description": "Distance to nearest international airport. Score: <10km=5, 10-20km=4, 20-35km=3, 35-50km=2, >50km=1.",
        "sort_order": 13,
    },
    {
        "criterion_code": "CRIT-014",
        "name": "Proximity — Top-rated School",
        "category": "location",
        "weight": 7.0,
        "scoring_type": "proximity_km",
        "description": "Distance to nearest reputed school (CBSE/ICSE/IB). Score: <0.5km=5, 0.5-1km=4, 1-2km=3, 2-4km=2, >4km=1.",
        "sort_order": 14,
    },
    {
        "criterion_code": "CRIT-015",
        "name": "Proximity — Hospital",
        "category": "location",
        "weight": 7.0,
        "scoring_type": "proximity_km",
        "description": "Distance to nearest multi-specialty hospital. Score: <0.5km=5, 0.5-1.5km=4, 1.5-3km=3, 3-5km=2, >5km=1.",
        "sort_order": 15,
    },
    {
        "criterion_code": "CRIT-016",
        "name": "Proximity — Mall / Shopping Centre",
        "category": "location",
        "weight": 6.0,
        "scoring_type": "proximity_km",
        "description": "Distance to nearest major mall or shopping centre. Score: <0.5km=5, 0.5-1.5km=4, 1.5-3km=3, 3-5km=2, >5km=1.",
        "sort_order": 16,
    },
    {
        "criterion_code": "CRIT-017",
        "name": "Proximity — Park / Greenery",
        "category": "location",
        "weight": 5.0,
        "scoring_type": "proximity_km",
        "description": "Distance to public park or significant green area. Score: <0.3km=5, 0.3-0.8km=4, 0.8-2km=3, 2-4km=2, >4km=1.",
        "sort_order": 17,
    },
    {
        "criterion_code": "CRIT-018",
        "name": "Proximity — IT / Business Park",
        "category": "location",
        "weight": 7.0,
        "scoring_type": "proximity_km",
        "description": "Distance to major IT or business park (employment hub). Score: <1km=5, 1-3km=4, 3-6km=3, 6-10km=2, >10km=1.",
        "sort_order": 18,
    },
    {
        "criterion_code": "CRIT-019",
        "name": "Public Bus Connectivity",
        "category": "location",
        "weight": 4.0,
        "scoring_type": "scale_1_5",
        "description": "Quality of bus connectivity. 5=excellent (multiple routes, frequent), 1=none.",
        "sort_order": 19,
    },
    {
        "criterion_code": "CRIT-020",
        "name": "Daily Essentials / Market Access",
        "category": "location",
        "weight": 5.0,
        "scoring_type": "proximity_km",
        "description": "Distance to nearest supermarket or daily essentials market. Score: <0.3km=5, 0.3-0.8km=4, 0.8-1.5km=3, 1.5-3km=2, >3km=1.",
        "sort_order": 20,
    },
    # Property (5)
    {
        "criterion_code": "CRIT-021",
        "name": "Floor Level",
        "category": "property",
        "weight": 4.0,
        "scoring_type": "scale_1_5",
        "description": "Floor position. 5=high floor with views (8+), 4=mid-high (5-7), 3=mid (3-4), 2=low (2), 1=ground floor.",
        "sort_order": 21,
    },
    {
        "criterion_code": "CRIT-022",
        "name": "Facing Direction",
        "category": "property",
        "weight": 4.0,
        "scoring_type": "scale_1_5",
        "description": "Property facing direction. 5=East, 4=North, 3=North-East, 2=West, 1=South.",
        "sort_order": 22,
    },
    {
        "criterion_code": "CRIT-023",
        "name": "Property Age",
        "category": "property",
        "weight": 6.0,
        "scoring_type": "scale_1_5",
        "description": "Age of the building. 5=0-3 years, 4=3-7 years, 3=7-12 years, 2=12-20 years, 1=20+ years.",
        "sort_order": 23,
    },
    {
        "criterion_code": "CRIT-024",
        "name": "Covered Parking",
        "category": "property",
        "weight": 5.0,
        "scoring_type": "scale_1_5",
        "description": "Parking availability. 5=2+ covered slots, 4=1 covered slot, 3=1 open slot, 2=visitor parking only, 1=none.",
        "sort_order": 24,
    },
    {
        "criterion_code": "CRIT-025",
        "name": "Power Backup",
        "category": "property",
        "weight": 3.0,
        "scoring_type": "boolean",
        "description": "100% power backup available in the unit and common areas.",
        "sort_order": 25,
    },
    # Society (5)
    {
        "criterion_code": "CRIT-026",
        "name": "Gated Community with Security",
        "category": "society",
        "weight": 6.0,
        "scoring_type": "boolean",
        "description": "Fully gated complex with 24/7 security personnel and CCTV.",
        "sort_order": 26,
    },
    {
        "criterion_code": "CRIT-027",
        "name": "Society Type",
        "category": "society",
        "weight": 5.0,
        "scoring_type": "scale_1_5",
        "description": "Society classification. 5=premium integrated township, 4=branded developer society, 3=standard society, 2=old co-operative, 1=standalone independent.",
        "sort_order": 27,
    },
    {
        "criterion_code": "CRIT-028",
        "name": "Lift Availability",
        "category": "society",
        "weight": 4.0,
        "scoring_type": "boolean",
        "description": "Functional passenger lift in the building.",
        "sort_order": 28,
    },
    {
        "criterion_code": "CRIT-029",
        "name": "Water Supply Quality",
        "category": "society",
        "weight": 4.0,
        "scoring_type": "scale_1_5",
        "description": "Water availability and quality. 5=24/7 municipal + backup, 4=regular municipal with backup, 3=timed supply with tank, 2=partial supply, 1=borewell only.",
        "sort_order": 29,
    },
    {
        "criterion_code": "CRIT-030",
        "name": "Society Maintenance Quality",
        "category": "society",
        "weight": 5.0,
        "scoring_type": "scale_1_5",
        "description": "Overall maintenance of common areas and building. 5=excellent, 1=poor.",
        "sort_order": 30,
    },
    # Vastu (1)
    {
        "criterion_code": "CRIT-031",
        "name": "Vastu Compliance",
        "category": "vastu",
        "weight": 5.0,
        "scoring_type": "scale_1_5",
        "description": "Vastu Shastra compliance. 5=highly compliant (North/NE facing, auspicious layout), 3=neutral, 1=significant Vastu doshas (South-facing, inauspicious layout). Scored by AI using vastu-shastra knowledge base.",
        "sort_order": 31,
    },
    # Reputation (3) — Phase 9, design doc §5.3/§11. Manually-triggered, optional
    # category like vastu (see propguru_verifier.OPTIONAL_CATEGORIES). Distinct
    # from the deterministic CRIT-027 (Society Type classification, scored from
    # property master data) and CRIT-029 (Water Supply Quality, a physical
    # infrastructure fact) — these three instead capture reputational signal
    # gathered by web search: builder track record, society's lived-in
    # reputation, and how reliable that water supply has actually been in
    # practice, independent of the on-paper supply arrangement.
    {
        "criterion_code": "CRIT-032",
        "name": "Builder Reputation",
        "category": "reputation",
        "weight": 5.0,
        "scoring_type": "scale_1_5",
        "description": "Builder/developer's market reputation and delivery track record, from web search. 5=top-tier builder with strong on-time delivery history, 3=average/mixed reviews, 1=poor reputation or history of delays/disputes.",
        "sort_order": 32,
    },
    {
        "criterion_code": "CRIT-033",
        "name": "Society Reputation",
        "category": "reputation",
        "weight": 4.0,
        "scoring_type": "scale_1_5",
        "description": "Society/complex's lived-in reputation among residents (management, disputes, upkeep), from web search and resident reviews. 5=excellent reputation, 3=no notable issues found, 1=frequent resident complaints or disputes.",
        "sort_order": 33,
    },
    {
        "criterion_code": "CRIT-034",
        "name": "Water Reliability Reputation",
        "category": "reputation",
        "weight": 3.0,
        "scoring_type": "scale_1_5",
        "description": "Real-world reliability of water supply in practice (independent of CRIT-029's on-paper arrangement), from resident reviews/local reports of shortages. 5=no reported shortages, 3=occasional/seasonal issues, 1=chronic shortage reports.",
        "sort_order": 34,
    },
]

# BRE demo rules (Phase 6, design doc §6/§11) — hand-authored master data, like
# _CRITERIA above, not inventory-derived. Deliberately use only fields already
# available in propguru_inventory.reference (Phase 1) — the design doc's own
# illustrative examples (registry_status_id, last_registry_year) are Phase 7
# "scraped" fields per the user's own field taxonomy and don't exist yet.
_BRE_RULES = [
    {
        "rule_code": "BRE-001",
        "name": "Aging building caution",
        "description": "Societies older than 20 years carry more refurbishment risk — trim the acquisition ceiling.",
        "scope": "price_y",
        "condition_field": "society_age_years",
        "condition_operator": "gt",
        "condition_value": "20",
        "effect_type": "pct",
        "effect_value": -5.0,
        "priority": 100,
    },
    {
        "rule_code": "BRE-002",
        "name": "Valuation blocked caution",
        "description": "A blocked valuation reason on the source inventory means unresolved data-quality issues — force confidence down regardless of coverage/score_factor.",
        "scope": "confidence",
        "condition_field": "valuation_blocked_reason",
        "condition_operator": "is_not_null",
        "condition_value": None,
        "effect_type": "set_confidence",
        "effect_confidence": "low",
        "priority": 100,
    },
    {
        "rule_code": "BRE-003",
        "name": "CRM-flagged duplicate caution",
        "description": "MySQL itself flagged this submission as a duplicate even though our own canonicalization (Phase 2) picked it as the winner — worth extra analyst scrutiny.",
        "scope": "confidence",
        "condition_field": "is_duplicate",
        "condition_operator": "is_true",
        "condition_value": None,
        "effect_type": "set_confidence",
        "effect_confidence": "medium",
        "priority": 110,
    },
    # BRE-004..009 added 2026-08-08 (user request: BRE data was "partially
    # missing many required fields" — only 3 rules existed, and 3 of
    # calculate_price's own bre_context fields (city_score/weather_score/
    # locality_score/pet_friendly_index, wired in Phase 9) had ZERO rules
    # referencing them). Each condition_field below is a real, deterministic
    # fact NOT already represented by a weighted evaluation criterion —
    # deliberately avoids double-counting a signal score_factor already
    # weighs in (e.g. no rule here duplicates CRIT-021 Floor or CRIT-032
    # Builder Reputation, which already cover floor level / builder quality).
    {
        "rule_code": "BRE-004",
        "name": "Unregistered property risk",
        "description": "No registry entry exists for this unit — real legal/title risk not captured by any scored criterion. Trim the ceiling and force confidence down.",
        "scope": "price_y",
        "condition_field": "registry_status_name",
        "condition_operator": "eq",
        "condition_value": "Not Registered",
        "effect_type": "pct",
        "effect_value": -8.0,
        "priority": 90,
    },
    {
        "rule_code": "BRE-005",
        "name": "Unregistered property confidence caution",
        "description": "Same trigger as BRE-004 — an unregistered property's evaluation should never be presented as high confidence regardless of coverage/score_factor.",
        "scope": "confidence",
        "condition_field": "registry_status_name",
        "condition_operator": "eq",
        "condition_value": "Not Registered",
        "effect_type": "set_confidence",
        "effect_confidence": "low",
        "priority": 90,
    },
    {
        "rule_code": "BRE-006",
        "name": "Registry pending caution",
        "description": "Registration is in progress but not complete — a smaller, temporary discount versus a fully unregistered unit (BRE-004).",
        "scope": "price_y",
        "condition_field": "registry_status_name",
        "condition_operator": "eq",
        "condition_value": "Pending",
        "effect_type": "pct",
        "effect_value": -3.0,
        "priority": 95,
    },
    {
        "rule_code": "BRE-007",
        "name": "Weak city fundamentals",
        "description": "Ops-rated city_score below 3/5 (economic/infrastructure fundamentals) — a locality-independent macro signal, not covered by any per-property criterion.",
        "scope": "price_y",
        "condition_field": "city_score",
        "condition_operator": "lt",
        "condition_value": "3",
        "effect_type": "pct",
        "effect_value": -3.0,
        "priority": 120,
    },
    {
        "rule_code": "BRE-008",
        "name": "Weak locality desirability",
        "description": "Ops-rated locality_score below 3/5 — micro-market demand/appreciation signal, independent of this specific unit's own scored attributes.",
        "scope": "price_y",
        "condition_field": "locality_score",
        "condition_operator": "lt",
        "condition_value": "3",
        "effect_type": "pct",
        "effect_value": -3.0,
        "priority": 120,
    },
    {
        "rule_code": "BRE-009",
        "name": "Adverse climate profile",
        "description": "Ops-rated weather_score below 3/5 — a smaller adjustment than city/locality desirability since climate affects livability, not transaction fundamentals, as directly.",
        "scope": "price_y",
        "condition_field": "weather_score",
        "condition_operator": "lt",
        "condition_value": "3",
        "effect_type": "pct",
        "effect_value": -2.0,
        "priority": 130,
    },
]

# Fallback carpet-area sizes by BHK configuration (added 2026-08-08) — the
# exact table that would have prevented the Amoda 2 / OWNER2403 incident (a
# manually-added property with no carpet_area_sqft anywhere produced a
# silent ₹0 base_price, since market_rate × 0 is still a number, not an
# error). Reasonable, round, Indian-apartment-typical carpet areas — always
# Ops-editable via PUT /bhk-default-sizes/{id}, and only ever a STARTING
# point: create_deal_from_inventory only reaches for this when the mirror
# genuinely has no real unit_size_sqft, and the specific property's own
# carpet_area_sqft is always still correctable afterward via PATCH
# /properties, exactly like every other field these fallbacks touch.
_BHK_DEFAULT_NOTE = "Seed default — correct via PUT /bhk-default-sizes/{id} if your market differs."
_BHK_DEFAULT_SIZES = [
    {
        "bhk_value": 1.0,
        "bhk_label": "1 BHK",
        "default_carpet_sqft": 600.0,
        "notes": _BHK_DEFAULT_NOTE,
    },
    {
        "bhk_value": 1.5,
        "bhk_label": "1.5 BHK",
        "default_carpet_sqft": 800.0,
        "notes": _BHK_DEFAULT_NOTE,
    },
    {
        "bhk_value": 2.0,
        "bhk_label": "2 BHK",
        "default_carpet_sqft": 1000.0,
        "notes": _BHK_DEFAULT_NOTE,
    },
    {
        "bhk_value": 2.5,
        "bhk_label": "2.5 BHK",
        "default_carpet_sqft": 1200.0,
        "notes": _BHK_DEFAULT_NOTE,
    },
    {
        "bhk_value": 3.0,
        "bhk_label": "3 BHK",
        "default_carpet_sqft": 1400.0,
        "notes": _BHK_DEFAULT_NOTE,
    },
    {
        "bhk_value": 3.5,
        "bhk_label": "3.5 BHK",
        "default_carpet_sqft": 1550.0,
        "notes": _BHK_DEFAULT_NOTE,
    },
    {
        "bhk_value": 4.0,
        "bhk_label": "4 BHK",
        "default_carpet_sqft": 1800.0,
        "notes": _BHK_DEFAULT_NOTE,
    },
    {
        "bhk_value": 4.5,
        "bhk_label": "4.5 BHK",
        "default_carpet_sqft": 2050.0,
        "notes": _BHK_DEFAULT_NOTE,
    },
    {
        "bhk_value": 5.0,
        "bhk_label": "5 BHK",
        "default_carpet_sqft": 2300.0,
        "notes": _BHK_DEFAULT_NOTE,
    },
]

# _PROPERTIES and _MARKET_COMPS used to be hardcoded here (10 fictional
# properties, 5 disconnected market comps). Design doc §11 Phase 4 / §8.1
# replaces both with generation from a real, synced, canonicalized sample of
# MySQL inventories — see _select_seed_sample / _market_comps_for_sample below.
# _CRITERIA stays hand-authored — it's genuinely master data (Propguru's own
# scoring rubric), not inventory-derived; there's no MySQL analog for it.
# Channel partners used to be hand-authored here too (_CHANNEL_PARTNERS, 8
# fictional CPs) — now read live from MySQL instead (see the note above).

# How many canonical inventories to promote into demo deals, and how many to
# take per city (for geographic variety) when selecting the sample.
SEED_SAMPLE_SIZE = 12
SEED_PER_CITY_CAP = 3

# Real area (sqft) isn't available yet — it lives behind unit_size_id, a
# "scraped" field per the design doc's field taxonomy (§4), not enriched until
# Phase 7. This assumed average area is a documented placeholder used only to
# derive a directionally-varied avg_price_per_sqft per locality for the demo
# seed; it is not presented as real market data (see data_source below).
_ASSUMED_AVG_AREA_SQFT = 1000.0


# Only inventories still in this CRM status are eligible to seed as a fresh
# Propguru "lead" (design doc §21) — every other status (Lost, Rejected,
# Negotiations Ongoing, any Executed/closed stage, etc.) represents a
# real-world submission that's already dead or already well past "just
# arrived," and re-surfacing it as a brand-new lead in the demo pipeline
# would misrepresent it. Confirmed via AskUserQuestion — user chose the
# conservative "only Submitted" option over broader alternatives.
_SEEDABLE_INVENTORY_STATUSES = {"Submitted"}


def _select_seed_sample(refs: list[PropguruInventoryReference]) -> list[PropguruInventoryReference]:
    """Pick a small, city-varied, price-varied sample of canonical, valid
    inventories to promote into demo deals (design doc §8.1 point 1) — not the
    whole mirror, which would flood the demo pipeline with hundreds of deals."""
    valid = [
        r
        for r in refs
        if r.is_canonical
        and r.initial_customer_asking_price
        and not r.valuation_blocked_reason
        and r.inventory_status_name in _SEEDABLE_INVENTORY_STATUSES
    ]
    by_city: dict[str, list[PropguruInventoryReference]] = {}
    for r in valid:
        by_city.setdefault(r.city_name or "Unknown", []).append(r)

    sample: list[PropguruInventoryReference] = []
    for city_refs in by_city.values():
        city_refs.sort(key=lambda r: r.initial_customer_asking_price)
        step = max(1, len(city_refs) // SEED_PER_CITY_CAP)
        sample.extend(city_refs[::step][:SEED_PER_CITY_CAP])
        if len(sample) >= SEED_SAMPLE_SIZE:
            break
    return sample[:SEED_SAMPLE_SIZE]


def _area_scores_for_sample(
    sample: list[PropguruInventoryReference],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Derive placeholder city_scores / locality_scores rows for every
    city/locality actually present in the sample (design doc §5.3/§11 Phase 9).

    Unlike _market_comps_for_sample, there is no signal anywhere in the
    mirror to derive real city/weather/locality/pet-friendly scores from —
    these are genuinely Ops-managed master data (like propguru_market_comps'
    own price fields started out). Seeded at a neutral 3.0/5 midpoint with a
    'notes' field flagging them as placeholders, purely so every seeded deal's
    city/locality has *a* row the BRE (§6) can look up and Ops can edit,
    rather than leaving calculate_price's area-grain BRE context permanently
    empty in the demo. Real values are an Ops master-data task, not something
    this seed script can responsibly fabricate.
    """
    cities: set[str] = set()
    localities: set[tuple[str, str | None]] = set()
    for r in sample:
        if r.city_name:
            cities.add(r.city_name)
        if r.locality_name:
            localities.add((r.locality_name, r.city_name))

    city_rows = [
        {
            "city_name": city,
            "city_score": 3.0,
            "weather_score": 3.0,
            "notes": "placeholder — seeded from demo sample, not real market data (design doc §11 Phase 9)",
        }
        for city in sorted(cities)
    ]
    locality_rows = [
        {
            "locality_name": locality,
            "city_name": city,
            "locality_score": 3.0,
            "pet_friendly_index": 3.0,
            "notes": "placeholder — seeded from demo sample, not real market data (design doc §11 Phase 9)",
        }
        for locality, city in sorted(localities)
    ]
    return city_rows, locality_rows


def _market_comps_for_sample(sample: list[PropguruInventoryReference]) -> list[dict[str, Any]]:
    """Cross-reference market comps to the localities actually present in the
    sample (design doc §8.1 point 4) instead of fictional disconnected names."""
    by_locality: dict[str, list[float]] = {}
    for r in sample:
        if r.locality_name and r.initial_customer_asking_price:
            by_locality.setdefault(r.locality_name, []).append(r.initial_customer_asking_price)

    comps = []
    for locality, prices in by_locality.items():
        avg_price = sum(prices) / len(prices)
        avg_per_sqft = round(avg_price / _ASSUMED_AVG_AREA_SQFT / 100) * 100
        comps.append(
            {
                "locality": locality,
                "property_type": "apartment",
                "avg_price_per_sqft": float(avg_per_sqft),
                "min_price_per_sqft": float(round(avg_per_sqft * 0.8 / 100) * 100),
                "max_price_per_sqft": float(round(avg_per_sqft * 1.25 / 100) * 100),
                "price_trend_6m_pct": 0.0,  # no real trend data available yet — see _ASSUMED_AVG_AREA_SQFT note
                "transaction_count_6m": len(prices),
                "data_source": "estimated from propguru_inventory mirror — design doc §11 Phase 4",
            }
        )
    return comps


# ── Seed helper ────────────────────────────────────────────────────────────────


async def _seed_master_data(
    session: AsyncSession,
    mysql_session: AsyncSession | None = None,
) -> dict[str, Any]:
    """Seed all Propguru master data. Idempotent — skips if already seeded.

    Deliberately does NOT create any properties/deals (design doc §22, changed
    2026-07-31 — this used to auto-promote a sample into deals, but that meant
    every fresh `make up` silently created deals nobody asked for). Seeding
    now only syncs the read-only inventory mirror (Phase 1) — deal creation is
    always a manual "+ Create Deal" action on the Inventory page from here on,
    the same production `create_deal_from_inventory` path, just never called
    automatically. `_select_seed_sample` is still used, but only to pick a
    representative locality/price sample for market comps and area-grain
    scores (§8.1 point 4) — it no longer feeds deal creation.
    """
    # Idempotency check — CRIT-001 is unconditionally seeded below regardless
    # of MySQL/channel-partner availability, so it's a reliable "already
    # seeded" signal (unlike checking for a channel partner, which is no
    # longer hand-inserted here — see the note above _CRITERIA).
    existing = (
        await session.execute(
            select(PropguruEvaluationCriteria).where(
                PropguruEvaluationCriteria.criterion_code == "CRIT-001"
            )
        )
    ).scalar_one_or_none()
    if existing:
        return {"status": "already seeded"}

    counts: dict[str, Any] = {}

    # 1. Channel partners are NOT bulk-seeded here — they're read live from
    # MySQL and only ever anchored into propguru_channel_partners lazily, one
    # at a time, when a deal is actually (manually) created from an inventory
    # (see create_deal_from_inventory / master.get_or_create_cp_anchor). Seed
    # itself never anchors any — there's no deal creation to trigger it.

    # 2. Evaluation criteria (hand-authored master data — not inventory-derived)
    for c in _CRITERIA:
        session.add(PropguruEvaluationCriteria(**c, is_active=True))
    await session.flush()
    counts["evaluation_criteria"] = len(_CRITERIA)

    # 2b. BRE demo rules (Phase 6, design doc §6) — hand-authored master data
    for r in _BRE_RULES:
        session.add(PropguruBreRule(**r, is_active=True))
    await session.flush()
    counts["bre_rules"] = len(_BRE_RULES)

    # 2c. BHK-default carpet-area fallback sizes (added 2026-08-08)
    for b in _BHK_DEFAULT_SIZES:
        session.add(PropguruBhkDefaultSize(**b))
    await session.flush()
    counts["bhk_default_sizes"] = len(_BHK_DEFAULT_SIZES)

    # 3. Sync the inventory mirror — fail-open. A stale/empty mirror degrades
    # the demo sample rather than blocking `make up` if MySQL isn't reachable
    # yet (e.g. fde_reader not created — see CLAUDE.md gotcha).
    sync_note = None
    if mysql_session is not None:
        try:
            # Discard newly_canonical_ids — seed deliberately never auto-enriches
            # (Phase 10, see SyncRequest.auto_pipeline's docstring): seeding
            # must stay cheap/fast/offline-friendly, unlike a real production
            # sync, and shouldn't require an LLM key just to run `make up`.
            await _run_sync(session, mysql_session, inventory_id=None, triggered_by="seed")
        except Exception as exc:
            sync_note = (
                f"inventory sync failed during seed, using whatever was already mirrored: {exc}"
            )
    else:
        sync_note = (
            "no MySQL session available — using whatever is already in propguru_inventory.reference"
        )

    all_refs = (await session.execute(select(PropguruInventoryReference))).scalars().all()
    sample = _select_seed_sample(list(all_refs))

    # 4. NO properties/deals are created here (design doc §22) — `sample` is
    # used below only to derive market comps / area scores for a
    # representative set of localities. Promoting an inventory into a deal is
    # always a manual "+ Create Deal" click on the Inventory page.
    counts["properties"] = 0
    counts["deals"] = 0
    counts["deals_note"] = (
        "Seed no longer auto-creates deals — use '+ Create Deal' on the Inventory page "
        "(or POST /api/v1/propguru/inventory/{inventory_id}/create-deal) for whichever "
        "real, synced inventories you want to promote."
    )
    if sync_note:
        counts["inventory_sync_note"] = sync_note
    if not sample:
        counts["warning"] = (
            "No inventories available yet for market comps/area scores — "
            "propguru_inventory.reference has no canonical, valid inventories. Run "
            "POST /api/v1/propguru/inventory/sync (or click 'Sync from CRM' on the "
            "Inventory page) once MySQL is reachable, then re-run /simulation/seed."
        )

    # 5. Market comps — cross-referenced to the localities actually present in
    # the sample (design doc §8.1 point 4), not fictional disconnected names.
    today = date.today()
    comps = _market_comps_for_sample(sample)
    for m in comps:
        session.add(PropguruMarketComp(**m, as_of_date=today))
    await session.flush()
    counts["market_comps"] = len(comps)

    # 6. Area-grain reputation scores (Phase 9, design doc §5.3) — placeholder
    # Ops-managed rows for every city/locality in the sample, so BRE context
    # (evaluation.py:calculate_price) always has something to look up in the demo.
    city_rows, locality_rows = _area_scores_for_sample(sample)
    for c in city_rows:
        session.add(PropguruCityScore(**c))
    for loc in locality_rows:
        session.add(PropguruLocalityScore(**loc))
    await session.flush()
    counts["city_scores"] = len(city_rows)
    counts["locality_scores"] = len(locality_rows)

    await session.commit()
    counts["status"] = "seeded"
    return counts


# ── Endpoints ──────────────────────────────────────────────────────────────────


@router.post("/simulation/seed")
async def seed_data(
    session: AsyncSession = Depends(get_session),
    mysql_session: AsyncSession = Depends(get_mysql_session),
    _: str = Depends(verify_api_key),
):
    """Seed all Propguru master data (idempotent)."""
    return await _seed_master_data(session, mysql_session)


@router.post("/simulation/reset")
async def reset_data(
    resync: bool = False,
    session: AsyncSession = Depends(get_session),
    mysql_session: AsyncSession = Depends(get_mysql_session),
    _: str = Depends(verify_api_key),
):
    """Delete all Propguru evaluation/deal data and reseed from scratch.

    Deliberately does NOT touch propguru_inventory.* by default (design doc §8.2)
    — the mirror is expensive to re-sync and isn't evaluation state. Pass
    ?resync=true to also wipe and re-pull the inventory mirror from MySQL.
    """
    tables = [
        "propguru_bre_rule_applications",  # FK -> evaluation_reports + bre_rules, must go first
        "propguru_evaluation_scores",
        "propguru_evaluation_reports",
        "propguru_deals",
        "propguru_market_comps",
        "propguru_city_scores",
        "propguru_locality_scores",
        "propguru_properties",
        "propguru_evaluation_criteria",
        "propguru_bre_rules",
        "propguru_bhk_default_sizes",
        "propguru_channel_partners",
    ]
    if resync:
        tables += ["propguru_inventory.sync_runs", "propguru_inventory.reference"]
    for table in tables:
        await session.execute(text(f"DELETE FROM {table}"))
    await session.commit()
    result = await _seed_master_data(session, mysql_session)
    return {"reset": True, "resync": resync, "seed": result}


# Demo scenarios used to point at hardcoded PROP-001/PROP-003/PROP-010 codes.
# Those no longer exist (design doc §11 Phase 4) — properties are now
# inventory-derived with codes like PROP-KHFN0376, which vary by environment
# and sync timing. Scenarios dynamically pick from whatever inventory-sourced
# deals currently exist, by relative characteristics (price, building age) —
# since deal creation is manual (design doc §22), that means "whatever's been
# manually created so far," not a fixed seeded sample.
_SCENARIOS = {
    "s1-normal": {
        "name": "Normal Evaluation",
        "description": "Selects the median-priced deal among existing inventory-sourced deals — a standard property, good connectivity, high-confidence evaluation expected.",
    },
    "s2-luxury": {
        "name": "Luxury Property",
        "description": "Selects the highest-priced deal among existing inventory-sourced deals — premium pricing expected.",
    },
    "s3-missing-data": {
        "name": "Aging / Incomplete Data",
        "description": "Selects the oldest-building deal among existing inventory-sourced deals. Note: bedrooms, area, and facing are unpopulated on ALL inventory-sourced properties until Phase 7 enrichment runs — this scenario is now representative of the norm, not an edge case.",
    },
}


@router.get("/simulation/scenarios")
async def list_scenarios(
    _: str = Depends(verify_api_key),
):
    """Return available demo scenarios."""
    return [{"id": sid, **meta} for sid, meta in _SCENARIOS.items()]


async def _seeded_deal_property_inventory_triples(
    session: AsyncSession,
) -> list[tuple[PropguruDeal, PropguruProperty, PropguruInventoryReference]]:
    result = await session.execute(
        select(PropguruDeal, PropguruProperty, PropguruInventoryReference)
        .join(PropguruProperty, PropguruDeal.property_id == PropguruProperty.id)
        .join(
            PropguruInventoryReference,
            PropguruProperty.source_inventory_id == PropguruInventoryReference.inventory_id,
        )
    )
    return list(result.all())


@router.post("/simulation/scenario/{scenario_id}")
async def run_scenario(
    scenario_id: str = Path(...),
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Highlight one of the existing, inventory-sourced deals matching a named
    scenario's characteristics. Does NOT create a deal itself — deal creation
    is always manual (design doc §22) — it just picks which existing deal
    best fits the scenario and advances it to `evaluation_pending` so it's
    ready to demo. One inventory is always exactly one deal (design doc §3.4)."""
    if scenario_id not in _SCENARIOS:
        raise HTTPException(status_code=404, detail=f"Unknown scenario '{scenario_id}'")

    triples = await _seeded_deal_property_inventory_triples(session)
    if not triples:
        raise HTTPException(
            status_code=404,
            detail=(
                "No inventory-sourced deals found yet — deal creation is manual now "
                "(design doc §22). Sync inventory and click '+ Create Deal' on a few "
                "records from the Inventory page first, then re-run this scenario."
            ),
        )

    if scenario_id == "s1-normal":
        triples.sort(key=lambda t: t[2].initial_customer_asking_price or 0)
        deal, prop, ref = triples[len(triples) // 2]
    elif scenario_id == "s2-luxury":
        deal, prop, ref = max(triples, key=lambda t: t[2].initial_customer_asking_price or 0)
    else:  # s3-missing-data
        deal, prop, ref = max(triples, key=lambda t: t[2].society_age_years or 0)

    if deal.stage == "lead":
        deal.stage = "evaluation_pending"
        await session.commit()

    return {
        "scenario": scenario_id,
        "status": "ready",
        "deal_code": deal.deal_code,
        "deal_id": str(deal.id),
        "property": prop.property_code,
        "source_inventory_id": ref.inventory_id,
    }
