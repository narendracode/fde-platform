"""E902AI deterministic statistical forecast baseline — design doc §7.1 /
§13 Phase 2. Zero LLM calls, pure functions, no DB access — same
"push anything expressible in code out of LLM judgment" discipline as
propguru_bre.py/propguru_geo.py, and the same "pure logic separated from
the DB-touching endpoint" split this project has used repeatedly (e.g.
Propguru's `_compute_canonical_assignments`) so the math is directly
unit-testable without a database.

METHOD: seasonal-naive / moving-average blend, per (sku_code, location_code)
combination that has ever actually sold (i.e. appeared in sales_history —
this project does NOT forecast a SKU for a location it's never been
distributed to, matching real FMCG practice and keeping line counts
grounded in what was actually synced, not every theoretical combination).

  1. base_avg  = mean(units_sold) across all of this combo's own history.
  2. seasonal index[month] = mean(units_sold in that calendar month) / base_avg,
     for whichever calendar months this combo has data for; months with no
     data default to an index of 1.0 (no adjustment).
  3. baseline(period) = base_avg * seasonal_index[period's month].

FALLBACK: a combination with fewer than MIN_PERIODS_FOR_OWN_HISTORY periods
of its own history (a genuinely new SKU, or a SKU newly distributed to a
location) uses the same seasonal-naive method applied to the CATEGORY's
combined history instead of its own — design doc §7.1's explicit
"category-level average when a SKU is too new to have its own history."
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from typing import Any

MIN_PERIODS_FOR_OWN_HISTORY = 3


def future_periods(n: int, start_offset: int = 1) -> list[str]:
    """Next n months as 'YYYY-MM' strings, starting `start_offset` months
    from today (default: starting next month). Same monthly grain as
    _trailing_months in simulation.py — see that module's docstring for
    why (volume-control simplification, design doc §13)."""
    today = date.today()
    out = []
    for i in range(n):
        idx = today.month - 1 + start_offset + i
        y = today.year + idx // 12
        m = (idx % 12) + 1
        out.append(f"{y:04d}-{m:02d}")
    return out


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _seasonal_index_by_month(history: list[tuple[str, float]]) -> dict[int, float]:
    by_month: dict[int, list[float]] = defaultdict(list)
    all_units = []
    for period, units in history:
        month = int(period[5:7])
        by_month[month].append(units)
        all_units.append(units)
    base_avg = _mean(all_units)
    if base_avg <= 0:
        return {}
    return {month: _mean(vals) / base_avg for month, vals in by_month.items()}


def _seasonal_naive_baseline(
    history: list[tuple[str, float]], target_periods: list[str]
) -> dict[str, dict[str, Any]]:
    """history: list of (period, units_sold) for one basis (either a single
    sku+location combo, or a whole category pooled together)."""
    if not history:
        return {p: {"baseline_units": 0.0, "periods_used": 0} for p in target_periods}
    base_avg = _mean([u for _, u in history])
    index = _seasonal_index_by_month(history)
    out = {}
    for period in target_periods:
        month = int(period[5:7])
        idx = index.get(month, 1.0)
        out[period] = {
            "baseline_units": max(0.0, round(base_avg * idx, 1)),
            "periods_used": len(history),
        }
    return out


def _confidence_for(basis: str, periods_used: int) -> str:
    if basis == "sku_location":
        if periods_used >= 12:
            return "high"
        if periods_used >= 6:
            return "medium"
        return "low"
    # category_fallback / insufficient_data — never better than medium,
    # since it's not this SKU's own demand signal.
    return "medium" if periods_used >= 6 else "low"


def generate_forecast_lines(
    sales_rows: list[dict[str, Any]],
    product_categories: dict[str, str | None],
    target_periods: list[str],
    min_periods_for_own_history: int = MIN_PERIODS_FOR_OWN_HISTORY,
) -> list[dict[str, Any]]:
    """sales_rows: flat dicts with sku_code/location_code/period/units_sold —
    MUST already be filtered to aggregate rows only (customer_code == ""),
    never the key-account breakout rows (design doc §11's "customer_code
    nullable = all-channel aggregate" — summing both would double-count).

    Returns one dict per (sku_code, location_code, period) with
    statistical_baseline_units/confidence/adjustment_reasoning, ready to
    persist onto E902aiForecastLine.
    """
    combos: dict[tuple[str, str], list[tuple[str, float]]] = defaultdict(list)
    category_history: dict[str, list[tuple[str, float]]] = defaultdict(list)

    for row in sales_rows:
        key = (row["sku_code"], row["location_code"])
        combos[key].append((row["period"], row["units_sold"]))
        category = product_categories.get(row["sku_code"])
        if category:
            category_history[category].append((row["period"], row["units_sold"]))

    lines: list[dict[str, Any]] = []
    for (sku, loc), history in sorted(combos.items()):
        category = product_categories.get(sku)
        if len(history) >= min_periods_for_own_history:
            basis = "sku_location"
            per_period = _seasonal_naive_baseline(history, target_periods)
            reasoning = (
                f"Baseline computed via seasonal-naive average of this SKU's own "
                f"{len(history)} months of sales history at this location."
            )
        else:
            basis = "category_fallback"
            fallback_history = category_history.get(category, [])
            per_period = _seasonal_naive_baseline(fallback_history, target_periods)
            reasoning = (
                f"Baseline computed via the '{category or 'unknown'}' category's average "
                f"(only {len(history)} months of this SKU's own history — below the "
                f"{min_periods_for_own_history}-month minimum for a self-derived seasonal baseline)."
            )

        for period in target_periods:
            calc = per_period.get(period, {"baseline_units": 0.0, "periods_used": 0})
            lines.append(
                {
                    "sku_code": sku,
                    "location_code": loc,
                    "period": period,
                    "statistical_baseline_units": calc["baseline_units"],
                    "confidence": _confidence_for(basis, calc["periods_used"]),
                    "adjustment_reasoning": reasoning,
                }
            )

    return lines
