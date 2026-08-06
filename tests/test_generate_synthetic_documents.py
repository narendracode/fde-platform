"""Unit tests for the synthetic document/registry manifest generator
(design doc §54, scripts/generate_synthetic_documents.py). All targeted
functions are pure (seeded-hash based) — no DB, no filesystem I/O.
Run with: uv run pytest tests/test_generate_synthetic_documents.py -v
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from generate_synthetic_documents import (  # noqa: E402
    _generate_society_entry,
    _generate_unit_entry,
    _pick,
    _stable_int,
)


class TestStableInt:
    def test_deterministic_across_calls(self):
        assert _stable_int("ABC123", "registry-status") == _stable_int("ABC123", "registry-status")

    def test_different_inputs_usually_differ(self):
        assert _stable_int("ABC123", "registry-status") != _stable_int("XYZ999", "registry-status")

    def test_different_seed_parts_change_result(self):
        assert _stable_int("ABC123", "a") != _stable_int("ABC123", "b")

    def test_non_negative(self):
        for inv_id in ("A1", "ZZZ999", "0000", "extremely-long-inventory-id-string"):
            assert _stable_int(inv_id, "x") >= 0


class TestPick:
    def test_always_returns_an_option(self):
        options = ["North", "South", "East", "West"]
        for inv_id in ("A", "B", "C", "D", "E"):
            assert _pick(options, inv_id) in options

    def test_deterministic(self):
        options = ["a", "b", "c"]
        assert _pick(options, "seed1", "seed2") == _pick(options, "seed1", "seed2")


class TestGenerateUnitEntry:
    def test_deterministic_full_regeneration(self):
        e1 = _generate_unit_entry("ABC123", 5_000_000)
        e2 = _generate_unit_entry("ABC123", 5_000_000)
        assert e1 == e2

    def test_orientation_hint_mentions_entrance_and_balcony(self):
        entry = _generate_unit_entry("ABC123", 5_000_000)
        assert "entrance" in entry["orientation_hint"].lower()
        assert "balcony" in entry["orientation_hint"].lower()

    def test_registered_status_has_all_registry_fields(self):
        # Find an inventory_id that deterministically lands on "Registered"
        # (3/6 weight) rather than special-casing the hash — try a few.
        found_registered = False
        for i in range(20):
            entry = _generate_unit_entry(f"SEED{i}", 5_000_000)
            if entry["registry"]["status"] == "Registered":
                found_registered = True
                assert entry["registry"]["last_registry_year"] is not None
                assert entry["registry"]["last_registry_month"] is not None
                assert entry["registry"]["registry_maxima"] is not None
                assert 2018 <= entry["registry"]["last_registry_year"] <= 2025
                assert 1 <= entry["registry"]["last_registry_month"] <= 12
        assert found_registered, "expected at least one Registered case in 20 samples"

    def test_not_registered_or_pending_has_null_registry_fields(self):
        found_not_registered = False
        for i in range(20):
            entry = _generate_unit_entry(f"SEED{i}", 5_000_000)
            if entry["registry"]["status"] != "Registered":
                found_not_registered = True
                assert entry["registry"]["last_registry_year"] is None
                assert entry["registry"]["last_registry_month"] is None
                assert entry["registry"]["registry_maxima"] is None
        assert found_not_registered, "expected at least one non-Registered case in 20 samples"

    def test_registry_maxima_below_asking_price_when_registered(self):
        for i in range(20):
            entry = _generate_unit_entry(f"SEED{i}", 10_000_000)
            maxima = entry["registry"]["registry_maxima"]
            if maxima is not None:
                assert maxima < 10_000_000
                assert maxima > 0

    def test_none_asking_price_leaves_maxima_none_even_if_registered(self):
        for i in range(20):
            entry = _generate_unit_entry(f"SEED{i}", None)
            if entry["registry"]["status"] == "Registered":
                assert entry["registry"]["registry_maxima"] is None


class TestGenerateSocietyEntry:
    def test_includes_society_name(self):
        entry = _generate_society_entry("Gaur 11th Avenue")
        assert "Gaur 11th Avenue" in entry["tower_hint"]

    def test_deterministic(self):
        assert _generate_society_entry("X") == _generate_society_entry("X")
