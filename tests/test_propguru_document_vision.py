"""Unit tests for vision-based floor plan / society layout plan extraction
(design doc §54). No network/OpenAI calls — _call_vision_model takes a
_client test seam, and the JSON-parsing/data-URL helpers are pure.
Run with: uv run pytest tests/test_propguru_document_vision.py -v
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from fde_agent.agent.propguru_document_vision import (
    _extract_json_object,
    _image_to_data_url,
    extract_society_layout_plan_facts,
    extract_unit_floor_plan_facts,
    is_enabled,
)


class TestIsEnabled:
    def test_true_when_key_present(self):
        with patch("fde_agent.agent.propguru_document_vision.settings") as mock_settings:
            mock_settings.openai_api_key = "sk-fake"
            assert is_enabled() is True

    def test_false_when_key_absent(self):
        with patch("fde_agent.agent.propguru_document_vision.settings") as mock_settings:
            mock_settings.openai_api_key = ""
            assert is_enabled() is False


class TestExtractJsonObject:
    def test_plain_json(self):
        assert _extract_json_object('{"a": 1}') == {"a": 1}

    def test_json_with_surrounding_prose(self):
        text = 'Sure, here it is:\n{"a": 1, "b": "x"}\nHope that helps.'
        assert _extract_json_object(text) == {"a": 1, "b": "x"}

    def test_empty_string_returns_empty_dict(self):
        assert _extract_json_object("") == {}

    def test_non_json_prose_returns_empty_dict(self):
        assert _extract_json_object("I cannot determine this.") == {}

    def test_json_array_at_top_level_returns_empty_dict(self):
        # A dict is expected — a bare array isn't a valid response shape.
        assert _extract_json_object("[1, 2, 3]") == {}


class TestImageToDataUrl:
    def test_produces_base64_data_url(self, tmp_path):
        img = tmp_path / "test.jpg"
        img.write_bytes(b"\xff\xd8\xff\xe0fake-jpeg-bytes")
        url = _image_to_data_url(str(img))
        assert url.startswith("data:image/jpeg;base64,")
        assert len(url) > len("data:image/jpeg;base64,")


def _fake_client(response_text: str) -> MagicMock:
    client = MagicMock()
    message = MagicMock()
    message.content = response_text
    choice = MagicMock()
    choice.message = message
    response = MagicMock()
    response.choices = [choice]
    client.chat.completions.create.return_value = response
    return client


class TestExtractUnitFloorPlanFacts:
    def test_no_orientation_hint_returns_empty_when_model_declines(self, tmp_path):
        # Matches the real, live-confirmed behavior: without orientation
        # context, the model can't determine an absolute compass direction
        # and must return null for both fields.
        img = tmp_path / "floor_plan.jpg"
        img.write_bytes(b"fake")
        response = (
            '{"balcony_facing_id": {"value": null, "confidence": null, "notes": "no compass ref"}, '
            '"sunlight_score": {"value": null, "confidence": null, "notes": "no compass ref"}}'
        )
        client = _fake_client(response)
        result = extract_unit_floor_plan_facts(str(img), orientation_hint="", _client=client)
        assert result == {}

    def test_with_orientation_hint_returns_grounded_answer(self, tmp_path):
        img = tmp_path / "floor_plan.jpg"
        img.write_bytes(b"fake")
        response = (
            '{"balcony_facing_id": {"value": "East", "confidence": 0.7, "notes": "entrance faces north, balcony on NE corner"}, '
            '"sunlight_score": {"value": "Good morning sun", "confidence": 0.7, "notes": "east-facing balcony"}}'
        )
        client = _fake_client(response)
        result = extract_unit_floor_plan_facts(
            str(img), orientation_hint="Entrance faces North.", _client=client
        )
        assert result["balcony_facing_id"]["value"] == "East"
        assert result["balcony_facing_id"]["confidence"] == 0.7
        assert result["sunlight_score"]["value"] == "Good morning sun"

    def test_partial_answer_only_includes_confident_field(self, tmp_path):
        img = tmp_path / "floor_plan.jpg"
        img.write_bytes(b"fake")
        response = (
            '{"balcony_facing_id": {"value": "West", "confidence": 0.6, "notes": "..."}, '
            '"sunlight_score": {"value": null, "confidence": null, "notes": "insufficient"}}'
        )
        client = _fake_client(response)
        result = extract_unit_floor_plan_facts(str(img), orientation_hint="hint", _client=client)
        assert "balcony_facing_id" in result
        assert "sunlight_score" not in result

    def test_malformed_model_output_returns_empty(self, tmp_path):
        img = tmp_path / "floor_plan.jpg"
        img.write_bytes(b"fake")
        client = _fake_client("I'm not sure, let me think about this...")
        result = extract_unit_floor_plan_facts(str(img), orientation_hint="hint", _client=client)
        assert result == {}


class TestExtractSocietyLayoutPlanFacts:
    def test_returns_exit_facing_when_confident(self, tmp_path):
        img = tmp_path / "society_plan.jpg"
        img.write_bytes(b"fake")
        response = '{"exit_facing_id": {"value": "East", "confidence": 0.9, "notes": "north arrow + marked gate"}}'
        client = _fake_client(response)
        result = extract_society_layout_plan_facts(
            str(img), society_name="Gaur 11th Avenue", _client=client
        )
        assert result["exit_facing_id"]["value"] == "East"
        assert result["exit_facing_id"]["confidence"] == 0.9

    def test_no_compass_reference_returns_empty(self, tmp_path):
        img = tmp_path / "society_plan.jpg"
        img.write_bytes(b"fake")
        response = '{"exit_facing_id": {"value": null, "confidence": null, "notes": "no north arrow visible"}}'
        client = _fake_client(response)
        result = extract_society_layout_plan_facts(
            str(img), society_name="Some Society", _client=client
        )
        assert result == {}
