"""E902AI forecast accuracy tracking — design doc §7.5/§13 Phase 5. Pure
functions, no DB — same "deterministic logic separated from the endpoint
that fetches/persists it" discipline as e902ai_forecast_baseline.py and
e902ai_review_thresholds.py.

WHY "SIMULATED ACTUALS" EXISTS
Real accuracy tracking needs real sales actuals to land for a period that
already had a forecast — which only happens as real time passes. This POC
has no time-lag (a forecast run always targets FUTURE periods relative to
"today"), so there's nothing to compare against yet. `generate_actuals()`
deterministically synthesizes what "the real numbers, once they came in"
would plausibly look like — injecting a realistic, per-line forecast
error (not simply echoing the forecast back, which would make every
accuracy metric trivially perfect and useless as a demo) — standing in
for the same "connect to a real system, eventually" gap Phase 1's
synthetic ERP/CRM sync already stands in for.

METRICS (design doc §7.5, standard FMCG demand-planning vocabulary)
  MAPE — Mean Absolute Percentage Error, unweighted average of per-line error.
  WAPE — Weighted APE, volume-weighted (the standard industry metric,
         since raw MAPE overweights low-volume SKUs).
  Bias — signed average error direction (over/under/on_target), tracked
         separately from magnitude since "always 10% high" is a different,
         more fixable problem than "±10% randomly".
  FVA  — Forecast Value Add: mape(baseline-only) - mape(final) for the
         SAME group. Positive means the AI adjustment layer measurably
         improved on the plain statistical baseline; negative means it
         made things worse. Only meaningful because the baseline is kept
         as its own permanent column (e902ai_forecast_baseline.py), never
         overwritten — the exact design choice §7.5 flags as the
         precondition for this metric to be computable at all.

All aggregate metrics are computed fresh from per-line records on every
call, never pre-materialized — matching design doc §6.5's own stated
"aggregated views computed on read" principle for this table.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Callable
from typing import Any

BIAS_TOLERANCE_PCT = 5.0


def _stable_int(*parts: str) -> int:
    digest = hashlib.sha256("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()
    return int(digest[:12], 16)


def generate_actuals(lines: list[dict[str, Any]], client_company_id: str) -> list[dict[str, Any]]:
    """lines: dicts with sku_code, location_code, period, final_units,
    statistical_baseline_units. Returns the same dicts plus a deterministic
    actual_units — a realistic ±20% forecast error injected per line, never
    identical to the forecast itself."""
    out = []
    for line in lines:
        base = line.get("final_units")
        if base is None:
            base = line.get("statistical_baseline_units") or 0.0
        seed = _stable_int(
            client_company_id, line["sku_code"], line["location_code"], line["period"], "actual"
        )
        error_pct = (seed % 41 - 20) / 100.0  # deterministic, -20% to +20%
        actual_units = max(0.0, round(base * (1 + error_pct), 1))
        out.append({**line, "actual_units": actual_units})
    return out


def _ape(predicted: float | None, actual: float | None) -> float | None:
    if predicted is None or actual is None or actual == 0:
        return None
    return abs(predicted - actual) / actual * 100.0


def _bias_pct(predicted: float | None, actual: float | None) -> float | None:
    if predicted is None or actual is None or actual == 0:
        return None
    return (predicted - actual) / actual * 100.0


def _bias_direction(
    bias_pct: float | None, tolerance_pct: float = BIAS_TOLERANCE_PCT
) -> str | None:
    if bias_pct is None:
        return None
    if bias_pct > tolerance_pct:
        return "over"
    if bias_pct < -tolerance_pct:
        return "under"
    return "on_target"


def compute_accuracy_metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    """records: dicts with statistical_baseline_units, final_units,
    actual_units. Returns the aggregate MAPE/WAPE/bias/FVA for this group —
    a group of 0 valid records returns all-null metrics rather than
    dividing by zero or crashing."""
    valid = [r for r in records if r.get("actual_units")]
    if not valid:
        return {
            "count": 0,
            "mape": None,
            "mape_baseline_only": None,
            "wape": None,
            "avg_bias_pct": None,
            "fva_pct": None,
            "over_count": 0,
            "under_count": 0,
            "on_target_count": 0,
        }

    final_apes = [_ape(r["final_units"], r["actual_units"]) for r in valid]
    baseline_apes = [_ape(r["statistical_baseline_units"], r["actual_units"]) for r in valid]
    bias_pcts = [_bias_pct(r["final_units"], r["actual_units"]) for r in valid]

    mape = sum(final_apes) / len(final_apes)
    mape_baseline = sum(baseline_apes) / len(baseline_apes)

    total_abs_error = sum(abs(r["final_units"] - r["actual_units"]) for r in valid)
    total_actual = sum(r["actual_units"] for r in valid)
    wape = (total_abs_error / total_actual * 100.0) if total_actual else None

    avg_bias = sum(bias_pcts) / len(bias_pcts)
    directions = [_bias_direction(b) for b in bias_pcts]

    return {
        "count": len(valid),
        "mape": round(mape, 2),
        "mape_baseline_only": round(mape_baseline, 2),
        "wape": round(wape, 2) if wape is not None else None,
        "avg_bias_pct": round(avg_bias, 2),
        "fva_pct": round(mape_baseline - mape, 2),
        "over_count": directions.count("over"),
        "under_count": directions.count("under"),
        "on_target_count": directions.count("on_target"),
    }


def group_accuracy_records(
    records: list[dict[str, Any]], key_fn: Callable[[dict[str, Any]], str]
) -> dict[str, dict[str, Any]]:
    """Groups records by key_fn(record) and computes metrics per group —
    the shared engine behind every group_by option the /accuracy endpoint
    supports (sku/category/location/forecast_run)."""
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in records:
        groups[key_fn(r)].append(r)
    return {k: compute_accuracy_metrics(v) for k, v in groups.items()}
