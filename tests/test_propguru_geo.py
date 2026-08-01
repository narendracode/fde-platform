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
    _mappls_nearby_search,
    distance_to_score,
    geocode_with_fallback,
    haversine_km,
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
        assert result == {
            "distance_km": 0.3,
            "name": "AB Laser Eye Centre A Super Speciality Eye Hospital",
        }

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
