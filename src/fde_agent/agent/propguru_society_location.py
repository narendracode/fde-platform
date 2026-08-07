"""Verified per-society location resolution (production-accuracy fix).

WHY THIS EXISTS
Reported live: a property's geocoded point was visibly wrong on a map even
after the plausibility-validation fix (propguru_geo._geocode_result_plausible)
correctly rejected a wrong-sector Nominatim match and fell back to an
honest, clearly-labeled city-level approximation. For a real production
launch, "honest but city-level" isn't good enough — a whole city spans many
km and property values genuinely vary by locality/society, so an
approximate origin still makes every downstream proximity score
meaningless. Investigated further: Nominatim has NO entry at all for this
specific society ("Birla Navya Amoda 2"), nor even for its bare locality
("Sector 63A") in Gurugram — confirmed by direct query, not assumed — and
Overpass (a separate, raw-OSM-data index) couldn't corroborate one either
when checked. This is a genuine data-completeness gap in the free geocoder,
not a bug this codebase's own query construction can tune its way out of.

THE FIX
Since every unit within the same society shares the identical coordinate,
the real production answer is: verify a society's location ONCE (a human
confirms the exact point, e.g. from their own knowledge of the address or a
map lookup), cache it, and reuse it for every property tied to that society
forever — checked FIRST, before any automated geocoding attempt. This is
the ONLY location source ever treated as fully trusted (precision=
"verified", never shown with pre_evaluate's "approximate" caveat) — it
doesn't depend on a third-party geocoder's data completeness at all.

This module is deliberately the one DB-aware layer sitting in front of
propguru_geo.py (which stays pure/DB-free by design, matching Phase 8's
original "no LLM judgment call, no DB access" intent for that module) —
callers (create_deal_from_inventory, pre_evaluate's self-healing retry,
regeocode_property) all already have a DB session, so resolving here rather
than pushing session access down into propguru_geo.py keeps that module's
existing scope intact.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fde_agent.agent.propguru_geo import geocode_with_fallback
from fde_agent.db.models import PropguruSocietyLocation


async def resolve_location(
    session: AsyncSession,
    society_name: str | None,
    micro_market_name: str | None,
    locality_name: str | None,
    city_name: str | None,
) -> tuple[tuple[float, float] | None, str | None]:
    """Returns (coords, precision) — checks the verified society-location
    cache first (precision="verified" when found there), then falls
    through to the existing automated geocode_with_fallback cascade
    (Google, if configured -> Nominatim) exactly as before. Deliberately
    does NOT auto-cache an unverified automated result into the society
    table — only an explicit human verification (save_verified_location)
    ever writes there, since caching an unverified (possibly still wrong)
    value would just spread the same risk this fix exists to close.
    """
    if society_name:
        cached = (
            await session.execute(
                select(PropguruSocietyLocation).where(
                    PropguruSocietyLocation.society_name == society_name
                )
            )
        ).scalar_one_or_none()
        if cached and cached.latitude is not None and cached.longitude is not None:
            return (cached.latitude, cached.longitude), "verified"

    return await geocode_with_fallback(society_name, micro_market_name, locality_name, city_name)


async def save_verified_location(
    session: AsyncSession,
    society_name: str,
    latitude: float,
    longitude: float,
    micro_market_name: str | None = None,
    locality_name: str | None = None,
    city_name: str | None = None,
    verified_by: str | None = None,
) -> PropguruSocietyLocation:
    """Upsert a verified society-level coordinate. Does NOT commit — the
    caller owns the transaction (matches every other write helper in this
    codebase, e.g. _clear_stale_location_scores in master.py). Every
    current property sharing this society_name should be updated by the
    caller too (see master.py's update_property) — this function only
    writes the cache entry itself, propagation is a separate, explicit
    step so it's visible in the caller's own code, not hidden here."""
    existing = (
        await session.execute(
            select(PropguruSocietyLocation).where(
                PropguruSocietyLocation.society_name == society_name
            )
        )
    ).scalar_one_or_none()
    if existing:
        existing.latitude = latitude
        existing.longitude = longitude
        if micro_market_name:
            existing.micro_market_name = micro_market_name
        if locality_name:
            existing.locality_name = locality_name
        if city_name:
            existing.city_name = city_name
        if verified_by:
            existing.verified_by = verified_by
        return existing
    row = PropguruSocietyLocation(
        society_name=society_name,
        latitude=latitude,
        longitude=longitude,
        micro_market_name=micro_market_name,
        locality_name=locality_name,
        city_name=city_name,
        verified_by=verified_by,
    )
    session.add(row)
    return row
