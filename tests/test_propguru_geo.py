"""Unit tests for Propguru geocoding/distance-scoring pure functions
(Phase 8 — no network calls).

haversine_km and distance_to_score are pure — these tests never hit Nominatim
or Overpass. Live network verification was done separately (see design doc
§11 Phase 8 implementation notes), not as part of this suite, since network
calls to third-party services would make CI flaky.

TestGeocodeWithFallback (design doc §39) mocks geocode_address to verify the
cascade's ORCHESTRATION logic (candidate order, stop-at-first-success,
skip-empty-fields) deterministically — same mocking pattern already
established in test_propguru_verifier.py for isolating logic from a network
call. It never hits Nominatim itself.
Run with: uv run pytest tests/test_propguru_geo.py -v
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from fde_agent.agent.propguru_geo import (
    _geocode_result_plausible,
    _google_geocode,
    _google_places_search,
    _mappls_nearby_search,
    _poi_name_excluded,
    _query_distinguishing_tokens,
    _tag_filter_tiers,
    distance_to_score,
    find_nearest_poi,
    geocode_address,
    geocode_with_fallback,
    haversine_km,
    maps_directions_link,
    maps_pin_link,
    score_location_criteria,
)


class TestHaversineKm:
    def test_same_point_is_zero(self):
        assert haversine_km(12.9698, 77.7500, 12.9698, 77.7500) == 0.0

    def test_known_distance_bengaluru_whitefield_to_koramangala(self):
        # Whitefield (~12.9698, 77.7500) to Koramangala (~12.9352, 77.6245) is
        # roughly 14 km as the crow flies — verified against a map, not exact.
        d = haversine_km(12.9698, 77.7500, 12.9352, 77.6245)
        assert 12.0 < d < 16.0

    def test_symmetric(self):
        d1 = haversine_km(12.9698, 77.7500, 19.0544, 72.8272)
        d2 = haversine_km(19.0544, 72.8272, 12.9698, 77.7500)
        assert d1 == d2

    def test_bengaluru_to_mumbai_roughly_correct(self):
        # Straight-line Bengaluru <-> Mumbai is ~840 km.
        d = haversine_km(12.9698, 77.7500, 19.0544, 72.8272)
        assert 800.0 < d < 900.0


class TestDistanceToScore:
    def test_metro_close_scores_five(self):
        assert distance_to_score("CRIT-011", 0.3) == 5.0

    def test_metro_far_scores_one(self):
        assert distance_to_score("CRIT-011", 10.0) == 1.0

    def test_metro_boundary_is_inclusive(self):
        assert distance_to_score("CRIT-011", 0.5) == 5.0

    def test_airport_uses_its_own_wider_bands_not_the_flat_formula(self):
        # This is the exact discrepancy this phase fixed: 15km should NOT be
        # scored "1" (which a flat <0.5/1/2/4km formula would give it) — the
        # airport criterion's own text says <20km=4.
        assert distance_to_score("CRIT-013", 15.0) == 4.0

    def test_airport_far_still_scores_something_reasonable(self):
        assert distance_to_score("CRIT-013", 45.0) == 2.0

    def test_unknown_criterion_defaults_to_one(self):
        assert distance_to_score("CRIT-999", 0.1) == 1.0

    def test_each_seeded_location_criterion_has_bands(self):
        # CRIT-019 (Bus Connectivity) is deliberately excluded — it's
        # scale_1_5, not a distance-based criterion.
        expected = {f"CRIT-{i:03d}" for i in (11, 12, 13, 14, 15, 16, 17, 18, 20)}
        from fde_agent.agent.propguru_geo import _CRITERION_DISTANCE_BANDS

        assert set(_CRITERION_DISTANCE_BANDS.keys()) == expected


class TestGeocodeWithFallback:
    """Design doc §39 — mocks geocode_address to verify the cascade tries
    progressively coarser candidates in the right order and stops at the
    first success, without ever hitting Nominatim itself."""

    @pytest.mark.asyncio
    async def test_society_level_success_stops_immediately(self):
        with patch(
            "fde_agent.agent.propguru_geo.geocode_address", new=AsyncMock(return_value=(1.0, 2.0))
        ) as mock_geocode:
            coords, precision = await geocode_with_fallback("Some Society", "MM", "Loc", "City")
        assert coords == (1.0, 2.0)
        assert precision == "society"
        mock_geocode.assert_awaited_once()  # never tried a coarser candidate

    @pytest.mark.asyncio
    async def test_falls_back_to_city_when_everything_else_fails(self):
        # Nothing succeeds until the last (city-level) candidate.
        results = [None, None, None, None, None, (28.0, 77.0)]
        with patch(
            "fde_agent.agent.propguru_geo.geocode_address", new=AsyncMock(side_effect=results)
        ):
            coords, precision = await geocode_with_fallback("Society", "MM", "Locality", "City")
        assert coords == (28.0, 77.0)
        assert precision == "city"

    @pytest.mark.asyncio
    async def test_all_candidates_fail_returns_none(self):
        with patch(
            "fde_agent.agent.propguru_geo.geocode_address", new=AsyncMock(return_value=None)
        ):
            coords, precision = await geocode_with_fallback("Society", "MM", "Locality", "City")
        assert coords is None
        assert precision is None

    @pytest.mark.asyncio
    async def test_skips_empty_fields_no_crash(self):
        # Only city_name provided — should go straight to the one city candidate.
        with patch(
            "fde_agent.agent.propguru_geo.geocode_address", new=AsyncMock(return_value=(9.0, 9.0))
        ) as mock_geocode:
            coords, precision = await geocode_with_fallback(None, None, None, "Greater Noida")
        assert coords == (9.0, 9.0)
        assert precision == "city"
        assert mock_geocode.await_args.args[0] == "Greater Noida, India"

    @pytest.mark.asyncio
    async def test_no_fields_at_all_returns_none_without_calling_geocode(self):
        with patch(
            "fde_agent.agent.propguru_geo.geocode_address", new=AsyncMock(return_value=(1.0, 1.0))
        ) as mock_geocode:
            coords, precision = await geocode_with_fallback(None, None, None, None)
        assert coords is None
        assert precision is None
        mock_geocode.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_micro_market_tried_before_locality(self):
        # society_name absent, micro_market present — micro_market-level
        # candidates should be attempted before the plain locality candidate.
        calls: list[str] = []

        async def fake_geocode(query: str):
            calls.append(query)
            return (5.0, 5.0) if "MM" in query and "Loc" not in query else None

        with patch("fde_agent.agent.propguru_geo.geocode_address", new=fake_geocode):
            coords, precision = await geocode_with_fallback(None, "MM", "Loc", "City")
        assert coords == (5.0, 5.0)
        assert precision == "micro_market"
        # The successful candidate was tried before any locality-only candidate.
        assert calls.index("MM, City, India") < len(calls)


class _FakeMapplsResponse:
    def __init__(self, status_code: int, body: dict):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


class _FakeMapplsClient:
    """Stands in for httpx.AsyncClient — returns a fixed canned response,
    never touches the network."""

    def __init__(self, response: _FakeMapplsResponse):
        self._response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, *args, **kwargs):
        return self._response


class TestMapplsNearbySearch:
    """Design doc §41.6 — the response shape below is a real, captured
    Mappls response (verified live 2026-08-01 against a real account, not
    guessed), trimmed to the fields the parser actually reads. Mocks
    _get_mappls_token + httpx.AsyncClient so these never touch the network."""

    _REAL_RESPONSE = {
        "suggestedLocations": [
            {
                "distance": 299,
                "eLoc": "F2DWCK",
                "placeAddress": "Embark Plaza, Gaur City 1, Sector 4, Greater Noida West, Uttar Pradesh, 201318",
                "placeName": "AB Laser Eye Centre A Super Speciality Eye Hospital",
                "orderIndex": 1,
                "type": "POI",
            },
            {
                "distance": 440,
                "eLoc": "H109PA",
                "placeAddress": "Galaxy Diamond Plaza, Haibatpur, Sector 4, Greater Noida West, Uttar Pradesh, 201318",
                "placeName": "Vedanta Netralya Eye Hospital",
                "orderIndex": 2,
                "type": "POI",
            },
        ]
    }

    @pytest.mark.asyncio
    async def test_parses_real_verified_response_shape(self):
        fake_client = _FakeMapplsClient(_FakeMapplsResponse(200, self._REAL_RESPONSE))
        with (
            patch(
                "fde_agent.agent.propguru_geo._get_mappls_token",
                new=AsyncMock(return_value="fake-token"),
            ),
            patch("fde_agent.agent.propguru_geo.httpx.AsyncClient", return_value=fake_client),
        ):
            result = await _mappls_nearby_search("CRIT-015", 28.6054205, 77.4274445)
        # distance is metres in the real API (confirmed live) — must convert to km.
        # source_url/source_title added by the proximity-accuracy fix — Mappls
        # has no per-result lat/lon, so the evidence link is a name search.
        assert result == {
            "distance_km": 0.3,
            "name": "AB Laser Eye Centre A Super Speciality Eye Hospital",
            "source_url": "https://www.google.com/maps/search/AB%20Laser%20Eye%20Centre%20A%20Super%20Speciality%20Eye%20Hospital",
            "source_title": "AB Laser Eye Centre A Super Speciality Eye Hospital (Mappls)",
        }

    @pytest.mark.asyncio
    async def test_excluded_result_is_skipped_in_favor_of_next_candidate(self):
        # Proximity-accuracy fix — the exact live-confirmed bug: an "Airport"
        # keyword match returning a military airbase ("Palam AFS") instead of
        # a real commercial airport. Two candidates here, the closer one is
        # a military base and must be rejected in favor of the farther,
        # genuinely commercial one.
        body = {
            "suggestedLocations": [
                {"distance": 5000, "placeName": "Palam Air Force Station"},
                {"distance": 22000, "placeName": "Indira Gandhi International Airport"},
            ]
        }
        fake_client = _FakeMapplsClient(_FakeMapplsResponse(200, body))
        with (
            patch(
                "fde_agent.agent.propguru_geo._get_mappls_token",
                new=AsyncMock(return_value="fake-token"),
            ),
            patch("fde_agent.agent.propguru_geo.httpx.AsyncClient", return_value=fake_client),
        ):
            result = await _mappls_nearby_search("CRIT-013", 28.47, 76.97)
        assert result["name"] == "Indira Gandhi International Airport"
        assert result["distance_km"] == 22.0

    @pytest.mark.asyncio
    async def test_all_candidates_excluded_returns_none(self):
        body = {"suggestedLocations": [{"distance": 5000, "placeName": "Local Flying Club"}]}
        fake_client = _FakeMapplsClient(_FakeMapplsResponse(200, body))
        with (
            patch(
                "fde_agent.agent.propguru_geo._get_mappls_token",
                new=AsyncMock(return_value="fake-token"),
            ),
            patch("fde_agent.agent.propguru_geo.httpx.AsyncClient", return_value=fake_client),
        ):
            result = await _mappls_nearby_search("CRIT-013", 28.47, 76.97)
        assert result is None

    @pytest.mark.asyncio
    async def test_picks_closest_result_not_first_in_list(self):
        body = {
            "suggestedLocations": [
                {"distance": 900, "placeName": "Far Place"},
                {"distance": 200, "placeName": "Close Place"},
            ]
        }
        fake_client = _FakeMapplsClient(_FakeMapplsResponse(200, body))
        with (
            patch(
                "fde_agent.agent.propguru_geo._get_mappls_token",
                new=AsyncMock(return_value="fake-token"),
            ),
            patch("fde_agent.agent.propguru_geo.httpx.AsyncClient", return_value=fake_client),
        ):
            result = await _mappls_nearby_search("CRIT-015", 28.6, 77.4)
        assert result["name"] == "Close Place"
        assert result["distance_km"] == 0.2

    @pytest.mark.asyncio
    async def test_not_configured_returns_none_without_network_call(self):
        with patch(
            "fde_agent.agent.propguru_geo._get_mappls_token", new=AsyncMock(return_value=None)
        ):
            result = await _mappls_nearby_search("CRIT-015", 28.6, 77.4)
        assert result is None

    @pytest.mark.asyncio
    async def test_unknown_criterion_returns_none_without_calling_token(self):
        mock_token = AsyncMock()
        with patch("fde_agent.agent.propguru_geo._get_mappls_token", new=mock_token):
            result = await _mappls_nearby_search("CRIT-999", 28.6, 77.4)
        assert result is None
        mock_token.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_empty_results_list_returns_none(self):
        body = {"suggestedLocations": []}
        fake_client = _FakeMapplsClient(_FakeMapplsResponse(200, body))
        with (
            patch(
                "fde_agent.agent.propguru_geo._get_mappls_token",
                new=AsyncMock(return_value="fake-token"),
            ),
            patch("fde_agent.agent.propguru_geo.httpx.AsyncClient", return_value=fake_client),
        ):
            result = await _mappls_nearby_search("CRIT-015", 28.6, 77.4)
        assert result is None

    @pytest.mark.asyncio
    async def test_missing_distance_field_skipped_not_crashed(self):
        body = {"suggestedLocations": [{"placeName": "No Distance Field"}]}
        fake_client = _FakeMapplsClient(_FakeMapplsResponse(200, body))
        with (
            patch(
                "fde_agent.agent.propguru_geo._get_mappls_token",
                new=AsyncMock(return_value="fake-token"),
            ),
            patch("fde_agent.agent.propguru_geo.httpx.AsyncClient", return_value=fake_client),
        ):
            result = await _mappls_nearby_search("CRIT-015", 28.6, 77.4)
        assert result is None

    @pytest.mark.asyncio
    async def test_non_200_status_returns_none(self):
        fake_client = _FakeMapplsClient(_FakeMapplsResponse(401, {"error": "invalid_token"}))
        with (
            patch(
                "fde_agent.agent.propguru_geo._get_mappls_token",
                new=AsyncMock(return_value="fake-token"),
            ),
            patch("fde_agent.agent.propguru_geo.httpx.AsyncClient", return_value=fake_client),
        ):
            result = await _mappls_nearby_search("CRIT-015", 28.6, 77.4)
        assert result is None


class TestPoiNameExcluded:
    def test_military_airport_names_excluded(self):
        for name in (
            "Palam Air Force Station",
            "Hindon AFS",
            "Some Airbase",
            "Local Flying Club",
            "City Heliport",
        ):
            assert _poi_name_excluded("CRIT-013", name) is True

    def test_real_commercial_airport_not_excluded(self):
        assert _poi_name_excluded("CRIT-013", "Indira Gandhi International Airport") is False
        assert _poi_name_excluded("CRIT-013", "Kalaburagi Airport") is False

    def test_hospital_false_positives_excluded(self):
        for name in ("City Veterinary Clinic", "ABC Pharmacy", "XYZ Diagnostic Centre"):
            assert _poi_name_excluded("CRIT-015", name) is True

    def test_real_hospital_not_excluded(self):
        assert _poi_name_excluded("CRIT-015", "Fortis Hospital") is False

    def test_criterion_with_no_patterns_never_excludes(self):
        assert _poi_name_excluded("CRIT-016", "Anything At All") is False

    def test_empty_name_not_excluded(self):
        assert _poi_name_excluded("CRIT-013", "") is False


class TestTagFilterTiers:
    def test_airport_has_two_tiers_iata_first(self):
        tiers = _tag_filter_tiers("CRIT-013")
        assert len(tiers) == 2
        assert "iata" in tiers[0][0]
        assert "iata" not in tiers[1][0]

    def test_criterion_without_tiers_falls_back_to_single_tier(self):
        tiers = _tag_filter_tiers("CRIT-015")
        assert len(tiers) == 1
        assert tiers[0] == ['node["amenity"="hospital"]', 'way["amenity"="hospital"]']

    def test_unknown_criterion_returns_empty(self):
        assert _tag_filter_tiers("CRIT-999") == []


class _FakeGooglePlacesResponse:
    def __init__(self, status_code: int, body: dict):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


class _FakeGooglePlacesClient:
    def __init__(self, response):
        self._response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, *args, **kwargs):
        return self._response


class TestGooglePlacesSearch:
    @pytest.mark.asyncio
    async def test_not_configured_returns_none_without_network_call(self):
        with patch("fde_agent.agent.propguru_geo.settings") as mock_settings:
            mock_settings.google_maps_api_key = ""
            result = await _google_places_search("CRIT-013", 28.47, 76.97)
        assert result is None

    @pytest.mark.asyncio
    async def test_unmapped_criterion_returns_none_without_network_call(self):
        with patch("fde_agent.agent.propguru_geo.settings") as mock_settings:
            mock_settings.google_maps_api_key = "fake-key"
            result = await _google_places_search("CRIT-012", 28.47, 76.97)
        assert result is None

    @pytest.mark.asyncio
    async def test_picks_closest_non_excluded_place(self):
        body = {
            "places": [
                {
                    "displayName": {"text": "Palam Air Force Station"},
                    "location": {"latitude": 28.50, "longitude": 76.99},
                    "types": ["airport"],
                    "primaryType": "airport",
                },
                {
                    "displayName": {"text": "Indira Gandhi International Airport"},
                    "location": {"latitude": 28.5665, "longitude": 77.1031},
                    "types": ["airport", "international_airport"],
                    "primaryType": "international_airport",
                },
            ]
        }
        fake_client = _FakeGooglePlacesClient(_FakeGooglePlacesResponse(200, body))
        with (
            patch("fde_agent.agent.propguru_geo.settings") as mock_settings,
            patch("fde_agent.agent.propguru_geo.httpx.AsyncClient", return_value=fake_client),
        ):
            mock_settings.google_maps_api_key = "fake-key"
            result = await _google_places_search("CRIT-013", 28.4754872, 76.9711747)
        assert result is not None
        assert result["name"] == "Indira Gandhi International Airport"
        assert "google.com/maps" in result["source_url"]
        assert "Google Places" in result["source_title"]

    @pytest.mark.asyncio
    async def test_loosely_tagged_non_airport_place_rejected_by_primary_type(self):
        # The exact live-confirmed bug: Google's `includedTypes: ["airport"]`
        # request filter is loose — it also returned a HOTEL and a
        # CORPORATE_OFFICE complex near IGI Airport, both merely carrying
        # "airport" as a secondary `types` entry. Only a place whose
        # `primaryType` genuinely is airport/international_airport may win,
        # regardless of how close it is or what else is in `types`.
        body = {
            "places": [
                {
                    "displayName": {"text": "Hotel Kian by JMD Group"},
                    "location": {"latitude": 28.545527, "longitude": 77.1229474},
                    "types": ["hotel", "international_airport", "airport", "lodging"],
                    "primaryType": "hotel",
                },
                {
                    "displayName": {"text": "GMR Aerocity"},
                    "location": {"latitude": 28.5528251, "longitude": 77.122559},
                    "types": ["corporate_office", "shopping_mall", "airport", "hotel"],
                    "primaryType": "corporate_office",
                },
                {
                    "displayName": {"text": "GENERAL AVIATION TERMINAL, IGI AIRPORT NEW DELHI"},
                    "location": {"latitude": 28.5501462, "longitude": 77.098702},
                    "types": ["airport", "transportation_service"],
                    "primaryType": "airport",
                },
            ]
        }
        fake_client = _FakeGooglePlacesClient(_FakeGooglePlacesResponse(200, body))
        with (
            patch("fde_agent.agent.propguru_geo.settings") as mock_settings,
            patch("fde_agent.agent.propguru_geo.httpx.AsyncClient", return_value=fake_client),
        ):
            mock_settings.google_maps_api_key = "fake-key"
            result = await _google_places_search("CRIT-013", 28.3946134, 77.095342)
        assert result is not None
        assert result["name"] == "GENERAL AVIATION TERMINAL, IGI AIRPORT NEW DELHI"

    @pytest.mark.asyncio
    async def test_place_missing_primary_type_rejected(self):
        body = {
            "places": [
                {
                    "displayName": {"text": "Some Place"},
                    "location": {"latitude": 28.50, "longitude": 76.99},
                    "types": ["airport"],
                    # no primaryType field at all
                },
            ]
        }
        fake_client = _FakeGooglePlacesClient(_FakeGooglePlacesResponse(200, body))
        with (
            patch("fde_agent.agent.propguru_geo.settings") as mock_settings,
            patch("fde_agent.agent.propguru_geo.httpx.AsyncClient", return_value=fake_client),
        ):
            mock_settings.google_maps_api_key = "fake-key"
            result = await _google_places_search("CRIT-013", 28.47, 76.97)
        assert result is None

    @pytest.mark.asyncio
    async def test_non_200_response_returns_none(self):
        fake_client = _FakeGooglePlacesClient(_FakeGooglePlacesResponse(403, {"error": "blocked"}))
        with (
            patch("fde_agent.agent.propguru_geo.settings") as mock_settings,
            patch("fde_agent.agent.propguru_geo.httpx.AsyncClient", return_value=fake_client),
        ):
            mock_settings.google_maps_api_key = "fake-key"
            result = await _google_places_search("CRIT-013", 28.47, 76.97)
        assert result is None

    @pytest.mark.asyncio
    async def test_empty_places_list_returns_none(self):
        fake_client = _FakeGooglePlacesClient(_FakeGooglePlacesResponse(200, {"places": []}))
        with (
            patch("fde_agent.agent.propguru_geo.settings") as mock_settings,
            patch("fde_agent.agent.propguru_geo.httpx.AsyncClient", return_value=fake_client),
        ):
            mock_settings.google_maps_api_key = "fake-key"
            result = await _google_places_search("CRIT-013", 28.47, 76.97)
        assert result is None


class TestFindNearestPoiProviderOrder:
    """Proximity-accuracy fix — Google is tried first, then Overpass, then
    Mappls last (reversed from the old Mappls-first order). Each stage
    mocked independently to verify the ordering/short-circuit logic itself,
    not any one provider's real behavior (covered by their own test classes
    above)."""

    @pytest.mark.asyncio
    async def test_google_result_short_circuits_overpass_and_mappls(self):
        with (
            patch(
                "fde_agent.agent.propguru_geo._google_places_search",
                new=AsyncMock(return_value={"distance_km": 1.0, "name": "Google Match"}),
            ),
            patch(
                "fde_agent.agent.propguru_geo._overpass_nearest_poi", new=AsyncMock()
            ) as mock_overpass,
            patch(
                "fde_agent.agent.propguru_geo._mappls_nearby_search", new=AsyncMock()
            ) as mock_mappls,
        ):
            result = await find_nearest_poi("CRIT-013", 28.47, 76.97)
        assert result["name"] == "Google Match"
        mock_overpass.assert_not_called()
        mock_mappls.assert_not_called()

    @pytest.mark.asyncio
    async def test_overpass_tried_before_mappls_when_google_empty(self):
        with (
            patch(
                "fde_agent.agent.propguru_geo._google_places_search",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "fde_agent.agent.propguru_geo._overpass_nearest_poi",
                new=AsyncMock(return_value={"distance_km": 2.0, "name": "Overpass Match"}),
            ),
            patch(
                "fde_agent.agent.propguru_geo._mappls_nearby_search", new=AsyncMock()
            ) as mock_mappls,
        ):
            result = await find_nearest_poi("CRIT-013", 28.47, 76.97)
        assert result["name"] == "Overpass Match"
        mock_mappls.assert_not_called()

    @pytest.mark.asyncio
    async def test_mappls_used_only_when_google_and_overpass_both_empty(self):
        with (
            patch(
                "fde_agent.agent.propguru_geo._google_places_search",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "fde_agent.agent.propguru_geo._overpass_nearest_poi",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "fde_agent.agent.propguru_geo._mappls_nearby_search",
                new=AsyncMock(return_value={"distance_km": 3.0, "name": "Mappls Match"}),
            ),
        ):
            result = await find_nearest_poi("CRIT-013", 28.47, 76.97)
        assert result["name"] == "Mappls Match"


class TestMapsLinks:
    """Verify-the-geolocation fix — a user reported a distance that looked
    wrong even though the destination and the distance math were both
    independently confirmed correct; nothing let them check whether the
    ORIGIN (the property's own geocoded point) was actually right."""

    def test_pin_link_contains_coordinates(self):
        link = maps_pin_link(28.4754872, 76.9711747)
        assert link.startswith("https://www.google.com/maps/search/")
        assert "28.4754872,76.9711747" in link

    def test_directions_link_contains_both_points(self):
        link = maps_directions_link(28.4754872, 76.9711747, 28.5554066, 77.0971222)
        assert link.startswith("https://www.google.com/maps/dir/")
        assert "origin=28.4754872,76.9711747" in link
        assert "destination=28.5554066,77.0971222" in link


class TestScoreLocationCriteriaEvidenceLinks:
    """score_location_criteria itself has both the property's origin
    (its own lat/lon params) and, when Google/Overpass answered, the POI's
    real destination coordinates — verifies it correctly builds a combined
    directions link in that case, and falls back to whatever find_nearest_poi
    already returned when the destination has no real coordinates (Mappls)."""

    @pytest.mark.asyncio
    async def test_directions_link_used_when_destination_coords_known(self):
        with patch(
            "fde_agent.agent.propguru_geo.find_nearest_poi",
            new=AsyncMock(
                return_value={
                    "distance_km": 15.18,
                    "name": "Indira Gandhi International Airport",
                    "lat": 28.5554066,
                    "lon": 77.0971222,
                    "source_url": "https://www.google.com/maps/search/?api=1&query=28.5554066,77.0971222",
                    "source_title": "Indira Gandhi International Airport (OpenStreetMap)",
                }
            ),
        ):
            results = await score_location_criteria(28.4754872, 76.9711747)
        # Every _POI_TAG_FILTERS criterion gets the same mocked result here —
        # just check one representative entry's evidence link shape.
        entry = results["CRIT-013"]
        assert entry["source_url"].startswith("https://www.google.com/maps/dir/")
        assert "origin=28.4754872,76.9711747" in entry["source_url"]
        assert "destination=28.5554066,77.0971222" in entry["source_url"]

    @pytest.mark.asyncio
    async def test_falls_back_to_poi_link_when_destination_coords_unknown(self):
        # Mappls-sourced result — no lat/lon at all, only a name-search link.
        with patch(
            "fde_agent.agent.propguru_geo.find_nearest_poi",
            new=AsyncMock(
                return_value={
                    "distance_km": 0.3,
                    "name": "Some Clinic",
                    "source_url": "https://www.google.com/maps/search/Some%20Clinic",
                    "source_title": "Some Clinic (Mappls)",
                }
            ),
        ):
            results = await score_location_criteria(28.4754872, 76.9711747)
        entry = results["CRIT-013"]
        assert entry["source_url"] == "https://www.google.com/maps/search/Some%20Clinic"


class TestQueryDistinguishingTokens:
    def test_extracts_digit_containing_tokens_only(self):
        tokens = _query_distinguishing_tokens("Sector 63A, Gurugram, India")
        assert tokens == {"63a"}

    def test_pincode_is_a_distinguishing_token(self):
        tokens = _query_distinguishing_tokens("122102, Gurugram, India")
        assert tokens == {"122102"}

    def test_no_digits_returns_empty_set(self):
        assert _query_distinguishing_tokens("Gurugram, India") == set()

    def test_multiple_distinguishing_tokens_in_first_segment(self):
        tokens = _query_distinguishing_tokens("Amoda 2 Sector 63A, Gurugram, India")
        assert tokens == {"2", "63a"}

    def test_only_first_segment_is_considered(self):
        # A pincode or sector number sitting in a LATER comma-segment must
        # not be required to match — geocode_with_fallback's candidates put
        # only the single most-specific field first (society_name, or
        # falling back to micro_market/locality/city); requiring every
        # digit-token from the WHOLE compound query previously caused a
        # correct, terser Google result to be wrongly rejected for not
        # restating a locality/pincode it never needed to repeat.
        tokens = _query_distinguishing_tokens("Sector 63A, 122102, India")
        assert tokens == {"63a"}


class TestGeocodeResultPlausible:
    """The real, live-confirmed bug this guards against: Nominatim returned
    'Sector 24, Gurgaon, Gurugram, Haryana, 122010, India' as the top
    (arbitrarily tied) result for a query naming 'Sector 63A' — a real,
    different sector, not a fuzzy near-match."""

    def test_wrong_sector_number_rejected(self):
        assert (
            _geocode_result_plausible(
                "Sector 63A, Gurugram, India",
                "Sector 24, Gurgaon, Gurugram, Haryana, 122010, India",
            )
            is False
        )

    def test_matching_sector_number_accepted(self):
        assert (
            _geocode_result_plausible(
                "Sector 63A, Gurugram, India",
                "Sector 63A, Gurgaon, Gurugram, Haryana, India",
            )
            is True
        )

    def test_query_with_no_distinguishing_tokens_always_passes(self):
        assert _geocode_result_plausible("Gurugram, India", "Anything At All, India") is True

    def test_case_insensitive_match(self):
        assert (
            _geocode_result_plausible("Sector 63a, Gurugram", "SECTOR 63A, GURGAON, INDIA") is True
        )

    def test_pincode_mismatch_rejected(self):
        assert (
            _geocode_result_plausible("122102, Gurugram, India", "122010, Sohna, Gurugram, India")
            is False
        )


class _FakeGoogleGeocodeResponse:
    def __init__(self, status_code: int, body: dict):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


class _FakeGoogleGeocodeClient:
    def __init__(self, response):
        self._response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, *args, **kwargs):
        return self._response


class TestGoogleGeocode:
    @pytest.mark.asyncio
    async def test_not_configured_returns_empty_without_network_call(self):
        with patch("fde_agent.agent.propguru_geo.settings") as mock_settings:
            mock_settings.google_maps_api_key = ""
            result = await _google_geocode("Sector 63A, Gurugram, India")
        assert result == []

    @pytest.mark.asyncio
    async def test_successful_response_parsed(self):
        body = {
            "status": "OK",
            "results": [
                {
                    "formatted_address": "Sector 63A, Gurugram, Haryana, India",
                    "geometry": {
                        "location": {"lat": 28.41, "lng": 77.06},
                        "location_type": "ROOFTOP",
                    },
                }
            ],
        }
        fake_client = _FakeGoogleGeocodeClient(_FakeGoogleGeocodeResponse(200, body))
        with (
            patch("fde_agent.agent.propguru_geo.settings") as mock_settings,
            patch("fde_agent.agent.propguru_geo.httpx.AsyncClient", return_value=fake_client),
        ):
            mock_settings.google_maps_api_key = "fake-key"
            result = await _google_geocode("Sector 63A, Gurugram, India")
        assert result == [(28.41, 77.06, "Sector 63A, Gurugram, Haryana, India", "ROOFTOP")]

    @pytest.mark.asyncio
    async def test_multiple_results_all_returned_not_just_first(self):
        # The exact live-confirmed bug: Google's own top result was a
        # generic road-level match, the genuinely correct ROOFTOP result was
        # second — this function must surface ALL candidates for the caller
        # to choose from, not just index [0].
        body = {
            "status": "OK",
            "results": [
                {
                    "formatted_address": "Golf Course Extension, Sector-63A, Gurugram, Haryana 122098, India",
                    "geometry": {
                        "location": {"lat": 28.3930937, "lng": 77.0868189},
                        "location_type": "GEOMETRIC_CENTER",
                    },
                },
                {
                    "formatted_address": "Birla Navya Amoda 2, Gurugram, Haryana 122098, India",
                    "geometry": {
                        "location": {"lat": 28.3946134, "lng": 77.095342},
                        "location_type": "ROOFTOP",
                    },
                },
            ],
        }
        fake_client = _FakeGoogleGeocodeClient(_FakeGoogleGeocodeResponse(200, body))
        with (
            patch("fde_agent.agent.propguru_geo.settings") as mock_settings,
            patch("fde_agent.agent.propguru_geo.httpx.AsyncClient", return_value=fake_client),
        ):
            mock_settings.google_maps_api_key = "fake-key"
            result = await _google_geocode("Birla Navya Amoda 2, Sector 63A, Gurugram, India")
        assert len(result) == 2
        assert result[0][3] == "GEOMETRIC_CENTER"
        assert result[1][3] == "ROOFTOP"

    @pytest.mark.asyncio
    async def test_zero_results_status_returns_empty(self):
        body = {"status": "ZERO_RESULTS", "results": []}
        fake_client = _FakeGoogleGeocodeClient(_FakeGoogleGeocodeResponse(200, body))
        with (
            patch("fde_agent.agent.propguru_geo.settings") as mock_settings,
            patch("fde_agent.agent.propguru_geo.httpx.AsyncClient", return_value=fake_client),
        ):
            mock_settings.google_maps_api_key = "fake-key"
            result = await _google_geocode("nonsense query")
        assert result == []

    @pytest.mark.asyncio
    async def test_request_denied_status_returns_empty(self):
        # The real, live-confirmed state of an unauthorized key — a valid
        # key, reaches Google, but not authorized for this API.
        body = {"status": "REQUEST_DENIED", "results": []}
        fake_client = _FakeGoogleGeocodeClient(_FakeGoogleGeocodeResponse(200, body))
        with (
            patch("fde_agent.agent.propguru_geo.settings") as mock_settings,
            patch("fde_agent.agent.propguru_geo.httpx.AsyncClient", return_value=fake_client),
        ):
            mock_settings.google_maps_api_key = "fake-key"
            result = await _google_geocode("Sector 63A, Gurugram, India")
        assert result == []

    @pytest.mark.asyncio
    async def test_non_200_response_returns_empty(self):
        fake_client = _FakeGoogleGeocodeClient(_FakeGoogleGeocodeResponse(403, {}))
        with (
            patch("fde_agent.agent.propguru_geo.settings") as mock_settings,
            patch("fde_agent.agent.propguru_geo.httpx.AsyncClient", return_value=fake_client),
        ):
            mock_settings.google_maps_api_key = "fake-key"
            result = await _google_geocode("Sector 63A, Gurugram, India")
        assert result == []


class TestGeocodeAddressProviderOrderAndValidation:
    """geocode_address tries Google first (if configured), then Nominatim —
    both validated via _geocode_result_plausible before being trusted."""

    @pytest.mark.asyncio
    async def test_plausible_google_result_short_circuits_nominatim(self):
        with (
            patch(
                "fde_agent.agent.propguru_geo._google_geocode",
                new=AsyncMock(
                    return_value=[(28.41, 77.06, "Sector 63A, Gurgaon, India", "ROOFTOP")]
                ),
            ),
            patch("fde_agent.agent.propguru_geo.httpx.AsyncClient") as mock_client_cls,
        ):
            result = await geocode_address("Sector 63A, Gurugram, India")
        assert result == (28.41, 77.06)
        mock_client_cls.assert_not_called()  # never fell through to Nominatim

    @pytest.mark.asyncio
    async def test_implausible_google_result_falls_through_to_nominatim(self):
        nominatim_body = [
            {"display_name": "Sector 63A, Gurgaon, Gurugram, Haryana, India", "lat": "28.41", "lon": "77.06"}
        ]
        fake_client = _FakeMapplsClient(_FakeMapplsResponse(200, nominatim_body))
        with (
            patch(
                "fde_agent.agent.propguru_geo._google_geocode",
                # Google's own top result names a DIFFERENT sector — must be rejected.
                new=AsyncMock(
                    return_value=[(28.49, 77.10, "Sector 24, Gurgaon, India", "GEOMETRIC_CENTER")]
                ),
            ),
            patch("fde_agent.agent.propguru_geo.httpx.AsyncClient", return_value=fake_client),
        ):
            result = await geocode_address("Sector 63A, Gurugram, India")
        assert result == (28.41, 77.06)

    @pytest.mark.asyncio
    async def test_google_picks_best_precision_among_plausible_candidates_not_first_listed(self):
        # The exact live-confirmed bug this whole class of test guards
        # against: Google's own result ORDER put a coarser, GEOMETRIC_CENTER
        # match first and the correct ROOFTOP match second — both plausible
        # (this test simulates both passing the token check), but the
        # ROOFTOP one must win regardless of list position.
        with (
            patch(
                "fde_agent.agent.propguru_geo._google_geocode",
                new=AsyncMock(
                    return_value=[
                        (28.3930937, 77.0868189, "Amoda 2 area, Gurugram, India", "GEOMETRIC_CENTER"),
                        (28.3946134, 77.0953420, "Amoda 2, Gurugram, India", "ROOFTOP"),
                    ]
                ),
            ),
        ):
            result = await geocode_address("Amoda 2, Sector 63A, Gurugram, India")
        assert result == (28.3946134, 77.0953420)

    @pytest.mark.asyncio
    async def test_nominatim_skips_implausible_candidates_for_a_later_plausible_one(self):
        # The exact live-confirmed shape: several tied, wrong-sector results
        # before (or without) a genuinely matching one — must not just take
        # index [0] blindly.
        nominatim_body = [
            {"display_name": "Sector 37, Gurgaon, Gurugram, Haryana, India", "lat": "1.0", "lon": "1.0"},
            {"display_name": "Sector 24, Gurgaon, Gurugram, Haryana, India", "lat": "2.0", "lon": "2.0"},
            {"display_name": "Sector 63A, Gurgaon, Gurugram, Haryana, India", "lat": "28.41", "lon": "77.06"},
        ]
        fake_client = _FakeMapplsClient(_FakeMapplsResponse(200, nominatim_body))
        with (
            patch(
                "fde_agent.agent.propguru_geo._google_geocode", new=AsyncMock(return_value=[])
            ),
            patch("fde_agent.agent.propguru_geo.httpx.AsyncClient", return_value=fake_client),
        ):
            result = await geocode_address("Sector 63A, Gurugram, India")
        assert result == (28.41, 77.06)

    @pytest.mark.asyncio
    async def test_no_plausible_candidate_anywhere_returns_none(self):
        # The exact live-confirmed failure case: NONE of Nominatim's returned
        # sectors actually match "63A" — correctly returns None (excluded,
        # honest) rather than accepting a wrong sector as if it were right.
        nominatim_body = [
            {"display_name": "Sector 37, Gurgaon, Gurugram, Haryana, India", "lat": "1.0", "lon": "1.0"},
            {"display_name": "Sector 24, Gurgaon, Gurugram, Haryana, India", "lat": "2.0", "lon": "2.0"},
        ]
        fake_client = _FakeMapplsClient(_FakeMapplsResponse(200, nominatim_body))
        with (
            patch(
                "fde_agent.agent.propguru_geo._google_geocode", new=AsyncMock(return_value=[])
            ),
            patch("fde_agent.agent.propguru_geo.httpx.AsyncClient", return_value=fake_client),
        ):
            result = await geocode_address("Sector 63A, Gurugram, India")
        assert result is None
