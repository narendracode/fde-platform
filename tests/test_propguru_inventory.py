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
    ALL_ENRICHMENT_FIELDS,
    DERIVE_AGENT_CRITERIA,
    ENRICHMENT_FIELD_DESCRIPTIONS,
    ENRICHMENT_STALENESS_DAYS,
    MIRROR_FALLBACK_ENRICHMENT_FIELDS,
    _address_line1_for,
    _apply_builder_enrichment_fallback,
    _apply_mirror_fallback_to_enrichment_display,
    _bedrooms_from_bhk_name,
    _build_location_query_prefix,
    _compute_canonical_assignments,
    _compute_enrichment_todo,
    _compute_property_enrichment_backfill,
    _deal_code_for,
    _filter_inventory_by_deal_status,
    _filter_inventory_by_readiness,
    _filter_inventory_by_search,
    _find_exact_match_url,
    _group_key,
    _mandatory_fields_missing,
    _normalize_enrichment_write,
    _normalize_facing,
    _paginate_items,
    _property_code_for,
    _should_queue_for_review,
    _society_name_tokens,
    _token_present,
    _validate_enrichment_society_match,
    _validate_enrichment_source,
    evaluate_derive_agent_readiness,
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


class TestDeriveAgentReadiness:
    """evaluate_derive_agent_readiness — the mandatory gate (design doc §32).
    Pure — takes a plain set of criterion_codes with at least one row
    (found=True or found=False both count as "attempted"), never touches a DB.
    """

    def test_nothing_attempted_all_six_missing(self):
        result = evaluate_derive_agent_readiness(set())
        assert result["ready"] is False
        assert set(result["missing_agents"]) == set(DERIVE_AGENT_CRITERIA.keys())

    def test_all_six_attempted_ready(self):
        # One code per agent is enough — "attempted" only requires at least
        # one owned code to have a row, not full coverage of every code.
        attempted = {codes[0] for codes in DERIVE_AGENT_CRITERIA.values()}
        result = evaluate_derive_agent_readiness(attempted)
        assert result["ready"] is True
        assert result["missing_agents"] == []

    def test_found_false_row_still_counts_as_attempted(self):
        # A found=False exclusion is still "attempted" for gating purposes —
        # the gate only cares whether the agent ran, not what it found. The
        # caller is responsible for passing every code with ANY row
        # (found True or False) into attempted_criterion_codes; this test
        # confirms the function itself doesn't distinguish the two once given
        # the code.
        attempted = {"CRIT-031"}  # vastu, found=False in practice
        result = evaluate_derive_agent_readiness(attempted)
        assert "propguru-vastu-scorer" not in result["missing_agents"]

    def test_partial_amenity_run_counts_as_attempted(self):
        # Amenity scorer saved only 3 of its 10 owned codes (e.g. an
        # analyst-locked criterion was skipped) — still "attempted", not
        # "never ran," per the plan's explicit "partial run still counts" rule.
        attempted = {"CRIT-001", "CRIT-002", "CRIT-003"}
        result = evaluate_derive_agent_readiness(attempted)
        assert "propguru-amenity-scorer" not in result["missing_agents"]

    def test_five_of_six_ready_one_missing(self):
        attempted = {codes[0] for name, codes in DERIVE_AGENT_CRITERIA.items() if name != "propguru-water-scorer"}
        result = evaluate_derive_agent_readiness(attempted)
        assert result["ready"] is False
        assert result["missing_agents"] == ["propguru-water-scorer"]

    def test_unrelated_codes_dont_satisfy_gate(self):
        # Location criterion codes (pre_evaluate-owned, not a derive agent)
        # must not accidentally satisfy any of the 6 derive-agent checks.
        attempted = {"CRIT-011", "CRIT-019", "CRIT-021"}
        result = evaluate_derive_agent_readiness(attempted)
        assert result["ready"] is False
        assert len(result["missing_agents"]) == 6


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


class TestNormalizeFacing:
    """Design doc §28 — a scraped exit_facing_id must only backfill
    propguru_properties.facing on a strict match against the exact vocabulary
    pre_evaluate's facing_map / propguru-vastu-scorer actually key off.
    Anything ambiguous stays unmapped rather than guessed."""

    def test_exact_lowercase_matches(self):
        for token in ("east", "north", "south", "west", "north_east", "northeast"):
            assert _normalize_facing(token) == token

    def test_case_and_whitespace_normalized(self):
        assert _normalize_facing("  East  ") == "east"
        assert _normalize_facing("NORTH") == "north"

    def test_hyphen_and_space_variants(self):
        assert _normalize_facing("North-East") == "north_east"
        assert _normalize_facing("North East") == "north_east"

    def test_facing_suffix_stripped(self):
        assert _normalize_facing("East facing") == "east"
        assert _normalize_facing("East Facing") == "east"

    def test_ambiguous_text_returns_none_not_a_guess(self):
        assert _normalize_facing("corner unit, faces the main road") is None
        assert _normalize_facing("south-west") is None  # not in the known vocabulary

    def test_none_and_empty_return_none(self):
        assert _normalize_facing(None) is None
        assert _normalize_facing("") is None


class TestComputePropertyEnrichmentBackfill:
    """Design doc §28 — the fix for CRIT-032 Builder Reputation showing
    'builder unknown' despite builder already being enriched: propagate
    enrichment onto propguru_properties, but only into empty columns."""

    def test_fills_empty_builder(self):
        current = {"builder": None, "facing": None}
        enrichment = {"builder": "Gaursons India Ltd"}
        assert _compute_property_enrichment_backfill(current, enrichment) == {
            "builder": "Gaursons India Ltd"
        }

    def test_never_overwrites_existing_builder(self):
        current = {"builder": "Existing Builder", "facing": None}
        enrichment = {"builder": "Some Other Builder"}
        assert _compute_property_enrichment_backfill(current, enrichment) == {}

    def test_empty_string_treated_as_empty(self):
        current = {"builder": "", "facing": None}
        enrichment = {"builder": "Gaursons India Ltd"}
        assert _compute_property_enrichment_backfill(current, enrichment) == {
            "builder": "Gaursons India Ltd"
        }

    def test_fills_facing_via_exit_facing_id(self):
        current = {"builder": None, "facing": None}
        enrichment = {"exit_facing_id": "East facing"}
        assert _compute_property_enrichment_backfill(current, enrichment) == {"facing": "east"}

    def test_ambiguous_facing_not_applied(self):
        current = {"builder": None, "facing": None}
        enrichment = {"exit_facing_id": "faces a green belt"}
        assert _compute_property_enrichment_backfill(current, enrichment) == {}

    def test_both_fields_backfilled_together(self):
        current = {"builder": None, "facing": None}
        enrichment = {"builder": "Gaursons India Ltd", "exit_facing_id": "north"}
        assert _compute_property_enrichment_backfill(current, enrichment) == {
            "builder": "Gaursons India Ltd",
            "facing": "north",
        }

    def test_no_enrichment_available_returns_empty(self):
        current = {"builder": None, "facing": None}
        assert _compute_property_enrichment_backfill(current, {}) == {}


class TestNormalizeEnrichmentWrite:
    """Design doc §30 — the code-level guardrail behind "consistent and
    robust" enrichment. Caught live: the enrichment agent sometimes called
    the save endpoint with found=true (the default) and value="" instead of
    found=false when nothing was found. This must never be trusted to the
    prompt alone."""

    def test_real_value_with_found_true_passes_through(self):
        assert _normalize_enrichment_write("East", True) == ("East", True)

    def test_empty_string_with_found_true_becomes_not_found(self):
        # The exact bug caught live: agent said found=true (default), value=""
        assert _normalize_enrichment_write("", True) == (None, False)

    def test_whitespace_only_value_becomes_not_found(self):
        assert _normalize_enrichment_write("   ", True) == (None, False)

    def test_none_value_with_found_true_becomes_not_found(self):
        assert _normalize_enrichment_write(None, True) == (None, False)

    def test_explicit_found_false_with_value_ignores_the_value(self):
        # A caller saying found=false but still passing a value shouldn't
        # accidentally record that value as if it were found.
        assert _normalize_enrichment_write("some value", False) == ("some value", False)

    def test_value_is_stripped(self):
        assert _normalize_enrichment_write("  East  ", True) == ("East", True)

    def test_none_value_with_found_false_stays_not_found(self):
        assert _normalize_enrichment_write(None, False) == (None, False)


class TestValidateEnrichmentSource:
    """Design doc §42 — housing_listing_range/acre_99_listing_range are tied
    to a SPECIFIC source site by definition, not just a preferred one. Caught
    live: the enrichment agent saved the same 99acres-sourced price into
    both fields for the same inventory, because nothing checked the
    source_url domain matched the field's required site before saving."""

    def test_matching_domain_passes_through(self):
        result = _validate_enrichment_source(
            "housing_listing_range", "₹75L - ₹1.6Cr", True, "https://housing.com/somewhere"
        )
        assert result == ("₹75L - ₹1.6Cr", True)

    def test_wrong_domain_forced_to_not_found(self):
        # The exact bug caught live: a 99acres URL saved into the
        # housing.com-specific field.
        result = _validate_enrichment_source(
            "housing_listing_range", "₹75L - ₹1.6Cr", True, "https://www.99acres.com/some-listing"
        )
        assert result == (None, False)

    def test_missing_source_url_forced_to_not_found(self):
        result = _validate_enrichment_source("housing_listing_range", "₹75L - ₹1.6Cr", True, None)
        assert result == (None, False)

    def test_99acres_field_rejects_housing_com_url(self):
        # The reverse mismatch must also be caught, not just the one observed live.
        result = _validate_enrichment_source(
            "acre_99_listing_range", "₹75L - ₹1.6Cr", True, "https://housing.com/somewhere"
        )
        assert result == (None, False)

    def test_99acres_field_accepts_99acres_url(self):
        result = _validate_enrichment_source(
            "acre_99_listing_range", "₹75L - ₹1.6Cr", True, "https://www.99acres.com/some-listing"
        )
        assert result == ("₹75L - ₹1.6Cr", True)

    def test_field_with_no_required_domain_is_untouched(self):
        # e.g. total_floor has no site restriction at all.
        result = _validate_enrichment_source(
            "total_floor", "20", True, "https://www.magicbricks.com/somewhere"
        )
        assert result == ("20", True)

    def test_already_not_found_is_left_alone(self):
        # found=False with no value — nothing to validate a source against.
        result = _validate_enrichment_source("housing_listing_range", None, False, None)
        assert result == (None, False)

    def test_case_insensitive_domain_match(self):
        result = _validate_enrichment_source(
            "housing_listing_range", "₹75L - ₹1.6Cr", True, "https://Housing.COM/somewhere"
        )
        assert result == ("₹75L - ₹1.6Cr", True)

    def test_source_title_alone_can_pass_when_url_is_opaque(self):
        # Design doc §52 — a Gemini grounding citation's source_url is a
        # Google redirect URL that never contains the real domain even when
        # the page genuinely is from the required site; the model's own
        # reported source_title is where that attribution shows up instead.
        result = _validate_enrichment_source(
            "acre_99_listing_range",
            "₹75L - ₹1.6Cr",
            True,
            "https://vertexaisearch.cloud.google.com/grounding-api-redirect/abc123",
            "Birla Navya Resale in Sector 63A Gurgaon - 99acres.com",
        )
        assert result == ("₹75L - ₹1.6Cr", True)

    def test_neither_url_nor_title_matching_is_rejected(self):
        result = _validate_enrichment_source(
            "acre_99_listing_range",
            "₹75L - ₹1.6Cr",
            True,
            "https://vertexaisearch.cloud.google.com/grounding-api-redirect/abc123",
            "Birla Navya Resale in Sector 63A Gurgaon - MagicBricks.com",
        )
        assert result == (None, False)

    def test_url_match_still_works_when_title_is_none(self):
        # Backward compatible — every pre-§52 call site never passed a title.
        result = _validate_enrichment_source(
            "housing_listing_range", "₹75L - ₹1.6Cr", True, "https://housing.com/somewhere", None
        )
        assert result == ("₹75L - ₹1.6Cr", True)


class TestSocietyNameTokens:
    def test_splits_and_lowercases(self):
        assert _society_name_tokens("Birla Navya Amoda 2") == ["birla", "navya", "amoda", "2"]

    def test_drops_stopwords(self):
        assert _society_name_tokens("The Gaur City by Gaurs") == ["gaur", "city", "gaurs"]

    def test_drops_single_char_noise(self):
        assert _society_name_tokens("Gaur - 11th Avenue") == ["gaur", "11th", "avenue"]

    def test_ordinal_and_avenue_both_kept(self):
        # Real sibling-society case from the live dataset — "avenue" alone
        # isn't distinguishing (5 different Gaur "Avenue" societies exist),
        # but it must still be a required token, not dropped.
        assert _society_name_tokens("Gaur 14th Avenue") == ["gaur", "14th", "avenue"]


class TestValidateEnrichmentSocietyMatch:
    """Design doc §43 — a source can be on the right site (§42 already
    covers that) and still describe a DIFFERENT sibling project under the
    same shared builder brand. Caught live: 'Birla Navya Amoda 2' enrichment
    accepted a 99acres page for 'Birla Navya Avik' (different project,
    same brand) and a RERA page for 'Birla Navya' in Sector 71 (different
    sector entirely) — both genuinely about 'Birla Navya' something, wrong
    specific project either way."""

    SOCIETY = "Birla Navya Amoda 2"

    def test_correct_project_url_passes_through(self):
        result = _validate_enrichment_society_match(
            self.SOCIETY,
            "unit_size_id",
            "876 - 3878 sqft",
            True,
            "https://birlahomes.co.in/birla-navya-amoda-2-gurugram",
        )
        assert result == ("876 - 3878 sqft", True)

    def test_sibling_project_url_forced_to_not_found(self):
        # The exact bug caught live: a 99acres page for "Avik" (a different
        # Birla Navya phase), not "Amoda 2".
        result = _validate_enrichment_society_match(
            self.SOCIETY,
            "acre_99_listing_range",
            "₹4.36 Cr - ₹6.68 Cr",
            True,
            "https://www.99acres.com/birla-navya-avik-sector-63a-gurgaon-npxid-r409743",
        )
        assert result == (None, False)

    def test_wrong_sector_same_brand_forced_to_not_found(self):
        # The second bug caught live: a RERA page for "Birla Navya" in
        # Sector 71 — same brand, no "amoda" token anywhere.
        result = _validate_enrichment_society_match(
            self.SOCIETY,
            "registry_status_id",
            "Registered",
            True,
            "https://sitesetu.app/rera/delhi/delhi/birla-navya",
        )
        assert result == (None, False)

    def test_builder_field_is_exempt(self):
        # Builder is legitimately brand-level — shared across every sibling
        # project under "Birla Navya" — so a generic brand page is a valid
        # source for this one field specifically.
        result = _validate_enrichment_society_match(
            self.SOCIETY,
            "builder",
            "Birla Estates Private Limited",
            True,
            "https://www.birlaestates.com/birla-navya-gurugram",
        )
        assert result == ("Birla Estates Private Limited", True)

    def test_generic_brand_page_rejected_for_non_exempt_field(self):
        # The same generic page is NOT good enough for a project-specific
        # fact like total_floor, which can genuinely differ between siblings.
        result = _validate_enrichment_society_match(
            self.SOCIETY,
            "total_floor",
            "4",
            True,
            "https://www.birlaestates.com/birla-navya-gurugram",
        )
        assert result == (None, False)

    def test_already_not_found_left_alone(self):
        result = _validate_enrichment_society_match(self.SOCIETY, "total_floor", None, False, None)
        assert result == (None, False)

    def test_unknown_society_name_is_a_noop(self):
        # No society context to check against — pass through rather than
        # blocking every save for a property whose reference row is thin.
        result = _validate_enrichment_society_match(
            None, "total_floor", "20", True, "https://example.com/anything"
        )
        assert result == ("20", True)

    def test_real_gaur_sibling_collision_correctly_distinguished(self):
        # Real data from the live dataset: "Gaur 11th Avenue" vs "Gaur 14th
        # Avenue" are different societies sharing 2 of 3 tokens.
        result = _validate_enrichment_society_match(
            "Gaur 14th Avenue",
            "total_floor",
            "20",
            True,
            "https://www.99acres.com/gaur-11th-avenue-sector-16c-greater-noida-npxid-r112719",
        )
        assert result == (None, False)

    def test_real_gaur_matching_url_passes(self):
        result = _validate_enrichment_society_match(
            "Gaur 11th Avenue",
            "total_floor",
            "20",
            True,
            "https://www.99acres.com/gaur-11th-avenue-sector-16c-greater-noida-npxid-r112719",
        )
        assert result == ("20", True)

    def test_opaque_url_but_matching_title_passes(self):
        # Design doc §45 — the real bug: a YouTube video specifically about
        # "Birla Navya Amoda 2" (transcript explicitly states "three covered
        # car parks with your unit") has an opaque URL with zero
        # distinguishing text — title is the ONLY place the match exists.
        result = _validate_enrichment_society_match(
            self.SOCIETY,
            "covered_parking",
            "3",
            True,
            "https://www.youtube.com/watch?v=OD7-4a2Cg_s",
            "3BHK • Birla Navya Amoda 2 | Sector 63A, Golf Course Extension Road",
        )
        assert result == ("3", True)

    def test_opaque_url_and_nonmatching_title_still_rejected(self):
        # An opaque URL doesn't get a free pass just because a title exists —
        # the title itself must still contain every distinguishing token.
        result = _validate_enrichment_society_match(
            self.SOCIETY,
            "covered_parking",
            "3",
            True,
            "https://www.youtube.com/watch?v=someOtherVideo",
            "Birla Navya Avik | Full Home Tour",
        )
        assert result == (None, False)

    def test_matching_url_with_no_title_still_passes(self):
        # Backward-compatible — title is an additional OR path, not a new
        # requirement; a caller that only ever sends source_url (every
        # pre-§45 call site) must keep working exactly as before.
        result = _validate_enrichment_society_match(
            self.SOCIETY,
            "unit_size_id",
            "876 - 3878 sqft",
            True,
            "https://birlahomes.co.in/birla-navya-amoda-2-gurugram",
            None,
        )
        assert result == ("876 - 3878 sqft", True)

    def test_neither_url_nor_title_matching_is_rejected(self):
        result = _validate_enrichment_society_match(
            self.SOCIETY,
            "covered_parking",
            "3",
            True,
            "https://sitesetu.app/rera/delhi/delhi/birla-navya",
            "Birla Navya RERA Registration — Sector 71",
        )
        assert result == (None, False)

    def test_excerpt_alone_can_pass_when_url_and_title_are_generic(self):
        # Real case, design doc §49: a developer's own official project page
        # has a generic URL/title, but its FAQ section explicitly names the
        # sub-project (using the roman numeral "Amoda II" for "Amoda 2").
        excerpt = (
            "Amoda I - Superstructure completed. Amoda II - Superstructure "
            "completed. What are the total no. of floors in each plot at "
            "Birla Navya Gurugram? Each plot consists of Basement + Stilt + "
            "4 Floors + Terrace"
        )
        result = _validate_enrichment_society_match(
            self.SOCIETY,
            "total_floor",
            "4",
            True,
            "https://www.birlaestates.com/birla-navya-gurugram",
            "Birla Navya - Buy 3 BHK & 4 BHK Premium Residential Flat",
            excerpt,
        )
        assert result == ("4", True)

    def test_excerpt_without_distinguishing_words_is_still_rejected(self):
        # The excerpt path is a genuine OR, not a bypass — an excerpt that
        # still only names the shared brand must not pass.
        result = _validate_enrichment_society_match(
            self.SOCIETY,
            "total_floor",
            "4",
            True,
            "https://www.birlaestates.com/birla-navya-gurugram",
            "Birla Navya - Buy 3 BHK & 4 BHK Premium Residential Flat",
            "Birla Navya offers premium floor residences across Gurugram.",
        )
        assert result == (None, False)

    def test_builder_field_still_exempt_regardless_of_excerpt(self):
        result = _validate_enrichment_society_match(
            self.SOCIETY,
            "builder",
            "Birla Estates",
            True,
            "https://www.birlaestates.com/birla-navya-gurugram",
            None,
            None,
        )
        assert result == ("Birla Estates", True)

    def test_registry_database_source_type_exempt_even_with_no_matching_text(self):
        # Design doc §54 — a THIRD kind of exemption: these source_types
        # come from a direct DB lookup keyed by inventory_id, never a search
        # result, so there's nothing to text-match — url/title carry zero
        # society-name tokens on purpose (they describe the DB record, not
        # a web page) and must still pass.
        result = _validate_enrichment_society_match(
            self.SOCIETY,
            "registry_status_id",
            "Registered",
            True,
            None,
            "Registry database record for unit D4E",
            None,
            "registry_database",
        )
        assert result == ("Registered", True)

    def test_floor_plan_vision_source_type_exempt(self):
        result = _validate_enrichment_society_match(
            self.SOCIETY,
            "balcony_facing_id",
            "East",
            True,
            None,
            "Unit floor plan document (unit OWNER2403)",
            None,
            "floor_plan_vision",
        )
        assert result == ("East", True)

    def test_society_plan_vision_source_type_exempt(self):
        result = _validate_enrichment_society_match(
            self.SOCIETY,
            "exit_facing_id",
            "South-East",
            True,
            None,
            f"Society layout plan document ({self.SOCIETY})",
            None,
            "society_plan_vision",
        )
        assert result == ("South-East", True)

    def test_unrelated_source_type_still_enforces_the_check(self):
        # The exemption is scoped to specific source_types only — a normal
        # web_search source for the same field must still be rejected on a
        # sibling-project mismatch exactly as before this change.
        result = _validate_enrichment_society_match(
            self.SOCIETY,
            "registry_status_id",
            "Registered",
            True,
            "https://sitesetu.app/rera/delhi/delhi/birla-navya",
            None,
            None,
            "web_search",
        )
        assert result == (None, False)


class TestTokenPresent:
    def test_plain_substring_match(self):
        assert _token_present("amoda", "birla navya amoda 2 gurugram") is True

    def test_plain_substring_no_match(self):
        assert _token_present("avik", "birla navya amoda 2 gurugram") is False

    def test_roman_numeral_matches_digit_token(self):
        assert _token_present("2", "amoda ii superstructure completed") is True

    def test_roman_numeral_four(self):
        assert _token_present("4", "this is phase iv of the township") is True

    def test_roman_numeral_uses_word_boundary_not_bare_substring(self):
        # "ii" must not match inside unrelated words like "skiing"/"building".
        assert _token_present("2", "we went skiing near a tall building") is False

    def test_roman_numeral_word_boundary_avoids_iv_inside_drive(self):
        assert _token_present("4", "a long drive through the city") is False

    def test_digit_token_still_matches_plain_digit(self):
        assert _token_present("2", "amoda 2 sector 63a") is True

    def test_non_numeric_token_has_no_roman_fallback(self):
        assert _token_present("amoda", "amoda ii project") is True  # substring still matches
        assert _token_present("avik", "amoda ii project") is False


class TestBuildLocationQueryPrefix:
    """Design doc §44 — a real, live-observed bug: locality_name and
    micro_market_name can describe genuinely overlapping ground (e.g. a
    locality name that folds in a pincode alongside a micro-market name
    that's already "Sector 63A"), producing a redundant, search-quality-
    degrading query string. Caught live: the resulting duplicated query
    missed a source a cleaner query found immediately."""

    def test_no_overlap_keeps_everything_in_order(self):
        result = _build_location_query_prefix(
            "Gaur 11th Avenue", "Gaur City", "Sector 16C Greater Noida West", "Ghaziabad"
        )
        # "Gaur" recurs (society vs. micro-market) and is correctly kept only
        # once — this is real, already-present overlap in the live dataset's
        # own naming (not the reported bug), so it's included deliberately,
        # not an oversight in this test's input.
        assert result == "Gaur 11th Avenue City Sector 16C Greater Noida West Ghaziabad"

    def test_the_exact_reported_duplication_is_removed(self):
        # The real case: micro_market_name="Sector 63A" and
        # locality_name="Sector 63A - 122102" — before the fix this produced
        # "...Sector 63A Sector 63A - 122102..." verbatim in every query.
        result = _build_location_query_prefix(
            "Birla Navya Amoda 2", "Sector 63A", "Sector 63A - 122102", "Gurugram"
        )
        assert result == "Birla Navya Amoda 2 Sector 63A 122102 Gurugram"
        assert result.count("Sector 63A") == 1

    def test_standalone_punctuation_word_is_dropped_not_kept(self):
        result = _build_location_query_prefix("Society", "Area", "Area - 999999", "City")
        assert "-" not in result.split()

    def test_dedup_is_case_insensitive(self):
        result = _build_location_query_prefix("Gaur City", "gaur city", None, "Noida")
        assert result == "Gaur City Noida"

    def test_missing_fields_skipped_cleanly(self):
        result = _build_location_query_prefix(None, "Sector 63A", None, "Gurugram")
        assert result == "Sector 63A Gurugram"

    def test_all_none_returns_empty_string(self):
        assert _build_location_query_prefix(None, None, None, None) == ""


class TestComputeEnrichmentTodo:
    """Design doc §31 — the fix for a real, live-observed bug: the enrichment
    agent was asked to judge "is this field already known" itself from raw
    JSON, and got it wrong (treated builder="" as already-known, silently
    never attempting it, even after the prompt explicitly said empty strings
    count as missing). This function makes that decision in code instead."""

    def test_all_fields_covered(self):
        todo = _compute_enrichment_todo({"builder": "", "total_floor": None, "sunlight_score": None})
        assert set(todo.keys()) == set(ALL_ENRICHMENT_FIELDS)

    def test_empty_string_mirror_field_is_attempt_not_skip(self):
        # The exact bug: "builder": "" must mean ATTEMPT, not SKIP.
        todo = _compute_enrichment_todo({"builder": ""})
        assert todo["builder"] == "ATTEMPT"

    def test_none_mirror_field_is_attempt(self):
        todo = _compute_enrichment_todo({"total_floor": None})
        assert todo["total_floor"] == "ATTEMPT"

    def test_real_mirror_value_is_skip(self):
        todo = _compute_enrichment_todo({"builder": "Gaurs Group"})
        assert todo["builder"].startswith("SKIP")
        assert "Gaurs Group" in todo["builder"]

    def test_regular_field_found_true_is_skip(self):
        detail = {"enrichment": {"toilet_id": {"found": True, "value": "2"}}}
        todo = _compute_enrichment_todo(detail)
        assert todo["toilet_id"].startswith("SKIP")
        assert "2" in todo["toilet_id"]

    def test_regular_field_found_false_is_attempt(self):
        detail = {"enrichment": {"toilet_id": {"found": False, "value": None}}}
        todo = _compute_enrichment_todo(detail)
        assert todo["toilet_id"] == "ATTEMPT"

    def test_regular_field_absent_entirely_is_attempt(self):
        todo = _compute_enrichment_todo({"enrichment": {}})
        assert todo["toilet_id"] == "ATTEMPT"

    def test_mirror_fallback_fields_check_mirror_before_enrichment(self):
        # builder is real in the mirror — must be SKIP even if enrichment
        # also (redundantly) has a found=false row for it.
        detail = {"builder": "Real Builder", "enrichment": {"builder": {"found": False}}}
        todo = _compute_enrichment_todo(detail)
        assert todo["builder"].startswith("SKIP")
        assert "Real Builder" in todo["builder"]

    def test_mirror_fallback_field_falls_through_to_enrichment_when_mirror_empty(self):
        detail = {"builder": "", "enrichment": {"builder": {"found": True, "value": "Scraped Builder"}}}
        todo = _compute_enrichment_todo(detail)
        assert todo["builder"].startswith("SKIP")
        assert "Scraped Builder" in todo["builder"]

    def test_non_mirror_fallback_field_never_reads_top_level(self):
        # toilet_id maps to "toilet_type_name" (design doc §35), not its own
        # key — a stray top-level "toilet_id" key (shouldn't exist in
        # practice) must never be read directly.
        detail = {"toilet_id": "should be ignored", "enrichment": {}}
        todo = _compute_enrichment_todo(detail)
        assert todo["toilet_id"] == "ATTEMPT"

    def test_unit_size_field_reads_resolved_sqft_key_not_its_own_name(self):
        # Design doc §35 — the exact bug this fix addresses: unit_size_id
        # must resolve from the mirror's own "unit_size_sqft" key, not a
        # stray "unit_size_id" (which would hold a raw MySQL FK integer, not
        # the resolved sqft value, if it existed at all).
        detail = {"unit_size_sqft": 1500.0, "enrichment": {}}
        todo = _compute_enrichment_todo(detail)
        assert todo["unit_size_id"].startswith("SKIP")
        assert "1500" in todo["unit_size_id"]

    def test_facing_fields_read_resolved_name_keys(self):
        detail = {
            "exit_facing_name": "North-East",
            "balcony_facing_name": "South-West",
            "enrichment": {},
        }
        todo = _compute_enrichment_todo(detail)
        assert todo["exit_facing_id"].startswith("SKIP") and "North-East" in todo["exit_facing_id"]
        assert todo["balcony_facing_id"].startswith("SKIP") and "South-West" in todo["balcony_facing_id"]

    def test_registry_status_reads_resolved_name(self):
        detail = {"registry_status_name": "Registered", "enrichment": {}}
        todo = _compute_enrichment_todo(detail)
        assert todo["registry_status_id"].startswith("SKIP")
        assert "Registered" in todo["registry_status_id"]

    def test_parking_fields_are_mirror_fallback_and_missing_is_attempt(self):
        # open_parking/covered_parking are NOT NULL columns in MySQL, so a
        # missing value here means the sync genuinely never populated them
        # (e.g. an old row synced before this fix) — must fall through to
        # ATTEMPT like any other missing mirror value.
        todo = _compute_enrichment_todo({"enrichment": {}})
        assert todo["open_parking"] == "ATTEMPT"
        assert todo["covered_parking"] == "ATTEMPT"

    def test_parking_zero_is_treated_as_unset_not_a_real_zero(self):
        # Verified live against the real MySQL dump: 508 of ~683 rows have
        # exactly (open_parking=0, covered_parking=0) — overwhelmingly a
        # "never filled in" default, not a confirmed zero-parking fact (same
        # reasoning already established for total_floor/sunlight_score's own
        # 0-as-sentinel convention in this CRM). 0 must still route to
        # ATTEMPT, matching the existing truthy-check semantics, not a new
        # NULL-only check that would treat 0 as authoritative.
        todo = _compute_enrichment_todo({"open_parking": 0, "covered_parking": 0, "enrichment": {}})
        assert todo["open_parking"] == "ATTEMPT"
        assert todo["covered_parking"] == "ATTEMPT"

    def test_parking_real_nonzero_value_is_skip(self):
        todo = _compute_enrichment_todo({"open_parking": 1, "covered_parking": 2, "enrichment": {}})
        assert todo["open_parking"].startswith("SKIP")
        assert todo["covered_parking"].startswith("SKIP")

    def test_all_14_fields_have_a_mirror_mapping_except_expected(self):
        # Every enrichment field should now be mirror-backed in principle —
        # this is a regression guard against silently losing the mapping for
        # one of the 14 in a future edit.
        assert set(MIRROR_FALLBACK_ENRICHMENT_FIELDS.keys()) == set(ALL_ENRICHMENT_FIELDS)

    def test_registry_database_found_false_is_a_terminal_skip_not_attempt(self):
        # Design doc §54 — a found=false row from the registry database is a
        # CONCLUSIVE determination (e.g. status=Not Registered, so no maxima
        # applies) — unlike a flaky web search, retrying it can't produce a
        # different answer, so this must be SKIP, not ATTEMPT (confirmed
        # live: without this, registry_maxima/last_registry_year were being
        # needlessly re-attempted by grounding/web-search on every run).
        todo = _compute_enrichment_todo(
            {
                "enrichment": {
                    "registry_maxima": {
                        "found": False,
                        "source_type": "registry_database",
                        "value": None,
                    }
                }
            }
        )
        assert todo["registry_maxima"].startswith("SKIP")

    def test_floor_plan_vision_found_false_is_a_terminal_skip(self):
        todo = _compute_enrichment_todo(
            {
                "enrichment": {
                    "balcony_facing_id": {
                        "found": False,
                        "source_type": "floor_plan_vision",
                        "value": None,
                    }
                }
            }
        )
        assert todo["balcony_facing_id"].startswith("SKIP")

    def test_society_plan_vision_found_false_is_a_terminal_skip(self):
        todo = _compute_enrichment_todo(
            {
                "enrichment": {
                    "exit_facing_id": {
                        "found": False,
                        "source_type": "society_plan_vision",
                        "value": None,
                    }
                }
            }
        )
        assert todo["exit_facing_id"].startswith("SKIP")

    def test_web_search_found_false_still_retries_as_before(self):
        # The terminal-skip behavior is scoped to the 3 new deterministic
        # source_types only — a normal web_search found=false row must keep
        # retrying on every run exactly as it always has (design doc §31).
        todo = _compute_enrichment_todo(
            {
                "enrichment": {
                    "toilet_id": {
                        "found": False,
                        "source_type": "web_search",
                        "value": None,
                    }
                }
            }
        )
        assert todo["toilet_id"] == "ATTEMPT"

    def test_found_true_from_document_source_is_a_normal_skip(self):
        # found=true always takes the ordinary "already known" branch,
        # regardless of source_type — this test just confirms the new
        # source_type check doesn't accidentally short-circuit that.
        todo = _compute_enrichment_todo(
            {
                "enrichment": {
                    "exit_facing_id": {
                        "found": True,
                        "source_type": "society_plan_vision",
                        "value": "East",
                    }
                }
            }
        )
        assert todo["exit_facing_id"].startswith("SKIP — already known from enrichment")


class TestBedroomsFromBhkName:
    """Design doc §35 — propguru_properties.bedrooms was always None on every
    inventory-sourced property; MySQL's own bhk_id/bhk_name were never used."""

    def test_whole_number_bhk(self):
        assert _bedrooms_from_bhk_name("2 BHK") == 2

    def test_half_bhk_floors_down(self):
        # "3.5 BHK" (bhk_id=6 in the real MySQL lookup) -> 3 bedrooms, a
        # documented approximation (a den/study isn't a bedroom here).
        assert _bedrooms_from_bhk_name("3.5 BHK") == 3

    def test_none_input(self):
        assert _bedrooms_from_bhk_name(None) is None

    def test_empty_string(self):
        assert _bedrooms_from_bhk_name("") is None

    def test_unparseable_string_returns_none_not_a_guess(self):
        assert _bedrooms_from_bhk_name("Studio") is None

    def test_leading_whitespace_tolerated(self):
        assert _bedrooms_from_bhk_name("  4.5 BHK") == 4


class TestApplyMirrorFallbackToEnrichmentDisplay:
    """Design doc §35 — the direct fix for the live-reported bug: a stale/
    wrong past scrape (e.g. unit_size_id's vague society-wide size list) must
    be superseded in the DISPLAY the moment the mirror has a real value, with
    no backfill script needed."""

    def test_mirror_value_overrides_existing_enrichment_entry(self):
        result = {
            "inventory_id": "ITRA4537",
            "unit_size_sqft": 1500.0,
            "enrichment": {
                "unit_size_id": {"found": True, "value": "2BHK: 890...; 3BHK: 1385...", "source_type": "web_search"},
            },
        }
        _apply_mirror_fallback_to_enrichment_display(result)
        assert result["enrichment"]["unit_size_id"]["value"] == "1500.0"
        assert result["enrichment"]["unit_size_id"]["source_type"] == "mysql_mirror"
        assert result["enrichment"]["unit_size_id"]["found"] is True

    def test_missing_mirror_value_leaves_existing_entry_untouched(self):
        result = {
            "inventory_id": "ITRA4537",
            "enrichment": {
                "unit_size_id": {"found": True, "value": "some scraped value", "source_type": "web_search"},
            },
        }
        _apply_mirror_fallback_to_enrichment_display(result)
        assert result["enrichment"]["unit_size_id"]["source_type"] == "web_search"

    def test_missing_mirror_value_does_not_synthesize_a_new_entry(self):
        result = {"inventory_id": "ITRA4537", "enrichment": {}}
        _apply_mirror_fallback_to_enrichment_display(result)
        assert "unit_size_id" not in result["enrichment"]

    def test_builder_is_excluded_even_with_a_mirror_value(self):
        # builder has its own dedicated, differently-shaped fallback
        # (_apply_builder_enrichment_fallback) — must not be double-handled.
        result = {"inventory_id": "ITRA4537", "builder": "Gaurs Group", "enrichment": {}}
        _apply_mirror_fallback_to_enrichment_display(result)
        assert "builder" not in result["enrichment"]

    def test_zero_mirror_value_does_not_override(self):
        # 0 is treated as "unset" for these fields (see the parking tests
        # above) — must not synthesize a misleading "found" entry for it.
        result = {"inventory_id": "ITRA4537", "open_parking": 0, "enrichment": {}}
        _apply_mirror_fallback_to_enrichment_display(result)
        assert "open_parking" not in result["enrichment"]


class TestEnrichmentFieldDescriptions:
    """Design doc §37 — a real, live-observed bug: the single-field agent
    rewrite (§34) dropped the old prompt's per-field descriptions, leaving
    the agent to infer meaning from a bare field_name — confirmed live it
    saved a sqft/area value into acre_99_listing_range (a PRICE field)."""

    def test_every_enrichment_field_has_a_description(self):
        assert set(ENRICHMENT_FIELD_DESCRIPTIONS.keys()) == set(ALL_ENRICHMENT_FIELDS)

    def test_no_description_is_empty(self):
        for field, desc in ENRICHMENT_FIELD_DESCRIPTIONS.items():
            assert desc.strip(), f"{field} has an empty description"

    def test_price_fields_are_described_as_money_not_area(self):
        for field in ("housing_listing_range", "acre_99_listing_range", "registry_maxima"):
            desc = ENRICHMENT_FIELD_DESCRIPTIONS[field].lower()
            assert "price" in desc or "rupee" in desc or "money" in desc
            assert "sqft" not in desc.split("never")[0] and "square" not in desc.split("never")[0]

    def test_area_field_is_described_as_area_not_money(self):
        desc = ENRICHMENT_FIELD_DESCRIPTIONS["unit_size_id"].lower()
        assert "sqft" in desc or "square" in desc
        assert "price" not in desc.split("never")[0] and "rupee" not in desc.split("never")[0]

    def test_price_and_area_fields_explicitly_cross_reference_each_other(self):
        # The exact confusion this fix targets — each of these fields'
        # description should explicitly warn against the other type.
        assert "area" in ENRICHMENT_FIELD_DESCRIPTIONS["acre_99_listing_range"].lower()
        assert "money" in ENRICHMENT_FIELD_DESCRIPTIONS["unit_size_id"].lower() or "price" in ENRICHMENT_FIELD_DESCRIPTIONS["unit_size_id"].lower()


class TestFindExactMatchUrl:
    SOCIETY = "Birla Navya Amoda 2"

    def test_returns_first_matching_url(self):
        results = [
            {"title": "Birla Navya Sector 63A", "url": "https://www.birlaproject.com/birla-navya-sector-63a"},
            {"title": "Birla Navya Amoda 2 Details", "url": "https://birlahomes.co.in/birla-navya-amoda-2-gurugram"},
        ]
        assert _find_exact_match_url(self.SOCIETY, results) == "https://birlahomes.co.in/birla-navya-amoda-2-gurugram"

    def test_no_match_returns_none(self):
        results = [
            {"title": "Birla Navya Avik", "url": "https://www.99acres.com/birla-navya-avik-r409743"},
            {"title": "Birla Navya Sector 63A", "url": "https://www.birlaproject.com/birla-navya-sector-63a"},
        ]
        assert _find_exact_match_url(self.SOCIETY, results) is None

    def test_skips_blocked_domains_even_if_matching(self):
        results = [
            {"title": "Amoda 2", "url": "https://www.99acres.com/birla-navya-amoda-2-npxid"},
            {"title": "Amoda 2 official", "url": "https://birlahomes.co.in/birla-navya-amoda-2-gurugram"},
        ]
        result = _find_exact_match_url(self.SOCIETY, results, blocked_domains=("99acres.com",))
        assert result == "https://birlahomes.co.in/birla-navya-amoda-2-gurugram"

    def test_all_blocked_returns_none(self):
        results = [{"title": "Amoda 2", "url": "https://www.99acres.com/birla-navya-amoda-2-npxid"}]
        result = _find_exact_match_url(self.SOCIETY, results, blocked_domains=("99acres.com",))
        assert result is None

    def test_roman_numeral_match_also_works_here(self):
        results = [{"title": "Amoda II", "url": "https://example.com/birla-navya-amoda-ii-project"}]
        assert _find_exact_match_url(self.SOCIETY, results) == "https://example.com/birla-navya-amoda-ii-project"

    def test_empty_society_name_returns_none(self):
        results = [{"title": "x", "url": "https://example.com/anything"}]
        assert _find_exact_match_url("", results) is None

    def test_empty_results_returns_none(self):
        assert _find_exact_match_url(self.SOCIETY, []) is None

    def test_result_missing_url_key_skipped_not_crashed(self):
        results = [{"title": "no url here"}, {"title": "Amoda 2", "url": "https://example.com/birla-navya-amoda-2"}]
        assert _find_exact_match_url(self.SOCIETY, results) == "https://example.com/birla-navya-amoda-2"


class TestShouldQueueForReview:
    def test_guardrail_rejected_real_value_queues(self):
        assert _should_queue_for_review(
            guardrail_rejected=True, original_found=True, original_value="4",
            already_rejected_url=False, existing_found=False,
        ) is True

    def test_agent_itself_said_not_found_does_not_queue(self):
        # Nothing to review — the agent genuinely found nothing, no proposal exists.
        assert _should_queue_for_review(
            guardrail_rejected=False, original_found=False, original_value=None,
            already_rejected_url=False, existing_found=False,
        ) is False

    def test_no_guardrail_rejection_does_not_queue(self):
        # A save that passed the guardrails cleanly isn't a "doubtful case."
        assert _should_queue_for_review(
            guardrail_rejected=False, original_found=True, original_value="4",
            already_rejected_url=False, existing_found=False,
        ) is False

    def test_already_rejected_url_does_not_requeue(self):
        # design doc §51 — an analyst's reject decision must stick.
        assert _should_queue_for_review(
            guardrail_rejected=True, original_found=True, original_value="4",
            already_rejected_url=True, existing_found=False,
        ) is False

    def test_field_already_confirmed_does_not_queue(self):
        # Nothing to review once a field has a real, confirmed answer.
        assert _should_queue_for_review(
            guardrail_rejected=True, original_found=True, original_value="4",
            already_rejected_url=False, existing_found=True,
        ) is False

    def test_empty_value_does_not_queue(self):
        # A guardrail "rejection" of an already-empty value isn't a real
        # candidate to review — _normalize_enrichment_write already turns
        # this into found=false before the society-match check even runs.
        assert _should_queue_for_review(
            guardrail_rejected=True, original_found=True, original_value="",
            already_rejected_url=False, existing_found=False,
        ) is False

    def test_none_value_does_not_queue(self):
        assert _should_queue_for_review(
            guardrail_rejected=True, original_found=True, original_value=None,
            already_rejected_url=False, existing_found=False,
        ) is False
