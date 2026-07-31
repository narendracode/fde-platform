"""Unit tests for Propguru inventory duplicate resolution and deal intake
(Phases 2-3 — no DB, no network).

_compute_canonical_assignments and the Phase 3 intake helpers are pure
functions (see inventory.py) — these tests construct plain
PropguruInventoryReference instances directly, never touching a database or
MySQL. Run with: uv run pytest tests/test_propguru_inventory.py -v
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fde_agent.api.routes.propguru.inventory import (
    ENRICHMENT_STALENESS_DAYS,
    _address_line1_for,
    _apply_builder_enrichment_fallback,
    _compute_canonical_assignments,
    _deal_code_for,
    _filter_inventory_by_deal_status,
    _filter_inventory_by_readiness,
    _filter_inventory_by_search,
    _group_key,
    _mandatory_fields_missing,
    _paginate_items,
    _property_code_for,
    evaluate_inventory_readiness,
)
from fde_agent.db.models import PropguruInventoryReference


def _row(inventory_id: str, **overrides) -> PropguruInventoryReference:
    defaults = dict(
        inventory_id=inventory_id,
        inventory_name="Test Unit",
        inventory_description="A flat",
        flat_number="A-101",
        floor_number=3,
        total_floor=10,
        initial_customer_asking_price=8_500_000.0,
        poc_type_id=1,
        society_name_id=100,
        society_tower_id=1,
        valuation_blocked_reason=None,
    )
    defaults.update(overrides)
    return PropguruInventoryReference(**defaults)


class TestGroupKey:
    def test_same_unit_same_key(self):
        a = _row("INV-1", society_name_id=100, society_tower_id=1, flat_number="A-101")
        b = _row("INV-2", society_name_id=100, society_tower_id=1, flat_number="a-101 ")
        assert _group_key(a) == _group_key(b)  # whitespace/case-insensitive

    def test_different_flat_different_key(self):
        a = _row("INV-1", flat_number="A-101")
        b = _row("INV-2", flat_number="A-102")
        assert _group_key(a) != _group_key(b)

    def test_different_tower_different_key(self):
        a = _row("INV-1", society_tower_id=1)
        b = _row("INV-2", society_tower_id=2)
        assert _group_key(a) != _group_key(b)


class TestMandatoryFieldsMissing:
    def test_complete_row_has_no_missing_fields(self):
        assert _mandatory_fields_missing(_row("INV-1")) == []

    def test_missing_floor_number_detected(self):
        assert "floor_number" in _mandatory_fields_missing(_row("INV-1", floor_number=None))

    def test_zero_floor_number_not_flagged_missing(self):
        # Ground floor (0) is a valid value, not a missing one — must not be
        # treated the same as None just because it's falsy.
        assert "floor_number" not in _mandatory_fields_missing(_row("INV-1", floor_number=0))

    def test_valuation_blocked_flagged(self):
        missing = _mandatory_fields_missing(_row("INV-1", valuation_blocked_reason="pending legal review"))
        assert any("valuation_blocked_reason" in m for m in missing)


class TestCanonicalAssignment:
    def test_singleton_is_trivially_canonical(self):
        rows = [_row("INV-1")]
        _compute_canonical_assignments(rows)
        assert rows[0].is_canonical is True
        assert rows[0].canonical_inventory_id is None
        assert rows[0].duplicate_group_key is not None
        assert "no duplicates" in rows[0].canonical_selection_reason.lower()

    def test_lowest_price_wins_among_valid_candidates(self):
        rows = [
            _row("INV-1", initial_customer_asking_price=9_000_000.0),
            _row("INV-2", initial_customer_asking_price=8_500_000.0),
            _row("INV-3", initial_customer_asking_price=9_500_000.0),
        ]
        _compute_canonical_assignments(rows)
        canonical = [r for r in rows if r.is_canonical]
        assert len(canonical) == 1
        assert canonical[0].inventory_id == "INV-2"
        for r in rows:
            if r.inventory_id != "INV-2":
                assert r.canonical_inventory_id == "INV-2"
        assert "INV-2" in canonical[0].canonical_selection_reason or "lowest asking price" in canonical[0].canonical_selection_reason

    def test_incomplete_candidate_excluded_even_if_cheapest(self):
        rows = [
            _row("INV-1", initial_customer_asking_price=8_000_000.0, floor_number=None),  # cheapest but incomplete
            _row("INV-2", initial_customer_asking_price=9_000_000.0),
        ]
        _compute_canonical_assignments(rows)
        canonical = [r for r in rows if r.is_canonical]
        assert len(canonical) == 1
        assert canonical[0].inventory_id == "INV-2"
        assert "INV-1" in canonical[0].canonical_selection_reason
        assert "excluded" in canonical[0].canonical_selection_reason.lower()

    def test_valuation_blocked_candidate_excluded(self):
        rows = [
            _row("INV-1", initial_customer_asking_price=7_000_000.0, valuation_blocked_reason="legal hold"),
            _row("INV-2", initial_customer_asking_price=9_000_000.0),
        ]
        _compute_canonical_assignments(rows)
        canonical = [r for r in rows if r.is_canonical]
        assert canonical[0].inventory_id == "INV-2"

    def test_all_candidates_incomplete_none_canonical(self):
        rows = [
            _row("INV-1", floor_number=None),
            _row("INV-2", poc_type_id=None),
        ]
        _compute_canonical_assignments(rows)
        assert all(not r.is_canonical for r in rows)
        assert all(r.canonical_inventory_id is None for r in rows)
        assert "none promotable" in rows[0].canonical_selection_reason.lower()

    def test_unrelated_units_do_not_interfere(self):
        rows = [
            _row("INV-1", society_name_id=100, flat_number="A-101", initial_customer_asking_price=9_000_000.0),
            _row("INV-2", society_name_id=100, flat_number="A-101", initial_customer_asking_price=8_500_000.0),
            _row("INV-3", society_name_id=200, flat_number="B-202", initial_customer_asking_price=1_000_000.0),
        ]
        _compute_canonical_assignments(rows)
        # INV-3 is in a different unit entirely — must be its own singleton, unaffected
        # by INV-1/INV-2's price comparison despite having the lowest price overall.
        inv3 = next(r for r in rows if r.inventory_id == "INV-3")
        assert inv3.is_canonical is True
        assert "no duplicates" in inv3.canonical_selection_reason.lower()
        canonical_group1 = [r for r in rows if r.inventory_id in ("INV-1", "INV-2") and r.is_canonical]
        assert len(canonical_group1) == 1
        assert canonical_group1[0].inventory_id == "INV-2"


class TestDealIntakeHelpers:
    """Phase 3 — pure field-mapping helpers used by create_deal_from_inventory."""

    def test_property_code_deterministic_and_prefixed(self):
        assert _property_code_for("KHFN0376") == "PROP-KHFN0376"

    def test_deal_code_deterministic_and_prefixed(self):
        assert _deal_code_for("KHFN0376") == "DEAL-KHFN0376"

    def test_property_and_deal_codes_fit_column_limit(self):
        # propguru_properties.property_code / propguru_deals.deal_code are
        # String(30) — real MySQL inventory_id values are <=8 chars (verified
        # against crm.sql), but guard the assumption explicitly.
        long_id = "X" * 21  # worst case still observed in the real dump is 8 chars
        assert len(_property_code_for(long_id)) <= 30
        assert len(_deal_code_for(long_id)) <= 30

    def test_address_prefers_flat_and_society(self):
        ref = _row("INV-1", flat_number="A-101")
        ref.society_name = "Green Meadows"
        assert _address_line1_for(ref) == "A-101, Green Meadows"

    def test_address_falls_back_to_inventory_name_when_flat_and_society_missing(self):
        ref = _row("INV-1", flat_number=None)
        ref.society_name = None
        ref.inventory_name = "Some Unit"
        assert _address_line1_for(ref) == "Some Unit"

    def test_address_falls_back_to_inventory_id_as_last_resort(self):
        ref = _row("INV-1", flat_number=None)
        ref.society_name = None
        ref.inventory_name = None
        assert _address_line1_for(ref) == "INV-1"


class TestInventoryReadiness:
    def test_never_enriched_not_ready(self):
        result = evaluate_inventory_readiness(0, None)
        assert result["ready"] is False
        assert result["status"] == "synced"

    def test_fresh_enrichment_ready(self):
        now = datetime(2026, 1, 1, tzinfo=UTC)
        scraped_at = now - timedelta(days=1)
        result = evaluate_inventory_readiness(5, scraped_at, now=now)
        assert result["ready"] is True
        assert result["status"] == "ready"
        assert result["reason"] is None

    def test_stale_enrichment_not_ready(self):
        now = datetime(2026, 1, 1, tzinfo=UTC)
        scraped_at = now - timedelta(days=ENRICHMENT_STALENESS_DAYS + 1)
        result = evaluate_inventory_readiness(5, scraped_at, now=now)
        assert result["ready"] is False
        assert result["status"] == "stale"
        assert "days old" in result["reason"]

    def test_boundary_exactly_at_staleness_window_still_ready(self):
        now = datetime(2026, 1, 1, tzinfo=UTC)
        scraped_at = now - timedelta(days=ENRICHMENT_STALENESS_DAYS)
        result = evaluate_inventory_readiness(5, scraped_at, now=now)
        assert result["ready"] is True

    def test_enrichment_count_with_no_scraped_at_still_ready(self):
        # defensive case — shouldn't happen in practice (scraped_at has a
        # server_default), but a missing timestamp shouldn't crash staleness math.
        result = evaluate_inventory_readiness(3, None)
        assert result["ready"] is True

    def test_defaults_now_when_omitted(self):
        # exercises the `now = now or datetime.now(UTC)` branch directly —
        # just confirm it doesn't raise and returns a sane, fresh-looking result.
        result = evaluate_inventory_readiness(2, datetime.now(UTC))
        assert result["ready"] is True


def _item(**overrides) -> dict:
    defaults = dict(
        inventory_id="INV-1", inventory_name="Prestige Tech Vista", society_name="Prestige Tech Vista",
        locality_name="Whitefield", builder="Prestige", readiness={"status": "ready", "ready": True},
    )
    defaults.update(overrides)
    return defaults


class TestFilterInventoryBySearch:
    def test_no_search_returns_all(self):
        items = [_item(inventory_id="A"), _item(inventory_id="B")]
        assert _filter_inventory_by_search(items, None) == items
        assert _filter_inventory_by_search(items, "") == items
        assert _filter_inventory_by_search(items, "   ") == items

    def test_matches_inventory_id(self):
        items = [_item(inventory_id="KHFN0376"), _item(inventory_id="OTHER1")]
        result = _filter_inventory_by_search(items, "khfn")
        assert [i["inventory_id"] for i in result] == ["KHFN0376"]

    def test_matches_society_name_case_insensitive(self):
        items = [_item(inventory_id="A", society_name="Green Meadows"), _item(inventory_id="B", society_name="Blue Hills")]
        result = _filter_inventory_by_search(items, "GREEN")
        assert [i["inventory_id"] for i in result] == ["A"]

    def test_matches_locality_name(self):
        items = [_item(inventory_id="A", locality_name="Koramangala"), _item(inventory_id="B", locality_name="Indiranagar")]
        result = _filter_inventory_by_search(items, "kora")
        assert [i["inventory_id"] for i in result] == ["A"]

    def test_matches_builder(self):
        items = [_item(inventory_id="A", builder="Sobha"), _item(inventory_id="B", builder="Brigade")]
        result = _filter_inventory_by_search(items, "sobha")
        assert [i["inventory_id"] for i in result] == ["A"]

    def test_no_match_returns_empty(self):
        items = [_item(inventory_id="A")]
        assert _filter_inventory_by_search(items, "nonexistent") == []

    def test_handles_missing_or_none_fields_without_crashing(self):
        items = [_item(inventory_id="A", builder=None, locality_name=None)]
        result = _filter_inventory_by_search(items, "a")
        assert len(result) == 1


class TestFilterInventoryByReadiness:
    def test_no_readiness_returns_all(self):
        items = [_item(readiness={"status": "ready"}), _item(readiness={"status": "stale"})]
        assert _filter_inventory_by_readiness(items, None) == items

    def test_filters_to_matching_status(self):
        items = [
            _item(inventory_id="A", readiness={"status": "ready"}),
            _item(inventory_id="B", readiness={"status": "stale"}),
            _item(inventory_id="C", readiness={"status": "synced"}),
        ]
        result = _filter_inventory_by_readiness(items, "stale")
        assert [i["inventory_id"] for i in result] == ["B"]

    def test_handles_missing_readiness_without_crashing(self):
        items = [_item(inventory_id="A", readiness=None)]
        assert _filter_inventory_by_readiness(items, "ready") == []


class TestPaginateItems:
    def test_first_page(self):
        items = list(range(10))
        page_items, total_pages = _paginate_items(items, page=1, page_size=4)
        assert page_items == [0, 1, 2, 3]
        assert total_pages == 3

    def test_middle_page(self):
        items = list(range(10))
        page_items, total_pages = _paginate_items(items, page=2, page_size=4)
        assert page_items == [4, 5, 6, 7]

    def test_last_partial_page(self):
        items = list(range(10))
        page_items, total_pages = _paginate_items(items, page=3, page_size=4)
        assert page_items == [8, 9]

    def test_out_of_range_page_clamps_to_last(self):
        items = list(range(10))
        page_items, total_pages = _paginate_items(items, page=99, page_size=4)
        assert page_items == [8, 9]
        assert total_pages == 3

    def test_page_zero_clamps_to_first(self):
        items = list(range(10))
        page_items, total_pages = _paginate_items(items, page=0, page_size=4)
        assert page_items == [0, 1, 2, 3]

    def test_empty_items(self):
        page_items, total_pages = _paginate_items([], page=1, page_size=4)
        assert page_items == []
        assert total_pages == 1

    def test_exact_multiple_of_page_size(self):
        items = list(range(8))
        page_items, total_pages = _paginate_items(items, page=2, page_size=4)
        assert page_items == [4, 5, 6, 7]
        assert total_pages == 2


class TestApplyBuilderEnrichmentFallback:
    def test_keeps_mirror_value_when_present(self):
        item = {"builder": "Prestige"}
        _apply_builder_enrichment_fallback(item, "Some Scraped Builder")
        assert item["builder"] == "Prestige"
        assert item["builder_source"] == "mirror"

    def test_falls_back_when_mirror_is_empty_string(self):
        # real data: inventory_societies.builder can be "" not just None
        item = {"builder": ""}
        _apply_builder_enrichment_fallback(item, "Gaurs Group")
        assert item["builder"] == "Gaurs Group"
        assert item["builder_source"] == "enrichment"

    def test_falls_back_when_mirror_is_none(self):
        item = {"builder": None}
        _apply_builder_enrichment_fallback(item, "Gaurs Group")
        assert item["builder"] == "Gaurs Group"
        assert item["builder_source"] == "enrichment"

    def test_no_enrichment_value_leaves_blank_as_mirror(self):
        item = {"builder": ""}
        _apply_builder_enrichment_fallback(item, None)
        assert item["builder"] == ""
        assert item["builder_source"] == "mirror"

    def test_missing_builder_key_treated_as_empty(self):
        item = {}
        _apply_builder_enrichment_fallback(item, "Gaurs Group")
        assert item["builder"] == "Gaurs Group"
        assert item["builder_source"] == "enrichment"


class TestFilterInventoryByDealStatus:
    def test_none_returns_all(self):
        items = [{"linked_deal_id": "x"}, {"linked_deal_id": None}]
        assert _filter_inventory_by_deal_status(items, None) == items

    def test_true_keeps_only_linked(self):
        items = [
            {"inventory_id": "A", "linked_deal_id": "deal-1"},
            {"inventory_id": "B", "linked_deal_id": None},
        ]
        result = _filter_inventory_by_deal_status(items, True)
        assert [i["inventory_id"] for i in result] == ["A"]

    def test_false_keeps_only_unlinked(self):
        items = [
            {"inventory_id": "A", "linked_deal_id": "deal-1"},
            {"inventory_id": "B", "linked_deal_id": None},
        ]
        result = _filter_inventory_by_deal_status(items, False)
        assert [i["inventory_id"] for i in result] == ["B"]

    def test_missing_key_treated_as_no_deal(self):
        items = [{"inventory_id": "A"}]
        assert _filter_inventory_by_deal_status(items, False) == items
        assert _filter_inventory_by_deal_status(items, True) == []

    def test_empty_string_treated_as_no_deal(self):
        items = [{"inventory_id": "A", "linked_deal_id": ""}]
        assert _filter_inventory_by_deal_status(items, False) == items
        assert _filter_inventory_by_deal_status(items, True) == []
