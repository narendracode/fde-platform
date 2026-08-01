"""Propguru geocoding + deterministic distance scoring (Phase 8 of
docs/propguru-inventory-evaluation-design.md §5.3 / §11).

Resolves the §9.3 gap ("no lat/long exists anywhere in the current MySQL
chain") using OpenStreetMap's free, keyless services: Nominatim for
geocoding (address/society name -> lat/long) and Overpass for nearby-POI
search (nearest station/airport/hospital/etc. -> distance -> score). Both are
public infrastructure with fair-use policies, not a paid API — no new env
var, no new docker-compose service, no API key to configure.

Since design doc §41, POI search optionally tries Mappls (MapmyIndia) first
when MAPPLS_CLIENT_ID/MAPPLS_CLIENT_SECRET are set — an India-focused
provider with private per-key rate limits, added after Overpass's shared
public instance was confirmed (§40) to enter long-duration blocks under
heavy traffic. Falls straight through to Overpass (unchanged, including its
own §40 mirror fallback) when Mappls isn't configured or returns nothing —
see find_nearest_poi. Mappls' OAuth2 auth + response parsing were VERIFIED
live 2026-08-01 against a real account (§41.6) — the response returns a
precomputed distance in metres per result, no per-result lat/lon at all
(the original defensive lat/lon-only design was a reasonable guess but
wrong on that specific point; see _mappls_nearby_search's docstring for
what was actually confirmed).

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
# Design doc §40 — overpass-api.de (the default upstream instance) can enter
# a long-duration connection-level block under heavy traffic; confirmed live
# 2026-08-01 (a burst of ~70 calls in one testing session caused every
# subsequent request to fail with httpx.ConnectError, persisting even across
# a full `docker compose down`/rebuild — i.e. an IP-level block on the
# service's side, not anything this environment's own state controls).
# overpass.openstreetmap.fr confirmed reachable and returning real results
# at the same moment overpass-api.de was refusing connections. Primary
# stays first (the documented, official default, may recover on its own);
# the fr mirror is the fallback. Kept to 2 fixed URLs, not configurable via
# env var — consistent with Phase 8's "no new env var, no billing setup"
# keyless design intent; add more mirrors here directly if this one also
# ever proves unreliable.
_OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.openstreetmap.fr/api/interpreter",
]
_USER_AGENT = os.getenv(
    "GEOCODING_USER_AGENT", "PropguruEvaluationPOC/1.0 (POC; no contact configured)"
)

# Nominatim usage policy: max 1 request/second. Best-effort process-wide
# limiter — fine for this POC's request volume (geocoding happens once per
# property at intake, not per second).
_last_nominatim_call = 0.0
_nominatim_lock = asyncio.Lock()

# Process-lifetime cache of which Overpass mirror last worked, so once the
# primary is discovered to be down we don't re-pay its connect-failure
# latency on every one of the (up to 18) POI calls in a single
# score_location_criteria run, or on every subsequent pre_evaluate call in
# this process — see _post_overpass.
_overpass_mirror_index = 0

# Design doc §41 — Mappls (MapmyIndia), tried before Overpass for POI search
# when configured. Motivation: overpass-api.de is a shared, global, free
# instance with no India-specific data advantage and a real, confirmed
# (§40) risk of long-duration blocks under heavy traffic; Mappls is an
# India-focused provider with a private per-API-key rate limit and likely
# denser India POI coverage. Optional — unset MAPPLS_CLIENT_ID/SECRET and
# this whole path no-ops, falling straight through to Overpass, same
# graceful-degradation pattern already used for TAVILY_API_KEY (web_search)
# and GEOCODING_USER_AGENT.
_MAPPLS_CLIENT_ID = os.getenv("MAPPLS_CLIENT_ID", "")
_MAPPLS_CLIENT_SECRET = os.getenv("MAPPLS_CLIENT_SECRET", "")
_MAPPLS_TOKEN_URL = "https://outpost.mappls.com/api/security/oauth/token"
_MAPPLS_NEARBY_URL = "https://atlas.mappls.com/api/places/nearby/json"

# Mappls' Nearby API searches by free-text keyword/category, not typed OSM
# tags — a parallel mapping to _POI_TAG_FILTERS below, not a replacement.
_MAPPLS_KEYWORDS: dict[str, str] = {
    "CRIT-011": "Railway Station",
    "CRIT-012": "Highway",
    "CRIT-013": "Airport",
    "CRIT-014": "School",
    "CRIT-015": "Hospital",
    "CRIT-016": "Shopping Mall",
    "CRIT-017": "Park",
    "CRIT-018": "IT Park",
    "CRIT-020": "Supermarket",
}

# OAuth2 client_credentials token cache — Mappls tokens are documented as
# valid ~24h; refreshed a little early to avoid an edge-of-expiry 401.
_mappls_token: str | None = None
_mappls_token_expiry = 0.0
_mappls_token_lock = asyncio.Lock()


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


async def geocode_with_fallback(
    society_name: str | None,
    micro_market_name: str | None,
    locality_name: str | None,
    city_name: str | None,
) -> tuple[tuple[float, float] | None, str | None]:
    """Try progressively coarser address strings until one geocodes, instead
    of a single society-level attempt that silently gives up (design doc
    §39). Nominatim's free-text matching is sensitive to exact phrasing in a
    way that isn't specific to this codebase — confirmed live for a real
    property that a full "<society>, <locality>, <city>, India" string
    returned no match at all, while "<city>, India" alone succeeded. An
    approximate, coarser-grained coordinate is still real, useful signal for
    distance-based LOCATION scoring (§5.3) — strictly better than excluding
    all 9 LOCATION criteria for lack of any coordinates whatsoever.

    Returns (coords, precision_label) where precision_label is one of
    "society" | "micro_market" | "locality" | "city" describing which
    cascade level actually succeeded (surfaced in the LOCATION criteria's
    raw_value text so an approximate geocode is never confused with a
    building-exact one — see pre_evaluate). Returns (None, None) if every
    level fails.
    """
    candidates: list[tuple[str, str]] = []
    if society_name:
        candidates.append(
            (
                "society",
                ", ".join(p for p in (society_name, locality_name, city_name, "India") if p),
            )
        )
        candidates.append(
            ("society", ", ".join(p for p in (society_name, city_name, "India") if p))
        )
    if micro_market_name:
        candidates.append(
            (
                "micro_market",
                ", ".join(p for p in (micro_market_name, locality_name, city_name, "India") if p),
            )
        )
        candidates.append(
            ("micro_market", ", ".join(p for p in (micro_market_name, city_name, "India") if p))
        )
    if locality_name:
        candidates.append(
            ("locality", ", ".join(p for p in (locality_name, city_name, "India") if p))
        )
    if city_name:
        candidates.append(("city", ", ".join(p for p in (city_name, "India") if p)))

    for precision, query in candidates:
        result = await geocode_address(query)
        if result:
            return result, precision
    return None, None


async def _get_mappls_token() -> str | None:
    """Fetch (and cache) a Mappls OAuth2 access token via the
    client_credentials grant (design doc §41). Returns None — never
    raises — if credentials aren't configured or the request fails, so
    every caller can fail open straight to Overpass without special-casing
    "not configured" vs. "configuration is wrong."
    """
    global _mappls_token, _mappls_token_expiry
    if not _MAPPLS_CLIENT_ID or not _MAPPLS_CLIENT_SECRET:
        return None
    async with _mappls_token_lock:
        if _mappls_token and time.monotonic() < _mappls_token_expiry:
            return _mappls_token
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(
                    _MAPPLS_TOKEN_URL,
                    data={
                        "grant_type": "client_credentials",
                        "client_id": _MAPPLS_CLIENT_ID,
                        "client_secret": _MAPPLS_CLIENT_SECRET,
                    },
                )
            if resp.status_code != 200:
                return None
            token = resp.json().get("access_token")
            if not token:
                return None
        except Exception:
            return None
        _mappls_token = token
        _mappls_token_expiry = (
            time.monotonic() + 23 * 3600
        )  # refresh a bit before the documented ~24h validity
        return token


async def _mappls_nearby_search(criterion_code: str, lat: float, lon: float) -> dict | None:
    """Search Mappls' Nearby API for this criterion's mapped keyword.
    Returns {"distance_km", "name"} for the closest match, or None on
    no-match/error/not-configured — same fail-open contract as the Overpass
    path, so a caller never needs to know which source actually answered.

    VERIFIED live 2026-08-01 against a real Mappls account (design doc
    §41.6), across 3 categories (Hospital/Railway Station/IT Park): the
    response is `{"suggestedLocations": [{"distance": <int>, "placeName":
    str, "orderIndex": int, ...}, ...]}`. No per-result lat/lon is ever
    returned — only a precomputed distance from refLocation — confirmed to
    be METRES, not km, by cross-checking real result addresses against
    known local geography (e.g. a same-neighbourhood clinic reporting
    "distance": 299 makes sense as 299m, not 299km). Results were observed
    already sorted ascending by distance/orderIndex in every response, but
    the min() below doesn't rely on that ordering holding forever.
    """
    keyword = _MAPPLS_KEYWORDS.get(criterion_code)
    if not keyword:
        return None
    token = await _get_mappls_token()
    if not token:
        return None
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                _MAPPLS_NEARBY_URL,
                params={"keywords": keyword, "refLocation": f"{lat},{lon}", "region": "IND"},
                headers={"Authorization": f"Bearer {token}"},
            )
    except Exception:
        return None
    if resp.status_code != 200:
        return None
    try:
        results = resp.json().get("suggestedLocations")
    except Exception:
        return None
    if not isinstance(results, list) or not results:
        return None

    best: dict | None = None
    for item in results:
        if not isinstance(item, dict):
            continue
        raw_distance = item.get("distance")
        if raw_distance is None:
            continue
        try:
            distance_km = round(float(raw_distance) / 1000.0, 2)
        except (TypeError, ValueError):
            continue
        name = item.get("placeName") or "unnamed"
        if best is None or distance_km < best["distance_km"]:
            best = {"distance_km": distance_km, "name": name}
    return best


async def _post_overpass(query: str) -> httpx.Response | None:
    """POST a query to Overpass, trying mirrors in order starting from the
    last known-working one (design doc §40). Falls through to the next
    mirror only on a connection-level failure or a non-200 response — never
    on a clean 200 with zero results, since that's a real "not found," not a
    mirror problem. Returns None if every mirror fails. Remembers whichever
    mirror last succeeded (module-level, process-lifetime) so a down primary
    doesn't re-pay its failure latency on every one of the ~18 calls a
    single score_location_criteria run makes.
    """
    global _overpass_mirror_index
    n = len(_OVERPASS_URLS)
    for offset in range(n):
        idx = (_overpass_mirror_index + offset) % n
        url = _OVERPASS_URLS[idx]
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(
                    url, data={"data": query}, headers={"User-Agent": _USER_AGENT}
                )
        except Exception:
            continue
        if resp.status_code == 200:
            _overpass_mirror_index = idx
            return resp
    return None


async def find_nearest_poi(criterion_code: str, lat: float, lon: float) -> dict | None:
    """Find the nearest POI matching this criterion, trying Mappls first
    (when configured, design doc §41) then falling back to OSM Overpass.

    Returns {"distance_km": float, "name": str} or None if nothing was found
    within the capped search radii, or on any error — fail-open.
    """
    mappls_result = await _mappls_nearby_search(criterion_code, lat, lon)
    if mappls_result:
        return mappls_result

    filters = _POI_TAG_FILTERS.get(criterion_code)
    if not filters:
        return None
    radii = _SEARCH_RADII_M.get(criterion_code, _DEFAULT_RADII_M)

    for radius_m in radii:
        clauses = "".join(f"{f}(around:{radius_m},{lat},{lon});" for f in filters)
        query = f"[out:json][timeout:8];({clauses});out center 10;"
        resp = await _post_overpass(query)
        if resp is None:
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
