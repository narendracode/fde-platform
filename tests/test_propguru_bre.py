"""Unit tests for the Propguru Business Rule Engine (Phase 6 — no DB, no network).

All functions in propguru_bre.py are pure — these tests construct plain
PropguruBreRule instances directly, never touching a database.
Run with: uv run pytest tests/test_propguru_bre.py -v
"""
from __future__ import annotations

from fde_agent.agent.propguru_bre import (
    apply_confidence_override,
    apply_value_adjustments,
    condition_snapshot,
    effect_summary,
    match_rules,
    rule_condition_met,
)
from fde_agent.db.models import PropguruBreRule


def _rule(rule_code: str, **overrides) -> PropguruBreRule:
    defaults = dict(
        rule_code=rule_code,
        name="Test rule",
        scope="price_y",
        condition_field="society_age_years",
        condition_operator="gt",
        condition_value="20",
        effect_type="pct",
        effect_value=-5.0,
        effect_confidence=None,
        priority=100,
        is_active=True,
    )
    defaults.update(overrides)
    return PropguruBreRule(**defaults)


class TestRuleConditionMet:
    def test_gt_matches(self):
        rule = _rule("BRE-1", condition_field="society_age_years", condition_operator="gt", condition_value="20")
        assert rule_condition_met(rule, {"society_age_years": 25}) is True

    def test_gt_does_not_match(self):
        rule = _rule("BRE-1", condition_field="society_age_years", condition_operator="gt", condition_value="20")
        assert rule_condition_met(rule, {"society_age_years": 10}) is False

    def test_missing_field_is_not_met(self):
        rule = _rule("BRE-1", condition_field="nonexistent_field")
        assert rule_condition_met(rule, {}) is False

    def test_is_not_null_matches_present_value(self):
        rule = _rule("BRE-1", condition_field="valuation_blocked_reason", condition_operator="is_not_null", condition_value=None)
        assert rule_condition_met(rule, {"valuation_blocked_reason": "legal hold"}) is True

    def test_is_not_null_false_when_absent(self):
        rule = _rule("BRE-1", condition_field="valuation_blocked_reason", condition_operator="is_not_null", condition_value=None)
        assert rule_condition_met(rule, {"valuation_blocked_reason": None}) is False

    def test_is_true_matches_boolean(self):
        rule = _rule("BRE-1", condition_field="is_duplicate", condition_operator="is_true", condition_value=None)
        assert rule_condition_met(rule, {"is_duplicate": True}) is True
        assert rule_condition_met(rule, {"is_duplicate": False}) is False

    def test_eq_string_comparison(self):
        rule = _rule("BRE-1", condition_field="inventory_status_name", condition_operator="eq", condition_value="Blocked")
        assert rule_condition_met(rule, {"inventory_status_name": "Blocked"}) is True
        assert rule_condition_met(rule, {"inventory_status_name": "Active"}) is False

    def test_lt_numeric_comparison(self):
        rule = _rule("BRE-1", condition_field="floor_number", condition_operator="lt", condition_value="2")
        assert rule_condition_met(rule, {"floor_number": 1}) is True
        assert rule_condition_met(rule, {"floor_number": 5}) is False


class TestMatchRules:
    def test_only_matching_rules_grouped(self):
        rules = [
            _rule("BRE-1", scope="price_y", condition_field="society_age_years", condition_operator="gt", condition_value="20"),
            _rule("BRE-2", scope="confidence", condition_field="is_duplicate", condition_operator="is_true", condition_value=None),
        ]
        matched = match_rules(rules, {"society_age_years": 25, "is_duplicate": False})
        assert list(matched.keys()) == ["price_y"]

    def test_multiple_rules_same_scope_grouped_together(self):
        rules = [
            _rule("BRE-1", scope="price_y", effect_value=-5.0),
            _rule("BRE-2", scope="price_y", effect_value=-3.0),
        ]
        matched = match_rules(rules, {"society_age_years": 25})
        assert len(matched["price_y"]) == 2


class TestApplyValueAdjustments:
    def test_single_pct_rule(self):
        rules = [_rule("BRE-1", effect_type="pct", effect_value=-5.0)]
        assert apply_value_adjustments(1_000_000, rules) == 950_000.0

    def test_pct_rules_summed_not_chained(self):
        # Two -5% rules must combine to -10% applied once, not 5% twice
        # (which would give 1_000_000 * 0.95 * 0.95 = 902_500, not 900_000).
        rules = [
            _rule("BRE-1", effect_type="pct", effect_value=-5.0),
            _rule("BRE-2", effect_type="pct", effect_value=-5.0),
        ]
        assert apply_value_adjustments(1_000_000, rules) == 900_000.0

    def test_absolute_applied_after_pct(self):
        rules = [
            _rule("BRE-1", effect_type="pct", effect_value=-10.0),
            _rule("BRE-2", effect_type="absolute", effect_value=-50_000.0, priority=100),
        ]
        # 1_000_000 * 0.9 = 900_000, then -50_000 = 850_000
        assert apply_value_adjustments(1_000_000, rules) == 850_000.0

    def test_no_matched_rules_returns_base_unchanged(self):
        assert apply_value_adjustments(1_000_000, []) == 1_000_000.0


class TestApplyConfidenceOverride:
    def test_no_matched_rules_keeps_original(self):
        assert apply_confidence_override("high", []) == "high"

    def test_set_confidence_lowers_from_high(self):
        rules = [_rule("BRE-1", effect_type="set_confidence", effect_confidence="low")]
        assert apply_confidence_override("high", rules) == "low"

    def test_most_conservative_of_multiple_rules_wins(self):
        rules = [
            _rule("BRE-1", effect_type="set_confidence", effect_confidence="medium"),
            _rule("BRE-2", effect_type="set_confidence", effect_confidence="low"),
        ]
        assert apply_confidence_override("high", rules) == "low"

    def test_rule_cannot_raise_confidence_above_computed(self):
        # A set_confidence rule saying "high" should never override a computed "low" upward.
        rules = [_rule("BRE-1", effect_type="set_confidence", effect_confidence="high")]
        assert apply_confidence_override("low", rules) == "low"


class TestTraceFormatting:
    def test_condition_snapshot_includes_actual_value(self):
        rule = _rule("BRE-1", condition_field="society_age_years", condition_operator="gt", condition_value="20")
        snapshot = condition_snapshot(rule, {"society_age_years": 25})
        assert "society_age_years" in snapshot
        assert "25" in snapshot

    def test_effect_summary_pct(self):
        rule = _rule("BRE-1", scope="price_y", effect_type="pct", effect_value=-5.0)
        assert effect_summary(rule) == "price_y -5.0%"

    def test_effect_summary_absolute(self):
        rule = _rule("BRE-1", scope="price_x", effect_type="absolute", effect_value=-50_000.0)
        assert "price_x" in effect_summary(rule)
        assert "-50,000" in effect_summary(rule)

    def test_effect_summary_set_confidence(self):
        rule = _rule("BRE-1", scope="confidence", effect_type="set_confidence", effect_confidence="low")
        assert effect_summary(rule) == "confidence -> confidence=low"
