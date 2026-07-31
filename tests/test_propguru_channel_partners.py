"""Unit tests for Propguru channel-partner live-MySQL-read helpers
(no DB, no network).

_cp_code_for, _cp_name_for, _cp_row_out, _cp_roles_from_inventory_rows, and
_parse_cp_id are pure functions (see master.py) — these tests construct plain
dicts/sets directly, never touching MySQL or Postgres.
Run with: uv run pytest tests/test_propguru_channel_partners.py -v
"""
from __future__ import annotations

from fde_agent.api.routes.propguru.master import (
    _cp_code_for,
    _cp_name_for,
    _cp_row_out,
    _cp_roles_from_inventory_rows,
    _parse_cp_id,
)


class TestCpCodeFor:
    def test_formats_with_prefix(self):
        assert _cp_code_for(14) == "CP-14"

    def test_large_id(self):
        assert _cp_code_for(1000001) == "CP-1000001"


class TestCpNameFor:
    def test_prefers_business_name(self):
        row = {"cp_id": 14, "business_name": "SRG INFRA", "first_name": "Balbir", "last_name": ""}
        assert _cp_name_for(row) == "SRG INFRA"

    def test_falls_back_to_full_name_when_no_business_name(self):
        row = {"cp_id": 21, "business_name": None, "first_name": "Rohit", "last_name": "Kumar"}
        assert _cp_name_for(row) == "Rohit Kumar"

    def test_falls_back_to_first_name_only_when_last_name_missing(self):
        row = {"cp_id": 19, "business_name": None, "first_name": "Nancy", "last_name": None}
        assert _cp_name_for(row) == "Nancy"

    def test_falls_back_to_cp_id_when_nothing_available(self):
        row = {"cp_id": 99, "business_name": None, "first_name": None, "last_name": None}
        assert _cp_name_for(row) == "CP #99"

    def test_blank_business_name_treated_as_missing(self):
        # real sample data has business_name="" for some Individual-structure CPs
        row = {"cp_id": 21, "business_name": "", "first_name": "Rohit", "last_name": "Kumar"}
        assert _cp_name_for(row) == "Rohit Kumar"


class TestCpRolesFromInventoryRows:
    def test_sourcing_only(self):
        roles = _cp_roles_from_inventory_rows({1, 2}, set())
        assert roles == {1: "sourcing", 2: "sourcing"}

    def test_selling_only(self):
        roles = _cp_roles_from_inventory_rows(set(), {3})
        assert roles == {3: "distribution"}

    def test_both_sides(self):
        roles = _cp_roles_from_inventory_rows({5}, {5})
        assert roles == {5: "both"}

    def test_mixed(self):
        roles = _cp_roles_from_inventory_rows({1, 5}, {5, 9})
        assert roles == {1: "sourcing", 5: "both", 9: "distribution"}

    def test_empty(self):
        assert _cp_roles_from_inventory_rows(set(), set()) == {}


class TestCpRowOut:
    def test_full_row(self):
        row = {
            "cp_id": 14, "business_name": "SRG INFRA", "first_name": "Balbir", "last_name": "",
            "mobile_number": 9891142908, "email_id": "srg@example.com",
            "activated": 1, "city_name": "Delhi",
        }
        out = _cp_row_out(row, "sourcing")
        assert out["cp_code"] == "CP-14"
        assert out["name"] == "SRG INFRA"
        assert out["cp_type"] == "sourcing"
        assert out["phone"] == "9891142908"
        assert out["email"] == "srg@example.com"
        assert out["city"] == "Delhi"
        assert out["status"] == "active"
        assert out["commission_pct"] is None
        assert out["source"] == "crm"

    def test_defaults_to_sourcing_role_when_unlinked(self):
        row = {"cp_id": 1, "business_name": "X", "first_name": None, "last_name": None,
               "mobile_number": None, "email_id": None, "activated": 0, "city_name": None}
        out = _cp_row_out(row, None)
        assert out["cp_type"] == "sourcing"

    def test_inactive_status(self):
        row = {"cp_id": 1, "business_name": "X", "first_name": None, "last_name": None,
               "mobile_number": None, "email_id": None, "activated": 0, "city_name": None}
        out = _cp_row_out(row, "sourcing")
        assert out["status"] == "inactive"

    def test_missing_mobile_number_is_none_not_zero(self):
        row = {"cp_id": 1, "business_name": "X", "first_name": None, "last_name": None,
               "mobile_number": None, "email_id": None, "activated": 1, "city_name": None}
        out = _cp_row_out(row, "sourcing")
        assert out["phone"] is None


class TestParseCpId:
    def test_parses_standard_code(self):
        assert _parse_cp_id("CP-14") == 14

    def test_case_insensitive_prefix(self):
        assert _parse_cp_id("cp-14") == 14

    def test_bare_numeric_id(self):
        assert _parse_cp_id("14") == 14

    def test_non_numeric_returns_none(self):
        assert _parse_cp_id("not-a-cp") is None

    def test_empty_string_returns_none(self):
        assert _parse_cp_id("") is None
