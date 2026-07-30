"""Propguru geocoding + deterministic distance scoring (Phase 8 of
docs/propguru-inventory-evaluation-design.md §5.3 / §11).

Resolves the §9.3 gap ("no lat/long exists anywhere in the current MySQL
chain") using OpenStreetMap's free, keyless services: Nominatim for
geocoding (address/society name -> lat/long) and Overpass for nearby-POI
search (nearest station/airport/hospital/etc. -> distance -> score). Both are
public infrastructure with fair-use policies, not a paid API — no new env
var, no new docker-compose service, no API key to configure.

Deliberately deterministic — no LLM involvement, per §5.3's "not an LLM
judgment call." `haversine_km` and `distance_to_score` are pure functions
(no network access), unit-tested directly; `geocode_address` and
`find_nearest_poi` do real HTTP calls and are exercised via a live smoke
test, not the unit test suite (network-dependent, would make CI flaky).

A note on `distance_to_score`: the design doc's §5.3 said to reuse the
existing `propguru_score_proximity` bucket formula "verbatim." Doing so
would have been WRONG — that tool applies one flat band (<0.5km=5 ... >4km=1)
to every criterion, but each LOCATION criterion's own seeded description in
simulation.py documents a DIFFERENT band (e.g. CRIT-013 Airport: <10km=5 ...
>50km=1 — an airport 15km away is a strong "4", not the "1" the flat formula
would give it). This was a real, pre-existing mismatch between the criteria
text and the tool's behavior, not something this phase introduced. Fixed
here with per-criterion bands matching each criterion's own text; the old
flat `propguru_score_proximity` tool is left untouched since it's still used
as the LLM scorer's fallback path when geocoding isn't available.
"""

from __future__ import annotations

import asyncio
import math
import os
import time

import httpx

_NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
_OVERPASS_URL = "https://overpass-api.de/api/interpreter"
_USER_AGENT = os.getenv(
    "GEOCODING_USER_AGENT", "PropguruEvaluationPOC/1.0 (POC; no contact configured)"
)

# Nominatim usage policy: max 1 request/second. Best-effort process-wide
# limiter — fine for this POC's request volume (geocoding happens once per
# property at intake, not per second).
_last_nominatim_call = 0.0
_nominatim_lock = asyncio.Lock()


# ── Pure functions (no network) ─────────────────────────────────────────────


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two lat/long points, in kilometres."""
    r = 6371.0088  # mean Earth radius, km
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return r * 2 * math.asin(math.sqrt(a))


# Per-criterion distance bands, matching each criterion's OWN documented text
# in simulation.py._CRITERIA (see module docstring for why this deviates from
# reusing the flat propguru_score_proximity formula). List of (max_km, score)
# ascending; anything beyond the last band's max_km scores 1.0.
_CRITERION_DISTANCE_BANDS: dict[str, list[tuple[float, float]]] = {
    "CRIT-011": [(0.5, 5.0), (1.0, 4.0), (2.0, 3.0), (4.0, 2.0)],  # Metro/Railway
    "CRIT-012": [(1.0, 5.0), (3.0, 4.0), (5.0, 3.0), (10.0, 2.0)],  # Highway/Expressway
    "CRIT-013": [(10.0, 5.0), (20.0, 4.0), (35.0, 3.0), (50.0, 2.0)],  # Airport
    "CRIT-014": [(0.5, 5.0), (1.0, 4.0), (2.0, 3.0), (4.0, 2.0)],  # Top-rated School
    "CRIT-015": [(0.5, 5.0), (1.5, 4.0), (3.0, 3.0), (5.0, 2.0)],  # Hospital
    "CRIT-016": [(0.5, 5.0), (1.5, 4.0), (3.0, 3.0), (5.0, 2.0)],  # Mall / Shopping Centre
    "CRIT-017": [(0.3, 5.0), (0.8, 4.0), (2.0, 3.0), (4.0, 2.0)],  # Park / Greenery
    "CRIT-018": [(1.0, 5.0), (3.0, 4.0), (6.0, 3.0), (10.0, 2.0)],  # IT / Business Park
    "CRIT-020": [(0.3, 5.0), (0.8, 4.0), (1.5, 3.0), (3.0, 2.0)],  # Daily Essentials / Market
}

# Overpass tag filters per criterion, tried together (nearest match across
# all filters wins). `out center` is used uniformly so both point (node) and
# area (way/relation) features yield a usable coordinate.
_POI_TAG_FILTERS: dict[str, list[str]] = {
    "CRIT-011": ['node["railway"="station"]', 'node["public_transport"="station"]'],
    "CRIT-012": ['node["highway"="motorway_junction"]'],
    "CRIT-013": ['node["aeroway"="aerodrome"]', 'way["aeroway"="aerodrome"]'],
    "CRIT-014": ['node["amenity"="school"]', 'way["amenity"="school"]'],
    "CRIT-015": ['node["amenity"="hospital"]', 'way["amenity"="hospital"]'],
    "CRIT-016": ['node["shop"="mall"]', 'way["shop"="mall"]', 'node["shop"="department_store"]'],
    "CRIT-017": ['node["leisure"="park"]', 'way["leisure"="park"]'],
    "CRIT-018": ['node["office"]', 'way["landuse"="commercial"]'],
    "CRIT-020": ['node["shop"="supermarket"]', 'node["shop"="convenience"]'],
}

# Search radii to try, in metres, smallest first — stops at the first radius
# that returns any match. Capped at 2 attempts to keep pre_evaluate's total
# runtime bounded (NFR-001's 5-minute pipeline budget) even in the worst case
# of 9 categories all missing at the first radius.
_SEARCH_RADII_M: dict[str, list[int]] = {
    "CRIT-013": [30_000, 80_000],  # airports are sparse — start wider
    "CRIT-012": [3_000, 10_000],
}
_DEFAULT_RADII_M = [3_000, 8_000]


def distance_to_score(criterion_code: str, distance_km: float) -> float:
    """Convert a distance to a 1-5 score using this criterion's own bands."""
    bands = _CRITERION_DISTANCE_BANDS.get(criterion_code)
    if not bands:
        return 1.0
    for max_km, score in bands:
        if distance_km <= max_km:
            return score
    return 1.0


# ── Network calls ────────────────────────────────────────────────────────────


async def geocode_address(query: str) -> tuple[float, float] | None:
    """Resolve an address/society/locality string to (lat, lon) via Nominatim.

    Returns None on no match or any error — fail-open, never raises. Rate
    limited to Nominatim's 1 req/sec usage policy.
    """
    global _last_nominatim_call
    async with _nominatim_lock:
        elapsed = time.monotonic() - _last_nominatim_call
        if elapsed < 1.0:
            await asyncio.sleep(1.0 - elapsed)
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.get(
                    _NOMINATIM_URL,
                    params={"q": query, "format": "json", "limit": 1},
                    headers={"User-Agent": _USER_AGENT},
                )
            _last_nominatim_call = time.monotonic()
        except Exception:
            return None

    if resp.status_code != 200:
        return None
    try:
        results = resp.json()
    except Exception:
        return None
    if not results:
        return None
    try:
        return float(results[0]["lat"]), float(results[0]["lon"])
    except (KeyError, ValueError, TypeError):
        return None


async def find_nearest_poi(criterion_code: str, lat: float, lon: float) -> dict | None:
    """Find the nearest OSM POI matching this criterion's tag filters.

    Returns {"distance_km": float, "name": str} or None if nothing was found
    within the capped search radii, or on any error — fail-open.
    """
    filters = _POI_TAG_FILTERS.get(criterion_code)
    if not filters:
        return None
    radii = _SEARCH_RADII_M.get(criterion_code, _DEFAULT_RADII_M)

    for radius_m in radii:
        clauses = "".join(f"{f}(around:{radius_m},{lat},{lon});" for f in filters)
        query = f"[out:json][timeout:8];({clauses});out center 10;"
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(
                    _OVERPASS_URL, data={"data": query}, headers={"User-Agent": _USER_AGENT}
                )
        except Exception:
            continue
        if resp.status_code != 200:
            continue
        try:
            elements = resp.json().get("elements", [])
        except Exception:
            continue
        if not elements:
            continue

        best: dict | None = None
        for el in elements:
            poi_lat = el.get("lat") or (el.get("center") or {}).get("lat")
            poi_lon = el.get("lon") or (el.get("center") or {}).get("lon")
            if poi_lat is None or poi_lon is None:
                continue
            d = haversine_km(lat, lon, poi_lat, poi_lon)
            if best is None or d < best["distance_km"]:
                best = {
                    "distance_km": round(d, 2),
                    "name": el.get("tags", {}).get("name", "unnamed"),
                }
        if best:
            return best
        await asyncio.sleep(0.5)  # be a reasonable citizen before widening the radius

    return None


async def score_location_criteria(lat: float, lon: float) -> dict[str, dict]:
    """Compute deterministic scores for all distance-based LOCATION criteria.

    Returns {criterion_code: {"score", "distance_km", "raw_value"}} — only
    for criteria where a POI was actually found; a missing entry means "not
    found within search radius," left for the LLM scorer fallback to handle,
    not silently defaulted here.
    """
    results: dict[str, dict] = {}
    for criterion_code in _POI_TAG_FILTERS:
        poi = await find_nearest_poi(criterion_code, lat, lon)
        if poi is None:
            continue
        score = distance_to_score(criterion_code, poi["distance_km"])
        results[criterion_code] = {
            "score": score,
            "distance_km": poi["distance_km"],
            "raw_value": f"{poi['distance_km']} km to {poi['name']}",
        }
        await asyncio.sleep(0.5)  # spread Overpass calls out — fair-use courtesy
    return results
