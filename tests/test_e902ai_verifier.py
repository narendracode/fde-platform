"""Unit tests for the E902AI Phase 1 code grader checks
(docs/e902ai-demand-forecasting-design.md §7.4/§13 Phase 3) — pure
functions operating on already-fetched dicts, no HTTP/DB."""

from __future__ import annotations

from fde_agent.agent.e902ai_verifier import (
    _check_baseline_coverage,
    _check_confidence_calibration,
    _check_line_count,
    _check_no_negative_adjustments,
    _check_proposal_completed,
    extract_action_id,
    extract_forecast_run_id,
)


def _line(sku="A", baseline=100.0, ai_adjusted=None, confidence="high", review_status="auto_approved"):
    return {
        "sku_code": sku,
        "location_code": "L1",
        "period": "2027-01",
        "statistical_baseline_units": baseline,
        "ai_adjusted_units": ai_adjusted,
        "confidence": confidence,
        "review_status": review_status,
    }


class TestCheckLineCount:
    def test_matching_count_passes(self):
        assert _check_line_count({"total_lines": 2}, [_line(), _line()]) is None

    def test_mismatch_fails(self):
        result = _check_line_count({"total_lines": 5}, [_line()])
        assert result is not None
        assert "5" in result and "1" in result


class TestCheckBaselineCoverage:
    def test_all_populated_passes(self):
        assert _check_baseline_coverage([_line(), _line()]) is None

    def test_missing_baseline_fails(self):
        lines = [_line(), _line(baseline=None)]
        result = _check_baseline_coverage(lines)
        assert result is not None
        assert "1 line" in result


class TestCheckNoNegativeAdjustments:
    def test_no_adjustments_passes(self):
        assert _check_no_negative_adjustments([_line()]) is None

    def test_positive_adjustment_passes(self):
        assert _check_no_negative_adjustments([_line(ai_adjusted=120.0)]) is None

    def test_negative_adjustment_fails(self):
        result = _check_no_negative_adjustments([_line(ai_adjusted=-5.0)])
        assert result is not None
        assert "1 line" in result


class TestCheckConfidenceCalibration:
    def test_low_confidence_pending_review_passes(self):
        line = _line(confidence="low", review_status="pending_review")
        assert _check_confidence_calibration([line]) is None

    def test_low_confidence_auto_approved_fails(self):
        line = _line(confidence="low", review_status="auto_approved")
        result = _check_confidence_calibration([line])
        assert result is not None
        assert "1 low-confidence" in result

    def test_high_confidence_auto_approved_passes(self):
        line = _line(confidence="high", review_status="auto_approved")
        assert _check_confidence_calibration([line]) is None


class TestCheckProposalCompleted:
    def test_review_status_passes(self):
        assert _check_proposal_completed({"status": "review"}) is None

    def test_approved_status_passes(self):
        assert _check_proposal_completed({"status": "approved"}) is None

    def test_still_running_fails(self):
        result = _check_proposal_completed({"status": "running"})
        assert result is not None
        assert "running" in result

    def test_still_baseline_ready_fails(self):
        result = _check_proposal_completed({"status": "baseline_ready"})
        assert result is not None


class TestExtractIds:
    def test_extract_forecast_run_id_finds_uuid(self):
        class FakeMsg:
            content = "Done. forecast_run_id: 7842884b-0511-4a50-a7ce-abec380c07c4"

        assert extract_forecast_run_id([FakeMsg()]) == "7842884b-0511-4a50-a7ce-abec380c07c4"

    def test_extract_forecast_run_id_returns_none_when_absent(self):
        class FakeMsg:
            content = "No id here."

        assert extract_forecast_run_id([FakeMsg()]) is None

    def test_extract_action_id_finds_uuid(self):
        class FakeMsg:
            content = "action_id: bcd0657b-4f31-4970-be61-092d8648436a"

        assert extract_action_id([FakeMsg()]) == "bcd0657b-4f31-4970-be61-092d8648436a"

    def test_extract_scans_most_recent_message_first(self):
        class MsgA:
            content = "forecast_run_id: 11111111-1111-1111-1111-111111111111"

        class MsgB:
            content = "forecast_run_id: 22222222-2222-2222-2222-222222222222"

        # reversed() scan means the LAST message in the list wins
        assert extract_forecast_run_id([MsgA(), MsgB()]) == "22222222-2222-2222-2222-222222222222"
