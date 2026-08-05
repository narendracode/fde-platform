"""Propguru inventory enrichment tools (Phase 7, design doc §5.2 / §11).

Used only by propguru-enrichment-scraper, a standalone leaf agent — not a
supervisor worker, not part of the live evaluation pipeline (§5.1.1).
"""

from __future__ import annotations

import json
import os
import re

import httpx
from langchain_core.tools import tool

_BASE_URL = os.getenv("API_BASE_URL", "http://localhost:8000")
_API_KEY = os.getenv("API_KEY", "dev-secret-key-change-in-prod")
_HEADERS = {"X-API-Key": _API_KEY, "Content-Type": "application/json"}

# Direct scraping of these two sites is deliberately deferred pending a
# ToS/legal review (design doc §5.2/§9.2) — never lift this for
# propguru_fetch_page_content, even though it's fine for every other
# real-estate site (developer sites, aggregators like magicbricks, etc.).
_FETCH_BLOCKED_DOMAINS = ("99acres.com", "housing.com")

# A realistic browser header set (design doc §50) — a bare User-Agent-only
# request gets a 403 from at least one real, publicly-indexed listing site
# whose own robots meta tag says "index, follow", confirming it's meant to
# be crawled. Sending the same headers a real browser sends is not evading
# a genuine anti-bot measure, it's presenting a complete, honest request.
_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
}


def _client() -> httpx.Client:
    return httpx.Client(base_url=_BASE_URL, headers=_HEADERS, timeout=30.0)


def _extract_page_text(html: str) -> str:
    import lxml.html  # type: ignore[import]

    tree = lxml.html.fromstring(html)
    for bad in tree.xpath("//script | //style | //nav | //footer | //header"):
        bad.drop_tree()
    text = tree.text_content()
    text = re.sub(r"\n{2,}", "\n", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return text.strip()


@tool
def propguru_fetch_page_content(url: str) -> str:
    """Fetch and read the FULL text content of a specific web page — use
    this when a web_search result's snippet doesn't give you a clear answer
    for a URL you've already confirmed is genuinely about the right society
    (its URL/title already contains the society's distinguishing words).

    Confirmed live: a search engine's snippet sometimes truncates to a
    DIFFERENT part of the page than the one that actually answers your
    question — e.g. a page's snippet showed unit sizes/BHK configurations
    while the SAME page separately stated the exact floor count in a
    sentence the snippet never surfaced at all. Before concluding a
    genuinely on-topic result doesn't have the answer, fetch its full page
    content with this tool and check again — don't give up based on the
    snippet alone if the URL/title already passed your society-match check.

    Refuses 99acres.com and housing.com URLs — direct scraping of those two
    specific sites is deliberately deferred pending legal review (design doc
    §5.2/§9.2). Rely on their web_search snippets only; never call this tool
    on a URL from either site.

    Args:
        url: The exact URL from a web_search result — never a guessed or
            constructed URL.
    """
    lowered = url.lower()
    for blocked in _FETCH_BLOCKED_DOMAINS:
        if blocked in lowered:
            return json.dumps(
                {
                    "error": f"Direct fetching of {blocked} is not allowed (design doc §9.2 — "
                    "pending legal review). Use the web_search snippet for this source instead."
                }
            )
    try:
        # Design doc §50 — confirmed live that a bare User-Agent-only request
        # (HTTP/1.1, no Accept/Accept-Language/Accept-Encoding) gets a 403
        # from at least one real, publicly-indexed listing site
        # (birlahomes.co.in) that DuckDuckGo/Tavily themselves crawl freely —
        # its own <meta name="robots" content="index, follow"...> confirms
        # it's meant to be publicly crawled, so this isn't defeating a real
        # anti-bot measure, just sending a complete, realistic browser
        # request instead of a bare one. A full header set + HTTP/2 (both
        # of which a real browser sends) got a 200 for the identical URL.
        with httpx.Client(
            http2=True,
            timeout=10.0,
            follow_redirects=True,
            headers=_BROWSER_HEADERS,
        ) as client:
            resp = client.get(url)
        resp.raise_for_status()
    except Exception as exc:
        return json.dumps({"error": f"Failed to fetch page: {exc}"})
    try:
        text = _extract_page_text(resp.text)
    except Exception as exc:
        return json.dumps({"error": f"Failed to parse page content: {exc}"})
    if not text:
        return json.dumps({"error": "Page fetched but contained no extractable text."})
    # Confirmed live (design doc §49): a real answer can sit well past the
    # marketing fold — an FAQ section stating an explicit floor count showed
    # up at character ~4700 on one real listing page. An earlier, tighter
    # 4000-char cap cut it off entirely. 8000 comfortably covers this class
    # of page while still bounding token cost.
    return text[:8000]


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
    source_excerpt: str = "",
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
    the save, checking source_url, source_title, AND source_excerpt for the
    society's distinguishing name/words (any ONE of the three is enough).
    Pass source_title whenever you have it — many legitimate sources
    (YouTube videos, forum posts, PDFs) have opaque URLs that carry no
    distinguishing text at all. Pass source_excerpt whenever the URL AND
    title are both generic/shared-brand (e.g. a developer's own general
    project page) but the actual page text you read specifically names the
    right society/sub-project — a literal, VERBATIM quote of that
    supporting text, never a paraphrase or your own summary (the platform
    needs to be able to trust it actually says what you claim). A save
    whose url, title, and excerpt ALL fail to name the specific society is
    NOT silently discarded (design doc §51) — if you reported found=True
    with a real value, it's queued for a human analyst to explicitly
    approve or reject (the platform's records will show found=False either
    way until that decision is made) — you don't need to do anything
    differently, just report honestly what you found and why.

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
        source_excerpt: A literal, verbatim excerpt of the exact text (from
            the search snippet or a propguru_fetch_page_content result) that
            supports your answer AND/OR names the specific society — required
            whenever source_url and source_title don't already both contain
            the society's full distinguishing name (see IMPORTANT above)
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
                "source_excerpt": source_excerpt or None,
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
