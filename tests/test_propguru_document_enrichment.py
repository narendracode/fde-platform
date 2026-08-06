"""Unit tests for the document/registry enrichment pre-pass (design doc
§54). Mocks the sync SQLAlchemy Session and object_store — no real Postgres
or MinIO required.
Run with: uv run pytest tests/test_propguru_document_enrichment.py -v
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from fde_agent.agent.propguru_document_enrichment import (
    _format_money,
    _resolve_registry_fields,
    resolve_document_and_registry_fields,
)


class TestFormatMoney:
    def test_lakhs(self):
        assert _format_money(400_000) == "₹4.00 L"

    def test_crores(self):
        assert _format_money(1_65_00_000) == "₹1.65 Cr"

    def test_boundary_exactly_one_crore(self):
        assert _format_money(1_00_00_000) == "₹1.00 Cr"

    def test_just_under_one_crore(self):
        assert _format_money(99_99_999) == "₹100.00 L"


def _make_registry_row(**kwargs):
    row = MagicMock()
    row.unit_number = kwargs.get("unit_number", "D4E")
    row.status = kwargs.get("status")
    row.registry_maxima = kwargs.get("registry_maxima")
    row.last_registry_year = kwargs.get("last_registry_year")
    return row


def _session_returning(row):
    session = MagicMock()
    session.execute.return_value.scalar_one_or_none.return_value = row
    return session


class TestResolveRegistryFields:
    def test_no_record_returns_empty(self):
        session = _session_returning(None)
        result = _resolve_registry_fields(session, "ANY123", {"registry_status_id"})
        assert result == {}

    def test_registered_unit_returns_all_three_found(self):
        row = _make_registry_row(
            status="Registered", registry_maxima=400_000, last_registry_year=2025
        )
        session = _session_returning(row)
        result = _resolve_registry_fields(
            session,
            "KMJG6558",
            {"registry_status_id", "registry_maxima", "last_registry_year"},
        )
        assert result["registry_status_id"]["value"] == "Registered"
        assert result["registry_status_id"]["found"] is True
        assert result["registry_status_id"]["source_type"] == "registry_database"
        assert result["registry_maxima"]["value"] == "₹4.00 L"
        assert result["registry_maxima"]["found"] is True
        assert result["last_registry_year"]["value"] == "2025"
        assert result["last_registry_year"]["found"] is True

    def test_not_registered_unit_conclusively_excludes_maxima_and_year(self):
        # This is the core "true, not-missing" state design doc §54 calls
        # out — a unit confirmed Not Registered genuinely has no maxima/year,
        # so both should come back found=False with a clear reason, not be
        # silently omitted (which would leave a wasted web-search attempt).
        row = _make_registry_row(
            status="Not Registered", registry_maxima=None, last_registry_year=None
        )
        session = _session_returning(row)
        result = _resolve_registry_fields(
            session,
            "OWNER2403",
            {"registry_status_id", "registry_maxima", "last_registry_year"},
        )
        assert result["registry_status_id"]["value"] == "Not Registered"
        assert result["registry_status_id"]["found"] is True
        assert result["registry_maxima"]["found"] is False
        assert result["registry_maxima"]["value"] is None
        assert "Not Registered" in result["registry_maxima"]["notes"]
        assert result["last_registry_year"]["found"] is False

    def test_only_wanted_fields_are_resolved(self):
        row = _make_registry_row(
            status="Registered", registry_maxima=500_000, last_registry_year=2020
        )
        session = _session_returning(row)
        result = _resolve_registry_fields(session, "X", {"registry_status_id"})
        assert set(result.keys()) == {"registry_status_id"}

    def test_record_with_no_status_at_all(self):
        row = _make_registry_row(status=None, registry_maxima=None, last_registry_year=None)
        session = _session_returning(row)
        result = _resolve_registry_fields(session, "X", {"registry_status_id"})
        assert result["registry_status_id"]["found"] is False


class TestResolveDocumentAndRegistryFields:
    def test_no_requested_fields_this_module_owns_returns_empty(self):
        session = _session_returning(None)
        result = resolve_document_and_registry_fields(
            session, "X", "Some Society", ["toilet_id", "builder"]
        )
        assert result == {}

    def test_dispatches_registry_fields_only_when_requested(self):
        row = _make_registry_row(status="Registered", registry_maxima=None, last_registry_year=None)
        session = _session_returning(row)
        result = resolve_document_and_registry_fields(
            session, "X", "Society", ["registry_status_id", "toilet_id"]
        )
        assert "registry_status_id" in result
        assert "toilet_id" not in result

    def test_no_society_name_skips_society_plan_lookup(self):
        session = MagicMock()
        session.execute.return_value.scalar_one_or_none.return_value = None
        result = resolve_document_and_registry_fields(session, "X", None, ["exit_facing_id"])
        assert result == {}


class TestResolveFloorPlanFields:
    def test_reuses_cached_extraction_without_calling_vision_again(self):
        from fde_agent.agent.propguru_document_enrichment import _resolve_floor_plan_fields

        row = MagicMock()
        row.extracted_at = "2026-08-06T00:00:00Z"  # already extracted
        row.extracted_balcony_facing = "East"
        row.extracted_sunlight_direction = "Good morning sun"
        row.extraction_confidence = 0.7
        row.extraction_notes = "cached reasoning"
        row.document_key = "floor_plans/X.jpg"
        session = _session_returning(row)

        with patch(
            "fde_agent.agent.propguru_document_enrichment._run_floor_plan_extraction"
        ) as mock_extract:
            result = _resolve_floor_plan_fields(
                session, "X", {"balcony_facing_id", "sunlight_score"}
            )
            mock_extract.assert_not_called()

        assert result["balcony_facing_id"]["value"] == "East"
        assert result["balcony_facing_id"]["source_type"] == "floor_plan_vision"
        assert result["sunlight_score"]["value"] == "Good morning sun"

    def test_no_row_returns_empty(self):
        session = _session_returning(None)
        from fde_agent.agent.propguru_document_enrichment import _resolve_floor_plan_fields

        result = _resolve_floor_plan_fields(session, "X", {"balcony_facing_id"})
        assert result == {}

    def test_failed_extraction_reports_found_false_with_reason(self):
        from fde_agent.agent.propguru_document_enrichment import _resolve_floor_plan_fields

        row = MagicMock()
        row.extracted_at = "2026-08-06T00:00:00Z"
        row.extracted_balcony_facing = None
        row.extracted_sunlight_direction = None
        row.extraction_confidence = None
        row.extraction_notes = None
        session = _session_returning(row)

        with patch("fde_agent.agent.propguru_document_enrichment._run_floor_plan_extraction"):
            result = _resolve_floor_plan_fields(session, "X", {"balcony_facing_id"})

        assert result["balcony_facing_id"]["found"] is False
        assert "insufficient" in result["balcony_facing_id"]["notes"].lower()
