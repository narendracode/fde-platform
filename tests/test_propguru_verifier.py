"""Unit tests for Propguru code grader (Phase 1 — no network calls).

Tests exercise the five grader checks in isolation using mocked API data.
Run with:  docker compose exec api uv run pytest tests/test_propguru_verifier.py -v
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from fde_agent.agent.propguru_verifier import (
    GraderResult,
    HIGH_CONF_MIN_COVERAGE_RATIO,
    HIGH_CONF_MIN_FACTOR,
    MAX_PRICE_ANCHOR_DEVIATION,
    MAX_PRICE_DEVIATION,
    _check_boolean_validity,
    _check_category_zeros,
    _check_confidence,
    _check_coverage,
    _check_price_sanity,
    _compute_price_anchor_issue,
    extract_action_id,
    extract_report_id,
    run_propguru_code_grader,
)


# ── Fixtures ──────────────────────────────────────────────────────────────────

def _make_criteria(n: int = 30) -> list[dict]:
    """Generate n fake criteria — first 10 amenity boolean, rest scale_1_5."""
    cats = ["amenity"] * 10 + ["location"] * 10 + ["property"] * 5 + ["society"] * 5
    types = ["boolean"] * 10 + ["scale_1_5"] * 20
    return [
        {
            "id": f"crit-{i:04d}",
            "criterion_code": f"CRIT-{i:03d}",
            "category": cats[i],
            "weight": 1.0,
            "scoring_type": types[i],
        }
        for i in range(n)
    ]


def _make_groups(
    criteria: list[dict],
    score_override: dict | None = None,
    found_override: dict | None = None,
) -> dict:
    """Build score groups where every criterion has score=3.0 (or override) and
    found=True (or found_override — design doc §32: a found=False row has
    score=None, matching the real API shape)."""
    groups: dict[str, list] = {"amenity": [], "location": [], "property": [], "society": []}
    for c in criteria:
        found = (found_override or {}).get(c["criterion_code"], True)
        if not found:
            s = None
        else:
            s = (score_override or {}).get(c["criterion_code"], (1.0 if c["scoring_type"] == "boolean" else 3.0))
        groups.setdefault(c["category"], []).append({
            "criterion_id": c["id"],
            "criterion_code": c["criterion_code"],
            "score": s,
            "found": found,
            "criterion": {
                "criterion_code": c["criterion_code"],
                "category": c["category"],
                "weight": c["weight"],
                "scoring_type": c["scoring_type"],
            },
        })
    return groups


def _make_report(
    base_price: float = 1_000_000,
    price_ceiling_y: float = 1_100_000,
    price_floor_x: float | None = None,
    listing_price_z: float | None = None,
    confidence: str = "medium",
    score_factor: float = 0.55,
) -> dict:
    return {
        "base_price": base_price,
        "price_floor_x": price_floor_x,
        "price_ceiling_y": price_ceiling_y,
        "listing_price_z": listing_price_z,
        "confidence": confidence,
        "score_factor": score_factor,
    }


# ── Coverage check ────────────────────────────────────────────────────────────

class TestCheckCoverage:
    def test_all_scored_passes(self):
        criteria = _make_criteria(30)
        groups = _make_groups(criteria)
        count, missing = _check_coverage(groups, criteria)
        assert count == 30
        assert missing == []

    def test_missing_two_returns_them(self):
        criteria = _make_criteria(30)
        groups = _make_groups(criteria)
        # Remove 2 scores from amenity
        groups["amenity"] = groups["amenity"][:-2]
        count, missing = _check_coverage(groups, criteria)
        assert count == 28
        assert len(missing) == 2

    def test_empty_groups_returns_all_missing(self):
        criteria = _make_criteria(30)
        groups = {"amenity": [], "location": [], "property": [], "society": []}
        count, missing = _check_coverage(groups, criteria)
        assert count == 0
        assert len(missing) == 30

    def test_low_coverage_count_still_computed_but_no_longer_blocking(self):
        # design doc §32 — coverage is informational only now (no MIN_COVERAGE
        # constant/blocking check exists anymore); _check_coverage itself is
        # unchanged and still returns an accurate count for logging.
        criteria = _make_criteria(30)
        groups = _make_groups(criteria)
        groups["society"] = groups["society"][:-3]   # 27 scored
        count, _ = _check_coverage(groups, criteria)
        assert count == 27

    def test_found_false_row_not_counted_as_scored(self):
        # A found=False row (design doc §32 — genuinely attempted, no data)
        # has score=None, so it must not count toward coverage — the same
        # filtering _check_coverage already did for "no row at all".
        criteria = _make_criteria(30)
        groups = _make_groups(criteria, found_override={"CRIT-000": False, "CRIT-001": False})
        count, missing = _check_coverage(groups, criteria)
        assert count == 28
        assert "CRIT-000" in missing and "CRIT-001" in missing


# ── Boolean validity check ────────────────────────────────────────────────────

class TestCheckBooleanValidity:
    def test_valid_boolean_scores_pass(self):
        criteria = _make_criteria(10)  # all boolean (amenity)
        groups = {"amenity": [], "location": [], "property": [], "society": []}
        for c in criteria:
            groups["amenity"].append({"criterion_id": c["id"], "score": 1.0, "criterion": c})
        errors = _check_boolean_validity(groups, criteria)
        assert errors == []

    def test_invalid_boolean_caught(self):
        criteria = _make_criteria(10)
        groups = {"amenity": [], "location": [], "property": [], "society": []}
        for i, c in enumerate(criteria):
            # One criterion has score=3 (invalid for boolean)
            s = 3.0 if i == 5 else 1.0
            groups["amenity"].append({"criterion_id": c["id"], "score": s, "criterion": c})
        errors = _check_boolean_validity(groups, criteria)
        assert len(errors) == 1
        assert "CRIT-005" in errors[0] or "3.0" in errors[0]

    def test_scale_scores_ignored(self):
        criteria = _make_criteria(30)
        groups = _make_groups(criteria, {"CRIT-010": 3.5})  # scale criterion — should not flag
        # CRIT-010 is scale_1_5 — won't appear in bool check
        errors = _check_boolean_validity(groups, criteria)
        assert errors == []


# ── Price sanity check ────────────────────────────────────────────────────────

class TestCheckPriceSanity:
    def test_within_range_passes(self):
        report = _make_report(base_price=1_000_000, price_ceiling_y=1_200_000)
        assert _check_price_sanity(report) is None

    def test_50pct_above_fails(self):
        report = _make_report(base_price=1_000_000, price_ceiling_y=1_600_000)
        result = _check_price_sanity(report)
        assert result is not None
        assert "above" in result

    def test_50pct_below_fails(self):
        report = _make_report(base_price=1_000_000, price_ceiling_y=400_000)
        result = _check_price_sanity(report)
        assert result is not None
        assert "below" in result

    def test_missing_prices_passes(self):
        report = {"base_price": None, "price_ceiling_y": None}
        assert _check_price_sanity(report) is None

    def test_zero_base_price_skipped(self):
        report = {"base_price": 0, "price_ceiling_y": 1_000_000}
        assert _check_price_sanity(report) is None

    def test_floor_above_ceiling_fails(self):
        report = _make_report(base_price=1_000_000, price_ceiling_y=1_100_000, price_floor_x=1_200_000)
        result = _check_price_sanity(report)
        assert result is not None
        assert "exceeds" in result

    def test_listing_below_ceiling_fails(self):
        report = _make_report(
            base_price=1_000_000, price_ceiling_y=1_100_000, listing_price_z=1_000_000
        )
        result = _check_price_sanity(report)
        assert result is not None
        assert "below price_ceiling_y" in result

    def test_valid_xyz_ordering_passes(self):
        report = _make_report(
            base_price=1_000_000,
            price_ceiling_y=1_100_000,
            price_floor_x=1_000_000,
            listing_price_z=1_300_000,
        )
        assert _check_price_sanity(report) is None


# ── Price anchor check (independent of base_price) ────────────────────────────

class TestComputePriceAnchorIssue:
    """The exact bug this check exists for: a locality market comp seeded
    from one sample property (avg_price_per_sqft = its own asking price ÷ an
    assumed area) reapplied against a separately-estimated real carpet area
    produced a Y ~1.9x the seller's real known asking price — invisible to
    _check_price_sanity since Y is computed FROM base_price."""

    def test_within_range_passes(self):
        # Real case: Birla Navya Amoda 2 unit 2403 after the fix — Y ≈ ₹4.94Cr
        # vs. a real ask of ₹4.0Cr (~23% premium, within the ±50% band).
        assert _compute_price_anchor_issue(49_370_000, 40_000_000) is None

    def test_the_actual_bug_case_flagged(self):
        # The exact numbers from the live incident: Y=₹9.29Cr computed from a
        # distorted market comp, real seller ask ₹4.0Cr — 2.3x over.
        result = _compute_price_anchor_issue(92_927_855, 40_000_000)
        assert result is not None
        assert "above" in result
        assert "asking price" in result

    def test_far_below_asking_flagged(self):
        result = _compute_price_anchor_issue(15_000_000, 40_000_000)
        assert result is not None
        assert "below" in result

    def test_exactly_at_deviation_boundary_passes(self):
        asking = 40_000_000
        y = asking * (1 + MAX_PRICE_ANCHOR_DEVIATION)
        assert _compute_price_anchor_issue(y, asking) is None

    def test_no_asking_price_never_fabricates_an_anchor(self):
        assert _compute_price_anchor_issue(92_927_855, None) is None
        assert _compute_price_anchor_issue(92_927_855, 0) is None

    def test_implausibly_low_asking_price_ignored(self):
        # Live incident 2026-08-08 (DEAL-YNLQ0582): a real
        # initial_customer_asking_price of ₹25 (a CRM data-entry artifact)
        # would otherwise have produced a nonsensical "625,799% above
        # asking" flag.
        assert _compute_price_anchor_issue(15_644_992.0, 25.0) is None

    def test_no_y_passes(self):
        assert _compute_price_anchor_issue(None, 40_000_000) is None
        assert _compute_price_anchor_issue(0, 40_000_000) is None


# ── Confidence calibration check ──────────────────────────────────────────────

class TestCheckConfidence:
    """_check_confidence now takes (report, groups, criteria) and computes a
    WEIGHT-based coverage ratio from found=True rows (design doc §32) —
    matching calculate_price's own confidence calculation exactly, rather
    than an absolute scored-criteria count."""

    def test_medium_confidence_always_passes(self):
        criteria = _make_criteria(30)
        groups = _make_groups(criteria)
        report = _make_report(confidence="medium", score_factor=0.3)
        assert _check_confidence(report, groups, criteria) is None

    def test_high_confidence_with_full_coverage_passes(self):
        criteria = _make_criteria(30)
        groups = _make_groups(criteria)  # all 30 found=True → 100% weighted coverage
        report = _make_report(confidence="high", score_factor=0.7)
        assert _check_confidence(report, groups, criteria) is None

    def test_high_confidence_low_coverage_fails(self):
        criteria = _make_criteria(30)
        # Exclude half the (equal-weight) criteria to drop well below
        # HIGH_CONF_MIN_COVERAGE_RATIO (0.90).
        groups = _make_groups(
            criteria, found_override={f"CRIT-{i:03d}": False for i in range(15)}
        )
        report = _make_report(confidence="high", score_factor=0.7)
        result = _check_confidence(report, groups, criteria)
        assert result is not None
        assert "coverage" in result

    def test_high_confidence_low_factor_fails(self):
        criteria = _make_criteria(30)
        groups = _make_groups(criteria)
        report = _make_report(confidence="high", score_factor=HIGH_CONF_MIN_FACTOR - 0.1)
        result = _check_confidence(report, groups, criteria)
        assert result is not None
        assert "score_factor" in result

    def test_high_confidence_both_low_fails(self):
        criteria = _make_criteria(30)
        groups = _make_groups(
            criteria, found_override={f"CRIT-{i:03d}": False for i in range(20)}
        )
        report = _make_report(confidence="high", score_factor=0.3)
        result = _check_confidence(report, groups, criteria)
        assert result is not None

    def test_found_false_rows_reduce_weighted_coverage(self):
        # Direct regression test for the weight-based recalibration: excluding
        # half the (equal-weight, weight=1.0 each) criteria must drop coverage
        # to ~50%, well under HIGH_CONF_MIN_COVERAGE_RATIO (0.90).
        criteria = _make_criteria(30)
        groups = _make_groups(
            criteria, found_override={f"CRIT-{i:03d}": False for i in range(15)}
        )
        report = _make_report(confidence="high", score_factor=0.9)
        result = _check_confidence(report, groups, criteria)
        assert result is not None
        assert "50%" in result or "coverage" in result


# ── Category zero-out check ───────────────────────────────────────────────────

class TestCheckCategoryZeros:
    def test_all_categories_nonzero_passes(self):
        criteria = _make_criteria(30)
        groups = _make_groups(criteria)
        assert _check_category_zeros(groups, criteria) == []

    def test_empty_category_flagged(self):
        criteria = _make_criteria(30)
        groups = _make_groups(criteria)
        groups["society"] = []   # no society scores
        zeroed = _check_category_zeros(groups, criteria)
        assert "society" in zeroed

    def test_all_zeros_in_category_flagged(self):
        criteria = _make_criteria(30)
        # score_override sets amenity CRIT-000..009 to 0.0
        overrides = {f"CRIT-{i:03d}": 0.0 for i in range(10)}
        groups = _make_groups(criteria, overrides)
        zeroed = _check_category_zeros(groups, criteria)
        assert "amenity" in zeroed

    def test_unscored_vastu_never_flagged(self):
        # Regression test: before this fix, every evaluation where "Score Vastu
        # Compliance" wasn't manually clicked first (the expected common case
        # since Phase 0) would fail CATEGORY_ZEROED, defeating the entire point
        # of making Vastu optional. _make_groups only auto-scores the base 30
        # criteria it's given — the vastu criterion is appended AFTER, so it
        # exists in `criteria` but has no entry in `groups` at all, exactly
        # like a report where Vastu was never manually triggered.
        base_criteria = _make_criteria(30)
        groups = _make_groups(base_criteria)
        criteria = base_criteria + [
            {"id": "crit-vastu", "criterion_code": "CRIT-031", "category": "vastu", "scoring_type": "scale_1_5"}
        ]
        zeroed = _check_category_zeros(groups, criteria)
        assert "vastu" not in zeroed

    def test_unscored_reputation_never_flagged(self):
        base_criteria = _make_criteria(30)
        groups = _make_groups(base_criteria)
        criteria = base_criteria + [
            {"id": "crit-rep", "criterion_code": "CRIT-032", "category": "reputation", "scoring_type": "scale_1_5"}
        ]
        zeroed = _check_category_zeros(groups, criteria)
        assert "reputation" not in zeroed

    def test_required_categories_still_flagged_when_optional_categories_present(self):
        # Confirm the exemption is scoped to vastu/reputation only — a genuinely
        # empty required category (society) must still be caught.
        base_criteria = _make_criteria(30)
        groups = _make_groups(base_criteria)
        groups["society"] = []
        criteria = base_criteria + [
            {"id": "crit-vastu", "criterion_code": "CRIT-031", "category": "vastu", "scoring_type": "scale_1_5"}
        ]
        zeroed = _check_category_zeros(groups, criteria)
        assert "society" in zeroed
        assert "vastu" not in zeroed


# ── Message parsing utilities ─────────────────────────────────────────────────

class TestExtractIds:
    def _msg(self, content: str):
        m = MagicMock()
        m.content = content
        return m

    def test_extract_report_id_from_content(self):
        msgs = [self._msg("report_id: 3691e6c0-699e-432e-83de-92b92823d64f")]
        assert extract_report_id(msgs) == "3691e6c0-699e-432e-83de-92b92823d64f"

    def test_extract_report_id_from_json_content(self):
        msgs = [self._msg('{"report_id": "abc12345-0000-0000-0000-000000000001"}')]
        assert extract_report_id(msgs) == "abc12345-0000-0000-0000-000000000001"

    def test_extract_report_id_returns_most_recent(self):
        msgs = [
            self._msg("report_id: 00000000-0000-0000-0000-000000000001"),
            self._msg("report_id: 00000000-0000-0000-0000-000000000002"),
        ]
        # reversed() search → most recent message wins
        assert extract_report_id(msgs) == "00000000-0000-0000-0000-000000000002"

    def test_extract_action_id(self):
        msgs = [self._msg('action_id: "dddddddd-0000-0000-0000-000000000009"')]
        assert extract_action_id(msgs) == "dddddddd-0000-0000-0000-000000000009"

    def test_no_match_returns_none(self):
        msgs = [self._msg("nothing relevant here")]
        assert extract_report_id(msgs) is None
        assert extract_action_id(msgs) is None


# ── Integration: run_propguru_code_grader with mocked API ────────────────────

_FAKE_OPTIONAL_CRITERIA = [
    {"id": "crit-vastu", "criterion_code": "CRIT-031", "category": "vastu", "weight": 1.0, "scoring_type": "scale_1_5"},
    {"id": "crit-rep-1", "criterion_code": "CRIT-032", "category": "reputation", "weight": 1.0, "scoring_type": "scale_1_5"},
    {"id": "crit-rep-2", "criterion_code": "CRIT-033", "category": "reputation", "weight": 1.0, "scoring_type": "scale_1_5"},
    {"id": "crit-rep-3", "criterion_code": "CRIT-034", "category": "reputation", "weight": 1.0, "scoring_type": "scale_1_5"},
]
# 34 total: 30 core + vastu + 3 reputation, all scored — the realistic "clean,
# fully-scored" fixture now that CRIT-031..034 exist as active criteria.
FAKE_CRITERIA = _make_criteria(30) + _FAKE_OPTIONAL_CRITERIA
FAKE_GROUPS_FULL = _make_groups(_make_criteria(30))
for _c in _FAKE_OPTIONAL_CRITERIA:
    FAKE_GROUPS_FULL.setdefault(_c["category"], []).append({
        "criterion_id": _c["id"],
        "criterion_code": _c["criterion_code"],
        "score": 3.0,
        "found": True,
        "criterion": {
            "criterion_code": _c["criterion_code"],
            "category": _c["category"],
            "weight": _c["weight"],
            "scoring_type": _c["scoring_type"],
        },
    })
FAKE_REPORT_GOOD = _make_report(
    base_price=1_000_000, price_ceiling_y=1_200_000,
    confidence="medium", score_factor=0.55
)

FAKE_SCORES_RESP_FULL = {
    "groups": FAKE_GROUPS_FULL,
    "total_scored": 34,
}


def _mock_fetch(report, scores_resp, criteria):
    groups = scores_resp.get("groups", {})
    return report, groups, criteria


class TestRunCodeGrader:
    """_check_price_anchor makes its own real HTTP calls (unlike every other
    check, which works off the data _fetch_data already returned) — mocked
    to None (no anchor issue) in every test below except the ones that
    specifically exercise it, so these tests never depend on a real network
    call or a live server actually running on localhost:8000."""

    @patch("fde_agent.agent.propguru_verifier._check_price_anchor")
    @patch("fde_agent.agent.propguru_verifier._fetch_data")
    def test_clean_report_passes(self, mock_fetch, mock_anchor):
        mock_anchor.return_value = None
        mock_fetch.return_value = (FAKE_REPORT_GOOD, FAKE_GROUPS_FULL, FAKE_CRITERIA)
        result = run_propguru_code_grader("any-report-id", "http://localhost:8000", "key")
        assert result.passed is True
        assert result.flags == []

    @patch("fde_agent.agent.propguru_verifier._check_price_anchor")
    @patch("fde_agent.agent.propguru_verifier._fetch_data")
    def test_low_coverage_no_longer_blocking(self, mock_fetch, mock_anchor):
        # design doc §32 — coverage is informational only now; a report with
        # thin coverage but no other issues (and at least one non-zero score
        # per required category) PASSES. This is the direct behavior change
        # from the old test_low_coverage_fails, which asserted the opposite.
        mock_anchor.return_value = None
        groups = _make_groups(FAKE_CRITERIA)
        groups["society"] = groups["society"][:1]   # only 1 of 5 society scored
        mock_fetch.return_value = (FAKE_REPORT_GOOD, groups, FAKE_CRITERIA)
        result = run_propguru_code_grader("any", "http://localhost:8000", "key")
        assert result.passed is True
        assert "COVERAGE" not in result.flags

    @patch("fde_agent.agent.propguru_verifier._check_price_anchor")
    @patch("fde_agent.agent.propguru_verifier._fetch_data")
    def test_excluded_criteria_dont_trigger_category_zero_if_one_real_score_remains(
        self, mock_fetch, mock_anchor
    ):
        # A category where most criteria are found=False (genuinely excluded)
        # but at least one has real, non-zero data must NOT be flagged
        # CATEGORY_ZEROED — exclusion is not the same as a scoring error.
        mock_anchor.return_value = None
        groups = _make_groups(
            FAKE_CRITERIA,
            found_override={f"CRIT-{i:03d}": False for i in range(20, 24)},  # 4 of 5 property excluded
        )
        mock_fetch.return_value = (FAKE_REPORT_GOOD, groups, FAKE_CRITERIA)
        result = run_propguru_code_grader("any", "http://localhost:8000", "key")
        assert "CATEGORY_ZEROED" not in result.flags

    @patch("fde_agent.agent.propguru_verifier._check_price_anchor")
    @patch("fde_agent.agent.propguru_verifier._fetch_data")
    def test_all_criteria_in_category_excluded_still_flags_category_zero(self, mock_fetch, mock_anchor):
        # If EVERY criterion in a required category is found=False, that
        # category genuinely has zero real data — still correctly flagged,
        # exclusion doesn't create a blanket exemption.
        mock_anchor.return_value = None
        groups = _make_groups(
            FAKE_CRITERIA,
            found_override={f"CRIT-{i:03d}": False for i in range(20, 25)},  # all 5 property excluded
        )
        mock_fetch.return_value = (FAKE_REPORT_GOOD, groups, FAKE_CRITERIA)
        result = run_propguru_code_grader("any", "http://localhost:8000", "key")
        assert "CATEGORY_ZEROED" in result.flags

    @patch("fde_agent.agent.propguru_verifier._check_price_anchor")
    @patch("fde_agent.agent.propguru_verifier._fetch_data")
    def test_price_anomaly_fails(self, mock_fetch, mock_anchor):
        mock_anchor.return_value = None
        report = _make_report(base_price=1_000_000, price_ceiling_y=2_000_000)
        mock_fetch.return_value = (report, FAKE_GROUPS_FULL, FAKE_CRITERIA)
        result = run_propguru_code_grader("any", "http://localhost:8000", "key")
        assert not result.passed
        assert "PRICE_SANITY" in result.flags

    @patch("fde_agent.agent.propguru_verifier._check_price_anchor")
    @patch("fde_agent.agent.propguru_verifier._fetch_data")
    def test_price_anchor_mismatch_fails(self, mock_fetch, mock_anchor):
        # Direct regression test for the wiring, not just the pure function —
        # the live incident (Birla Navya Amoda 2) had a "sane relative to
        # base_price" Y that was still wildly wrong vs. reality.
        mock_anchor.return_value = "price_ceiling_y ₹9.29Cr is 132% above the seller's known asking price"
        mock_fetch.return_value = (FAKE_REPORT_GOOD, FAKE_GROUPS_FULL, FAKE_CRITERIA)
        result = run_propguru_code_grader("any", "http://localhost:8000", "key")
        assert not result.passed
        assert "PRICE_ANCHOR_MISMATCH" in result.flags

    @patch("fde_agent.agent.propguru_verifier._fetch_data")
    def test_confidence_mismatch_fails(self, mock_fetch):
        report = _make_report(confidence="high", score_factor=0.3)
        mock_fetch.return_value = (report, FAKE_GROUPS_FULL, FAKE_CRITERIA)
        result = run_propguru_code_grader("any", "http://localhost:8000", "key")
        assert not result.passed
        assert "CONFIDENCE_MISMATCH" in result.flags

    @patch("fde_agent.agent.propguru_verifier._fetch_data")
    def test_network_error_passes_through(self, mock_fetch):
        mock_fetch.side_effect = Exception("connection refused")
        result = run_propguru_code_grader("any", "http://localhost:8000", "key")
        assert result.passed is True
        assert "GRADER_DATA_ERROR" in result.flags

    @patch("fde_agent.agent.propguru_verifier._fetch_data")
    def test_multiple_issues_all_flagged(self, mock_fetch):
        bad_report = _make_report(
            base_price=1_000_000, price_ceiling_y=2_500_000,
            confidence="high", score_factor=0.2
        )
        groups = _make_groups(FAKE_CRITERIA)
        groups["location"] = []   # missing location → low coverage + zero category
        mock_fetch.return_value = (bad_report, groups, FAKE_CRITERIA)
        result = run_propguru_code_grader("any", "http://localhost:8000", "key")
        assert not result.passed
        assert len(result.flags) >= 3   # COVERAGE, PRICE_SANITY, CONFIDENCE_MISMATCH, CATEGORY_ZEROED
        assert result.feedback != ""
