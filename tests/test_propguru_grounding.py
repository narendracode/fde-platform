"""Unit tests for Gemini + Google Search grounding (design doc §52).

No network calls — discover_enrichment_facts takes a `_generate` test seam
(same pattern as the reference script this was adapted from), so these
exercise the real prompt-building/parsing/normalization logic against a
fixed, fake model response.
Run with: uv run pytest tests/test_propguru_grounding.py -v
"""
from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from fde_agent.agent.propguru_grounding import (
    GroundingError,
    _build_field_block,
    _extract_json_object,
    _fact_to_result,
    discover_enrichment_facts,
    is_enabled,
)


class TestIsEnabled:
    def test_true_when_key_present(self):
        with patch("fde_agent.agent.propguru_grounding.settings") as mock_settings:
            mock_settings.google_api_key = "fake-key"
            with patch.dict("os.environ", {}, clear=False):
                assert is_enabled() is True

    def test_false_when_key_absent(self):
        with patch("fde_agent.agent.propguru_grounding.settings") as mock_settings:
            mock_settings.google_api_key = ""
            assert is_enabled() is False

    def test_false_when_explicitly_disabled(self):
        with patch("fde_agent.agent.propguru_grounding.settings") as mock_settings:
            mock_settings.google_api_key = "fake-key"
            with patch.dict("os.environ", {"GROUNDING": "off"}):
                assert is_enabled() is False

    def test_false_for_various_disable_spellings(self):
        with patch("fde_agent.agent.propguru_grounding.settings") as mock_settings:
            mock_settings.google_api_key = "fake-key"
            for val in ("0", "false", "False", "no", "NO"):
                with patch.dict("os.environ", {"GROUNDING": val}):
                    assert is_enabled() is False


class TestBuildFieldBlock:
    def test_includes_description_when_present(self):
        block = _build_field_block(["total_floor"], {"total_floor": "Number of floors."})
        assert "total_floor: Number of floors." in block

    def test_handles_missing_description(self):
        block = _build_field_block(["total_floor"], {})
        assert "total_floor" in block

    def test_multiple_fields_each_on_own_line(self):
        block = _build_field_block(["a", "b"], {"a": "A field", "b": "B field"})
        lines = block.split("\n")
        assert len(lines) == 2


class TestExtractJsonObject:
    def test_plain_json_object(self):
        text = '{"total_floor": {"value": "4"}}'
        assert _extract_json_object(text) == {"total_floor": {"value": "4"}}

    def test_json_wrapped_in_markdown_fence(self):
        text = '```json\n{"total_floor": {"value": "4"}}\n```'
        assert _extract_json_object(text) == {"total_floor": {"value": "4"}}

    def test_json_with_surrounding_prose(self):
        text = 'Here is what I found:\n{"total_floor": {"value": "4"}}\nHope this helps.'
        assert _extract_json_object(text) == {"total_floor": {"value": "4"}}

    def test_empty_text_returns_empty_dict(self):
        assert _extract_json_object("") == {}

    def test_unparseable_text_returns_empty_dict_not_crash(self):
        assert _extract_json_object("not json at all, sorry") == {}

    def test_json_array_not_object_returns_empty_dict(self):
        # A malformed/wrong-shape response must never crash the pipeline.
        assert _extract_json_object("[1, 2, 3]") == {}


class TestFactToResult:
    def test_valid_fact_normalized(self):
        raw = {
            "value": "4",
            "confidence": 0.9,
            "source_url": "https://example.com/page",
            "source_title": "Example Page",
            "source_excerpt": "The building has 4 floors.",
        }
        result = _fact_to_result(raw)
        assert result["value"] == "4"
        assert result["confidence"] == 0.9
        assert result["source_url"] == "https://example.com/page"
        assert result["source_type"] == "google_grounding"
        assert result["found"] is True

    def test_null_fact_returns_none(self):
        assert _fact_to_result(None) is None

    def test_empty_value_returns_none(self):
        assert _fact_to_result({"value": ""}) is None

    def test_missing_value_key_returns_none(self):
        assert _fact_to_result({"confidence": 0.5}) is None

    def test_non_dict_returns_none(self):
        assert _fact_to_result("not a dict") is None

    def test_non_numeric_confidence_becomes_none_not_crash(self):
        result = _fact_to_result({"value": "4", "confidence": "high"})
        assert result["confidence"] is None

    def test_value_coerced_to_string(self):
        # A model might return a bare number instead of a string.
        result = _fact_to_result({"value": 4})
        assert result["value"] == "4"


class TestDiscoverEnrichmentFacts:
    SUBJECT = {
        "society_name": "Birla Navya Amoda 2",
        "micro_market_name": "Sector 63A",
        "locality_name": "Sector 63A",
        "city_name": "Gurugram",
    }
    FIELDS = ["total_floor", "unit_size_id"]
    DESCRIPTIONS = {"total_floor": "Number of floors.", "unit_size_id": "Area in sqft."}

    def test_returns_only_found_fields(self):
        fake_response = json.dumps(
            {
                "total_floor": {
                    "value": "4",
                    "confidence": 0.9,
                    "source_url": "https://example.com/a",
                    "source_title": "A",
                    "source_excerpt": "4 floors.",
                },
                "unit_size_id": None,
            }
        )
        results = discover_enrichment_facts(
            self.SUBJECT, self.FIELDS, self.DESCRIPTIONS, _generate=lambda *a, **k: fake_response
        )
        assert set(results.keys()) == {"total_floor"}
        assert results["total_floor"]["value"] == "4"

    def test_empty_response_returns_empty_dict(self):
        results = discover_enrichment_facts(
            self.SUBJECT, self.FIELDS, self.DESCRIPTIONS, _generate=lambda *a, **k: "{}"
        )
        assert results == {}

    def test_no_society_name_raises(self):
        with pytest.raises(GroundingError):
            discover_enrichment_facts(
                {}, self.FIELDS, self.DESCRIPTIONS, _generate=lambda *a, **k: "{}"
            )

    def test_no_fields_returns_empty_without_calling_generate(self):
        called = {"count": 0}

        def fake_generate(*a, **k):
            called["count"] += 1
            return "{}"

        results = discover_enrichment_facts(
            self.SUBJECT, [], self.DESCRIPTIONS, _generate=fake_generate
        )
        assert results == {}
        assert called["count"] == 0

    def test_generate_receives_built_prompt_with_subject_and_fields(self):
        captured = {}

        def fake_generate(prompt, *, model, timeout):
            captured["prompt"] = prompt
            return "{}"

        discover_enrichment_facts(
            self.SUBJECT, self.FIELDS, self.DESCRIPTIONS, _generate=fake_generate
        )
        assert "Birla Navya Amoda 2" in captured["prompt"]
        assert "total_floor" in captured["prompt"]
        assert "unit_size_id" in captured["prompt"]

    def test_progress_callback_invoked(self):
        stages = []
        discover_enrichment_facts(
            self.SUBJECT,
            self.FIELDS,
            self.DESCRIPTIONS,
            _generate=lambda *a, **k: "{}",
            progress=lambda stage, detail="": stages.append(stage),
        )
        assert "prompt" in stages
        assert "done" in stages

    def test_malformed_response_does_not_crash(self):
        results = discover_enrichment_facts(
            self.SUBJECT,
            self.FIELDS,
            self.DESCRIPTIONS,
            _generate=lambda *a, **k: "not valid json at all",
        )
        assert results == {}
