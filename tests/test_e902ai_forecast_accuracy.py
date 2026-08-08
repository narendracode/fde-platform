"""Unit tests for E902AI forecast accuracy tracking
(docs/e902ai-demand-forecasting-design.md §7.5/§13 Phase 5) — pure
functions, no DB."""

from __future__ import annotations

from fde_agent.agent.e902ai_forecast_accuracy import (
    BIAS_TOLERANCE_PCT,
    compute_accuracy_metrics,
    generate_actuals,
    group_accuracy_records,
)

CID = "11111111-1111-1111-1111-111111111111"


def _line(sku="SKU-1", loc="LOC-1", period="2027-01", baseline=100.0, final=None):
    return {
        "sku_code": sku,
        "location_code": loc,
        "period": period,
        "statistical_baseline_units": baseline,
        "final_units": final if final is not None else baseline,
    }


class TestGenerateActuals:
    def test_returns_one_record_per_line(self):
        lines = [_line(sku="A"), _line(sku="B")]
        actuals = generate_actuals(lines, CID)
        assert len(actuals) == 2

    def test_actual_units_present_and_non_negative(self):
        actuals = generate_actuals([_line()], CID)
        assert actuals[0]["actual_units"] >= 0

    def test_deterministic_across_calls(self):
        lines = [_line()]
        assert generate_actuals(lines, CID) == generate_actuals(lines, CID)

    def test_different_companies_get_different_actuals(self):
        lines = [_line()]
        a = generate_actuals(lines, CID)
        b = generate_actuals(lines, "22222222-2222-2222-2222-222222222222")
        assert a[0]["actual_units"] != b[0]["actual_units"]

    def test_actual_is_not_identical_to_forecast_for_at_least_some_lines(self):
        # if every line's error were 0%, accuracy metrics would be
        # trivially perfect and useless as a demo — confirm real variance
        lines = [_line(sku=f"SKU-{i}", final=200.0) for i in range(20)]
        actuals = generate_actuals(lines, CID)
        distinct_errors = {a["actual_units"] for a in actuals}
        assert len(distinct_errors) > 1

    def test_falls_back_to_baseline_when_final_units_missing(self):
        line = {**_line(baseline=150.0), "final_units": None}
        actuals = generate_actuals([line], CID)
        # actual should be computed relative to the baseline, not crash/be zero
        assert actuals[0]["actual_units"] > 0


class TestComputeAccuracyMetrics:
    def test_empty_records_returns_null_metrics_not_a_crash(self):
        result = compute_accuracy_metrics([])
        assert result["count"] == 0
        assert result["mape"] is None
        assert result["wape"] is None

    def test_zero_actual_units_excluded_not_divided_by(self):
        records = [
            {"statistical_baseline_units": 100.0, "final_units": 100.0, "actual_units": 0.0},
            {"statistical_baseline_units": 100.0, "final_units": 100.0, "actual_units": 100.0},
        ]
        result = compute_accuracy_metrics(records)
        assert result["count"] == 1  # the zero-actual record is excluded

    def test_perfect_forecast_has_zero_mape(self):
        records = [{"statistical_baseline_units": 100.0, "final_units": 100.0, "actual_units": 100.0}]
        result = compute_accuracy_metrics(records)
        assert result["mape"] == 0.0
        assert result["wape"] == 0.0
        assert result["avg_bias_pct"] == 0.0

    def test_over_forecast_produces_positive_bias(self):
        records = [{"statistical_baseline_units": 100.0, "final_units": 120.0, "actual_units": 100.0}]
        result = compute_accuracy_metrics(records)
        assert result["avg_bias_pct"] == 20.0
        assert result["over_count"] == 1

    def test_under_forecast_produces_negative_bias(self):
        records = [{"statistical_baseline_units": 100.0, "final_units": 80.0, "actual_units": 100.0}]
        result = compute_accuracy_metrics(records)
        assert result["avg_bias_pct"] == -20.0
        assert result["under_count"] == 1

    def test_within_tolerance_is_on_target(self):
        records = [
            {
                "statistical_baseline_units": 100.0,
                "final_units": 100.0 * (1 + (BIAS_TOLERANCE_PCT - 1) / 100),
                "actual_units": 100.0,
            }
        ]
        result = compute_accuracy_metrics(records)
        assert result["on_target_count"] == 1

    def test_positive_fva_when_ai_adjustment_improves_on_baseline(self):
        # baseline was far off (150 vs actual 100); the AI-adjusted final
        # value (105) is much closer -> FVA should be positive
        records = [{"statistical_baseline_units": 150.0, "final_units": 105.0, "actual_units": 100.0}]
        result = compute_accuracy_metrics(records)
        assert result["fva_pct"] > 0

    def test_negative_fva_when_ai_adjustment_makes_it_worse(self):
        records = [{"statistical_baseline_units": 100.0, "final_units": 150.0, "actual_units": 100.0}]
        result = compute_accuracy_metrics(records)
        assert result["fva_pct"] < 0

    def test_zero_fva_when_no_ai_adjustment_was_made(self):
        records = [{"statistical_baseline_units": 100.0, "final_units": 100.0, "actual_units": 90.0}]
        result = compute_accuracy_metrics(records)
        assert result["fva_pct"] == 0.0

    def test_wape_is_volume_weighted_unlike_mape(self):
        # one low-volume line way off, one high-volume line right on —
        # WAPE should be much closer to 0 than MAPE, since it weights by volume
        records = [
            {"statistical_baseline_units": 10.0, "final_units": 20.0, "actual_units": 10.0},  # 100% error, tiny volume
            {"statistical_baseline_units": 1000.0, "final_units": 1000.0, "actual_units": 1000.0},  # 0% error, huge volume
        ]
        result = compute_accuracy_metrics(records)
        assert result["wape"] < result["mape"]


class TestGroupAccuracyRecords:
    def test_groups_by_key_and_computes_per_group(self):
        records = [
            {"sku_code": "A", "statistical_baseline_units": 100.0, "final_units": 100.0, "actual_units": 100.0},
            {"sku_code": "A", "statistical_baseline_units": 100.0, "final_units": 100.0, "actual_units": 100.0},
            {"sku_code": "B", "statistical_baseline_units": 100.0, "final_units": 120.0, "actual_units": 100.0},
        ]
        grouped = group_accuracy_records(records, lambda r: r["sku_code"])
        assert set(grouped.keys()) == {"A", "B"}
        assert grouped["A"]["count"] == 2
        assert grouped["A"]["mape"] == 0.0
        assert grouped["B"]["count"] == 1
        assert grouped["B"]["mape"] == 20.0

    def test_empty_input_returns_empty_groups(self):
        assert group_accuracy_records([], lambda r: r["sku_code"]) == {}
