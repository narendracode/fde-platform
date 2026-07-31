"""Unit tests for evaluation-criteria create/update/delete support (design doc
§26 — criteria are now addable/removable, not just weight/active editable).

_next_sort_order and _normalize_criterion_code are pure functions; the two
_validate_criterion_* helpers raise HTTPException directly and are exercised
the same way — no DB, no network. Run with:
uv run pytest tests/test_propguru_criteria_crud.py -v
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from fde_agent.api.routes.propguru.master import (
    VALID_CRITERIA_CATEGORIES,
    VALID_SCORING_TYPES,
    _next_sequential_code,
    _next_sort_order,
    _normalize_criterion_code,
    _validate_criterion_category,
    _validate_criterion_scoring_type,
)


class TestNextSortOrder:
    def test_empty_list_starts_at_zero(self):
        assert _next_sort_order([]) == 0

    def test_all_none_starts_at_zero(self):
        assert _next_sort_order([None, None]) == 0

    def test_picks_one_past_max(self):
        assert _next_sort_order([1, 5, 3]) == 6

    def test_ignores_none_values_mixed_in(self):
        assert _next_sort_order([2, None, 7, None]) == 8

    def test_negative_values_handled(self):
        assert _next_sort_order([-3, -1]) == 0


class TestNormalizeCriterionCode:
    def test_strips_and_uppercases(self):
        assert _normalize_criterion_code("  crit-035  ") == "CRIT-035"

    def test_already_normalized_unchanged(self):
        assert _normalize_criterion_code("CRIT-035") == "CRIT-035"


class TestValidateCriterionCategory:
    def test_all_known_categories_pass(self):
        for cat in VALID_CRITERIA_CATEGORIES:
            _validate_criterion_category(cat)  # should not raise

    def test_unknown_category_raises_422(self):
        with pytest.raises(HTTPException) as exc:
            _validate_criterion_category("resale_value")
        assert exc.value.status_code == 422
        assert "resale_value" in exc.value.detail

    def test_case_sensitive(self):
        with pytest.raises(HTTPException):
            _validate_criterion_category("Amenity")


class TestValidateCriterionScoringType:
    def test_all_known_types_pass(self):
        for t in VALID_SCORING_TYPES:
            _validate_criterion_scoring_type(t)  # should not raise

    def test_unknown_type_raises_422(self):
        with pytest.raises(HTTPException) as exc:
            _validate_criterion_scoring_type("percentage")
        assert exc.value.status_code == 422
        assert "percentage" in exc.value.detail


class TestNextSequentialCode:
    """Auto-assigns Criteria Code / Rule Code — no more manual entry in either
    the Add Criterion or Add BRE Rule modal (user request, 2026-07-31)."""

    def test_empty_starts_at_one(self):
        assert _next_sequential_code([], "CRIT") == "CRIT-001"

    def test_picks_one_past_max(self):
        codes = ["CRIT-001", "CRIT-002", "CRIT-034"]
        assert _next_sequential_code(codes, "CRIT") == "CRIT-035"

    def test_out_of_order_input_still_finds_max(self):
        codes = ["CRIT-020", "CRIT-003", "CRIT-011"]
        assert _next_sequential_code(codes, "CRIT") == "CRIT-021"

    def test_different_prefix_ignored(self):
        # BRE codes must never influence CRIT numbering and vice versa.
        codes = ["BRE-001", "BRE-002", "CRIT-005"]
        assert _next_sequential_code(codes, "CRIT") == "CRIT-006"
        assert _next_sequential_code(codes, "BRE") == "BRE-003"

    def test_non_standard_code_ignored_not_crashing(self):
        # A hand-entered/legacy code that doesn't match "<prefix>-<digits>"
        # (e.g. an old ad-hoc test row) must not break numbering or crash on
        # a non-numeric suffix.
        codes = ["CRIT-001", "CRIT-TEST-EV", "CRIT-"]
        assert _next_sequential_code(codes, "CRIT") == "CRIT-002"

    def test_bre_prefix_sequences_independently(self):
        assert _next_sequential_code(["BRE-001", "BRE-002", "BRE-003"], "BRE") == "BRE-004"

    def test_width_is_zero_padded_to_three(self):
        assert _next_sequential_code(["CRIT-009"], "CRIT") == "CRIT-010"
        assert _next_sequential_code(["CRIT-099"], "CRIT") == "CRIT-100"
