"""E902AI review-by-exception thresholds — design doc §7.3/§13 Phase 3.

Pure functions, no DB/HTTP — same "deterministic decision logic separated
from the endpoint that fetches/persists it" discipline as
e902ai_forecast_baseline.py and Propguru's BRE/verifier modules.

At FMCG scale (thousands of SKU x location x period lines per run),
requiring a human to review every single line would defeat the point of
automating this — see design doc §7.3 for the full rationale. A line is
auto-approved unless it trips one of these thresholds:

  1. large_deviation  — |final - baseline| / baseline > DEVIATION_THRESHOLD_PCT
  2. low_confidence    — confidence == "low" (already captures "no full
     seasonal cycle of own history" per Phase 2's own confidence heuristic
     — see e902ai_forecast_baseline.py's _confidence_for — so this document
     treats that as the SAME threshold rather than a separate check, unlike
     design doc §7.3's original 2-row split)
  3. promo_no_comp     — an active promotion overlaps this line's period
     for this SKU, but no historical promo-period sales exist for this SKU
     to estimate a lift from (nothing to anchor the AI's adjustment against)

A 5th threshold from the original design ("planner-flagged SKU watchlist")
is NOT implemented — no watchlist data source exists yet in this schema;
documented as a real gap, not silently dropped.
"""

from __future__ import annotations

from typing import Any

DEVIATION_THRESHOLD_PCT = 25.0


def _has_promo_overlap(sku_code: str, period: str, promotions: list[dict[str, Any]]) -> bool:
    year, month = int(period[:4]), int(period[5:7])
    for promo in promotions:
        if promo.get("sku_code") != sku_code:
            continue
        start = promo["start_date"]  # "YYYY-MM-DD" strings from the API
        end = promo["end_date"]
        period_date = f"{year:04d}-{month:02d}-15"
        if start <= period_date <= end:
            return True
    return False


def _has_historical_promo_comp(sku_code: str, sales_history: list[dict[str, Any]]) -> bool:
    return any(row.get("sku_code") == sku_code and row.get("promo_flag") for row in sales_history)


def classify_line(
    line: dict[str, Any],
    promotions: list[dict[str, Any]],
    sales_history: list[dict[str, Any]],
) -> tuple[str, str | None]:
    """Returns (review_status, exception_reason) for one forecast line.
    `line` needs: sku_code, period, statistical_baseline_units, final_units,
    confidence."""
    baseline = line.get("statistical_baseline_units") or 0.0
    final = line.get("final_units")
    if final is None:
        final = baseline

    if baseline > 0:
        deviation_pct = abs(final - baseline) / baseline * 100.0
        if deviation_pct > DEVIATION_THRESHOLD_PCT:
            return "pending_review", "large_deviation"

    if line.get("confidence") == "low":
        return "pending_review", "low_confidence"

    if _has_promo_overlap(
        line["sku_code"], line["period"], promotions
    ) and not _has_historical_promo_comp(line["sku_code"], sales_history):
        return "pending_review", "promo_no_comp"

    return "auto_approved", None


def classify_forecast_lines(
    lines: list[dict[str, Any]],
    promotions: list[dict[str, Any]],
    sales_history: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Classifies every line; returns the same dicts with review_status/
    exception_reason set (and final_units defaulted from the baseline if
    not already set by an AI adjustment)."""
    out = []
    for line in lines:
        final = line.get("final_units")
        if final is None:
            final = line.get("ai_adjusted_units")
        if final is None:
            final = line.get("statistical_baseline_units")
        line = {**line, "final_units": final}
        review_status, exception_reason = classify_line(line, promotions, sales_history)
        line["review_status"] = review_status
        line["exception_reason"] = exception_reason
        out.append(line)
    return out
