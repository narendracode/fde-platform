"""Unit tests for Propguru geocoding/distance-scoring pure functions
(Phase 8 — no network calls).

haversine_km and distance_to_score are pure — these tests never hit Nominatim
or Overpass. Live network verification was done separately (see design doc
§11 Phase 8 implementation notes), not as part of this suite, since network
calls to third-party services would make CI flaky.
Run with: uv run pytest tests/test_propguru_geo.py -v
"""
from __future__ import annotations

from fde_agent.agent.propguru_geo import distance_to_score, haversine_km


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
