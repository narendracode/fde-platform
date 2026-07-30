"""Unit tests for Propguru seed-sample selection and market-comp derivation
(Phase 4 — no DB, no network).

_select_seed_sample and _market_comps_for_sample are pure functions (see
simulation.py) — these tests construct plain PropguruInventoryReference
instances directly. Run with: uv run pytest tests/test_propguru_simulation.py -v
"""
from __future__ import annotations

from fde_agent.api.routes.propguru.simulation import (
    SEED_PER_CITY_CAP,
    SEED_SAMPLE_SIZE,
    _market_comps_for_sample,
    _select_seed_sample,
)
from fde_agent.db.models import PropguruInventoryReference


def _ref(inventory_id: str, **overrides) -> PropguruInventoryReference:
    defaults = dict(
        inventory_id=inventory_id,
        is_canonical=True,
        initial_customer_asking_price=8_500_000.0,
        valuation_blocked_reason=None,
        city_name="Bengaluru",
        locality_name="Whitefield",
        society_age_years=5,
    )
    defaults.update(overrides)
    return PropguruInventoryReference(**defaults)


class TestSelectSeedSample:
    def test_excludes_non_canonical(self):
        refs = [_ref("INV-1", is_canonical=False), _ref("INV-2", is_canonical=True)]
        sample = _select_seed_sample(refs)
        assert [r.inventory_id for r in sample] == ["INV-2"]

    def test_excludes_missing_price(self):
        refs = [_ref("INV-1", initial_customer_asking_price=None), _ref("INV-2")]
        sample = _select_seed_sample(refs)
        assert [r.inventory_id for r in sample] == ["INV-2"]

    def test_excludes_valuation_blocked(self):
        refs = [_ref("INV-1", valuation_blocked_reason="legal hold"), _ref("INV-2")]
        sample = _select_seed_sample(refs)
        assert [r.inventory_id for r in sample] == ["INV-2"]

    def test_caps_per_city(self):
        refs = [_ref(f"INV-{i}", city_name="Mumbai", initial_customer_asking_price=float(i)) for i in range(10)]
        sample = _select_seed_sample(refs)
        assert len(sample) <= SEED_PER_CITY_CAP

    def test_spans_multiple_cities(self):
        refs = []
        for city in ("Mumbai", "Bengaluru", "Pune", "Gurgaon"):
            refs.extend(_ref(f"INV-{city}-{i}", city_name=city) for i in range(3))
        sample = _select_seed_sample(refs)
        cities_in_sample = {r.city_name for r in sample}
        assert len(cities_in_sample) > 1

    def test_never_exceeds_total_cap(self):
        refs = []
        for city_idx in range(10):
            refs.extend(
                _ref(f"INV-{city_idx}-{i}", city_name=f"City{city_idx}", initial_customer_asking_price=float(i))
                for i in range(5)
            )
        sample = _select_seed_sample(refs)
        assert len(sample) <= SEED_SAMPLE_SIZE

    def test_missing_city_bucketed_as_unknown_not_dropped(self):
        refs = [_ref("INV-1", city_name=None)]
        sample = _select_seed_sample(refs)
        assert len(sample) == 1


class TestMarketCompsForSample:
    def test_groups_by_locality(self):
        sample = [
            _ref("INV-1", locality_name="Whitefield", initial_customer_asking_price=8_000_000.0),
            _ref("INV-2", locality_name="Whitefield", initial_customer_asking_price=9_000_000.0),
            _ref("INV-3", locality_name="Koramangala", initial_customer_asking_price=12_000_000.0),
        ]
        comps = _market_comps_for_sample(sample)
        localities = {c["locality"] for c in comps}
        assert localities == {"Whitefield", "Koramangala"}

    def test_avg_price_per_sqft_derived_from_assumed_area(self):
        # avg asking price 10,000,000 / assumed 1000 sqft = 10,000/sqft
        sample = [_ref("INV-1", locality_name="TestLocality", initial_customer_asking_price=10_000_000.0)]
        comps = _market_comps_for_sample(sample)
        assert comps[0]["avg_price_per_sqft"] == 10_000.0

    def test_min_max_bracket_the_average(self):
        sample = [_ref("INV-1", locality_name="TestLocality", initial_customer_asking_price=10_000_000.0)]
        comps = _market_comps_for_sample(sample)
        comp = comps[0]
        assert comp["min_price_per_sqft"] < comp["avg_price_per_sqft"] < comp["max_price_per_sqft"]

    def test_skips_rows_missing_locality(self):
        sample = [_ref("INV-1", locality_name=None)]
        comps = _market_comps_for_sample(sample)
        assert comps == []

    def test_transaction_count_matches_group_size(self):
        sample = [
            _ref("INV-1", locality_name="Whitefield"),
            _ref("INV-2", locality_name="Whitefield"),
            _ref("INV-3", locality_name="Whitefield"),
        ]
        comps = _market_comps_for_sample(sample)
        assert comps[0]["transaction_count_6m"] == 3

    def test_data_source_flags_estimate_not_real_market_data(self):
        sample = [_ref("INV-1")]
        comps = _market_comps_for_sample(sample)
        assert "estimated" in comps[0]["data_source"].lower()
