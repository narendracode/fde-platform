"""Propguru inventory enrichment tools (Phase 7, design doc §5.2 / §11).

Used only by propguru-enrichment-scraper, a standalone leaf agent — not a
supervisor worker, not part of the live evaluation pipeline (§5.1.1).
"""

from __future__ import annotations

import json
import os

import httpx
from langchain_core.tools import tool

_BASE_URL = os.getenv("API_BASE_URL", "http://localhost:8000")
_API_KEY = os.getenv("API_KEY", "dev-secret-key-change-in-prod")
_HEADERS = {"X-API-Key": _API_KEY, "Content-Type": "application/json"}


def _client() -> httpx.Client:
    return httpx.Client(base_url=_BASE_URL, headers=_HEADERS, timeout=30.0)


@tool
def propguru_get_inventory_details(inventory_id: str) -> str:
    """Get an inventory record's mandatory/mirrored fields plus its current
    enrichment state, in one call.

    Use this first to see what's already known (society name, locality, city,
    builder, acres_99_listing_url if present) and which scraped fields are
    still missing before searching for anything. The response includes an
    "enrichment_todo" object — a pre-computed SKIP/ATTEMPT decision for every
    enrichable field, already accounting for the mirror-vs-enrichment
    distinction. Trust it; do not re-derive skip/attempt yourself from the
    raw field values (design doc §31 — a past version of this agent tried
    that and got it wrong on a live inventory).

    Args:
        inventory_id: The inventory_id (e.g. 'KHFN0376'), not a UUID
    """
    with _client() as c:
        resp = c.get(f"/api/v1/propguru/inventory/{inventory_id}")
        if resp.status_code == 404:
            return json.dumps(
                {"error": f"Inventory '{inventory_id}' not found in the synced mirror"}
            )
        if resp.status_code != 200:
            return json.dumps({"error": f"Failed to fetch inventory: {resp.text}"})
        return json.dumps(resp.json(), indent=2)


@tool
def propguru_save_inventory_enrichment(
    inventory_id: str,
    field_name: str,
    value: str | None = None,
    confidence: float | None = None,
    source_url: str = "",
    source_title: str = "",
    source_type: str = "web_search",
    found: bool = True,
) -> str:
    """Save one scraped/inferred field value for an inventory — or record that
    the field was genuinely searched for and NOT found (found=false).

    NEVER writes to the mirror (`reference`) — always to a separate
    `enrichment` table, keyed by field, so this is always distinguishable
    from (and never silently overrides) a real MySQL/CRM value. If the
    field was already verified by an analyst, this call is a safe no-op —
    a scrape can never overwrite a human decision. Likewise, a found=false
    call can never downgrade a field that was already found=true on a
    previous run — a re-run can only add information, never erase it.

    ALWAYS call this for every field you attempted, whether you found a
    value or not — never silently skip a field without a call. A missing
    call looks identical to "never attempted this field" to anyone reading
    the enrichment record later, which defeats the purpose of recording the
    attempt at all.

    IMPORTANT — the platform verifies that your source is actually about
    the right society (not a same-brand sibling project) before trusting
    the save, checking BOTH source_url and source_title for the society's
    name. ALWAYS pass source_title too, not just source_url — many
    legitimate sources (YouTube videos, forum posts, PDFs) have opaque URLs
    that carry no distinguishing text at all, and a save that could
    otherwise be correctly verified will be wrongly rejected if you only
    pass the URL. Use the full title text exactly as shown in the search
    result (e.g. the "[...]"-bracketed heading).

    Args:
        inventory_id: The inventory_id (e.g. 'KHFN0376'), not a UUID
        field_name: One of: toilet_id, last_registry_year, housing_listing_range,
            acre_99_listing_range, open_parking, covered_parking, unit_size_id,
            registry_maxima, registry_status_id, exit_facing_id, balcony_facing_id,
            total_floor, sunlight_score
        value: The found/inferred value as plain text (e.g. '2', 'East', 'Registered').
            Omit (or leave null) when found=false.
        confidence: Your confidence in this value, 0.0-1.0 (be honest — a guess
            from a general web search is not 0.9 confidence). Omit when found=false.
        source_url: The URL the information came from, if any
        source_title: The page/result title exactly as shown in the search
            result — always include this, especially for sources whose URL
            alone doesn't identify what they're about (see IMPORTANT above)
        source_type: '99acres' | 'housing' | 'web_search' | 'mysql_native'
        found: True (default) if you found a real value. Set to False — and
            leave value/confidence unset — when you searched for this field
            and genuinely could not find a specific answer. Do NOT fabricate
            a value just to set found=True.
    """
    with _client() as c:
        resp = c.post(
            f"/api/v1/propguru/inventory/{inventory_id}/enrichment",
            json={
                "field_name": field_name,
                "value": value,
                "confidence": confidence,
                "source_url": source_url or None,
                "source_title": source_title or None,
                "source_type": source_type,
                "found": found,
            },
        )
        if resp.status_code == 404:
            return json.dumps(
                {"error": f"Inventory '{inventory_id}' not found in the synced mirror"}
            )
        if resp.status_code != 200:
            return json.dumps({"error": f"Failed to save enrichment: {resp.text}"})
        data = resp.json()
        if data.get("verified_by_analyst"):
            return json.dumps(
                {
                    "saved": False,
                    "reason": f"Field '{field_name}' was already verified by an analyst — protected from being overwritten.",
                },
                indent=2,
            )
        return json.dumps(
            {
                "saved": True,
                "inventory_id": inventory_id,
                "field_name": field_name,
                "value": data.get("value"),
                "confidence": data.get("confidence"),
                "found": data.get("found"),
            },
            indent=2,
        )
