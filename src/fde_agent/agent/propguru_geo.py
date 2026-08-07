"""Propguru geocoding + deterministic distance scoring (Phase 8 of
docs/propguru-inventory-evaluation-design.md §5.3 / §11).

Resolves the §9.3 gap ("no lat/long exists anywhere in the current MySQL
chain") using OpenStreetMap's free, keyless services: Nominatim for
geocoding (address/society name -> lat/long) and Overpass for nearby-POI
search (nearest station/airport/hospital/etc. -> distance -> score). Both are
public infrastructure with fair-use policies, not a paid API — no new env
var, no new docker-compose service, no API key to configure.

Since design doc §41, POI search optionally tries Mappls (MapmyIndia) when
MAPPLS_CLIENT_ID/MAPPLS_CLIENT_SECRET are set — an India-focused provider
with private per-key rate limits, added after Overpass's shared public
instance was confirmed (§40) to enter long-duration blocks under heavy
traffic. Mappls' OAuth2 auth + response parsing were VERIFIED live
2026-08-01 against a real account (§41.6) — the response returns a
precomputed distance in metres per result, no per-result lat/lon at all
(the original defensive lat/lon-only design was a reasonable guess but
wrong on that specific point; see _mappls_nearby_search's docstring for
what was actually confirmed).

PROVIDER PRIORITY, revised (proximity-accuracy fix, 2026-08-06): Google
Places API (New) -> Overpass -> Mappls, in that order. Mappls used to be
tried FIRST, but was demoted to last resort after two concrete, independently
verified live bugs: (1) a plain "Airport" keyword search returned "Palam
AFS" (an Indian Air Force Station — military, not commercial) instead of
the real nearest commercial airport, IGI (~22km, confirmed via web search);
(2) an "IT Park" keyword search returned "Emaar Business District 99" as
"1.55 km away," when that specific project is actually in Sector 99,
Gurgaon — a different, distant part of the city from the property being
scored (confirmed via web search). Root cause: Mappls' Nearby API returns
only a free-text-matched name + a precomputed distance, with NO per-result
lat/lon at all — there is no way to independently verify or correct a wrong
distance the way there is for Overpass/Google, both of which return real
coordinates so distance is always computed here via haversine_km, never
blindly trusted from the provider. Mappls is kept as a last-resort fallback
for its India-specific coverage, not removed — but no longer the primary
source of truth for correctness. Google Places/Geocoding are optional
(fails open, same pattern as Mappls/Tavily/every other provider in this
codebase) and use their OWN dedicated credential, settings.google_maps_api_key
— deliberately a SEPARATE key/project from settings.google_api_key (used
only for Gemini grounding, design doc §52), since Maps Platform is a
different Google Cloud product with its own billing/quota; see
docs/google-maps-api-setup.md for how to create this key. Activates
automatically the moment a key is set and Places API + Geocoding API +
billing are enabled on that key's project — no further code change needed.
The exact place `type` strings in _GOOGLE_PLACE_TYPES should be
spot-checked against a real response the first time this actually returns
data for a given deployment.

A second, provider-agnostic fix layered on top of the reordering:
_POI_NAME_EXCLUDE_PATTERNS rejects a candidate purely by name (e.g. "air
force", "heliport", "veterinary") before it's ever allowed to become the
"nearest" result, applied uniformly across all three providers — this is
what actually closes the Airport bug even for whichever provider answers,
not just Mappls specifically.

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
import re
import time
from urllib.parse import quote

import httpx

from fde_agent.config.settings import settings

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
# area (way/relation) features yield a usable coordinate. CRIT-013's plain
# aeroway=aerodrome tag covers everything from IGI International Airport
# down to a village airstrip/aeroclub — OSM doesn't distinguish by scale —
# so it's superseded by _POI_TAG_FILTER_TIERS below, which tries a stricter
# filter first; this entry is kept only as the tiers' own final fallback.
_POI_TAG_FILTERS: dict[str, list[str]] = {
    "CRIT-011": ['node["railway"="station"]', 'node["public_transport"="station"]'],
    "CRIT-012": ['node["highway"="motorway_junction"]'],
    # relation included alongside node/way — verified live that Indira
    # Gandhi International Airport itself is tagged as a `relation` in OSM
    # (a real bug in an earlier version of this fix: querying node+way only
    # missed IGI entirely and fell through to a farther-away node/way-tagged
    # airport instead).
    "CRIT-013": [
        'node["aeroway"="aerodrome"]',
        'way["aeroway"="aerodrome"]',
        'relation["aeroway"="aerodrome"]',
    ],
    "CRIT-014": ['node["amenity"="school"]', 'way["amenity"="school"]'],
    "CRIT-015": ['node["amenity"="hospital"]', 'way["amenity"="hospital"]'],
    "CRIT-016": ['node["shop"="mall"]', 'way["shop"="mall"]', 'node["shop"="department_store"]'],
    "CRIT-017": ['node["leisure"="park"]', 'way["leisure"="park"]'],
    "CRIT-018": ['node["office"]', 'way["landuse"="commercial"]'],
    "CRIT-020": ['node["shop"="supermarket"]', 'node["shop"="convenience"]'],
}

# Proximity-accuracy fix — a criterion whose plain tag match is too broad to
# reliably mean "commercial" gets a stricter filter tier tried FIRST, only
# falling back to the loose _POI_TAG_FILTERS entry above if the strict tier
# finds nothing in range. CRIT-013 (Airport): requiring a real `iata` tag is
# a strong, principled signal of scheduled commercial passenger service —
# small airstrips/aeroclubs/military airbases essentially never have an IATA
# code, confirmed live this fixes the "Palam AFS instead of IGI" bug.
_POI_TAG_FILTER_TIERS: dict[str, list[list[str]]] = {
    "CRIT-013": [
        [
            'node["aeroway"="aerodrome"]["iata"]',
            'way["aeroway"="aerodrome"]["iata"]',
            'relation["aeroway"="aerodrome"]["iata"]',
        ],
        _POI_TAG_FILTERS["CRIT-013"],
    ],
}


def _tag_filter_tiers(criterion_code: str) -> list[list[str]]:
    """Returns the ordered list of filter-sets to try for this criterion —
    a criterion in _POI_TAG_FILTER_TIERS gets its own tiers; everything else
    is a single-tier list wrapping its plain _POI_TAG_FILTERS entry."""
    if criterion_code in _POI_TAG_FILTER_TIERS:
        return _POI_TAG_FILTER_TIERS[criterion_code]
    base = _POI_TAG_FILTERS.get(criterion_code)
    return [base] if base else []


# Proximity-accuracy fix — rejects a candidate purely by name before it's
# ever allowed to become the "nearest" result, applied uniformly across
# every provider (Google/Overpass/Mappls) regardless of which one answers.
# CRIT-013 entries confirmed necessary live: a keyword/tag match for
# "airport" can still return a military airbase (a real aerodrome by OSM's
# own tagging, and a real "airport"-type place by free-text search) — this
# is what actually excludes it, not just the IATA-tag tier above, since the
# name filter also protects the Google/Mappls paths which have no IATA
# concept at all. CRIT-015 entries are a defensive addition for the same
# class of category-confusion risk (a "Hospital" search matching a
# pharmacy/clinic/diagnostic-lab result), not yet independently proven live
# the way the Airport case was, but a well-known India-Maps-data pattern.
_POI_NAME_EXCLUDE_PATTERNS: dict[str, list[str]] = {
    "CRIT-013": [
        "air force",
        "afs",
        "airbase",
        "air base",
        "flying club",
        "aero club",
        "aeroclub",
        "heliport",
        "helipad",
        "airstrip",
        "air strip",
        "naval air",
        " iaf ",
    ],
    "CRIT-015": [
        "veterinary",
        "vet clinic",
        "pet clinic",
        "pharmacy",
        "medical store",
        "chemist",
        "dispensary",
        "diagnostic centre",
        "diagnostic center",
        "pathology lab",
        "path lab",
        "blood bank",
    ],
}


def _poi_name_excluded(criterion_code: str, name: str) -> bool:
    """Pure — substring match against this criterion's exclusion patterns,
    case-insensitive, padded with spaces so a pattern like " iaf " doesn't
    accidentally match inside an unrelated longer word."""
    patterns = _POI_NAME_EXCLUDE_PATTERNS.get(criterion_code)
    if not patterns or not name:
        return False
    padded = f" {name.lower()} "
    return any(p in padded for p in patterns)


# Search radii to try, in metres, smallest first — stops at the first radius
# that returns any match. Capped at 2 attempts to keep pre_evaluate's total
# runtime bounded (NFR-001's 5-minute pipeline budget) even in the worst case
# of 9 categories all missing at the first radius.
_SEARCH_RADII_M: dict[str, list[int]] = {
    "CRIT-013": [30_000, 80_000],  # airports are sparse — start wider
    "CRIT-012": [3_000, 10_000],
}
_DEFAULT_RADII_M = [3_000, 8_000]

# Google Places API (New) place type per criterion — see
# https://developers.google.com/maps/documentation/places/web-service/place-types
# NOT yet live-tested against a real, enabled key (see module docstring) —
# verify these against a real response once Places API is enabled, in case
# an exact type string needs adjusting. A criterion with no mapped type here
# (CRIT-012 Highway — Google Places has no "road junction" concept, it's a
# POI database, not a road network) is skipped entirely, falling through to
# Overpass, not guessed at.
_GOOGLE_PLACE_TYPES: dict[str, str] = {
    "CRIT-011": "train_station",
    "CRIT-013": "airport",
    "CRIT-014": "school",
    "CRIT-015": "hospital",
    "CRIT-016": "shopping_mall",
    "CRIT-017": "park",
    "CRIT-018": "corporate_office",
    "CRIT-020": "supermarket",
}
_GOOGLE_SEARCH_RADIUS_M: dict[str, int] = {
    "CRIT-013": 50_000,
}
_GOOGLE_DEFAULT_RADIUS_M = 8_000
_GOOGLE_PLACES_SEARCH_URL = "https://places.googleapis.com/v1/places:searchNearby"

# Live-confirmed bug (Places API "New"): `includedTypes` in the request is a
# LOOSE filter — it matches any place carrying the requested type ANYWHERE
# in its (often long) secondary `types` list, not just its actual
# `primaryType`. A real nearby-airport search for CRIT-013 returned "Hotel
# Kian by JMD Group" (primaryType "hotel") and "GMR Aerocity" (primaryType
# "corporate_office") right alongside real airports — both merely tagged
# "airport" as a secondary type because they sit in an airport hospitality
# zone. Filtering on `primaryType` instead of trusting `includedTypes` alone
# closes this. IGI Airport's own primaryType is "international_airport", not
# "airport" — so a criterion's allowed set must list every real variant, not
# just its own request type; default (no explicit entry) is just the
# requested type itself, since this bug was only confirmed for CRIT-013 so
# far — the other 7 categories haven't independently shown it live yet, but
# the same allowlist mechanism applies to them for free if one does.
_GOOGLE_PRIMARY_TYPE_ALLOWLIST: dict[str, set[str]] = {
    "CRIT-013": {"airport", "international_airport"},
}


def maps_pin_link(lat: float, lon: float) -> str:
    """Public — a universal, keyless Google Maps pin link for a single
    point. Used internally by this module for POI evidence, and by
    evaluation.py to show which coordinates were used as the PROPERTY's own
    location — so an analyst can visually verify the origin point actually
    sits on their building, not just trust a plausible-looking km figure.
    Confirmed live this matters: a user reported a distance that looked
    wrong even though the destination POI and the distance math were both
    independently verified correct — the property's own geocoded point was
    the part nothing let them check."""
    return f"https://www.google.com/maps/search/?api=1&query={lat},{lon}"


def maps_directions_link(
    origin_lat: float, origin_lon: float, dest_lat: float, dest_lon: float
) -> str:
    """Public — a Google Maps link plotting BOTH the property's own location
    (pin A) and a found POI's location (pin B) on one map, so an analyst can
    visually verify both ends of a reported distance at once, not just the
    destination in isolation. Used by evaluation.py's LOCATION-criteria
    evidence links whenever both a real origin and a real destination
    coordinate are available (Google/Overpass-sourced results only — Mappls
    never returns per-result lat/lon, see _mappls_nearby_search)."""
    return (
        "https://www.google.com/maps/dir/?api=1"
        f"&origin={origin_lat},{origin_lon}&destination={dest_lat},{dest_lon}"
    )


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


def _query_distinguishing_tokens(query: str) -> set[str]:
    """Pure — extracts tokens that contain a digit, e.g. '63a', '122102',
    from ONLY the query's first comma-separated segment — the most specific
    part of any candidate geocode_with_fallback builds (it always puts
    society_name/micro_market_name/locality_name first, broader context
    after). Scoping to just this segment is a real, live-found fix: Google's
    own correct, ROOFTOP-precision match for "Birla Navya Amoda 2" doesn't
    happen to restate "Sector 63A" in its own terse formatted_address, so
    requiring locality-level tokens from LATER in the query to also appear
    would have wrongly rejected the genuinely correct result. Digit tokens
    remain the target (not every word) for the same reason as before — the
    parts of an Indian real-estate address most likely to be a specific,
    meaningful identifier, as opposed to a generic place-type word many
    different real locations legitimately share."""
    first_segment = query.split(",", 1)[0]
    tokens = re.findall(r"[A-Za-z0-9]+", first_segment)
    return {t.lower() for t in tokens if any(c.isdigit() for c in t)}


def _geocode_result_plausible(query: str, display_name: str) -> bool:
    """Pure — accuracy fix, confirmed necessary live TWICE: (1) geocoding
    "Sector 63A, Gurugram, India" returned "Sector 24, Gurgaon, ..." as its
    (arbitrary, tied-for-first-place) top Nominatim result — OSM has no
    "Sector 63A" entry for this city at all, so its free-text matcher fell
    back to matching just "Sector"+"Gurgaon" and picked essentially any
    sector. (2) Google's OWN top result for "Birla Navya Amoda 2, Sector
    63A, Gurugram, India" was a generic "Golf Course Extension" ROAD match —
    the genuinely correct, ROOFTOP-precision "Birla Navya Amoda 2" result
    was only second in the list. A result is only trusted if every
    distinguishing token from the query's first segment (see
    _query_distinguishing_tokens) also appears in the result's own address
    as a whole WORD — not a bare substring, which is what let a lone "2"
    token spuriously match inside "122098" (a postal code) in the first
    live case this was tested against; \\b word-boundary matching correctly
    tells "Amoda 2" (a real standalone token) apart from "2" occurring
    mid-number inside an unrelated pincode. A query with no distinguishing
    tokens at all (e.g. a bare city name) always passes — there's nothing
    specific in it a result could contradict."""
    tokens = _query_distinguishing_tokens(query)
    if not tokens:
        return True
    lname = display_name.lower()
    return all(re.search(rf"\b{re.escape(t)}\b", lname) for t in tokens)


_GOOGLE_GEOCODE_URL = "https://maps.googleapis.com/maps/api/geocode/json"

# Google's own confidence signal for a geocode result — used to pick the
# BEST among several PLAUSIBLE candidates, not just whichever is first in
# Google's own response order (confirmed live: for one real query, the
# genuinely correct ROOFTOP-precision result was ranked SECOND, behind a
# coarser, GEOMETRIC_CENTER-precision road match — Google's own ordering is
# not reliably precision-first). Lower number = more precise = preferred.
_GOOGLE_LOCATION_TYPE_RANK = {
    "ROOFTOP": 0,
    "RANGE_INTERPOLATED": 1,
    "GEOMETRIC_CENTER": 2,
    "APPROXIMATE": 3,
}


async def _google_geocode(query: str) -> list[tuple[float, float, str, str]]:
    """Google's Geocoding API — tried FIRST in geocode_address when
    configured (accuracy fix), since Google's real-world address database is
    generally far more complete/accurate for exact addresses than OSM/
    Nominatim's community-maintained one, especially for India-specific
    concepts like builder-assigned "Sector 63A"-style micro-addressing that
    often isn't mapped as a real OSM administrative boundary at all. Uses its
    own dedicated credential, settings.google_maps_api_key (a separate
    Google Cloud project/key from the one used for Gemini grounding — see
    docs/google-maps-api-setup.md for how to create it) — fails open
    (returns []) until a key is set and the Geocoding API + billing are
    enabled on that key's project, exactly like every other optional
    provider in this module.

    Returns EVERY candidate Google returned (lat, lon, formatted_address,
    location_type), not just the top one — a real, live-found bug in an
    earlier version of this function only checked results[0], which for one
    real query was a generic road-level match while the genuinely correct,
    ROOFTOP-precision result was second in the list. The caller
    (geocode_address) is responsible for validating and ranking these.
    """
    if not settings.google_maps_api_key:
        return []
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(
                _GOOGLE_GEOCODE_URL,
                params={"address": query, "key": settings.google_maps_api_key},
            )
    except Exception:
        return []
    if resp.status_code != 200:
        return []
    try:
        data = resp.json()
    except Exception:
        return []
    if data.get("status") != "OK":
        return []
    candidates: list[tuple[float, float, str, str]] = []
    for item in data.get("results") or []:
        try:
            loc = item["geometry"]["location"]
            candidates.append(
                (
                    float(loc["lat"]),
                    float(loc["lng"]),
                    item.get("formatted_address", ""),
                    (item.get("geometry") or {}).get("location_type", ""),
                )
            )
        except (KeyError, ValueError, TypeError):
            continue
    return candidates


async def geocode_address(query: str) -> tuple[float, float] | None:
    """Resolve an address/society/locality string to (lat, lon). Tries
    Google Geocoding first (if configured, accuracy fix), then Nominatim.
    Both providers' results are validated via _geocode_result_plausible
    before being trusted — a result that doesn't actually contain the
    query's own distinguishing tokens (as a whole word — see
    _geocode_result_plausible) is rejected rather than silently accepted,
    which is what let a wrong sector-level match through before this fix.
    Among Google's own PLAUSIBLE candidates, the one with the best
    location_type (ROOFTOP preferred) wins, not just whichever Google
    listed first. Returns None on no match, an implausible match, or any
    error — fail-open, never raises. Nominatim calls are rate limited to
    its 1 req/sec usage policy; Google calls are not (no such policy for a
    paid, keyed API).
    """
    google_candidates = await _google_geocode(query)
    plausible_google = [
        (lat, lon, precision)
        for lat, lon, address, precision in google_candidates
        if _geocode_result_plausible(query, address)
    ]
    if plausible_google:
        plausible_google.sort(key=lambda c: _GOOGLE_LOCATION_TYPE_RANK.get(c[2], 99))
        best_lat, best_lon, _precision = plausible_google[0]
        return best_lat, best_lon

    global _last_nominatim_call
    async with _nominatim_lock:
        elapsed = time.monotonic() - _last_nominatim_call
        if elapsed < 1.0:
            await asyncio.sleep(1.0 - elapsed)
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.get(
                    _NOMINATIM_URL,
                    # limit=5, not 1 — Nominatim can return several
                    # candidates tied at the same "importance" score with no
                    # further ranking signal; checking more than just the
                    # very top one gives a real chance of finding an actually
                    # plausible match instead of an arbitrary tied one.
                    params={"q": query, "format": "json", "limit": 5},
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
    for candidate in results:
        display_name = candidate.get("display_name", "")
        if not _geocode_result_plausible(query, display_name):
            continue
        try:
            return float(candidate["lat"]), float(candidate["lon"])
        except (KeyError, ValueError, TypeError):
            continue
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
    Returns {"distance_km", "name", "source_url", "source_title"} for the
    closest NON-EXCLUDED match, or None on no-match/error/not-configured/
    every-candidate-excluded — same fail-open contract as every other
    provider, so a caller never needs to know which source actually
    answered. Last resort in the provider order (see module docstring) —
    demoted after two proven-live bugs where its own reported distance was
    simply wrong.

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

    Without a per-result lat/lon, there's no way to build a real pin link —
    source_url falls back to a plain Google Maps name search, which is
    weaker evidence than the Google/Overpass paths but still lets an analyst
    manually verify what Mappls actually matched.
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
        if _poi_name_excluded(criterion_code, name):
            continue
        if best is None or distance_km < best["distance_km"]:
            best = {
                "distance_km": distance_km,
                "name": name,
                "source_url": f"https://www.google.com/maps/search/{quote(name)}",
                "source_title": f"{name} (Mappls)",
            }
    return best


async def _google_places_search(criterion_code: str, lat: float, lon: float) -> dict | None:
    """Google Places API (New) Nearby Search — tried FIRST when configured
    (proximity-accuracy fix, see module docstring), since it's generally the
    most accurate/best-maintained POI dataset available and returns each
    result's own lat/lon, so distance here is ALWAYS independently computed
    via haversine_km, never blindly trusted from the provider (unlike
    Mappls, which has no lat/lon to check against). Uses its own dedicated
    credential, settings.google_maps_api_key (see docs/google-maps-api-setup.md) —
    fails open (returns None) until a key is set and Places API + billing
    are enabled on that key's Google Cloud project, exactly like every other
    optional provider in this module.
    """
    place_type = _GOOGLE_PLACE_TYPES.get(criterion_code)
    if not place_type or not settings.google_maps_api_key:
        return None
    radius_m = _GOOGLE_SEARCH_RADIUS_M.get(criterion_code, _GOOGLE_DEFAULT_RADIUS_M)
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                _GOOGLE_PLACES_SEARCH_URL,
                headers={
                    "Content-Type": "application/json",
                    "X-Goog-Api-Key": settings.google_maps_api_key,
                    "X-Goog-FieldMask": "places.displayName,places.location,places.types,places.primaryType",
                },
                json={
                    "includedTypes": [place_type],
                    "maxResultCount": 10,
                    "locationRestriction": {
                        "circle": {
                            "center": {"latitude": lat, "longitude": lon},
                            "radius": radius_m,
                        }
                    },
                },
            )
    except Exception:
        return None
    if resp.status_code != 200:
        return None
    try:
        places = resp.json().get("places", [])
    except Exception:
        return None
    if not isinstance(places, list) or not places:
        return None

    allowed_primary_types = _GOOGLE_PRIMARY_TYPE_ALLOWLIST.get(criterion_code, {place_type})
    best: dict | None = None
    for place in places:
        if not isinstance(place, dict):
            continue
        loc = place.get("location") or {}
        p_lat, p_lon = loc.get("latitude"), loc.get("longitude")
        if p_lat is None or p_lon is None:
            continue
        # `includedTypes` is a loose filter (matches ANY secondary type) —
        # `primaryType` is Google's own answer to "what IS this place," and
        # is what must actually match, not just appear somewhere in `types`.
        if place.get("primaryType") not in allowed_primary_types:
            continue
        name = (place.get("displayName") or {}).get("text") or "unnamed"
        if _poi_name_excluded(criterion_code, name):
            continue
        d = haversine_km(lat, lon, p_lat, p_lon)
        if best is None or d < best["distance_km"]:
            best = {
                "distance_km": round(d, 2),
                "name": name,
                "lat": p_lat,
                "lon": p_lon,
                "source_url": maps_pin_link(p_lat, p_lon),
                "source_title": f"{name} (Google Places)",
            }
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


async def _overpass_nearest_poi(criterion_code: str, lat: float, lon: float) -> dict | None:
    """Tag-filtered Overpass search — tries each filter tier in order
    (_tag_filter_tiers), and within each tier each configured radius,
    stopping at the first tier+radius combination that yields a real,
    non-excluded match. Always returns real lat/lon from OSM's own data, so
    distance is independently computed here via haversine_km."""
    tiers = _tag_filter_tiers(criterion_code)
    if not tiers:
        return None
    radii = _SEARCH_RADII_M.get(criterion_code, _DEFAULT_RADII_M)

    for filters in tiers:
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
                name = el.get("tags", {}).get("name", "unnamed")
                if _poi_name_excluded(criterion_code, name):
                    continue
                d = haversine_km(lat, lon, poi_lat, poi_lon)
                if best is None or d < best["distance_km"]:
                    best = {
                        "distance_km": round(d, 2),
                        "name": name,
                        "lat": poi_lat,
                        "lon": poi_lon,
                        "source_url": maps_pin_link(poi_lat, poi_lon),
                        "source_title": f"{name} (OpenStreetMap)",
                    }
            if best:
                return best
            await asyncio.sleep(0.5)  # be a reasonable citizen before widening the radius/tier

    return None


async def find_nearest_poi(criterion_code: str, lat: float, lon: float) -> dict | None:
    """Find the nearest POI matching this criterion. Provider order (see
    module docstring for the proximity-accuracy fix that established this):
    Google Places (if configured) -> Overpass -> Mappls (if configured,
    last resort). Google and Overpass both return real per-result lat/lon,
    so their distances are always independently computed via haversine_km;
    Mappls has no lat/lon at all and is kept only as a coverage fallback,
    not trusted as the primary source of truth.

    Returns {"distance_km": float, "name": str, "source_url": str,
    "source_title": str} or None if nothing was found within the capped
    search radii (or every candidate was name-excluded), or on any error —
    fail-open.
    """
    google_result = await _google_places_search(criterion_code, lat, lon)
    if google_result:
        return google_result

    overpass_result = await _overpass_nearest_poi(criterion_code, lat, lon)
    if overpass_result:
        return overpass_result

    return await _mappls_nearby_search(criterion_code, lat, lon)


async def score_location_criteria(lat: float, lon: float) -> dict[str, dict]:
    """Compute deterministic scores for all distance-based LOCATION criteria.

    Returns {criterion_code: {"score", "distance_km", "raw_value",
    "source_url", "source_title"}} — only for criteria where a POI was
    actually found; a missing entry means "not found within search radius,"
    left for the LLM scorer fallback to handle, not silently defaulted here.

    Verify-the-geolocation fix: a user reported a distance that looked
    wrong even though the destination POI and the haversine math were both
    independently confirmed correct — the ORIGIN side (the property's own
    geocoded point) was the part nothing let them check. source_url now
    plots BOTH points (a Google Maps directions link, origin=property,
    destination=POI) whenever the POI's own coordinates are known
    (Google/Overpass) — falls back to a destination-only/name-search link
    when they aren't (Mappls never returns per-result coordinates).
    """
    results: dict[str, dict] = {}
    for criterion_code in _POI_TAG_FILTERS:
        poi = await find_nearest_poi(criterion_code, lat, lon)
        if poi is None:
            continue
        score = distance_to_score(criterion_code, poi["distance_km"])
        if poi.get("lat") is not None and poi.get("lon") is not None:
            evidence_url = maps_directions_link(lat, lon, poi["lat"], poi["lon"])
        else:
            evidence_url = poi.get("source_url")
        results[criterion_code] = {
            "score": score,
            "distance_km": poi["distance_km"],
            "raw_value": f"{poi['distance_km']} km to {poi['name']}",
            "source_url": evidence_url,
            "source_title": poi.get("source_title"),
        }
        await asyncio.sleep(0.5)  # spread Overpass calls out — fair-use courtesy
    return results
