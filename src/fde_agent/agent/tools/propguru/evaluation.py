"""Propguru evaluation tools — scoring, pricing, HITL proposal."""

from __future__ import annotations

import json
import os

import httpx
from langchain_core.tools import tool

_BASE_URL = os.getenv("API_BASE_URL", "http://localhost:8000")
_API_KEY = os.getenv("API_KEY", "dev-secret-key-change-in-prod")
_HEADERS = {"X-API-Key": _API_KEY, "Content-Type": "application/json"}

# Proximity scoring bands: closer = better
_PROXIMITY_BANDS = [
    (0.5, 5.0),
    (1.0, 4.0),
    (2.0, 3.0),
    (4.0, 2.0),
]  # (max_km, score) — if > 4 km, score = 1.0


def _client() -> httpx.Client:
    return httpx.Client(base_url=_BASE_URL, headers=_HEADERS, timeout=30.0)


def _proximity_score(distance_km: float) -> float:
    """Convert a distance in km to a 1–5 proximity score."""
    for max_km, score in _PROXIMITY_BANDS:
        if distance_km <= max_km:
            return score
    return 1.0


@tool
def propguru_get_criteria() -> str:
    """Fetch all 30 active evaluation criteria with weights and scoring types.

    Returns criterion_code, name, category, weight, scoring_type, description.
    Call this first so you know what to score and how each criterion is measured.
    Categories: amenity (10), location (10), property (5), society (5).
    Scoring types: boolean (0/1), scale_1_5 (1-5), proximity_km (distance in km → scored 1-5).
    """
    with _client() as c:
        resp = c.get("/api/v1/propguru/evaluation-criteria", params={"is_active": "true"})
        if resp.status_code != 200:
            return json.dumps({"error": f"Failed to fetch criteria: {resp.text}"})
        data = resp.json()
        return json.dumps(
            {
                "total": len(data),
                "criteria": [
                    {
                        "id": c["id"],
                        "criterion_code": c["criterion_code"],
                        "name": c["name"],
                        "category": c["category"],
                        "weight": c["weight"],
                        "scoring_type": c["scoring_type"],
                        "description": c.get("description", ""),
                    }
                    for c in data
                ],
            },
            indent=2,
        )


@tool
def propguru_get_market_comp(locality: str) -> str:
    """Fetch market comp data for a locality — avg/min/max price per sqft and 6-month trend.

    Use the locality name from the property record (e.g. 'Whitefield', 'Andheri East').
    Returns avg_price_per_sqft, price_trend_6m_pct, transaction_count_6m, data_source.
    The avg_price_per_sqft is the basis for computing base_price = market_rate × carpet_area.

    Args:
        locality: Locality name from the property record
    """
    with _client() as c:
        resp = c.get("/api/v1/propguru/market-comps", params={"locality": locality})
        if resp.status_code != 200:
            return json.dumps({"error": f"Failed to fetch market comps: {resp.text}"})
        data = resp.json()
        if not data:
            return json.dumps(
                {
                    "locality": locality,
                    "found": False,
                    "message": "No market comp data found for this locality. Use citywide average or mark confidence as low.",
                }
            )
        comp = data[0]
        return json.dumps(
            {
                "locality": comp["locality"],
                "found": True,
                "avg_price_per_sqft": comp["avg_price_per_sqft"],
                "min_price_per_sqft": comp["min_price_per_sqft"],
                "max_price_per_sqft": comp["max_price_per_sqft"],
                "price_trend_6m_pct": comp["price_trend_6m_pct"],
                "transaction_count_6m": comp["transaction_count_6m"],
                "data_source": comp["data_source"],
                "as_of_date": comp["as_of_date"],
                # verified=false means this is a seed-time PLACEHOLDER estimate
                # (design doc §11 Phase 4 — sometimes literally one unit's own
                # asking price ÷ an assumed area), not real market data. If
                # false, you should still research and call
                # propguru_save_market_comp — do not treat an unverified
                # number as a reason to skip research.
                "verified": comp.get("verified", False),
                "sources_consulted": comp.get("sources_consulted"),
            },
            indent=2,
        )


@tool
def propguru_save_market_comp(
    locality: str,
    avg_price_per_sqft: float,
    sources_consulted: str,
    property_type: str = "apartment",
    min_price_per_sqft: float | None = None,
    max_price_per_sqft: float | None = None,
    price_trend_6m_pct: float | None = None,
) -> str:
    """Save a researched market rate for a locality, from DIVERSE independent
    web sources — never from the seller's/customer's own asking price for the
    specific unit being evaluated (a seller always has an incentive to ask
    for more; the market rate must be independent of any one deal).

    This marks the comp 'verified' — Propguru's price-finalization step
    refuses to compute a price from an unverified (placeholder) comp, so
    this is a required step before that can succeed for a new locality.

    Args:
        locality: Locality name (match the property record exactly)
        avg_price_per_sqft: Your synthesized average rate across all sources consulted
        sources_consulted: Plain-English trail of what you actually checked, e.g.
            "99acres (₹19,500/sqft avg), housing.com (₹21,000/sqft avg), magicbricks
            (₹20,200/sqft avg), general web search (2 more listings, ₹18,800-22,000/sqft)
            — 4 independent sources, converged around ₹19,500-21,000/sqft, median ₹20,200"
        property_type: 'apartment' or 'independent_house' (default 'apartment')
        min_price_per_sqft: Lowest credible rate seen across sources (optional)
        max_price_per_sqft: Highest credible rate seen across sources (optional)
        price_trend_6m_pct: 6-month price trend percentage if you found one (optional)
    """
    with _client() as c:
        resp = c.post(
            "/api/v1/propguru/market-comps/research",
            json={
                "locality": locality,
                "property_type": property_type,
                "avg_price_per_sqft": avg_price_per_sqft,
                "min_price_per_sqft": min_price_per_sqft,
                "max_price_per_sqft": max_price_per_sqft,
                "price_trend_6m_pct": price_trend_6m_pct,
                "sources_consulted": sources_consulted,
            },
        )
        if resp.status_code not in (200, 201):
            return json.dumps({"error": f"Failed to save market comp: {resp.text}"})
        return json.dumps(
            {"success": True, "locality": locality, "avg_price_per_sqft": avg_price_per_sqft},
            indent=2,
        )


@tool
def propguru_create_evaluation_report(deal_id: str, version: int = 1) -> str:
    """Create a new draft evaluation report for a deal.

    Returns the report_id needed by all subsequent scoring and pricing tools.
    Always call this before propguru_save_evaluation_score.

    Args:
        deal_id: Deal UUID or deal_code (e.g. 'DEAL-001')
        version: Version number (default 1, increment on re-evaluation)
    """
    with _client() as c:
        resp = c.post("/api/v1/propguru/evaluations", json={"deal_id": deal_id, "version": version})
        if resp.status_code not in (200, 201):
            return json.dumps({"error": f"Failed to create report: {resp.text}"})
        data = resp.json()
        return json.dumps(
            {
                "report_id": data["id"],
                "deal_id": data["deal_id"],
                "version": data["version"],
                "status": data["status"],
                "message": "Draft report created. Use report_id in all subsequent scoring calls.",
            },
            indent=2,
        )


@tool
def propguru_save_evaluation_score(
    report_id: str,
    criterion_id: str,
    score: float | None = None,
    found: bool = True,
    raw_value: str = "",
    notes: str = "",
    source_url: str = "",
    source_title: str = "",
    source_excerpt: str = "",
) -> str:
    """Save one criterion score to the evaluation report — OR record that no
    real supporting data exists for this criterion (found=False).

    For boolean criteria: score = 1.0 (present) or 0.0 (absent).
    For scale_1_5 criteria: score = raw value 1.0–5.0.
    For proximity_km criteria: pass the distance in km as raw_value; compute score using
      the proximity bands (< 0.5 km = 5, 0.5-1 = 4, 1-2 = 3, 2-4 = 2, > 4 = 1).

    IMPORTANT — always call this once per criterion you were asked to score, even when you
    found nothing. Never simply skip a criterion because no data exists for it: pass
    found=False (and omit score) instead. A criterion with found=False is deliberately
    EXCLUDED from the price calculation (design doc §32) — it contributes nothing to
    score_factor, rather than being defaulted to a neutral/guessed value. Only pass a real
    score when you have genuine supporting data (a source column, a search result, an
    analyst-provided value) — never invent one just to have something to save.

    IMPORTANT — whenever your value came from a web_search result, ALWAYS pass source_url
    (the exact URL of the specific result you used) and source_title (its title, exactly as
    the search result gave it) so an analyst can see the actual evidence, not just your
    summary of it. source_excerpt is optional — a short, VERBATIM quote from the result
    that directly supports the value, when you have one handy. Never fabricate a URL/title —
    leave them blank if the value wasn't grounded in a specific web result (e.g. a value the
    analyst already confirmed, or derived from a semantic knowledge base rather than a live
    search).

    Call this once per criterion. Upserts if called twice for the same criterion.

    Args:
        report_id: UUID of the evaluation report (from propguru_create_evaluation_report)
        criterion_id: UUID or criterion_code (e.g. 'CRIT-001') of the criterion to score
        score: Numeric score (0.0–5.0 for scale/proximity; 0.0 or 1.0 for boolean). Omit
            when found=False.
        found: True (default) if you have real supporting data for this criterion; False if
            you genuinely could not find/derive any and are recording that as an exclusion.
        raw_value: The raw collected value, e.g. '0.8 km', 'yes', '3' (for audit trail)
        notes: Optional explanation of how this score was determined, or why nothing was found
        source_url: The exact URL of the web_search result this value came from, if any
        source_title: That result's title, if any
        source_excerpt: A short, verbatim supporting quote from that result, if any
    """
    with _client() as c:
        resp = c.post(
            f"/api/v1/propguru/evaluations/{report_id}/scores",
            json={
                "criterion_id": criterion_id,
                "score": score,
                "found": found,
                "raw_value": raw_value or None,
                "source": "agent",
                "notes": notes or None,
                "source_url": source_url or None,
                "source_title": source_title or None,
                "source_excerpt": source_excerpt or None,
            },
        )
        if resp.status_code not in (200, 201):
            return json.dumps({"error": f"Failed to save score: {resp.text}"})
        data = resp.json()
        return json.dumps(
            {
                "saved": True,
                "score_id": data["id"],
                "criterion_id": criterion_id,
                "score": data["score"],
                "found": data["found"],
                "raw_value": data["raw_value"],
            },
            indent=2,
        )


@tool
def propguru_calculate_price(report_id: str) -> str:
    """Compute the weighted score_factor and X/Y/Z acquisition/listing prices from all saved scores.

    Formula: score_factor = Σ(weight_i × normalized_score_i) / Σ(weight_i)
             price_ceiling_y (Y) = base_price × (1 + score_factor × 35%) — max acquisition price
             price_floor_x (X)   = Y × (1 - 10%) — min acquisition price, floor anchored to Y
             listing_price_z (Z) = Y × (1 + 20%) — a SEPARATE preliminary resale listing estimate,
                                    not part of the acquisition negotiation X/Y represent
    Automatically applies any matching Business Rule Engine (BRE) rules (Phase 6) to these
    numbers and to confidence before saving — see bre_rules_applied in the response for a
    plain-English list of what fired, if anything. This is server-side; you never call a
    separate BRE tool.
    Saves results to the report and returns the full pricing breakdown.
    Call this after saving all criterion scores and after setting base_price via
    propguru_set_base_price.

    Args:
        report_id: UUID of the evaluation report
    """
    with _client() as c:
        resp = c.post(f"/api/v1/propguru/evaluations/{report_id}/calculate-price")
        if resp.status_code != 200:
            return json.dumps({"error": f"Failed to calculate price: {resp.text}"})
        data = resp.json()
        base = data.get("base_price") or 0
        x = data.get("price_floor_x") or 0
        y = data.get("price_ceiling_y") or 0
        z = data.get("listing_price_z") or 0
        return json.dumps(
            {
                "report_id": report_id,
                "score_factor": data["score_factor"],
                "price_premium_pct": data["price_premium_pct"],
                "base_price": base,
                "base_price_lakhs": round(base / 100000, 2) if base else None,
                "price_floor_x": x,
                "price_floor_x_lakhs": round(x / 100000, 2) if x else None,
                "price_ceiling_y": y,
                "price_ceiling_y_lakhs": round(y / 100000, 2) if y else None,
                "listing_price_z": z,
                "listing_price_z_lakhs": round(z / 100000, 2) if z else None,
                "confidence": data["confidence"],
                "found_criteria": data["found_criteria"],
                "excluded_criteria": data["excluded_criteria"],
                "total_criteria": data["total_criteria"],
                "coverage_pct": data["coverage_pct"],
                "bre_rules_applied": data.get("bre_rules_applied", []),
            },
            indent=2,
        )


@tool
def propguru_set_base_price(
    report_id: str, market_rate_per_sqft: float, carpet_area_sqft: float
) -> str:
    """Set the base price on the evaluation report.

    base_price = market_rate_per_sqft × carpet_area_sqft
    Call this before propguru_calculate_price. Uses market comp data as the rate.

    Args:
        report_id: UUID of the evaluation report
        market_rate_per_sqft: Average market rate from propguru_get_market_comp
        carpet_area_sqft: Carpet area from the property record
    """
    base_price = market_rate_per_sqft * carpet_area_sqft
    with _client() as c:
        resp = c.patch(
            f"/api/v1/propguru/evaluations/{report_id}/base-price",
            json={
                "market_rate_per_sqft": market_rate_per_sqft,
                "base_price": base_price,
            },
        )
        if resp.status_code != 200:
            return json.dumps({"error": f"Failed to set base price: {resp.text}"})
        data = resp.json()
        return json.dumps(
            {
                "report_id": report_id,
                "market_rate_per_sqft": market_rate_per_sqft,
                "carpet_area_sqft": carpet_area_sqft,
                "base_price": data.get("base_price"),
                "base_price_lakhs": round(base_price / 100000, 2),
                "message": "Base price set. Now call propguru_calculate_price after scoring all criteria.",
            },
            indent=2,
        )


@tool
def propguru_score_proximity(
    report_id: str,
    criterion_id: str,
    distance_km: float,
    landmark_name: str = "",
) -> str:
    """Score a proximity criterion by converting a distance in km to a 1–5 score.

    Scoring bands: < 0.5 km → 5, 0.5-1 km → 4, 1-2 km → 3, 2-4 km → 2, > 4 km → 1.
    Saves the score automatically. Use this for all CRIT-011 through CRIT-018, CRIT-020.

    Args:
        report_id: UUID of the evaluation report
        criterion_id: Criterion UUID or criterion_code
        distance_km: Distance in kilometres to the nearest landmark
        landmark_name: Name of the landmark (for the raw_value audit trail)
    """
    score = _proximity_score(distance_km)
    raw = f"{distance_km} km" + (f" to {landmark_name}" if landmark_name else "")
    with _client() as c:
        resp = c.post(
            f"/api/v1/propguru/evaluations/{report_id}/scores",
            json={
                "criterion_id": criterion_id,
                "score": score,
                "raw_value": raw,
                "source": "agent",
                "notes": f"Proximity band: {distance_km} km → score {score}/5",
            },
        )
        if resp.status_code not in (200, 201):
            return json.dumps({"error": f"Failed to save proximity score: {resp.text}"})
        return json.dumps(
            {
                "criterion_id": criterion_id,
                "distance_km": distance_km,
                "score": score,
                "raw_value": raw,
                "message": f"Distance {distance_km} km → proximity score {score}/5",
            },
            indent=2,
        )


@tool
def propguru_propose_evaluation(
    report_id: str,
    deal_code: str,
    property_summary: str,
    price_floor_x: float,
    price_ceiling_y: float,
    listing_price_z: float,
    confidence: str,
    score_factor: float,
    scored_count: int,
    total_count: int,
    reasoning: str = "",
) -> str:
    """Propose the completed evaluation for analyst review via the HITL inbox.

    Creates an AgentAction visible at /approvals and /propguru/evaluation.
    On approval, the deal stage advances to evaluation_done at price_ceiling_y
    (unless the analyst overrides it). Call this as the FINAL step after
    propguru_calculate_price — pass through the price_floor_x/price_ceiling_y/
    listing_price_z values it returned.

    Args:
        report_id: UUID of the evaluation report
        deal_code: Deal code for display (e.g. 'DEAL-001')
        property_summary: One-line property description (e.g. '3BHK, 1250 sqft, Whitefield')
        price_floor_x: Acquisition floor (X) in INR — from propguru_calculate_price
        price_ceiling_y: Acquisition ceiling (Y) in INR — from propguru_calculate_price
        listing_price_z: Preliminary resale listing estimate (Z) in INR — from propguru_calculate_price
        confidence: 'high', 'medium', or 'low'
        score_factor: Weighted score factor 0-1
        scored_count: Number of criteria scored by agent
        total_count: Total criteria (30)
        reasoning: Agent's explanation of the evaluation
    """
    x_lakhs = round(price_floor_x / 100_000, 2) if price_floor_x else 0
    y_lakhs = round(price_ceiling_y / 100_000, 2) if price_ceiling_y else 0
    z_lakhs = round(listing_price_z / 100_000, 2) if listing_price_z else 0
    auto_scored = scored_count
    analyst_needed = total_count - scored_count

    display_data = [
        {"label": "Property", "value": property_summary},
        {
            "label": "Score Factor",
            "value": f"{round(score_factor * 100, 1)}% ({confidence} confidence)",
        },
        {"label": "Acquisition Floor (X)", "value": f"₹{x_lakhs} L"},
        {"label": "Acquisition Ceiling (Y)", "value": f"₹{y_lakhs} L"},
        {"label": "Resale Listing Estimate (Z)", "value": f"₹{z_lakhs} L"},
        {
            "label": "Criteria Coverage",
            "value": f"{auto_scored}/{total_count} auto-scored"
            + (f", {analyst_needed} need review" if analyst_needed else ""),
        },
    ]

    payload = {
        "agent_name": "propguru-evaluator",
        "title": f"Property Evaluation — {deal_code} ({property_summary})",
        "summary": f"Acquisition ₹{x_lakhs}L–₹{y_lakhs}L, resale est. ₹{z_lakhs}L — confidence: {confidence} — {auto_scored}/{total_count} criteria scored",
        "reasoning": reasoning
        or f"Evaluation completed for {deal_code}. Score factor: {round(score_factor * 100, 1)}%.",
        "confidence": confidence,
        "display_data": display_data,
        "tags": ["propguru", "evaluation", f"{confidence}_confidence"],
        "approval_action": {
            "method": "PATCH",
            "url": f"/api/v1/propguru/evaluations/{report_id}/approve",
            "url_params": {"report_id": report_id},
            "body": {"approved_by": "analyst"},
        },
    }

    with _client() as c:
        resp = c.post("/api/v1/actions", json=payload)
        if resp.status_code not in (200, 201):
            return json.dumps({"error": f"Failed to create HITL action: {resp.text}"})
        data = resp.json()

        # Transition report to pending_review so the analyst UI shows the correct state
        c.patch(
            f"/api/v1/propguru/evaluations/{report_id}/status", json={"status": "pending_review"}
        )

        return json.dumps(
            {
                "success": True,
                "action_id": data.get("id"),
                "report_id": report_id,
                "message": f"Evaluation for {deal_code} proposed for analyst review at /approvals",
            },
            indent=2,
        )
