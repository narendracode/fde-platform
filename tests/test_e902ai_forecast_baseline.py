"""Unit tests for the E902AI deterministic statistical forecast baseline
(docs/e902ai-demand-forecasting-design.md §7.1/§13 Phase 2) — pure
functions, no DB."""

from __future__ import annotations

from fde_agent.agent.e902ai_forecast_baseline import (
    future_periods,
    generate_forecast_lines,
)


class TestFuturePeriods:
    def test_returns_requested_count(self):
        assert len(future_periods(6)) == 6

    def test_starts_next_month_by_default(self):
        periods = future_periods(1)
        assert len(periods) == 1
        assert len(periods[0]) == 7  # "YYYY-MM"

    def test_ascending_and_no_duplicates(self):
        periods = future_periods(13)
        assert periods == sorted(periods)
        assert len(periods) == len(set(periods))

    def test_offset_shifts_the_window(self):
        immediate = future_periods(3, start_offset=0)
        shifted = future_periods(3, start_offset=3)
        assert immediate != shifted
        assert immediate[0] < shifted[0]


def _history_row(sku, loc, period, units, customer=""):
    return {"sku_code": sku, "location_code": loc, "period": period, "units_sold": units, "customer_code": customer}


class TestGenerateForecastLines:
    def test_produces_one_line_per_combo_per_target_period(self):
        sales = [_history_row("SKU-1", "LOC-1", f"2026-{m:02d}", 100.0) for m in range(1, 13)]
        target_periods = ["2027-01", "2027-02"]
        lines = generate_forecast_lines(sales, {"SKU-1": "Snacks"}, target_periods)
        assert len(lines) == 2
        assert {line["period"] for line in lines} == set(target_periods)

    def test_own_history_basis_used_when_enough_periods(self):
        sales = [_history_row("SKU-1", "LOC-1", f"2026-{m:02d}", 100.0) for m in range(1, 13)]
        lines = generate_forecast_lines(sales, {"SKU-1": "Snacks"}, ["2027-01"])
        assert "own" in lines[0]["adjustment_reasoning"]
        assert lines[0]["confidence"] == "high"  # 12 periods of own history

    def test_category_fallback_used_when_too_little_own_history(self):
        # SKU-1 (new) has only 1 month; SKU-2 (established) has 12 in the same category.
        sales = [_history_row("SKU-1", "LOC-1", "2026-06", 50.0)]
        sales += [_history_row("SKU-2", "LOC-2", f"2026-{m:02d}", 200.0) for m in range(1, 13)]
        lines = generate_forecast_lines(
            sales, {"SKU-1": "Beverages", "SKU-2": "Beverages"}, ["2027-01"]
        )
        sku1_line = next(line for line in lines if line["sku_code"] == "SKU-1")
        assert "category" in sku1_line["adjustment_reasoning"]
        assert "Beverages" in sku1_line["adjustment_reasoning"]

    def test_baseline_units_never_negative(self):
        sales = [_history_row("SKU-1", "LOC-1", f"2026-{m:02d}", 0.0) for m in range(1, 13)]
        lines = generate_forecast_lines(sales, {"SKU-1": "Snacks"}, ["2027-01"])
        assert all(line["statistical_baseline_units"] >= 0 for line in lines)

    def test_seasonal_pattern_is_reflected_in_baseline(self):
        # December always 3x every other month -> the December baseline
        # should clearly exceed a random non-December month's baseline.
        sales = []
        for year_offset in range(2):
            for m in range(1, 13):
                units = 300.0 if m == 12 else 100.0
                sales.append(_history_row("SKU-1", "LOC-1", f"202{6 + year_offset}-{m:02d}", units))
        lines = generate_forecast_lines(sales, {"SKU-1": "Snacks"}, ["2027-12", "2027-06"])
        dec_line = next(line for line in lines if line["period"] == "2027-12")
        jun_line = next(line for line in lines if line["period"] == "2027-06")
        assert dec_line["statistical_baseline_units"] > jun_line["statistical_baseline_units"]

    def test_no_history_for_combo_produces_no_lines(self):
        # generate_forecast_lines only forecasts combos that appear in
        # sales history at all — never a SKU x location that's never sold.
        lines = generate_forecast_lines([], {}, ["2027-01"])
        assert lines == []

    def test_missing_category_does_not_crash(self):
        sales = [_history_row("SKU-1", "LOC-1", "2026-06", 50.0)]
        lines = generate_forecast_lines(sales, {}, ["2027-01"])
        assert len(lines) == 1
        assert lines[0]["confidence"] in {"low", "medium"}

    def test_deterministic_across_calls(self):
        sales = [_history_row("SKU-1", "LOC-1", f"2026-{m:02d}", 100.0 + m) for m in range(1, 13)]
        a = generate_forecast_lines(sales, {"SKU-1": "Snacks"}, ["2027-01", "2027-02"])
        b = generate_forecast_lines(sales, {"SKU-1": "Snacks"}, ["2027-01", "2027-02"])
        assert a == b

    def test_results_sorted_by_sku_then_location(self):
        sales = [
            _history_row("SKU-2", "LOC-1", "2026-01", 10.0),
            _history_row("SKU-1", "LOC-2", "2026-01", 10.0),
            _history_row("SKU-1", "LOC-1", "2026-01", 10.0),
        ]
        lines = generate_forecast_lines(sales, {"SKU-1": "A", "SKU-2": "A"}, ["2027-01"])
        combo_order = [(line["sku_code"], line["location_code"]) for line in lines]
        assert combo_order == sorted(combo_order)
