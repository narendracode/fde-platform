"""Unit tests for the E902AI review-by-exception threshold classification
(docs/e902ai-demand-forecasting-design.md §7.3/§13 Phase 3) — pure
functions, no DB."""

from __future__ import annotations

from fde_agent.agent.e902ai_review_thresholds import (
    DEVIATION_THRESHOLD_PCT,
    classify_forecast_lines,
    classify_line,
)


def _line(sku="SKU-1", period="2027-01", baseline=100.0, final=None, confidence="high"):
    return {
        "sku_code": sku,
        "period": period,
        "statistical_baseline_units": baseline,
        "final_units": final if final is not None else baseline,
        "confidence": confidence,
    }


class TestClassifyLine:
    def test_normal_line_auto_approved(self):
        status, reason = classify_line(_line(final=105.0), [], [])
        assert status == "auto_approved"
        assert reason is None

    def test_large_deviation_flagged(self):
        line = _line(baseline=100.0, final=100.0 * (1 + (DEVIATION_THRESHOLD_PCT + 1) / 100))
        status, reason = classify_line(line, [], [])
        assert status == "pending_review"
        assert reason == "large_deviation"

    def test_deviation_exactly_at_threshold_not_flagged(self):
        # strictly greater than the threshold, not >=
        line = _line(baseline=100.0, final=100.0 * (1 + DEVIATION_THRESHOLD_PCT / 100))
        status, reason = classify_line(line, [], [])
        assert status == "auto_approved"

    def test_negative_deviation_also_flagged(self):
        line = _line(baseline=100.0, final=100.0 * (1 - (DEVIATION_THRESHOLD_PCT + 1) / 100))
        status, reason = classify_line(line, [], [])
        assert status == "pending_review"
        assert reason == "large_deviation"

    def test_low_confidence_flagged_even_with_no_deviation(self):
        status, reason = classify_line(_line(confidence="low"), [], [])
        assert status == "pending_review"
        assert reason == "low_confidence"

    def test_zero_baseline_never_divides_by_zero(self):
        line = _line(baseline=0.0, final=50.0, confidence="medium")
        status, reason = classify_line(line, [], [])
        # baseline=0 skips the deviation check entirely (can't compute a
        # meaningful percentage) — falls through to the other checks
        assert status == "auto_approved"

    def test_promo_overlap_with_no_comp_flagged(self):
        line = _line(sku="SKU-9", period="2027-03")
        promotions = [{"sku_code": "SKU-9", "start_date": "2027-03-01", "end_date": "2027-03-31"}]
        sales_history = [{"sku_code": "SKU-9", "promo_flag": False}]
        status, reason = classify_line(line, promotions, sales_history)
        assert status == "pending_review"
        assert reason == "promo_no_comp"

    def test_promo_overlap_with_real_comp_not_flagged(self):
        line = _line(sku="SKU-9", period="2027-03")
        promotions = [{"sku_code": "SKU-9", "start_date": "2027-03-01", "end_date": "2027-03-31"}]
        sales_history = [{"sku_code": "SKU-9", "promo_flag": True}]
        status, reason = classify_line(line, promotions, sales_history)
        assert status == "auto_approved"

    def test_promo_for_different_sku_does_not_flag_this_line(self):
        line = _line(sku="SKU-9", period="2027-03")
        promotions = [{"sku_code": "SKU-OTHER", "start_date": "2027-03-01", "end_date": "2027-03-31"}]
        status, reason = classify_line(line, promotions, [])
        assert status == "auto_approved"

    def test_promo_outside_period_does_not_flag(self):
        line = _line(sku="SKU-9", period="2027-03")
        promotions = [{"sku_code": "SKU-9", "start_date": "2027-06-01", "end_date": "2027-06-30"}]
        status, reason = classify_line(line, promotions, [])
        assert status == "auto_approved"

    def test_deviation_check_takes_priority_over_promo_check(self):
        # a line can trip more than one threshold — large_deviation wins
        # since it's checked first (both are real problems either way)
        line = _line(sku="SKU-9", period="2027-03", baseline=100.0, final=200.0, confidence="high")
        promotions = [{"sku_code": "SKU-9", "start_date": "2027-03-01", "end_date": "2027-03-31"}]
        status, reason = classify_line(line, promotions, [])
        assert status == "pending_review"
        assert reason == "large_deviation"


class TestClassifyForecastLines:
    def test_defaults_final_units_from_ai_adjusted_then_baseline(self):
        lines = [
            {"sku_code": "A", "location_code": "L1", "period": "2027-01",
             "statistical_baseline_units": 100.0, "ai_adjusted_units": 120.0,
             "final_units": None, "confidence": "high"},
            {"sku_code": "B", "location_code": "L1", "period": "2027-01",
             "statistical_baseline_units": 50.0, "ai_adjusted_units": None,
             "final_units": None, "confidence": "high"},
        ]
        classified = classify_forecast_lines(lines, [], [])
        assert classified[0]["final_units"] == 120.0
        assert classified[1]["final_units"] == 50.0

    def test_every_line_gets_a_review_status(self):
        lines = [
            {"sku_code": "A", "location_code": "L1", "period": "2027-01",
             "statistical_baseline_units": 100.0, "ai_adjusted_units": None,
             "final_units": None, "confidence": "low"},
        ]
        classified = classify_forecast_lines(lines, [], [])
        assert classified[0]["review_status"] == "pending_review"
        assert classified[0]["exception_reason"] == "low_confidence"

    def test_mixed_batch_produces_mixed_results(self):
        lines = [
            {"sku_code": "A", "location_code": "L1", "period": "2027-01",
             "statistical_baseline_units": 100.0, "ai_adjusted_units": None,
             "final_units": None, "confidence": "high"},
            {"sku_code": "B", "location_code": "L1", "period": "2027-01",
             "statistical_baseline_units": 100.0, "ai_adjusted_units": None,
             "final_units": None, "confidence": "low"},
        ]
        classified = classify_forecast_lines(lines, [], [])
        statuses = {c["sku_code"]: c["review_status"] for c in classified}
        assert statuses == {"A": "auto_approved", "B": "pending_review"}
