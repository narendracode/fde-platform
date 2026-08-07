"""Propguru inventory mirror — MySQL (CRM, read-only) -> Postgres `propguru_inventory` schema.

Phases 1-3 and 7 of docs/propguru-inventory-evaluation-design.md §11: syncs the
raw mirror (Phase 1), resolves duplicate submissions of the same unit to a
single canonical row (Phase 2, §3.5), promotes canonical inventories into
deals (Phase 3, §5.1), and records scraped/enriched field values (Phase 7,
§5.2). This module is the only place in the codebase that queries MySQL, and
it only ever SELECTs — see design doc §3.3 for why MySQL must stay strictly
read-only, and §9 for the PII risk that makes the column whitelist below
non-negotiable.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from fde_agent.agent.propguru_society_location import resolve_location
from fde_agent.api.dependencies import verify_api_key
from fde_agent.api.routes.propguru.evaluation import (
    _bhk_default_carpet_sqft,
    _bhk_value_from_bhk_name,
    pre_evaluate,
)
from fde_agent.api.routes.propguru.master import get_or_create_cp_anchor
from fde_agent.db.models import (
    Agent,
    AgentRun,
    PropguruDeal,
    PropguruInventoryEnrichment,
    PropguruInventoryReference,
    PropguruInventorySyncRun,
    PropguruProperty,
)
from fde_agent.db.mysql_session import get_mysql_session
from fde_agent.db.session import get_session

router = APIRouter(prefix="/api/v1/propguru/inventory", tags=["propguru-inventory"])

# Whitelisted SELECT — `inventories` + the minimal locality/builder lookup chain
# (inventory_societies -> localities -> micro_markets -> cities) plus each
# field's own small classification/lookup table (bhk, unit size, toilet type,
# facing x2, registry status) only. NEVER join customers, channel_partners
# financials, or any other table — that's where the real PII (PAN, bank
# details, mobile numbers) lives in this MySQL dump. Design doc §35: these
# additional joins are what let previously-"scraped" fields (unit size,
# facing, registry status, parking, etc.) resolve deterministically from
# MySQL's own data instead of a web search, whenever MySQL actually has them.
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
        i.is_duplicate, i.valuation_blocked_reason, i.updated_at AS mysql_updated_at,
        i.bhk_id, bhk.name AS bhk_name,
        i.unit_size_id AS mysql_unit_size_id, usz.size AS unit_size_sqft,
        i.toilet_id AS toilet_type_id, toilet.name AS toilet_type_name,
        i.exit_facing_id AS exit_facing_id_mysql, exit_f.name AS exit_facing_name,
        i.balcony_facing_id AS balcony_facing_id_mysql, balc_f.name AS balcony_facing_name,
        i.registry_status_id AS registry_status_id_mysql, reg.name AS registry_status_name,
        i.registry_maxima, i.last_registry_year, i.last_registry_month,
        i.housing_listing_range, i.acre_99_listing_range,
        i.open_parking, i.covered_parking
    FROM inventories i
    LEFT JOIN inventory_poc_types pt ON pt.id = i.poc_type_id
    LEFT JOIN inventory_societies soc ON soc.id = i.society_name_id
    LEFT JOIN localities loc ON loc.id = soc.locality_id
    LEFT JOIN micro_markets mm ON mm.id = loc.micro_market_id
    LEFT JOIN cities city ON city.id = mm.city_id
    LEFT JOIN inventory_status_types st ON st.id = i.inventory_status_id
    LEFT JOIN inventory_bhk_types bhk ON bhk.id = i.bhk_id
    LEFT JOIN inventory_society_unit_sizes usz ON usz.id = i.unit_size_id
    LEFT JOIN inventory_inventorytoilettype toilet ON toilet.id = i.toilet_id
    LEFT JOIN inventory_facing_types exit_f ON exit_f.id = i.exit_facing_id
    LEFT JOIN inventory_facing_types balc_f ON balc_f.id = i.balcony_facing_id
    LEFT JOIN inventory_registry_status_types reg ON reg.id = i.registry_status_id
"""
_INVENTORY_QUERY_ALL = text(_INVENTORY_SELECT)
_INVENTORY_QUERY_ONE = text(_INVENTORY_SELECT + " WHERE i.inventory_id = :inventory_id")


class SyncRequest(BaseModel):
    inventory_id: str | None = None  # sync a single record; omit to sync everything
    # Phase 10, design doc §5.1.1/§11 "automated mode" — when true, automatically
    # queue enrichment (Phase 7) for every newly-canonical inventory this sync
    # pulled in, instead of waiting for a manual "Enrich" click. Defaults to
    # false: this incurs real LLM/web-search cost per inventory, so it must be
    # opted into explicitly rather than firing on every routine sync (and
    # deliberately never auto-enabled for /simulation/seed — see simulation.py).
    auto_pipeline: bool = False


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
        "duplicate_group_key": r.duplicate_group_key,
        "is_canonical": r.is_canonical,
        "canonical_inventory_id": r.canonical_inventory_id,
        "canonical_selection_reason": r.canonical_selection_reason,
        "canonical_selected_at": r.canonical_selected_at.isoformat()
        if r.canonical_selected_at
        else None,
        "mysql_updated_at": r.mysql_updated_at.isoformat() if r.mysql_updated_at else None,
        "synced_at": r.synced_at.isoformat() if r.synced_at else None,
        "sync_status": r.sync_status,
        # Design doc §35 — real MySQL-resolved values for fields that used to
        # be enrichment-only. Exposed under clear, unambiguous names here;
        # MIRROR_FALLBACK_ENRICHMENT_FIELDS maps each enrichment field_name to
        # the key below that holds its authoritative mirror value.
        "bhk_id": r.bhk_id,
        "bhk_name": r.bhk_name,
        "unit_size_sqft": r.unit_size_sqft,
        "toilet_type_name": r.toilet_type_name,
        "exit_facing_name": r.exit_facing_name,
        "balcony_facing_name": r.balcony_facing_name,
        "registry_status_name": r.registry_status_name,
        "registry_maxima": r.registry_maxima,
        "last_registry_year": r.last_registry_year,
        "last_registry_month": r.last_registry_month,
        "housing_listing_range": r.housing_listing_range,
        "acre_99_listing_range": r.acre_99_listing_range,
        "open_parking": r.open_parking,
        "covered_parking": r.covered_parking,
    }


def _apply_builder_enrichment_fallback(
    item: dict[str, Any], enrichment_builder_value: str | None
) -> None:
    """If the mirror's own `builder` (inventory_societies.builder in MySQL) is
    empty — common, not just theoretical, see design doc §16 — fall back to a
    scraped enrichment value so the Inventory list/detail views show
    *something* useful instead of a blank. This is a read-time display
    fallback only: `reference.builder` itself is never written to by
    enrichment (§5.2's "never writes to the mirror" rule is unchanged), so
    storage stays exactly as separated as before — only what's *displayed*
    for the compact `builder` field now prefers a known value over a blank
    one, the same "MySQL-native, enrichment fills the gap when missing"
    convention already documented for total_floor/sunlight_score.
    `item["builder_source"]` lets the UI mark a fallback value as scraped
    rather than implying it's a confirmed CRM fact.
    """
    item["builder_source"] = "mirror"
    if not item.get("builder") and enrichment_builder_value:
        item["builder"] = enrichment_builder_value
        item["builder_source"] = "enrichment"


def _apply_mirror_fallback_to_enrichment_display(result: dict[str, Any]) -> None:
    """Design doc §35 — once a field becomes mirror-backed (real MySQL data),
    the mirror value must win in the DISPLAY too, not just in future
    `_compute_enrichment_todo` decisions. Without this, a field enriched via
    web search *before* this fix (or before MySQL ever had the value) keeps
    showing its old, possibly-wrong scraped value in `result["enrichment"]`
    forever — exactly the live-reported bug (`unit_size_id` showing a vague
    scraped society-wide size list when the exact unit's own size was sitting
    in MySQL the whole time). This never touches the underlying
    `propguru_inventory.enrichment` row (that historical record is left
    alone) — it only overrides what THIS response shows, synthesizing a
    mirror-sourced display entry whenever the mirror has a real value,
    self-healing every future read with zero backfill/migration script
    needed. `builder` is excluded — it already has its own dedicated,
    differently-shaped fallback (`_apply_builder_enrichment_fallback`, mirror
    empty -> use enrichment, the opposite direction from this function).
    """
    enrichment = result.setdefault("enrichment", {})
    for field, mirror_key in MIRROR_FALLBACK_ENRICHMENT_FIELDS.items():
        if field == "builder":
            continue
        mirror_value = result.get(mirror_key)
        if not mirror_value:
            continue
        enrichment[field] = {
            "id": None,
            "inventory_id": result.get("inventory_id"),
            "field_name": field,
            "value": str(mirror_value),
            "confidence": 1.0,
            "source_url": None,
            "source_title": None,
            "source_excerpt": None,
            "source_type": "mysql_mirror",
            "found": True,
            "scraped_at": None,
            "verified_by_analyst": False,
            "verified_at": None,
            "pending_value": None,
            "pending_confidence": None,
            "pending_source_url": None,
            "pending_source_title": None,
            "pending_source_excerpt": None,
            "pending_reason": None,
            "pending_since": None,
        }


# The 14 fields propguru-enrichment-scraper is responsible for — kept here as
# the one canonical list (mirrors ENRICHMENT_FIELD_LABELS' keys in
# inventory.html and the field list in propguru-enrichment-scraper.yaml;
# duplicated across languages/files necessarily, but this is the copy
# _compute_enrichment_todo below is authoritative against).
ALL_ENRICHMENT_FIELDS = (
    "toilet_id",
    "last_registry_year",
    "housing_listing_range",
    "acre_99_listing_range",
    "open_parking",
    "covered_parking",
    "unit_size_id",
    "registry_maxima",
    "registry_status_id",
    "exit_facing_id",
    "balcony_facing_id",
    "total_floor",
    "sunlight_score",
    "builder",
)

# Design doc §37 — a real, live-observed bug: `propguru-enrichment-scraper`'s
# single-field rewrite (§34) dropped the old multi-field prompt's per-field
# descriptions, leaving the agent to infer what a bare field_name like
# "housing_listing_range" means on its own. Confirmed live: the agent saved a
# SQFT/area value ("890 - 1880 sq.ft.") into `acre_99_listing_range`, which is
# supposed to be a PRICE range (e.g. "₹75L - ₹1.6Cr") — a listing page's
# Configuration/Size/Price table gives it both numbers side by side, and
# nothing told it which column this field actually wants. Injected as
# `field_description` context per field (queue/tasks.py) so the agent reads
# an explicit, disambiguating definition instead of guessing from the name.
ENRICHMENT_FIELD_DESCRIPTIONS: dict[str, str] = {
    "toilet_id": "Number of toilets/bathrooms in THIS SPECIFIC unit — a small integer count (e.g. '2'), not an area or price.",
    "last_registry_year": "The calendar year this specific unit was last registered (a 4-digit year, e.g. '2023') — not a price, not an area.",
    "housing_listing_range": (
        "The ASKING PRICE range for this unit/society as listed on housing.com, in Indian Rupees "
        "(e.g. '₹73.87 L - ₹1.58 Cr' or 'Rs. 33 Lacs to 80 Lacs'). This is a MONEY value, never a "
        "square-footage/area value — a listing page often shows Size AND Price columns side by "
        "side; make sure you read the PRICE column, not the Size column, even if the Size numbers "
        "are physically closer to a 'range' heading."
    ),
    "acre_99_listing_range": (
        "The ASKING PRICE range for this unit/society as listed on 99acres, in Indian Rupees "
        "(e.g. '₹75 L - ₹1.6 Cr'). Same distinction as housing_listing_range above: this is a "
        "MONEY value, never a square-footage/area value — do not confuse it with unit_size_id."
    ),
    "open_parking": "Number of open (uncovered) parking slots for this unit — a small integer count.",
    "covered_parking": "Number of covered parking slots for this unit — a small integer count.",
    "unit_size_id": (
        "The carpet/built-up AREA of this unit in SQUARE FEET (e.g. '1500 sqft' or a range like "
        "'890 - 1205 sqft' if the exact configuration isn't specified). This is an AREA value, "
        "never a money/price value — do not confuse it with housing_listing_range/acre_99_listing_range."
    ),
    "registry_maxima": "The maximum registered transaction value on record for this unit/society, in Indian Rupees — a MONEY value.",
    "registry_status_id": "The registration status of this unit — a short status word/phrase (e.g. 'Registered', 'Unregistered', 'Pending'), never a number.",
    "exit_facing_id": "The main door/entrance facing direction of this unit (e.g. 'East', 'North-West') — a compass direction, never a number.",
    "balcony_facing_id": "The balcony facing direction of this unit (e.g. 'South', 'North-East') — a compass direction, never a number.",
    "total_floor": "The TOTAL number of floors in the building/tower (not this unit's own floor number) — a small integer count.",
    "sunlight_score": "A qualitative description or rating of this unit's natural sunlight/daylight (e.g. 'excellent', '4 hours of direct sunlight') — descriptive text, not a price or area.",
    "builder": "The name of the real-estate developer/builder company for this society (e.g. 'Gaurs Group') — a company name.",
}
# Design doc §35 — a user-reported bad `unit_size_id` scrape (a vague
# society-wide size list, when the exact unit's own size was already sitting
# in MySQL via `inventories.unit_size_id`) traced back to a much larger gap:
# nearly every one of these 14 fields already exists as a real, deterministic
# MySQL column or FK lookup — only 3 (total_floor, sunlight_score, builder)
# were ever actually wired into "mirror first, enrichment only if genuinely
# missing." This maps each enrichment field_name to the _reference_out() dict
# key that holds its resolved MySQL value — deliberately NOT the same key
# name in most cases (e.g. "unit_size_id" -> "unit_size_sqft"), since the
# reference row stores a clearly-named resolved value while the enrichment
# taxonomy's field names are historically "_id"-suffixed even though they
# hold descriptive text, not literal foreign keys (that naming predates this
# fix and isn't worth renaming everywhere it's referenced).
# `toilet_id` maps to a real column/lookup too, but `inventory_inventorytoilettype`
# has zero rows in this dataset (verified live) — every toilet_id resolves to
# None here, so this field remains effectively enrichment-only for THIS data,
# not because the mechanism doesn't apply to it.
MIRROR_FALLBACK_ENRICHMENT_FIELDS: dict[str, str] = {
    "total_floor": "total_floor",
    "sunlight_score": "sunlight_score",
    "builder": "builder",
    "toilet_id": "toilet_type_name",
    "unit_size_id": "unit_size_sqft",
    "exit_facing_id": "exit_facing_name",
    "balcony_facing_id": "balcony_facing_name",
    "registry_status_id": "registry_status_name",
    "registry_maxima": "registry_maxima",
    "last_registry_year": "last_registry_year",
    "housing_listing_range": "housing_listing_range",
    "acre_99_listing_range": "acre_99_listing_range",
    "open_parking": "open_parking",
    "covered_parking": "covered_parking",
}


def _compute_enrichment_todo(detail: dict[str, Any]) -> dict[str, str]:
    """Pure — design doc §31's fix for a real, live-observed failure mode:
    the enrichment agent was asked to judge "is builder already known" itself
    by reading raw JSON (an empty string "" counts as missing, per the
    prompt) — and it got this wrong live, treating `"builder": ""` as
    already-known and silently never attempting it, even after the prompt
    was rewritten to state the rule explicitly twice. Judgment calls left to
    an LLM over raw data are not reliable enough for something this
    consequential — so this function makes the SKIP/ATTEMPT decision in code
    instead, for all 14 fields, and the agent is instructed to just read the
    answer rather than re-derive it. `detail` is the same dict get_inventory_detail
    returns (mandatory/mirrored fields at the top level + "enrichment" dict).
    """
    enrichment = detail.get("enrichment") or {}
    todo: dict[str, str] = {}
    for field in ALL_ENRICHMENT_FIELDS:
        mirror_key = MIRROR_FALLBACK_ENRICHMENT_FIELDS.get(field)
        if mirror_key:
            mirror_value = detail.get(mirror_key)
            if mirror_value:
                todo[field] = f"SKIP — already known from the CRM mirror: {mirror_value!r}"
                continue
        entry = enrichment.get(field)
        if entry and entry.get("found"):
            todo[field] = f"SKIP — already known from enrichment: {entry.get('value')!r}"
        elif entry and entry.get("source_type") in _SOCIETY_MATCH_EXEMPT_SOURCE_TYPES:
            # Design doc §54 — a found=false row from the registry database
            # or a vision-extracted document is a CONCLUSIVE determination
            # (e.g. "registry status is Not Registered, so no maxima/year
            # applies"; "floor plan has no usable orientation context"), not
            # a flaky, possibly-stale web search result — unlike every other
            # source_type, retrying it on the next run can't produce a
            # different answer (the same DB record / same document is still
            # there), so this is a terminal SKIP rather than the normal
            # "found=false always retries" rule below. Without this, these 3
            # fields would otherwise get needlessly re-attempted by
            # grounding/web-search on every single enrichment run, wasting a
            # call AND overwriting the informative registry/document reason
            # with a generic, less useful "web search found nothing" result
            # — confirmed live this was happening before this check existed.
            todo[field] = (
                f"SKIP — conclusively determined via {entry.get('source_type')}: not applicable"
            )
        elif entry and entry.get("pending_value"):
            # Design doc §51 — a guardrail-flagged proposal is awaiting an
            # explicit analyst approve/reject; re-attempting it would just
            # waste a search/LLM call on a question already answered
            # (pending), not yet resolved (found either way).
            todo[field] = (
                f"PENDING — awaiting analyst review: proposed {entry.get('pending_value')!r}"
            )
        else:
            todo[field] = "ATTEMPT"
    return todo


# Facing tokens propguru_properties.facing is actually read against — see
# pre_evaluate's facing_map and propguru-vastu-scorer's prompt in evaluation.py.
# A scraped exit_facing_id value only gets applied if it matches one of these
# EXACTLY after normalizing case/whitespace/hyphens — anything ambiguous
# ("corner unit, faces road") is left unmapped rather than guessed, so this
# can only ever move facing from unset to correct, never unset to wrong.
_KNOWN_FACING_TOKENS = {"east", "north", "south", "west", "north_east", "northeast"}


def _normalize_facing(raw: str | None) -> str | None:
    """Pure — strict-match a scraped facing string to propguru_properties.facing's
    expected vocabulary. Returns None (not a guess) for anything not an exact match."""
    if not raw:
        return None
    token = raw.strip().lower().replace("-", "_").replace(" ", "_")
    token = token.removesuffix("_facing").removesuffix("facing").strip("_")
    return token if token in _KNOWN_FACING_TOKENS else None


def _bedrooms_from_bhk_name(bhk_name: str | None) -> int | None:
    """Pure — design doc §35. propguru_properties.bedrooms was always None
    for every inventory-sourced property (a documented gap since Phase 3) —
    `inventories.bhk_id` was never even synced, let alone used. Parses the
    resolved MySQL label (e.g. "3.5 BHK", "2 BHK") into a whole-number
    bedroom count via floor — a documented approximation for half-BHK
    configurations (a den/study is not a bedroom in this platform's model),
    same "reasonable, documented approximation" precedent already used for
    avg_price_per_sqft in the seed-sample market comps (design doc §11 Phase
    4). Returns None for anything that doesn't parse, never a guess."""
    if not bhk_name:
        return None
    match = re.match(r"\s*(\d+(?:\.\d+)?)", bhk_name)
    if not match:
        return None
    return int(float(match.group(1)))


# Which propguru_properties columns can be backfilled from which
# propguru_inventory.enrichment field_name, and how to turn the scraped text
# into that column's expected value. Deliberately small and explicit — see
# design doc §28 for why builder/facing were chosen and others (e.g.
# total_floor) were not yet added to this table.
_PROPERTY_ENRICHMENT_BACKFILL_FIELDS: dict[str, tuple[str, Any]] = {
    "builder": ("builder", lambda v: v.strip() if v and v.strip() else None),
    "facing": ("exit_facing_id", _normalize_facing),
}


def _compute_property_enrichment_backfill(
    current_property_values: dict[str, Any], enrichment_by_field: dict[str, str | None]
) -> dict[str, Any]:
    """Pure — given a property's CURRENT column values and the inventory's
    scraped enrichment values (by field_name), returns only the columns that
    should change: current value is empty AND a usable (non-ambiguous)
    enrichment value exists. Never overwrites a non-empty existing value —
    same "gap-fill only, never clobber" discipline as every other
    enrichment-consumption path in this codebase (verified_by_analyst lock,
    total_floor/sunlight_score's MySQL-native-first rule)."""
    updates: dict[str, Any] = {}
    for prop_field, (enrichment_field, normalize) in _PROPERTY_ENRICHMENT_BACKFILL_FIELDS.items():
        if current_property_values.get(prop_field):
            continue  # never overwrite a value that's already set
        raw = enrichment_by_field.get(enrichment_field)
        normalized = normalize(raw)
        if normalized:
            updates[prop_field] = normalized
    return updates


def _normalize_enrichment_write(value: str | None, found: bool) -> tuple[str | None, bool]:
    """Pure — the code-level guardrail behind design doc §30's "consistent and
    robust" fix. An enrichment agent (or any other caller) saying found=true
    with an empty/whitespace-only value is treated as found=false regardless
    — caught live 2026-07-31 when the enrichment-scraper agent, despite an
    explicit prompt instruction to call with found=false and no value when
    nothing was found, instead sometimes called with the default found=true
    and value="". Relying on prompt compliance alone for something this
    consequential (a false "found" silently defeats the whole point of
    tracking attempts, and blocks the anti-downgrade guard from ever letting
    a future real value in) isn't robust enough — this makes the outcome
    correct regardless of what the caller actually passed."""
    stripped = (value.strip() if value else "") or None
    return (stripped, found and bool(stripped))


# Design doc §42 — two enrichment fields are tied to a SPECIFIC source site by
# definition, not just a preferred one: housing_listing_range means "the price
# as listed on housing.com," acre_99_listing_range means "the price as listed
# on 99acres" — the two sites can and do list different prices for the same
# unit, which is the entire reason there are two separate fields. Confirmed
# live 2026-08-01: the enrichment agent saved the SAME 99acres-sourced price
# into both fields for the same inventory (ITRA4537) — its query construction
# never restricted the search to the field's required site, so a generic
# search just surfaced whichever site ranked highest (99acres, for that
# society), and nothing checked the mismatch before saving.
_ENRICHMENT_FIELD_REQUIRED_SOURCE_DOMAIN: dict[str, str] = {
    "housing_listing_range": "housing.com",
    "acre_99_listing_range": "99acres.com",
}


def _validate_enrichment_source(
    field_name: str,
    value: str | None,
    found: bool,
    source_url: str | None,
    source_title: str | None = None,
) -> tuple[str | None, bool]:
    """Pure — the code-level guardrail behind design doc §42. If field_name
    requires a specific source site and neither source_url nor source_title
    mentions it, the save is coerced to found=False/value=None regardless of
    what the caller reported. A wrong-site value is worse than no value here
    — it silently answers a different question than the field represents,
    not just a lower-confidence version of the right answer. Only applies
    when found is already True and a real value exists (found=False saves
    pass through unchanged); fields with no required domain are untouched.

    source_title is checked too, not just source_url (design doc §52) — a
    grounded (Gemini Search-grounding) citation's source_url is a Google
    redirect URL (vertexaisearch.cloud.google.com/grounding-api-redirect/...)
    that never contains the real site's domain even when the underlying page
    genuinely is from it; the model's own reported source_title (e.g.
    "... - 99acres.com") is where that attribution actually shows up for
    this class of source."""
    if not found or value is None:
        return value, found
    required_domain = _ENRICHMENT_FIELD_REQUIRED_SOURCE_DOMAIN.get(field_name)
    if not required_domain:
        return value, found
    url_matches = bool(source_url and required_domain in source_url.lower())
    title_matches = bool(source_title and required_domain in source_title.lower())
    if not (url_matches or title_matches):
        return None, False
    return value, found


# Design doc §43 — a different, subtler entity-mismatch bug than §42: the
# domain can be exactly right and the source can still describe a DIFFERENT
# sibling project under the same shared builder/brand name. Confirmed live
# 2026-08-01 on "Birla Navya Amoda 2" (Sector 63A, Gurugram) — a real
# multi-phase development where "Birla Navya" alone matches several distinct
# projects (Avik, Amoda I, Amoda II, ...) across different sectors. The
# enrichment agent saved a 99acres price sourced from a page for "Birla Navya
# AVIK" (a different sibling project) and a RERA registration status sourced
# from a page for "Birla Navya" in Sector 71 (a different sector entirely) —
# both pages are genuinely about "Birla Navya" something, on the correct
# site, just the wrong specific project. This is NOT unique to this one
# property: the same live dataset has 6 different "Gaur"-branded sibling
# societies (Gaur 11th/14th/4th Avenue, Gaur City, Gaur City 7th Avenue, Gaur
# Grandeur) across 38 real inventory rows, so this is a systemic risk, not a
# one-off.
#
# `builder` is deliberately exempt — the builder/developer company is
# legitimately shared across every sibling project under the same brand (all
# Birla Navya phases are built by Birla Estates), so a builder-level source
# page is a genuinely valid source for that one field, unlike every other
# field here, which is a fact specific to the one unit/society being enriched.
_ENRICHMENT_STOPWORDS = frozenset({"the", "a", "an", "of", "by", "in", "at", "and", "phase"})
_SOCIETY_MATCH_EXEMPT_FIELDS = frozenset({"builder"})
# Design doc §54 — a THIRD, orthogonal exemption: these source_types are
# resolved via a direct database lookup keyed by inventory_id (registry
# database record, unit floor plan document) or by an exact society_name FK
# match (society layout plan document) — never by matching text in a search
# result. Correctness here comes from the DB relationship itself, not from
# string-matching a URL/title/excerpt, so the society-match guardrail (which
# exists specifically to catch a search result that's genuinely about a
# DIFFERENT sibling project) has nothing to check — there was never a search
# result to begin with.
_SOCIETY_MATCH_EXEMPT_SOURCE_TYPES = frozenset(
    {"registry_database", "floor_plan_vision", "society_plan_vision"}
)
# Design doc §49 — a plain digit token in the society name (e.g. the "2" in
# "Amoda 2") may appear in a real source as a roman numeral instead (e.g.
# "Amoda II") — a notation difference, not a different project. Only 1-10;
# Indian real-estate phase numbering essentially never goes past this.
_ROMAN_NUMERAL_FOR_DIGIT = {
    "1": "i",
    "2": "ii",
    "3": "iii",
    "4": "iv",
    "5": "v",
    "6": "vi",
    "7": "vii",
    "8": "viii",
    "9": "ix",
    "10": "x",
}


def _society_name_tokens(society_name: str) -> list[str]:
    """Pure — split a society name into normalized, non-trivial tokens for
    the source-match check below. Splits on any non-alphanumeric character
    (spaces, hyphens, etc.), lowercases, and drops stopwords and short
    alphabetic fragments — but NOT short numeric tokens, since a single
    digit is often exactly the distinguishing part of a society name (e.g.
    the "2" in "Amoda 2") and must never be silently dropped as noise."""
    raw = re.split(r"[^a-z0-9]+", society_name.lower())
    return [t for t in raw if t and (t.isdigit() or len(t) >= 2) and t not in _ENRICHMENT_STOPWORDS]


def _token_present(token: str, text: str) -> bool:
    """Pure — is `token` present in `text`? A plain substring check, except
    for numeric tokens (design doc §49) where a roman-numeral spelling also
    counts (e.g. society token "2" matches a source's "amoda ii"). The roman
    form is matched with a word boundary, not plain substring — "ii"/"iv"
    etc. are short enough to appear inside unrelated words (e.g. "skiing")
    otherwise, which plain digits like "2" aren't at meaningful risk of."""
    if token in text:
        return True
    roman = _ROMAN_NUMERAL_FOR_DIGIT.get(token)
    if roman and re.search(rf"\b{roman}\b", text):
        return True
    return False


def _validate_enrichment_society_match(
    society_name: str | None,
    field_name: str,
    value: str | None,
    found: bool,
    source_url: str | None,
    source_title: str | None = None,
    source_excerpt: str | None = None,
    source_type: str | None = None,
) -> tuple[str | None, bool]:
    """Pure — the code-level guardrail behind design doc §43/§45/§49. Requires
    EVERY non-stopword token of the actual society name to appear in ANY ONE
    of source_url, source_title, OR source_excerpt before a save is trusted,
    for every field except `builder` (see module comment above). A source
    describing a same-brand sibling project is worse than no source at all
    here — it silently answers a question about a DIFFERENT property, not a
    lower-confidence version of the right answer, the same "wrong data is
    worse than missing data" principle as _validate_enrichment_source (§42).
    Deliberately strict — a genuinely ambiguous source (e.g. missing just one
    distinguishing token in url, title, AND excerpt) is rejected rather than
    guessed at; a caller can always retry. No-op if society_name is unknown
    or field_name is exempt.

    title and excerpt are each checked as a genuine OR, not just a fallback
    when url is empty (§45/§49) — some real, legitimate sources have opaque
    URLs that carry zero distinguishing text at all (confirmed live: a
    YouTube video specifically about "Birla Navya Amoda 2" with an explicit,
    correct answer in its transcript, but a URL that's just an opaque video
    ID) — for those, the title may be the only place a match can be found.
    Separately, some sources' URL AND title carry only the shared-brand name,
    with the distinguishing fact sitting deep in the page body (confirmed
    live: a developer's own official listing page whose FAQ section, ~4700
    characters in, explicitly named the specific sub-project while the
    URL/title stayed generic) — excerpt is what lets THAT class of source
    pass. source_excerpt must be a literal, verbatim quote of supporting
    text (from a search snippet or a fetched page), never a paraphrase — this
    keeps it independently auditable against source_url, unlike trusting the
    caller's own summary of what a source says."""
    if not found or value is None:
        return value, found
    if (
        field_name in _SOCIETY_MATCH_EXEMPT_FIELDS
        or source_type in _SOCIETY_MATCH_EXEMPT_SOURCE_TYPES
        or not society_name
    ):
        return value, found
    tokens = _society_name_tokens(society_name)
    if not tokens:
        return value, found
    url = (source_url or "").lower()
    title = (source_title or "").lower()
    excerpt = (source_excerpt or "").lower()
    if (
        all(_token_present(t, url) for t in tokens)
        or all(_token_present(t, title) for t in tokens)
        or all(_token_present(t, excerpt) for t in tokens)
    ):
        return value, found
    return None, False


def _find_exact_match_url(
    society_name: str | None, search_results: list[dict], blocked_domains: tuple[str, ...] = ()
) -> str | None:
    """Pure — design doc §50. Given a list of {"title","url",...} search
    results, returns the first URL that already contains EVERY
    distinguishing token of society_name (reusing the same
    _society_name_tokens/_token_present matching the save-time guardrail
    itself trusts, so a URL this picks is exactly as strict as what would
    ultimately be accepted downstream). Skips any URL on a blocked domain
    (99acres.com/housing.com — §9.2's direct-fetch deferral) even if it
    would otherwise match, since it could never actually be fetched.

    Exists because an LLM, given the same search results across multiple
    per-field calls for the same property, inconsistently chose between
    this exact-match source and a weaker, non-specific one depending on the
    field — confirmed live (§50) it settled for a generic "Birla Navya
    Sector 63A" source for total_floor/unit_size_id in the same run where
    it correctly used the exact "Birla Navya Amoda 2" URL for other fields.
    Finding this URL ONCE, deterministically, before the per-field loop
    starts (see run_enrichment_fields_task) removes that inconsistency
    rather than trying to prompt the model into it more forcefully."""
    tokens = _society_name_tokens(society_name or "")
    if not tokens:
        return None
    for r in search_results:
        url = (r.get("url") or "").lower()
        if not url:
            continue
        if any(b in url for b in blocked_domains):
            continue
        if all(_token_present(t, url) for t in tokens):
            return r.get("url")
    return None


def _should_queue_for_review(
    guardrail_rejected: bool,
    original_found: bool,
    original_value: str | None,
    already_rejected_url: bool,
    existing_found: bool,
) -> bool:
    """Pure — design doc §51's decision of whether a rejected proposal is
    worth surfacing to an analyst, vs. silently discarding as before.
    Requires ALL of: a code-level guardrail (not the agent itself) is what
    caused the rejection; the agent honestly reported found=True with a
    real, non-empty value (nothing to review if it already said "not
    found"); the exact source hasn't already been explicitly rejected once
    before (§51's "remembers the feedback" half); and the field doesn't
    already have a confirmed found=True answer (nothing to review once
    settled — a confirmed field is done, a later rejected proposal for it
    is simply discarded, same as before §51)."""
    return bool(
        guardrail_rejected
        and original_found
        and original_value
        and not already_rejected_url
        and not existing_found
    )


def _build_location_query_prefix(
    society_name: str | None,
    micro_market_name: str | None,
    locality_name: str | None,
    city_name: str | None,
) -> str:
    """Pure — builds the deterministic search-query location prefix (design
    doc §36) with a word-level dedup pass, since two of these four fields
    describing genuinely overlapping ground (e.g. locality_name="Sector 63A
    - 122102" alongside micro_market_name="Sector 63A") otherwise produces a
    degraded, redundant query. Confirmed live (design doc §44): a real
    locality name folding in a pincode this way produced "...Sector 63A
    Sector 63A - 122102..." in every search query for that property, and a
    cleaner, de-duplicated query surfaced a source the original one missed.
    Dedup is WORD-level (case-insensitive), not whole-string, and preserves
    first-seen order — "Sector 63A - 122102" contributes only "122102" after
    "Sector"/"63A" are already covered by micro_market_name (a standalone
    punctuation word like "-" is dropped outright, not treated as new)."""
    seen: set[str] = set()
    words: list[str] = []
    for part in (society_name, micro_market_name, locality_name, city_name):
        if not part:
            continue
        for word in part.split():
            if not any(c.isalnum() for c in word):
                continue  # pure punctuation (e.g. a stray "-"), never worth keeping
            key = word.lower()
            if key in seen:
                continue
            seen.add(key)
            words.append(word)
    return " ".join(words)


async def _backfill_property_from_enrichment(
    session: AsyncSession, inventory_id: str, field_name: str, value: str | None
) -> None:
    """Thin DB wrapper around _compute_property_enrichment_backfill — looks up
    the property linked to this inventory (if any) and applies whatever
    backfill is due for this one enrichment field. Does not commit; caller
    owns the transaction. A no-op if field_name isn't one of the tracked
    enrichment fields, no property is linked yet, or the property's column
    is already set."""
    tracked_fields = {ef for ef, _ in _PROPERTY_ENRICHMENT_BACKFILL_FIELDS.values()}
    if field_name not in tracked_fields:
        return
    prop = (
        await session.execute(
            select(PropguruProperty).where(PropguruProperty.source_inventory_id == inventory_id)
        )
    ).scalar_one_or_none()
    if not prop:
        return
    updates = _compute_property_enrichment_backfill(
        {"builder": prop.builder, "facing": prop.facing}, {field_name: value}
    )
    for field, new_value in updates.items():
        setattr(prop, field, new_value)


def _row_to_values(row: Any) -> dict[str, Any]:
    price = row["initial_customer_asking_price"]
    registry_maxima = row["registry_maxima"]
    unit_size_sqft = row["unit_size_sqft"]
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
        # Design doc §35 — real MySQL columns/lookups most of the platform
        # was treating as "needs a web search" for. See MIRROR_FALLBACK_ENRICHMENT_FIELDS.
        bhk_id=row["bhk_id"],
        bhk_name=row["bhk_name"],
        mysql_unit_size_id=row["mysql_unit_size_id"],
        unit_size_sqft=float(unit_size_sqft) if unit_size_sqft is not None else None,
        toilet_type_id=row["toilet_type_id"],
        toilet_type_name=row["toilet_type_name"],
        exit_facing_id_mysql=row["exit_facing_id_mysql"],
        exit_facing_name=row["exit_facing_name"],
        balcony_facing_id_mysql=row["balcony_facing_id_mysql"],
        balcony_facing_name=row["balcony_facing_name"],
        registry_status_id_mysql=row["registry_status_id_mysql"],
        registry_status_name=row["registry_status_name"],
        registry_maxima=float(registry_maxima) if registry_maxima is not None else None,
        last_registry_year=row["last_registry_year"],
        last_registry_month=row["last_registry_month"],
        housing_listing_range=row["housing_listing_range"],
        acre_99_listing_range=row["acre_99_listing_range"],
        open_parking=row["open_parking"],
        covered_parking=row["covered_parking"],
        synced_at=datetime.now(UTC),
        sync_status="synced",
    )


# ── Duplicate resolution (Phase 2, design doc §3.5) ─────────────────────────────
# Same physical unit can be submitted by multiple channel partners as separate
# inventory_ids. Exactly one per unit is "canonical" and eligible for promotion
# into a deal (Phase 3) — everything below is deterministic, not an LLM call,
# so the outcome is reproducible and auditable.

# Mandatory fields (design doc §4) — "accurate details" is operationalized as
# having all of these non-null/non-empty, not a fuzzy judgment call.
_MANDATORY_FIELDS = (
    "inventory_name",
    "inventory_description",
    "flat_number",
    "floor_number",
    "initial_customer_asking_price",
    "poc_type_id",
    "society_name_id",
    "society_tower_id",
)


def _group_key(r: PropguruInventoryReference) -> str:
    """Natural key for 'same physical unit' — society + tower + flat number."""
    flat = (r.flat_number or "").strip().lower()
    return f"soc{r.society_name_id}:tower{r.society_tower_id}:flat{flat}"


def _mandatory_fields_missing(r: PropguruInventoryReference) -> list[str]:
    missing = [f for f in _MANDATORY_FIELDS if getattr(r, f) in (None, "")]
    if r.valuation_blocked_reason:
        missing.append("valuation_blocked_reason (valuation blocked)")
    return missing


def _compute_canonical_assignments(rows: list[PropguruInventoryReference]) -> None:
    """Group `rows` by unit and mutate each row's duplicate_group_key /
    is_canonical / canonical_inventory_id / canonical_selection_reason in place.

    Pure function — no DB access, no I/O — so it's testable directly against
    plain constructed model instances (see tests/test_propguru_inventory.py).
    Deliberately recomputes every group on every call (idempotent); Phase 2
    does not yet freeze already-promoted groups, since propguru_deals has no
    source_inventory_id link to check against until Phase 3 exists.
    """
    now = datetime.now(UTC)
    groups: dict[str, list[PropguruInventoryReference]] = {}
    for r in rows:
        groups.setdefault(_group_key(r), []).append(r)

    for key, members in groups.items():
        for r in members:
            r.duplicate_group_key = key
            r.canonical_selected_at = now

        if len(members) == 1:
            solo = members[0]
            solo.is_canonical = True
            solo.canonical_inventory_id = None
            solo.canonical_selection_reason = "Only submission for this unit — no duplicates found."
            continue

        candidates = [r for r in members if not _mandatory_fields_missing(r)]
        excluded = [
            f"{r.inventory_id} (missing {', '.join(_mandatory_fields_missing(r))})"
            for r in members
            if _mandatory_fields_missing(r)
        ]

        if not candidates:
            reason = (
                f"No candidate passed the mandatory-field completeness check among "
                f"{len(members)} submissions for this unit — none promotable."
            )
            for r in members:
                r.is_canonical = False
                r.canonical_inventory_id = None
                r.canonical_selection_reason = reason
            continue

        winner = min(candidates, key=lambda r: r.initial_customer_asking_price)
        price_label = (
            f"₹{winner.initial_customer_asking_price / 100000:.1f}L"
            if winner.initial_customer_asking_price is not None
            else "unknown price"
        )
        reason = (
            f"lowest asking price {price_label} among {len(candidates)} valid candidate(s) "
            f"of {len(members)} submissions for this unit"
        )
        if excluded:
            reason += f" — excluded for incomplete data: {'; '.join(excluded)}"

        for r in members:
            r.is_canonical = r is winner
            r.canonical_inventory_id = None if r is winner else winner.inventory_id
            r.canonical_selection_reason = reason


# ── Readiness gate (Phase 10, design doc §5.1.1/§11) ────────────────────────────
# Number of distinct fields the enrichment agent's prompt declares it looks for
# (agents/configs/propguru-enrichment-scraper.yaml) — kept in sync by hand, same
# spirit as other cross-file constants in this codebase (e.g. MAX_PREMIUM_PCT).
# Used only as a soft signal for the list-view badge below, NOT as a hard
# completeness requirement — many inventories will legitimately never reach 13
# saved rows, since the agent skips fields already present in the MySQL mirror
# (total_floor, sunlight_score) rather than re-saving them as enrichment.
ENRICHMENT_EXPECTED_FIELD_COUNT = 13

# How old the most recent enrichment scrape can be before it's considered stale
# and worth re-running — design doc §5.1.1's "staleness window."
ENRICHMENT_STALENESS_DAYS = 90


def evaluate_inventory_readiness(
    enrichment_count: int,
    most_recent_scraped_at: datetime | None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Pure readiness check for one inventory — no DB access.

    Deliberately checks only what's actually computable pre-deal: whether
    enrichment (Phase 7) has run at all, and whether it's stale. It does NOT
    check qualitative derived scores (vastu/builder/society/water, Phase 0/9)
    — those are scored per evaluation *report*, which doesn't exist until a
    deal is created, so they can't be verified before that point under the
    current architecture (a real gap between this design doc's §12.1 vision —
    "step 3 derived scores... before any deal/report exists" — and how Phases
    0/9 actually tied those scorers to report_id; not resolved here, see
    design doc §11 Phase 10 for the full note).
    """
    now = now or datetime.now(UTC)
    if enrichment_count <= 0:
        return {
            "ready": False,
            "status": "synced",
            "reason": "No enrichment has been run yet for this property's source inventory.",
        }
    if most_recent_scraped_at is not None:
        age_days = (now - most_recent_scraped_at).days
        if age_days > ENRICHMENT_STALENESS_DAYS:
            return {
                "ready": False,
                "status": "stale",
                "reason": (
                    f"Enrichment data is {age_days} days old "
                    f"(stale after {ENRICHMENT_STALENESS_DAYS} days) — consider re-running it."
                ),
            }
    return {"ready": True, "status": "ready", "reason": None}


# ── Mandatory derive-agent gate (design doc §32) ────────────────────────────
# Single source of truth for "which agent owns which criteria," used by the
# hard gate on trigger_evaluation (deals.py) and by evaluation.html's
# pre-flight checklist. Previously this mapping existed only implicitly and
# duplicated (frontend-only) as MANUAL_SCORERS/RESEARCH_SCORERS in
# evaluation.html — collapsed into this one server-side map.
DERIVE_AGENT_CRITERIA: dict[str, list[str]] = {
    "propguru-amenity-scorer": [f"CRIT-{i:03d}" for i in range(1, 11)],
    "propguru-society-facility-scorer": [
        "CRIT-024",
        "CRIT-025",
        "CRIT-026",
        "CRIT-027",
        "CRIT-028",
        "CRIT-029",
        "CRIT-030",
    ],
    "propguru-vastu-scorer": ["CRIT-031"],
    "propguru-builder-scorer": ["CRIT-032"],
    "propguru-society-scorer": ["CRIT-033"],
    "propguru-water-scorer": ["CRIT-034"],
}


def evaluate_derive_agent_readiness(attempted_criterion_codes: set[str]) -> dict[str, Any]:
    """Pure — the mandatory gate behind design doc §32. `attempted_criterion_codes`
    is every criterion_code with AT LEAST ONE row in propguru_evaluation_scores
    for the deal's current draft report — found=True or found=False both count,
    since a row's mere existence (regardless of what it found) means the agent
    that owns it was genuinely attempted. Returns which of the 6 derive agents
    have zero rows yet for every criterion they own (never attempted at all) —
    a partial run (some but not all owned codes attempted) still counts as
    "attempted," since real-world agent runs can legitimately skip
    analyst-locked criteria (see each agent's own skip logic).
    """
    missing_agents = [
        agent_name
        for agent_name, codes in DERIVE_AGENT_CRITERIA.items()
        if not any(code in attempted_criterion_codes for code in codes)
    ]
    return {"ready": not missing_agents, "missing_agents": missing_agents}


async def _run_sync(
    pg_session: AsyncSession,
    mysql_session: AsyncSession,
    inventory_id: str | None,
    triggered_by: str,
) -> tuple[PropguruInventorySyncRun, list[str]]:
    """Sync from MySQL. Returns (sync_run, newly_canonical_inventory_ids) —
    the second element is the set of inventory_ids that (a) didn't already
    exist in propguru_inventory.reference before this call and (b) ended up
    canonical after this call's canonicalization pass. This is what Phase 10's
    automation trigger (design doc §5.1.1/§11) uses to decide which inventories
    to auto-enrich — re-synced/updated rows and non-canonical duplicates are
    deliberately excluded so a routine re-sync doesn't repeatedly re-trigger
    enrichment for inventories that already went through the pipeline."""
    run = PropguruInventorySyncRun(triggered_by=triggered_by, started_at=datetime.now(UTC))
    pg_session.add(run)
    await pg_session.flush()

    existing_ids = set(
        (await pg_session.execute(select(PropguruInventoryReference.inventory_id))).scalars().all()
    )
    seen_ids: list[str] = []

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
                seen_ids.append(values["inventory_id"])
            except Exception:
                run.rows_failed += 1

    except Exception as exc:
        run.error = str(exc)

    # Recompute duplicate resolution across ALL synced rows (not just this
    # batch) — a duplicate sibling may have been synced in an earlier run.
    newly_canonical_ids: list[str] = []
    all_rows: list[PropguruInventoryReference] = []
    try:
        all_rows = (await pg_session.execute(select(PropguruInventoryReference))).scalars().all()
        _compute_canonical_assignments(list(all_rows))
        canonical_by_id = {r.inventory_id: r.is_canonical for r in all_rows}
        new_ids = set(seen_ids) - existing_ids
        newly_canonical_ids = [i for i in new_ids if canonical_by_id.get(i)]
    except Exception as exc:
        run.error = (run.error + "; " if run.error else "") + f"canonicalization failed: {exc}"

    # Design doc §54 — "used in application when inventory is loaded in
    # CRM" (the user's own words): materializes synthetic floor-plan/
    # society-plan/registry data for every currently-canonical inventory,
    # not just newly-canonical ones, so a routine re-sync also backfills
    # inventories that predate this feature. Idempotent (skips anything
    # already loaded) and fully fail-open — a missing manifest or a MinIO
    # outage never blocks the sync itself.
    try:
        from fde_agent.agent.propguru_synthetic_documents import (
            ensure_documents_for_canonical_inventories,
        )

        canonical_refs = [r for r in all_rows if r.is_canonical]
        if canonical_refs:
            await ensure_documents_for_canonical_inventories(pg_session, canonical_refs)
    except Exception:
        pass  # never let synthetic-document loading fail the sync itself

    run.completed_at = datetime.now(UTC)
    await pg_session.commit()
    return run, newly_canonical_ids


_AUTO_ENRICH_AGENT_NAME = "propguru-enrichment-scraper"


async def _auto_enrich_inventories(
    pg_session: AsyncSession, inventory_ids: list[str]
) -> dict[str, Any]:
    """Queue a deterministic per-field enrichment run (design doc §33.6) for
    each inventory_id — the same dispatch the manual "Enrich" button's
    endpoint performs (POST /inventory/{id}/enrichment/run), just called
    in-process instead of over HTTP, and for many inventories at once.
    Fail-open: if the enrichment agent isn't registered/active yet (the
    one-time setup CLAUDE.md documents), this skips queuing entirely rather
    than raising — a sync call should never fail because of an unrelated
    agent-activation gap."""
    if not inventory_ids:
        return {"queued": 0, "skipped_reason": None}

    agent = (
        await pg_session.execute(select(Agent).where(Agent.name == _AUTO_ENRICH_AGENT_NAME))
    ).scalar_one_or_none()
    if not agent or not agent.is_active:
        return {
            "queued": 0,
            "skipped_reason": (
                f"'{_AUTO_ENRICH_AGENT_NAME}' is not registered/active — "
                "see CLAUDE.md for the one-time register+activate step."
            ),
        }

    from fde_agent.queue.tasks import run_enrichment_fields_task

    queued = 0
    for inv_id in inventory_ids:
        run = AgentRun(
            agent_id=agent.id,
            input={
                "message": "Enrich this inventory record (deterministic per-field orchestration).",
                "extra_context": {"inventory_id": inv_id},
            },
            status="pending",
        )
        pg_session.add(run)
        await pg_session.flush()

        task = run_enrichment_fields_task.delay(run_id=str(run.id), inventory_id=inv_id)
        run.task_id = task.id
        queued += 1

    await pg_session.commit()
    return {"queued": queued, "skipped_reason": None}


@router.post("/sync")
async def sync_inventory(
    req: SyncRequest = SyncRequest(),
    pg_session: AsyncSession = Depends(get_session),
    mysql_session: AsyncSession = Depends(get_mysql_session),
    _: str = Depends(verify_api_key),
):
    """Manually trigger a read-only sync from MySQL `inventories` into
    `propguru_inventory.reference`. Pass auto_pipeline=true to also
    automatically queue enrichment for newly-canonical inventories (Phase 10,
    design doc §11) — off by default, see SyncRequest.auto_pipeline."""
    triggered_by = "single_inventory" if req.inventory_id else "manual"
    run, newly_canonical_ids = await _run_sync(
        pg_session, mysql_session, req.inventory_id, triggered_by
    )
    out = _sync_run_out(run)
    if req.auto_pipeline:
        out["auto_enrich"] = await _auto_enrich_inventories(pg_session, newly_canonical_ids)
    return out


# ── Inventory -> deal/property intake (Phase 3, design doc §11) ────────────────
# Deterministic field mapping, not an LLM agent — no judgment is required to
# copy known inventory fields onto the domain schema, consistent with the
# platform's existing trend of replacing agent workers with plain code wherever
# the task is fully structured (see pre_evaluate). Deliberately does NOT create
# an evaluation report here — that still happens lazily via the existing
# pre-evaluate endpoint when an analyst clicks "Evaluate", exactly as for any
# other deal; creating one at intake time would be premature.


def _property_code_for(inventory_id: str) -> str:
    return f"PROP-{inventory_id}"


def _deal_code_for(inventory_id: str) -> str:
    return f"DEAL-{inventory_id}"


def _address_line1_for(ref: PropguruInventoryReference) -> str:
    parts = [p for p in (ref.flat_number, ref.society_name) if p]
    return ", ".join(parts) if parts else (ref.inventory_name or ref.inventory_id)


@router.post("/{inventory_id}/create-deal")
async def create_deal_from_inventory(
    inventory_id: str,
    session: AsyncSession = Depends(get_session),
    mysql_session: AsyncSession | None = Depends(get_mysql_session),
    _: str = Depends(verify_api_key),
):
    """Promote a canonical inventory record into a propguru_properties +
    propguru_deals row. Idempotent — calling again for the same inventory_id
    returns the existing property/deal instead of creating duplicates. Only
    the canonical submission for a unit (§3.5) may be promoted."""
    ref = (
        await session.execute(
            select(PropguruInventoryReference).where(
                PropguruInventoryReference.inventory_id == inventory_id
            )
        )
    ).scalar_one_or_none()
    if not ref:
        raise HTTPException(
            status_code=404, detail=f"Inventory '{inventory_id}' not found in the synced mirror"
        )

    if not ref.is_canonical:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Inventory '{inventory_id}' is not the canonical submission for its unit — "
                f"only the canonical row can be promoted to a deal. "
                f"Canonical: {ref.canonical_inventory_id or 'none (see canonical_selection_reason)'}."
            ),
        )

    existing_property = (
        await session.execute(
            select(PropguruProperty).where(PropguruProperty.source_inventory_id == inventory_id)
        )
    ).scalar_one_or_none()
    if existing_property:
        existing_deal = (
            await session.execute(
                select(PropguruDeal).where(PropguruDeal.property_id == existing_property.id)
            )
        ).scalar_one_or_none()
        return {
            "already_existed": True,
            "property_id": str(existing_property.id),
            "deal_id": str(existing_deal.id) if existing_deal else None,
            "deal_code": existing_deal.deal_code if existing_deal else None,
        }

    # Geocode once, at intake (Phase 8, design doc §5.3/§9.3), via a
    # progressively-coarser fallback cascade (design doc §39) rather than one
    # single society-level attempt — Nominatim's free-text matching is
    # sensitive to exact phrasing, and a society-level query can fail even
    # when the surrounding micro-market/locality/city clearly geocodes. Fail-
    # open: a geocoding miss (every level of the cascade) never blocks deal
    # creation, latitude/longitude just stay None (matching how every other
    # optional field here degrades) — pre_evaluate retries this later.
    lat, lon, geocode_precision = None, None, None
    try:
        # Checks the verified society-location cache FIRST (production-
        # accuracy fix) — falls through to the automated geocode_with_fallback
        # cascade only when no analyst has verified this society's location yet.
        coords, geocode_precision = await resolve_location(
            session, ref.society_name, ref.micro_market_name, ref.locality_name, ref.city_name
        )
        if coords:
            lat, lon = coords
    except Exception:
        pass  # never let a geocoding failure block deal creation

    # Carpet area: real mirror value first; if genuinely unknown (the exact
    # gap that once left a property with carpet_area_sqft=None entirely and
    # a silent ₹0 base_price — see design doc's Amoda 2 incident), fall back
    # to the Ops-editable BHK-default table instead of leaving it null.
    # Always analyst-correctable afterward via PATCH /properties, same as
    # every other field here — carpet_area_source just tracks how confident
    # this starting value is.
    carpet_area_sqft = ref.unit_size_sqft
    carpet_area_source = "mirror" if carpet_area_sqft else None
    if not carpet_area_sqft:
        fallback_sqft = await _bhk_default_carpet_sqft(
            session, _bhk_value_from_bhk_name(ref.bhk_name)
        )
        if fallback_sqft:
            carpet_area_sqft = fallback_sqft
            carpet_area_source = "bhk_default"

    prop = PropguruProperty(
        property_code=_property_code_for(inventory_id),
        address_line1=_address_line1_for(ref),
        city=ref.city_name,
        locality=ref.locality_name,
        # inventories are unit/flat records — no independent_house signal exists
        # in the mandatory field set yet, so "apartment" is the safe default.
        property_type="apartment",
        floor_number=ref.floor_number,
        total_floors=ref.total_floor,
        building_age_years=ref.society_age_years,
        builder=ref.builder,
        # Design doc §35 — bedrooms/carpet_area_sqft were always None on every
        # inventory-sourced property (documented gap since Phase 3: bhk_id/
        # unit_size_id were never synced at all). Both now come straight from
        # MySQL's own deterministic columns via the mirror, not a guess.
        bedrooms=_bedrooms_from_bhk_name(ref.bhk_name),
        carpet_area_sqft=carpet_area_sqft,
        carpet_area_source=carpet_area_source,
        latitude=lat,
        longitude=lon,
        geocode_precision=geocode_precision,
        source_inventory_id=inventory_id,
    )
    session.add(prop)
    await session.flush()

    # Backfill from any enrichment that already exists for this inventory —
    # the mirror-native fields above only cover the "enrichment ran AFTER
    # deal creation" case is handled separately in save_inventory_enrichment;
    # this covers "enrichment ran BEFORE deal creation" (design doc §28).
    existing_enrichment = (
        (
            await session.execute(
                select(PropguruInventoryEnrichment).where(
                    PropguruInventoryEnrichment.inventory_id == inventory_id,
                    PropguruInventoryEnrichment.found == True,
                )
            )
        )
        .scalars()
        .all()
    )
    if existing_enrichment:
        enrichment_by_field = {e.field_name: e.value for e in existing_enrichment}
        updates = _compute_property_enrichment_backfill(
            {"builder": prop.builder, "facing": prop.facing}, enrichment_by_field
        )
        for field, value in updates.items():
            setattr(prop, field, value)

    # Link the deal to its real sourcing channel partner, read live from
    # MySQL (inventories.sourcing_channel_partner_id) — closes the gap noted
    # but deferred in Phase 3 (design doc §9.5: "sourcing_cp_id is left None
    # on inventory-created deals for now"). Fail-open, same discipline as
    # geocoding above: never let a missing MySQL session, a missing CP link
    # on this inventory, or an anchor-creation error block deal creation.
    sourcing_cp_id: uuid.UUID | None = None
    if mysql_session is not None:
        try:
            cp_row = (
                await mysql_session.execute(
                    text(
                        "SELECT sourcing_channel_partner_id FROM inventories WHERE inventory_id = :iid"
                    ),
                    {"iid": inventory_id},
                )
            ).first()
            mysql_cp_id = cp_row[0] if cp_row else None
            if mysql_cp_id is not None:
                cp_anchor = await get_or_create_cp_anchor(session, mysql_session, mysql_cp_id)
                if cp_anchor:
                    sourcing_cp_id = cp_anchor.id
        except Exception:
            pass  # never let a CP lookup failure block deal creation

    deal = PropguruDeal(
        deal_code=_deal_code_for(inventory_id),
        property_id=prop.id,
        sourcing_cp_id=sourcing_cp_id,
        stage="lead",
        lead_source="propguru_inventory_sync",
        notes=f"Auto-created from canonical inventory {inventory_id} ({ref.inventory_name or 'unnamed'}).",
    )
    session.add(deal)
    await session.commit()
    await session.refresh(prop)
    await session.refresh(deal)

    # Auto-prepare the deal for evaluation (2026-08-07 UX fix) — this used to
    # require a separate manual "▶ Prepare for Evaluation" click on the
    # Evaluation page before deterministic scores/the report even existed.
    # pre_evaluate is pure deterministic DB work (no LLM/external calls, and
    # already idempotent per deal — design doc §23), so there's no reason to
    # make an analyst ask for it explicitly; every inventory-sourced deal is
    # now immediately viewable/report-ready the moment it's created. Fail-
    # open, same discipline as every other best-effort step in this
    # function — a pre-evaluate failure must never block deal creation
    # itself; the Evaluation page can still self-heal this later.
    report_id: str | None = None
    try:
        pre_result = await pre_evaluate(str(deal.id), session, "internal")
        report_id = pre_result["report_id"]
    except Exception:
        pass

    return {
        "already_existed": False,
        "property_id": str(prop.id),
        "deal_id": str(deal.id),
        "deal_code": deal.deal_code,
        "sourcing_cp_id": str(sourcing_cp_id) if sourcing_cp_id else None,
        "report_id": report_id,
    }


# ── List: pagination, filtering, sorting ────────────────────────────────────
# Added after the initial ship — the endpoint used to return every synced row
# unpaginated (fine at Phase 1's ~700-row scale per the design doc, but a
# real page shouldn't render hundreds of rows in one table). Sort/filter
# fields are an explicit allowlist (never a raw column name from the client)
# to keep this from becoming an arbitrary-order-by injection surface.

_INVENTORY_SORT_FIELDS: dict[str, Any] = {
    "synced_at": PropguruInventoryReference.synced_at,
    "inventory_id": PropguruInventoryReference.inventory_id,
    "asking_price": PropguruInventoryReference.initial_customer_asking_price,
    "city": PropguruInventoryReference.city_name,
    "status": PropguruInventoryReference.inventory_status_name,
    "society_age_years": PropguruInventoryReference.society_age_years,
}


def _filter_inventory_by_search(
    items: list[dict[str, Any]], search: str | None
) -> list[dict[str, Any]]:
    """Pure: case-insensitive substring match across the fields an Ops user
    would actually search by. Operates on the already-serialized list (post
    DB fetch), not a DB query — no DB access, unit-testable directly."""
    needle = (search or "").strip().lower()
    if not needle:
        return items
    fields = ("inventory_id", "inventory_name", "society_name", "locality_name", "builder")
    return [item for item in items if any(needle in str(item.get(f) or "").lower() for f in fields)]


def _filter_inventory_by_readiness(
    items: list[dict[str, Any]], readiness: str | None
) -> list[dict[str, Any]]:
    """Pure: filter by the readiness.status already computed on each item
    (synced|stale|ready — see evaluate_inventory_readiness)."""
    if not readiness:
        return items
    return [item for item in items if (item.get("readiness") or {}).get("status") == readiness]


def _filter_inventory_by_deal_status(
    items: list[dict[str, Any]], has_deal: bool | None
) -> list[dict[str, Any]]:
    """Pure: filter by whether a deal has already been promoted from this
    inventory (item["linked_deal_id"] is set by list_inventory before this
    runs — see create_deal_from_inventory, §11 Phase 3)."""
    if has_deal is None:
        return items
    return [item for item in items if bool(item.get("linked_deal_id")) == has_deal]


def _paginate_items(
    items: list[dict[str, Any]], page: int, page_size: int
) -> tuple[list[dict[str, Any]], int]:
    """Pure: 1-indexed slice. Clamps an out-of-range page to the last valid
    page rather than erroring or returning empty (a stale page number, e.g.
    from a filter that shrank the result set, degrades gracefully)."""
    total_pages = max(1, -(-len(items) // page_size))  # ceil division
    page = min(max(1, page), total_pages)
    start = (page - 1) * page_size
    return items[start : start + page_size], total_pages


@router.get("")
async def list_inventory(
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=200),
    city: str | None = Query(None),
    status: str | None = Query(None),
    readiness: str | None = Query(None),
    search: str | None = Query(None),
    has_deal: bool | None = Query(None),
    sort_by: str = Query("synced_at"),
    sort_dir: str = Query("desc"),
    include_duplicates: bool = Query(False),
    duplicate_group_key: str | None = Query(None),
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Paginated, filterable, sortable list of synced inventory.

    Default view is canonical rows only — one per real unit (§3.5) — since
    that's the meaningful unit to page/sort/filter over. Pass
    duplicate_group_key to fetch every submission for one specific unit
    instead (used by the "N duplicates — show" expand action on the list
    page); that mode ignores pagination and returns the whole group.
    include_duplicates=true includes every row (canonical and not) in the
    main paginated list instead. has_deal=true/false filters to inventories
    that have/haven't already been promoted into a propguru_deals row.
    """
    q = select(PropguruInventoryReference)
    if duplicate_group_key:
        q = q.where(PropguruInventoryReference.duplicate_group_key == duplicate_group_key)
    elif not include_duplicates:
        q = q.where(PropguruInventoryReference.is_canonical == True)
    if city:
        q = q.where(PropguruInventoryReference.city_name == city)
    if status:
        q = q.where(PropguruInventoryReference.inventory_status_name == status)

    sort_col = _INVENTORY_SORT_FIELDS.get(sort_by, PropguruInventoryReference.synced_at)
    q = q.order_by(sort_col.asc().nullslast() if sort_dir == "asc" else sort_col.desc().nullslast())

    refs = (await session.execute(q)).scalars().all()

    # Look up already-created deals so the UI can offer "View Deal" instead of
    # "Create Deal" (Phase 3) — avoids accidentally promoting the same
    # inventory into a second deal.
    prop_result = await session.execute(
        select(PropguruProperty).where(PropguruProperty.source_inventory_id.isnot(None))
    )
    props_by_inventory_id = {p.source_inventory_id: p for p in prop_result.scalars().all()}
    deals_by_property_id: dict[Any, PropguruDeal] = {}
    if props_by_inventory_id:
        deal_result = await session.execute(
            select(PropguruDeal).where(
                PropguruDeal.property_id.in_([p.id for p in props_by_inventory_id.values()])
            )
        )
        deals_by_property_id = {d.property_id: d for d in deal_result.scalars().all()}

    # Enrichment progress per inventory (Phase 7) — powers the "N fields found"
    # indicator and the Phase 10 readiness badge on the Inventory list, without
    # a separate call per row. found=True only (design doc §30) — a "searched,
    # nothing there" row is a real attempt worth showing in the detail modal,
    # but must never count toward "N fields found," or a re-run that fails to
    # find anything new would still misleadingly bump the completeness count.
    enrichment_stats_result = await session.execute(
        select(
            PropguruInventoryEnrichment.inventory_id,
            func.count(),
            func.max(PropguruInventoryEnrichment.scraped_at),
        )
        .where(PropguruInventoryEnrichment.found == True)
        .group_by(PropguruInventoryEnrichment.inventory_id)
    )
    enrichment_stats = {row[0]: (row[1], row[2]) for row in enrichment_stats_result.all()}

    # Pending-review counts (design doc §51) — powers a "N need review" badge
    # on the Inventory list without a separate call per row, same pattern as
    # enrichment_stats above.
    pending_review_result = await session.execute(
        select(PropguruInventoryEnrichment.inventory_id, func.count())
        .where(PropguruInventoryEnrichment.pending_value.isnot(None))
        .group_by(PropguruInventoryEnrichment.inventory_id)
    )
    pending_review_counts = dict(pending_review_result.all())

    # Duplicate-group sizes (Phase 2, §3.5) — across ALL rows, not just the
    # canonical ones fetched above, so the list page knows whether a "N
    # duplicates — show" link is even worth rendering without a separate
    # lookup per row. Cheap group-by at this table's scale, same as enrichment_stats.
    group_size_result = await session.execute(
        select(PropguruInventoryReference.duplicate_group_key, func.count()).group_by(
            PropguruInventoryReference.duplicate_group_key
        )
    )
    group_sizes = dict(group_size_result.all())

    # Builder-enrichment fallback (design doc §16/§19) — one cheap query for
    # every inventory's scraped "builder" value, if any, so a blank
    # reference.builder doesn't have to mean a blank list cell.
    builder_enrichment_result = await session.execute(
        select(PropguruInventoryEnrichment.inventory_id, PropguruInventoryEnrichment.value).where(
            PropguruInventoryEnrichment.field_name == "builder",
            PropguruInventoryEnrichment.found == True,
        )
    )
    builder_enrichment = dict(builder_enrichment_result.all())

    out = []
    for r in refs:
        item = _reference_out(r)
        prop = props_by_inventory_id.get(r.inventory_id)
        deal = deals_by_property_id.get(prop.id) if prop else None
        item["linked_deal_id"] = str(deal.id) if deal else None
        item["linked_deal_code"] = deal.deal_code if deal else None
        count, most_recent_scraped_at = enrichment_stats.get(r.inventory_id, (0, None))
        item["enrichment_count"] = count
        item["readiness"] = evaluate_inventory_readiness(count, most_recent_scraped_at)
        item["pending_review_count"] = pending_review_counts.get(r.inventory_id, 0)
        item["duplicate_count"] = max(0, group_sizes.get(r.duplicate_group_key, 1) - 1)
        _apply_builder_enrichment_fallback(item, builder_enrichment.get(r.inventory_id))
        out.append(item)

    out = _filter_inventory_by_search(out, search)
    out = _filter_inventory_by_readiness(out, readiness)
    out = _filter_inventory_by_deal_status(out, has_deal)

    if duplicate_group_key:
        # Single-group lookup — no pagination, no filter_options (the expand
        # action already has the canonical row's data; it just needs siblings).
        return {
            "items": out,
            "total": len(out),
            "page": 1,
            "page_size": max(len(out), 1),
            "total_pages": 1,
        }

    page_items, total_pages = _paginate_items(out, page, page_size)

    # Filter dropdown options computed from the full canonical set (never the
    # filtered/paginated one) so choosing a filter doesn't shrink the other
    # dropdown's own choices out from under the user.
    option_rows = (
        await session.execute(
            select(
                PropguruInventoryReference.city_name,
                PropguruInventoryReference.inventory_status_name,
            ).where(PropguruInventoryReference.is_canonical == True)
        )
    ).all()
    cities = sorted({c for c, _ in option_rows if c})
    statuses = sorted({s for _, s in option_rows if s})

    return {
        "items": page_items,
        "total": len(out),
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "filter_options": {"cities": cities, "statuses": statuses},
    }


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


# ── Enrichment (Phase 7, design doc §5.2 / §11) ─────────────────────────────────
# Fields the enrichment agent looks for — see agents/configs/propguru-enrichment-scraper.yaml.
# Deliberately excludes anything already populated by the Phase 1 mirror
# (sunlight_score, total_floor are real MySQL columns) except as a gap-filler
# when those happen to be null.


def _enrichment_out(e: PropguruInventoryEnrichment) -> dict[str, Any]:
    return {
        "id": str(e.id),
        "inventory_id": e.inventory_id,
        "field_name": e.field_name,
        "value": e.value,
        "confidence": e.confidence,
        "source_url": e.source_url,
        "source_title": e.source_title,
        "source_excerpt": e.source_excerpt,
        "source_type": e.source_type,
        "found": e.found,
        "scraped_at": e.scraped_at.isoformat() if e.scraped_at else None,
        "verified_by_analyst": e.verified_by_analyst,
        "verified_at": e.verified_at.isoformat() if e.verified_at else None,
        # Design doc §51 — non-null pending_value means this field has a
        # guardrail-flagged proposal awaiting an explicit analyst decision.
        "pending_value": e.pending_value,
        "pending_confidence": e.pending_confidence,
        "pending_source_url": e.pending_source_url,
        "pending_source_title": e.pending_source_title,
        "pending_source_excerpt": e.pending_source_excerpt,
        "pending_reason": e.pending_reason,
        "pending_since": e.pending_since.isoformat() if e.pending_since else None,
    }


class SaveEnrichmentRequest(BaseModel):
    field_name: str
    value: str | None = None
    confidence: float | None = None
    source_url: str | None = None
    # Design doc §45 — the page/result title, e.g. "3BHK • Birla Navya
    # Amoda 2 | Sector 63A...". Needed alongside source_url because some
    # legitimate sources (YouTube, forums) have opaque URLs with nothing
    # for the society-match guardrail to check.
    source_title: str | None = None
    # Design doc §49 — a literal, verbatim excerpt of supporting text.
    # Needed when a source's URL AND title carry only the shared-brand name,
    # with the distinguishing fact sitting deeper in the page body.
    source_excerpt: str | None = None
    source_type: str = "web_search"
    # False = "searched this field, found nothing" — a real, persisted
    # attempt, not a skip. Design doc §30.
    found: bool = True


class VerifyEnrichmentRequest(BaseModel):
    value: str | None = None  # optional correction — if omitted, verifies the scraped value as-is


class ResolvePendingEnrichmentRequest(BaseModel):
    # "approve": promotes the pending proposal to a real, locked value
    # (design doc §51). "reject": discards it and remembers the source_url
    # so it's never re-proposed for review again.
    decision: str


@router.get("/{inventory_id}")
async def get_inventory_detail(
    inventory_id: str,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Single inventory record: mandatory/mirrored fields + current enrichment
    state, in one call — what propguru_get_inventory_details (the enrichment
    agent's tool) reads."""
    ref = (
        await session.execute(
            select(PropguruInventoryReference).where(
                PropguruInventoryReference.inventory_id == inventory_id
            )
        )
    ).scalar_one_or_none()
    if not ref:
        raise HTTPException(
            status_code=404, detail=f"Inventory '{inventory_id}' not found in the synced mirror"
        )

    enrichment_rows = (
        (
            await session.execute(
                select(PropguruInventoryEnrichment).where(
                    PropguruInventoryEnrichment.inventory_id == inventory_id
                )
            )
        )
        .scalars()
        .all()
    )
    result = _reference_out(ref)
    result["enrichment"] = {e.field_name: _enrichment_out(e) for e in enrichment_rows}
    builder_enrichment_value = result["enrichment"].get("builder", {}).get("value")
    _apply_builder_enrichment_fallback(result, builder_enrichment_value)
    # Design doc §35 — mirror wins over any stale/wrong past scrape for
    # fields that are now mirror-backed (must run after the builder fallback
    # above, which is a different, one-off case already handled).
    _apply_mirror_fallback_to_enrichment_display(result)
    # Pre-computed SKIP/ATTEMPT per field (design doc §31) — this is what
    # propguru_get_inventory_details (the enrichment agent's own tool) reads
    # so it never has to judge "is this field already known" from raw data
    # itself. Computed AFTER the builder fallback above so it sees the same
    # effective builder value a human reading this response would.
    result["enrichment_todo"] = _compute_enrichment_todo(result)
    # Readiness (design doc §32) — same pure check the list view and the
    # mandatory evaluate gate use, computed here from the rows already
    # fetched above rather than a second query, so the evaluation page's
    # pre-flight checklist can show a real enrichment status inline.
    found_rows = [e for e in enrichment_rows if e.found]
    most_recent = max((e.scraped_at for e in found_rows), default=None)
    result["readiness"] = evaluate_inventory_readiness(len(found_rows), most_recent)
    return result


@router.get("/{inventory_id}/enrichment")
async def list_inventory_enrichment(
    inventory_id: str,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    rows = (
        (
            await session.execute(
                select(PropguruInventoryEnrichment).where(
                    PropguruInventoryEnrichment.inventory_id == inventory_id
                )
            )
        )
        .scalars()
        .all()
    )
    return [_enrichment_out(r) for r in rows]


@router.post("/{inventory_id}/enrichment")
async def save_inventory_enrichment(
    inventory_id: str,
    req: SaveEnrichmentRequest,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Upsert one scraped field. Never written to `reference` — always here,
    keyed by field, so a scrape is always distinguishable from a real MySQL
    value (§5.2). An analyst-verified field is protected from being silently
    overwritten by a later scrape — same discipline as source='analyst' scores
    elsewhere in this app."""
    ref = (
        await session.execute(
            select(PropguruInventoryReference).where(
                PropguruInventoryReference.inventory_id == inventory_id
            )
        )
    ).scalar_one_or_none()
    if not ref:
        raise HTTPException(
            status_code=404, detail=f"Inventory '{inventory_id}' not found in the synced mirror"
        )

    existing = (
        await session.execute(
            select(PropguruInventoryEnrichment).where(
                PropguruInventoryEnrichment.inventory_id == inventory_id,
                PropguruInventoryEnrichment.field_name == req.field_name,
            )
        )
    ).scalar_one_or_none()

    if existing and existing.verified_by_analyst:
        # Protected — the enrichment ROW itself is a no-op (never overwrite a
        # verified value). That protection is unrelated to whether the
        # property has already picked up this value, though — an
        # already-verified builder/facing is exactly as safe to propagate as
        # a freshly-scraped one, so still run the backfill using the
        # existing (unchanged) value. Caught live 2026-07-31: without this,
        # re-triggering enrichment for an already-verified field silently
        # never backfilled the property, which is how CRIT-032 kept showing
        # "builder unknown" even after the fix below was first written.
        await _backfill_property_from_enrichment(
            session, inventory_id, req.field_name, existing.value
        )
        await session.commit()
        return _enrichment_out(existing)

    # Design doc §51 — a source URL an analyst has already EXPLICITLY
    # rejected for this field is never re-surfaced for review again; the
    # guardrails below will naturally re-reject it too (deterministic given
    # the same url/title/excerpt), this just skips re-queuing it as pending.
    already_rejected_url = bool(
        req.source_url
        and existing
        and existing.rejected_source_urls
        and req.source_url in existing.rejected_source_urls
    )

    original_proposed_found = req.found
    original_proposed_value = req.value

    # Guardrail 1, design doc §30 — caught live: the enrichment agent, told
    # to call this with found=false and value omitted when nothing was
    # found, instead sometimes called it with found=true (the default) and
    # value="" for the same case. Trusting the agent to always pass `found`
    # correctly isn't robust enough on its own — see _normalize_enrichment_write.
    effective_value, effective_found = _normalize_enrichment_write(req.value, req.found)
    # Guardrail 2, design doc §42 — a value sourced from the wrong SITE for a
    # site-specific field (housing_listing_range/acre_99_listing_range) is
    # coerced to not-found rather than accepted as-is.
    before_domain_check = effective_found
    effective_value, effective_found = _validate_enrichment_source(
        req.field_name, effective_value, effective_found, req.source_url, req.source_title
    )
    rejected_by_domain_check = before_domain_check and not effective_found
    # Guardrail 3, design doc §43/§45/§49 — a value sourced from the right
    # site but describing a DIFFERENT sibling project under the same shared
    # brand (e.g. "Birla Navya Avik" instead of "Birla Navya Amoda 2") is
    # also coerced to not-found. Checks source_title (§45) and source_excerpt
    # (§49) too, not just source_url — some legitimate sources have opaque
    # URLs/titles with no distinguishing text at all, but a literal, quoted
    # excerpt from deeper in the page can still carry it. Runs last so all
    # three compose correctly regardless of which invalid combination a
    # caller sends.
    before_society_check = effective_found
    effective_value, effective_found = _validate_enrichment_society_match(
        ref.society_name,
        req.field_name,
        effective_value,
        effective_found,
        req.source_url,
        req.source_title,
        req.source_excerpt,
        req.source_type,
    )
    rejected_by_society_check = before_society_check and not effective_found

    if not effective_found and existing and existing.found:
        # Never let a "not found this time" attempt downgrade a field that
        # was already genuinely found — a flaky search on a re-run must not
        # erase real data. This is the "robust" half of design doc §30: a
        # re-run can only add/confirm information, never regress it.
        await session.commit()  # no-op, but keeps behavior consistent with the branch above
        return _enrichment_out(existing)

    # Design doc §51 — a guardrail (not the agent itself) rejected an
    # honestly-proposed, real value: instead of silently discarding it,
    # park it for an analyst to explicitly approve or reject. Real example
    # that prompted this: a genuine 99acres listing for the user's own unit
    # whose page just says "Birla Navya 63A" rather than "Birla Navya Amoda
    # 2, 63A" — the guardrail correctly can't tell this apart from a listing
    # for a genuinely different property, but the actual owner can. Only
    # queues when there's a REAL candidate to review (a guardrail rejected
    # it, not the agent itself reporting found=false) and it isn't a source
    # already explicitly rejected before, and the field doesn't already have
    # a confirmed found=true answer (nothing to review once settled).
    guardrail_rejected = rejected_by_domain_check or rejected_by_society_check
    should_queue_for_review = _should_queue_for_review(
        guardrail_rejected=guardrail_rejected,
        original_found=original_proposed_found,
        original_value=original_proposed_value,
        already_rejected_url=already_rejected_url,
        existing_found=bool(existing and existing.found),
    )
    if should_queue_for_review:
        pending_reason = (
            f"Source URL doesn't appear to be from "
            f"{_ENRICHMENT_FIELD_REQUIRED_SOURCE_DOMAIN.get(req.field_name, 'the required site')}, "
            "which this field specifically requires."
            if rejected_by_domain_check
            else (
                f'Source doesn\'t explicitly name "{ref.society_name}" in its URL, title, or '
                "excerpt — it may describe a different building/phase under the same shared "
                "name. Please confirm this is genuinely about your specific unit before approving."
            )
        )
        now = datetime.now(UTC)
        row = existing or PropguruInventoryEnrichment(
            inventory_id=inventory_id, field_name=req.field_name, found=False
        )
        row.pending_value = original_proposed_value
        row.pending_confidence = req.confidence
        row.pending_source_url = req.source_url
        row.pending_source_title = req.source_title
        row.pending_source_excerpt = req.source_excerpt
        row.pending_reason = pending_reason
        row.pending_since = now
        if not existing:
            session.add(row)
        await session.commit()
        await session.refresh(row)
        return _enrichment_out(row)

    now = datetime.now(UTC)
    # Confidence/source only mean anything for a genuinely found value — a
    # "not found" row should never carry a stale/misleading confidence score
    # or source pointing at a search that didn't actually answer the question.
    effective_confidence = req.confidence if effective_found else None
    effective_source_url = req.source_url if effective_found else None
    effective_source_title = req.source_title if effective_found else None
    effective_source_excerpt = req.source_excerpt if effective_found else None
    if existing:
        existing.value = effective_value
        existing.confidence = effective_confidence
        existing.source_url = effective_source_url
        existing.source_title = effective_source_title
        existing.source_excerpt = effective_source_excerpt
        existing.source_type = req.source_type
        existing.found = effective_found
        existing.scraped_at = now
        row = existing
    else:
        row = PropguruInventoryEnrichment(
            inventory_id=inventory_id,
            field_name=req.field_name,
            value=effective_value,
            confidence=effective_confidence,
            source_url=effective_source_url,
            source_title=effective_source_title,
            source_excerpt=effective_source_excerpt,
            source_type=req.source_type,
            found=effective_found,
            scraped_at=now,
        )
        session.add(row)

    # Backfill onto the linked property, if one already exists and its own
    # column is still empty (design doc §28) — closes the "enrichment ran
    # AFTER the deal was already created" half of the propagation gap. The
    # other half (enrichment ran BEFORE deal creation) is handled in
    # create_deal_from_inventory.
    await _backfill_property_from_enrichment(session, inventory_id, req.field_name, effective_value)

    await session.commit()
    await session.refresh(row)
    return _enrichment_out(row)


@router.patch("/{inventory_id}/enrichment/{field_name}/resolve-pending")
async def resolve_pending_enrichment(
    inventory_id: str,
    field_name: str,
    req: ResolvePendingEnrichmentRequest,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Design doc §51/§53 — an analyst's explicit approve/reject decision on
    a proposal a code-level guardrail flagged as doubtful (§42/§43/§45/§49),
    rather than silently discarding it. Approve promotes it to a real,
    permanently-locked value (found=true, verified_by_analyst=true) — the
    exact same protection an explicit /verify call gets. Reject remembers
    the source_url so a future re-enrichment run never re-proposes the
    identical source for another round of review (`rejected_source_urls`).

    Approve does NOT blanket-trust a pending proposal — §42's domain-match
    check (housing_listing_range must be from housing.com,
    acre_99_listing_range must be from 99acres.com) is re-verified here
    before promoting. This is deliberately NOT the same as the §43/§45/§49
    society-match check, which approve is specifically meant to override
    (that's a genuine human-judgment call the whole pending-review feature
    exists for). Domain match is different — it's a hard, mechanical,
    field-definitional fact no amount of "yes this is genuinely my
    property" confirmation can satisfy for the wrong site. Real bug found
    live: a value from a Gemini-grounding source that actually resolved to
    housing.com (confirmed by following its redirect URL) had been flagged
    pending for exactly this domain mismatch, then approved anyway into
    acre_99_listing_range — an analyst reviewing "is this my property"
    reasonably wouldn't also separately re-derive "is this specifically
    99acres, not housing.com" from an opaque, unreadable redirect URL."""
    row = (
        await session.execute(
            select(PropguruInventoryEnrichment).where(
                PropguruInventoryEnrichment.inventory_id == inventory_id,
                PropguruInventoryEnrichment.field_name == field_name,
            )
        )
    ).scalar_one_or_none()
    if not row or not row.pending_value:
        raise HTTPException(
            status_code=404,
            detail=f"No pending review item for field '{field_name}' on inventory '{inventory_id}'.",
        )

    if req.decision == "approve":
        _, domain_ok = _validate_enrichment_source(
            field_name, row.pending_value, True, row.pending_source_url, row.pending_source_title
        )
        if not domain_ok:
            required_domain = _ENRICHMENT_FIELD_REQUIRED_SOURCE_DOMAIN.get(
                field_name, "the required site"
            )
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Cannot approve — this field requires a source from {required_domain}, "
                    f"and neither the source URL nor title confirm that (source_url="
                    f"{row.pending_source_url!r}, source_title={row.pending_source_title!r}). "
                    "Reject this proposal, or use PATCH .../verify to enter a value you've "
                    "confirmed yourself if you have one."
                ),
            )
        row.value = row.pending_value
        row.confidence = row.pending_confidence
        row.source_url = row.pending_source_url
        row.source_title = row.pending_source_title
        row.source_excerpt = row.pending_source_excerpt
        row.source_type = "analyst"
        row.found = True
        row.verified_by_analyst = True
        row.verified_at = datetime.now(UTC)
        await _backfill_property_from_enrichment(session, inventory_id, field_name, row.value)
    elif req.decision == "reject":
        if row.pending_source_url:
            existing_rejected = list(row.rejected_source_urls or [])
            if row.pending_source_url not in existing_rejected:
                existing_rejected.append(row.pending_source_url)
            row.rejected_source_urls = existing_rejected
    else:
        raise HTTPException(status_code=422, detail="decision must be 'approve' or 'reject'")

    row.pending_value = None
    row.pending_confidence = None
    row.pending_source_url = None
    row.pending_source_title = None
    row.pending_source_excerpt = None
    row.pending_reason = None
    row.pending_since = None

    await session.commit()
    await session.refresh(row)
    return _enrichment_out(row)


@router.post("/{inventory_id}/enrichment/run")
async def run_enrichment_for_inventory(
    inventory_id: str,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Trigger enrichment for ALL still-missing fields of one inventory,
    via deterministic per-field orchestration (design doc §33.6) — this is
    what the "▶ Enrich" button now calls, replacing a direct
    POST /agents/propguru-enrichment-scraper/run/async call. The single
    multi-field agent run that endpoint used to trigger repeatedly,
    unpredictably batched all its searches before any of its saves despite
    an explicit prompt instruction not to (see design doc §33) — looping
    over fields in Python and invoking one fresh, single-field-scoped agent
    call per field removes that judgment call from the LLM entirely, rather
    than trying to word a prompt around it again.

    Creates exactly one AgentRun (same as the old direct-agent-call path),
    so GET /api/v1/runs/{run_id} polling in the UI is unchanged.
    """
    ref = (
        await session.execute(
            select(PropguruInventoryReference).where(
                PropguruInventoryReference.inventory_id == inventory_id
            )
        )
    ).scalar_one_or_none()
    if not ref:
        raise HTTPException(
            status_code=404, detail=f"Inventory '{inventory_id}' not found in the synced mirror"
        )

    agent = (
        await session.execute(select(Agent).where(Agent.name == "propguru-enrichment-scraper"))
    ).scalar_one_or_none()
    if not agent:
        raise HTTPException(
            status_code=404,
            detail="Agent 'propguru-enrichment-scraper' not registered. "
            "POST /api/v1/agents/register first.",
        )
    if not agent.is_active:
        raise HTTPException(
            status_code=403,
            detail="Agent 'propguru-enrichment-scraper' is not active. "
            "Activate it via PATCH /api/v1/agents/propguru-enrichment-scraper/activate.",
        )

    run = AgentRun(
        agent_id=agent.id,
        status="pending",
        input={
            "message": "Enrich this inventory record (deterministic per-field orchestration).",
            "extra_context": {"inventory_id": inventory_id},
        },
    )
    session.add(run)
    await session.commit()
    await session.refresh(run)

    from fde_agent.queue.tasks import run_enrichment_fields_task

    task = run_enrichment_fields_task.delay(run_id=str(run.id), inventory_id=inventory_id)
    run.task_id = task.id
    await session.commit()

    return {"run_id": str(run.id), "task_id": task.id, "status": "queued"}


@router.patch("/{inventory_id}/enrichment/{field_name}/verify")
async def verify_inventory_enrichment(
    inventory_id: str,
    field_name: str,
    req: VerifyEnrichmentRequest,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Analyst confirms (or corrects) a scraped field, or manually adds a
    value for a field that was never found (found=false, or no row at all —
    design doc §30). Once verified, the field is protected from being
    overwritten by a future scrape."""
    row = (
        await session.execute(
            select(PropguruInventoryEnrichment).where(
                PropguruInventoryEnrichment.inventory_id == inventory_id,
                PropguruInventoryEnrichment.field_name == field_name,
            )
        )
    ).scalar_one_or_none()
    if not row:
        if req.value is None:
            raise HTTPException(
                status_code=404,
                detail=f"No enrichment field '{field_name}' found for inventory '{inventory_id}' "
                f"— nothing to verify. Provide a value to add one manually.",
            )
        row = PropguruInventoryEnrichment(
            inventory_id=inventory_id,
            field_name=field_name,
            value=req.value,
            confidence=1.0,
            source_type="analyst",
            found=True,
        )
        session.add(row)
    elif req.value is not None:
        row.value = req.value
        row.found = True  # a manually-corrected/added value is now genuinely known
    row.verified_by_analyst = True
    row.verified_at = datetime.now(UTC)
    await session.commit()
    await session.refresh(row)
    return _enrichment_out(row)
