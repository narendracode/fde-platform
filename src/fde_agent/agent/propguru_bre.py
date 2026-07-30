"""Propguru Business Rule Engine (BRE) — Phase 6 of
docs/propguru-inventory-evaluation-design.md §6 / §11.

Deterministic, auditable conditional rules — data, not code — that adjust
X/Y/Z prices, confidence, or individual criterion scores based on inventory
and report data. Never an LLM judgment call: rules live in
`propguru_bre_rules`, evaluated by plain Python here, and every match is
recorded to `propguru_bre_rule_applications` so the analyst-facing report can
show a plain-English trace (§6.3).

Applied automatically inside `calculate_price` (evaluation.py) — not a
separate agent-invoked tool call (§6.1: "Automatic, inside the live
evaluation run").

Propguru-scoped by deliberate choice, not the generic company-scoped store
`docs/bre-design.md` separately proposes — the two designs were not merged
(see design doc §9.7 / §11 Phase 6).

The condition/effect functions below are pure — no DB access — so they can be
unit-tested directly against plain constructed PropguruBreRule instances (see
tests/test_propguru_bre.py), the same discipline used for the Phase 2/3
canonicalization and intake logic.
"""

from __future__ import annotations

from typing import Any

_CONFIDENCE_RANK = {"low": 1, "medium": 2, "high": 3}

_COMPARISON_OPERATORS = {
    "eq": lambda a, b: a == b,
    "neq": lambda a, b: a != b,
    "lt": lambda a, b: a < b,
    "lte": lambda a, b: a <= b,
    "gt": lambda a, b: a > b,
    "gte": lambda a, b: a >= b,
}
_NULLARY_OPERATORS = {"is_true", "is_false", "is_null", "is_not_null"}


def _cast_condition_value(raw_value: str | None, actual: Any) -> Any:
    """Cast the rule's stored string condition_value to match the actual field's type."""
    if raw_value is None:
        return None
    if isinstance(actual, bool):
        return str(raw_value).strip().lower() in ("true", "1", "yes")
    if isinstance(actual, (int, float)):
        try:
            return float(raw_value)
        except (TypeError, ValueError):
            return raw_value
    return raw_value


def rule_condition_met(rule: Any, context: dict[str, Any]) -> bool:
    """Evaluate a single rule's condition against a context dict.

    A field missing from context (e.g. a Phase 7 enrichment field that
    doesn't exist yet) evaluates to "condition not met", never an error —
    fail-open/safe default, consistent with the rest of this design.
    """
    op = rule.condition_operator
    field_value = context.get(rule.condition_field)

    if op == "is_true":
        return bool(field_value) is True
    if op == "is_false":
        return field_value is not None and bool(field_value) is False
    if op == "is_null":
        return field_value is None
    if op == "is_not_null":
        return field_value is not None

    op_fn = _COMPARISON_OPERATORS.get(op)
    if op_fn is None or field_value is None:
        return False
    target = _cast_condition_value(rule.condition_value, field_value)
    try:
        return op_fn(field_value, target)
    except TypeError:
        return False


def match_rules(rules: list[Any], context: dict[str, Any]) -> dict[str, list[Any]]:
    """Group active rules whose condition matches the context, keyed by scope."""
    matched: dict[str, list[Any]] = {}
    for rule in rules:
        if rule_condition_met(rule, context):
            matched.setdefault(rule.scope, []).append(rule)
    return matched


def apply_value_adjustments(base_value: float, matched_rules: list[Any]) -> float:
    """Apply pct + absolute effects to a numeric base value.

    Percentage effects are SUMMED, not chained multiplicatively (§6.3) — two
    -5% rules combine to a single -10% adjustment on the pre-BRE value, not
    two sequential 5% multiplications, so the result never depends on rule
    ordering. Absolute effects are applied after, in priority order.
    """
    pct_sum = sum(r.effect_value or 0.0 for r in matched_rules if r.effect_type == "pct")
    value = base_value * (1 + pct_sum / 100.0)
    absolute_rules = sorted(
        (r for r in matched_rules if r.effect_type == "absolute"), key=lambda r: r.priority
    )
    for r in absolute_rules:
        value += r.effect_value or 0.0
    return value


def apply_confidence_override(computed_confidence: str, matched_rules: list[Any]) -> str:
    """If any matched rule sets confidence, use the most conservative (lowest)
    of all set_confidence effects and the originally computed confidence —
    multiple rules trying to raise/lower confidence should never fight each
    other silently; the safest outcome always wins."""
    candidates = [computed_confidence] + [
        r.effect_confidence
        for r in matched_rules
        if r.effect_type == "set_confidence" and r.effect_confidence
    ]
    return min(candidates, key=lambda c: _CONFIDENCE_RANK.get(c, 2))


def condition_snapshot(rule: Any, context: dict[str, Any]) -> str:
    """Human-readable trace of what a rule's condition evaluated against."""
    actual = context.get(rule.condition_field)
    if rule.condition_operator in _NULLARY_OPERATORS:
        return f"{rule.condition_field} {rule.condition_operator} (actual: {actual!r})"
    return f"{rule.condition_field} {rule.condition_operator} {rule.condition_value} (actual: {actual!r})"


def effect_summary(rule: Any) -> str:
    """Human-readable trace of what effect a rule applied."""
    if rule.effect_type == "pct":
        return f"{rule.scope} {rule.effect_value:+.1f}%"
    if rule.effect_type == "absolute":
        return f"{rule.scope} {rule.effect_value:+,.0f}"
    return f"{rule.scope} -> confidence={rule.effect_confidence}"
