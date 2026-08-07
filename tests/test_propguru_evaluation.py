"""Unit tests for Propguru evaluation pure helpers (design doc §32 — no DB, no
network). normalize_score and _normalize_score_write are pure functions in
evaluation.py — these tests call them directly, never touching a database.
Run with: uv run pytest tests/test_propguru_evaluation.py -v
"""
from __future__ import annotations

from fde_agent.api.routes.propguru.evaluation import (
    _bhk_value_from_bhk_name,
    _compute_price_anchor_comparison,
    _normalize_score_write,
    _parse_inr_range,
    normalize_score,
)


class TestNormalizeScore:
    """The single shared normalize implementation (design doc §32) — used by
    calculate_price, the refine-preview partial, and the price-breakdown
    endpoint. Previously duplicated inline in two places with an identical
    dormant None-crash bug; this is now the only implementation."""

    def test_boolean_one(self):
        assert normalize_score(1.0, "boolean") == 1.0

    def test_boolean_zero(self):
        assert normalize_score(0.0, "boolean") == 0.0

    def test_scale_1_5_midpoint(self):
        assert normalize_score(3.0, "scale_1_5") == 0.5

    def test_scale_1_5_min(self):
        assert normalize_score(1.0, "scale_1_5") == 0.0

    def test_scale_1_5_max(self):
        assert normalize_score(5.0, "scale_1_5") == 1.0

    def test_proximity_km_midpoint(self):
        assert normalize_score(2.5, "proximity_km") == 0.5

    def test_proximity_km_max(self):
        assert normalize_score(5.0, "proximity_km") == 1.0

    def test_clamps_above_range(self):
        # Defensive — a BRE adjustment or bad data could push a normalized
        # value out of [0,1]; normalize_score always clamps.
        assert normalize_score(7.0, "scale_1_5") == 1.0

    def test_clamps_below_range(self):
        assert normalize_score(-1.0, "boolean") == 0.0

    def test_unknown_scoring_type_falls_back_to_clamp(self):
        assert normalize_score(0.3, "unknown_type") == 0.3
        assert normalize_score(1.5, "unknown_type") == 1.0


class TestNormalizeScoreWrite:
    """_normalize_score_write — the code-level guardrail behind design doc
    §32, mirroring inventory.py's _normalize_enrichment_write. A caller
    claiming found=True with score=None is contradictory; this function
    resolves that server-side rather than trusting the flag blindly."""

    def test_real_score_with_found_true_passes_through(self):
        score, found = _normalize_score_write(4.0, True)
        assert score == 4.0
        assert found is True

    def test_none_score_forces_found_false_even_if_caller_said_true(self):
        # The exact failure mode this guardrail exists to prevent — an agent
        # (or a buggy caller) sending found=True with no score.
        score, found = _normalize_score_write(None, True)
        assert score is None
        assert found is False

    def test_none_score_with_found_false_stays_excluded(self):
        score, found = _normalize_score_write(None, False)
        assert score is None
        assert found is False

    def test_real_score_with_found_false_is_respected(self):
        # An unusual but not contradictory combination (a caller might send a
        # score alongside found=False by mistake) — the score is real, so it
        # passes through as given; the function only forces found=False when
        # score is genuinely None, it doesn't second-guess found=True→False
        # in the other direction.
        score, found = _normalize_score_write(3.0, False)
        assert score == 3.0
        assert found is False

    def test_zero_score_is_not_treated_as_missing(self):
        # 0.0 is a real, valid boolean/scale score — must not be confused
        # with None via a falsy check.
        score, found = _normalize_score_write(0.0, True)
        assert score == 0.0
        assert found is True


class TestParseInrRange:
    """Display-only best-effort parser for scraped listing-range text (the
    "ⓘ" price-breakdown modal, added after a live incident where the
    computed price was ~2.3x the seller's real asking price and nothing
    surfaced the actual scraped listing ranges for comparison)."""

    def test_cr_range(self):
        result = _parse_inr_range("₹1.04 Cr - ₹4.83 Cr")
        assert result == {"low": 10_400_000.0, "high": 48_300_000.0, "raw": "₹1.04 Cr - ₹4.83 Cr"}

    def test_mixed_lakh_and_crore_units(self):
        result = _parse_inr_range("₹75.87 L - ₹1.6 Cr")
        assert result["low"] == 7_587_000.0
        assert result["high"] == 16_000_000.0

    def test_single_value_no_range(self):
        result = _parse_inr_range("Starts from ₹2.26 Cr onwards")
        assert result == {"low": 22_600_000.0, "high": 22_600_000.0, "raw": "Starts from ₹2.26 Cr onwards"}

    def test_lakh_spelled_out(self):
        result = _parse_inr_range("40 Lakh")
        assert result["low"] == 4_000_000.0

    def test_none_input(self):
        assert _parse_inr_range(None) is None

    def test_empty_string(self):
        assert _parse_inr_range("") is None

    def test_unparseable_text_returns_none_not_a_guess(self):
        assert _parse_inr_range("price on request") is None

    def test_comma_thousand_separators(self):
        result = _parse_inr_range("₹1,04,00,000")
        # This parser only recognizes Cr/L unit suffixes, not raw digit
        # strings with Indian comma grouping — correctly returns None rather
        # than misreading "1,04,00,000" as a plain number.
        assert result is None


class TestComputePriceAnchorComparison:
    """Structured, display-only version of the same comparison
    propguru_verifier._compute_price_anchor_issue makes as a blocking check —
    independent, never used to alter the actual price."""

    def test_within_range_in_range_verdict(self):
        result = _compute_price_anchor_comparison(49_370_000, 40_000_000)
        assert result["verdict"] == "in_range"
        assert result["asking_price"] == 40_000_000

    def test_the_actual_incident_flagged_above_asking(self):
        # Live incident numbers: Y=₹9.29Cr computed, real seller ask ₹4.0Cr.
        result = _compute_price_anchor_comparison(92_927_855.03, 40_000_000.0)
        assert result["verdict"] == "above_asking"
        assert result["ratio"] > 2.0

    def test_far_below_asking_flagged(self):
        result = _compute_price_anchor_comparison(15_000_000, 40_000_000)
        assert result["verdict"] == "below_asking"

    def test_no_asking_price_returns_none(self):
        assert _compute_price_anchor_comparison(92_927_855, None) is None
        assert _compute_price_anchor_comparison(92_927_855, 0) is None

    def test_no_price_ceiling_returns_none(self):
        assert _compute_price_anchor_comparison(None, 40_000_000) is None
        assert _compute_price_anchor_comparison(0, 40_000_000) is None

    def test_implausibly_low_asking_price_ignored_not_fabricated_ratio(self):
        # Live incident 2026-08-08 (DEAL-YNLQ0582): a real MySQL-mirrored
        # initial_customer_asking_price of ₹25 (a CRM data-entry artifact)
        # produced a "625,799% above asking" comparison — technically
        # correct arithmetic, actively confusing. Must return None instead.
        assert _compute_price_anchor_comparison(15_644_992.0, 25.0) is None

    def test_asking_price_at_plausibility_floor_is_trusted(self):
        result = _compute_price_anchor_comparison(150_000.0, 100_000.0)
        assert result is not None
        assert result["verdict"] == "in_range"


class TestBhkValueFromBhkName:
    """Added 2026-08-08 for the BHK-default carpet-area fallback table —
    unlike inventory.py's _bedrooms_from_bhk_name (which floors to a whole
    bedroom count), this keeps the exact half-BHK value so a 3.5 BHK looks
    up a different fallback than a 3 BHK."""

    def test_whole_number(self):
        assert _bhk_value_from_bhk_name("2 BHK") == 2.0

    def test_half_bhk_preserved_not_floored(self):
        assert _bhk_value_from_bhk_name("3.5 BHK") == 3.5

    def test_all_seeded_values_parse(self):
        for label, expected in [
            ("1 BHK", 1.0), ("1.5 BHK", 1.5), ("2 BHK", 2.0), ("2.5 BHK", 2.5),
            ("3 BHK", 3.0), ("3.5 BHK", 3.5), ("4 BHK", 4.0), ("4.5 BHK", 4.5),
            ("5 BHK", 5.0),
        ]:
            assert _bhk_value_from_bhk_name(label) == expected

    def test_none_input(self):
        assert _bhk_value_from_bhk_name(None) is None

    def test_empty_string(self):
        assert _bhk_value_from_bhk_name("") is None

    def test_unparseable_text(self):
        assert _bhk_value_from_bhk_name("Studio") is None
