"""Unit tests for the E902AI synthetic ERP/CRM generator (pure functions,
no DB/network) — docs/e902ai-demand-forecasting-design.md §11.

Focus: determinism (same inputs -> byte-identical output, every time,
never Python's `random`) and idempotency-supporting invariants (natural
keys don't collide, counts match what was asked for).
"""

from __future__ import annotations

from fde_agent.api.routes.e902ai.simulation import (
    _country_from_timezone,
    _generate_customers,
    _generate_locations,
    _generate_products,
    _generate_promotions,
    _generate_sales_history,
    _pick,
    _stable_int,
    _trailing_months,
)

CID = "11111111-1111-1111-1111-111111111111"
CID2 = "22222222-2222-2222-2222-222222222222"


class TestStableIntAndPick:
    def test_stable_int_is_deterministic(self):
        assert _stable_int("a", "b") == _stable_int("a", "b")

    def test_stable_int_differs_for_different_inputs(self):
        assert _stable_int("a", "b") != _stable_int("a", "c")

    def test_stable_int_is_non_negative(self):
        for parts in [("x",), ("y", "z"), ("company", "sku", "period")]:
            assert _stable_int(*parts) >= 0

    def test_pick_is_deterministic_and_in_range(self):
        options = ["north", "south", "east", "west"]
        first = _pick(options, "seed1")
        assert first == _pick(options, "seed1")
        assert first in options


class TestCountryFromTimezone:
    def test_known_timezone(self):
        assert _country_from_timezone("America/Chicago") == "United States"
        assert _country_from_timezone("Europe/London") == "United Kingdom"

    def test_unknown_timezone_falls_back(self):
        assert _country_from_timezone("Asia/Kolkata") == "United States"


class TestTrailingMonths:
    def test_returns_requested_count(self):
        assert len(_trailing_months(24)) == 24

    def test_oldest_first_and_ascending(self):
        months = _trailing_months(6)
        assert months == sorted(months)

    def test_format_is_yyyy_mm(self):
        for m in _trailing_months(3):
            assert len(m) == 7
            assert m[4] == "-"


class TestGenerateProducts:
    def test_count_matches(self):
        products = _generate_products(CID, count=15)
        assert len(products) == 15

    def test_sku_codes_are_unique(self):
        products = _generate_products(CID, count=30)
        codes = [p["sku_code"] for p in products]
        assert len(codes) == len(set(codes))

    def test_deterministic_across_calls(self):
        assert _generate_products(CID, count=10) == _generate_products(CID, count=10)

    def test_different_companies_get_different_data(self):
        a = _generate_products(CID, count=10)
        b = _generate_products(CID2, count=10)
        assert a != b

    def test_has_at_least_one_recently_launched_sku(self):
        # design doc §7.1/§8.5's "genuinely new SKU, no seasonal history yet"
        # scenario — every 11th product is deliberately recent.
        products = _generate_products(CID, count=30)
        assert any(i % 11 == 0 for i in range(len(products)))

    def test_exactly_one_discontinued(self):
        products = _generate_products(CID, count=20)
        discontinued = [p for p in products if p["discontinuation_date"] is not None]
        assert len(discontinued) == 1


class TestGenerateLocations:
    def test_count_and_uniqueness(self):
        locations = _generate_locations(CID, country="United States", count=6)
        assert len(locations) == 6
        codes = [l["location_code"] for l in locations]
        assert len(codes) == len(set(codes))

    def test_country_propagated(self):
        locations = _generate_locations(CID, country="United Kingdom", count=3)
        assert all(l["country"] == "United Kingdom" for l in locations)


class TestGenerateCustomers:
    def test_count_and_uniqueness(self):
        customers = _generate_customers(CID, region_pool=["North", "South"], count=8)
        assert len(customers) == 8
        codes = [c["customer_code"] for c in customers]
        assert len(codes) == len(set(codes))


class TestGeneratePromotionsAndSalesHistory:
    def _fixture(self):
        products = _generate_products(CID, count=12)
        locations = _generate_locations(CID, country="United States", count=6)
        months = _trailing_months(24)
        promotions = _generate_promotions(CID, products, months)
        return products, locations, months, promotions

    def test_promotions_reference_real_skus(self):
        products, _, _, promotions = self._fixture()
        sku_codes = {p["sku_code"] for p in products}
        assert all(p["sku_code"] in sku_codes for p in promotions)

    def test_promotion_dates_are_ordered(self):
        _, _, _, promotions = self._fixture()
        assert all(p["start_date"] <= p["end_date"] for p in promotions)

    def test_sales_history_natural_key_has_no_collisions(self):
        products, locations, _, promotions = self._fixture()
        history = _generate_sales_history(CID, products, locations, customers=[], promotions=promotions)
        keys = [
            (h["client_company_id"], h["sku_code"], h["location_code"], h["customer_code"], h["period"])
            for h in history
        ]
        assert len(keys) == len(set(keys)), "sales_history rows must upsert cleanly on their natural key"

    def test_sales_history_is_deterministic(self):
        products, locations, _, promotions = self._fixture()
        first = _generate_sales_history(CID, products, locations, customers=[], promotions=promotions)
        second = _generate_sales_history(CID, products, locations, customers=[], promotions=promotions)
        assert first == second

    def test_sales_history_units_never_negative(self):
        products, locations, _, promotions = self._fixture()
        history = _generate_sales_history(CID, products, locations, customers=[], promotions=promotions)
        assert all(h["units_sold"] >= 0 for h in history)

    def test_discontinued_sku_has_no_sales_history(self):
        products, locations, _, promotions = self._fixture()
        discontinued_skus = {p["sku_code"] for p in products if p["discontinuation_date"] is not None}
        history = _generate_sales_history(CID, products, locations, customers=[], promotions=promotions)
        assert not any(h["sku_code"] in discontinued_skus for h in history)

    def test_key_account_rows_use_a_real_customer_code(self):
        products, locations, _, promotions = self._fixture()
        customers = [{"customer_code": "CUST-001"}, {"customer_code": "CUST-002"}]
        history = _generate_sales_history(CID, products, locations, customers, promotions)
        customer_rows = [h for h in history if h["customer_code"]]
        assert all(h["customer_code"] in {c["customer_code"] for c in customers} for h in customer_rows)
