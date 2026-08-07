"""Propguru evaluation report endpoints — get, scores, approve, reject."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import delete, desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from fde_agent.agent.propguru_bre import (
    apply_confidence_override,
    apply_value_adjustments,
    condition_snapshot,
    effect_summary,
    match_rules,
)
from fde_agent.agent.propguru_geo import score_location_criteria
from fde_agent.agent.propguru_society_location import resolve_location
from fde_agent.api.dependencies import verify_api_key
from fde_agent.db.models import (
    Agent,
    AgentAction,
    AgentRun,
    PropguruBhkDefaultSize,
    PropguruBreRule,
    PropguruBreRuleApplication,
    PropguruCityScore,
    PropguruDeal,
    PropguruEvaluationCriteria,
    PropguruEvaluationReport,
    PropguruEvaluationScore,
    PropguruInventoryEnrichment,
    PropguruInventoryReference,
    PropguruLocalityScore,
    PropguruMarketComp,
    PropguruProperty,
)
from fde_agent.db.session import get_session

router = APIRouter(prefix="/api/v1/propguru", tags=["propguru"])

# X/Y/Z pricing model (Phase 5, design doc §7). This is the SINGLE place these
# are computed — the refine-preview partial (pages.py) and the code grader
# (propguru_verifier.py) must call into or exactly mirror this logic, never
# duplicate it (see CLAUDE.md hard stop #3).
MAX_PREMIUM_PCT = 0.35  # ceiling Y = base_price * (1 + score_factor * this)
FLOOR_MARGIN_PCT = (
    0.10  # floor X = Y * (1 - this) — acquisition floor, anchored to Y so X <= Y by construction
)
RESALE_MARGIN_PCT = 0.20  # listing Z = Y * (1 + this) — a PRELIMINARY resale/listing estimate,
# a separate transaction from the acquisition X/Y range (confirmed with user, not a
# negotiation buffer on the acquisition price). Placeholder until real refurbishment
# cost and resale-market data exist (see design doc §7.3 / a future use case).

# The 9 distance-based LOCATION criteria pre_evaluate can score deterministically
# from geocoded coordinates (Phase 8) — CRIT-019 (Bus Connectivity) is scale_1_5,
# not distance-based, and is never in this list (always propguru-scorer's job).
_LOCATION_DISTANCE_CODES = [
    "CRIT-011",
    "CRIT-012",
    "CRIT-013",
    "CRIT-014",
    "CRIT-015",
    "CRIT-016",
    "CRIT-017",
    "CRIT-018",
    "CRIT-020",
]


def normalize_score(score: float, scoring_type: str) -> float:
    """Pure — the ONE normalize implementation (design doc §32). Previously
    duplicated inline in both calculate_price and pages.py's refine-preview
    partial (a real CLAUDE.md hard-stop-#3 violation caught while building
    the criteria/BRE-driven overhaul) — both now call this instead. Also used
    by the price-breakdown endpoint (§32) purely for display."""
    if scoring_type == "boolean":
        return min(1.0, max(0.0, score))
    if scoring_type == "scale_1_5":
        return min(1.0, max(0.0, (score - 1.0) / 4.0))
    if scoring_type == "proximity_km":
        return min(1.0, max(0.0, score / 5.0))
    return min(1.0, max(0.0, score))


def _bhk_value_from_bhk_name(bhk_name: str | None) -> float | None:
    """Pure — parses '3.5 BHK' -> 3.5 (kept as a float, unlike
    inventory.py's _bedrooms_from_bhk_name which floors to a whole bedroom
    count) — used to look up PropguruBhkDefaultSize, keyed by this exact
    value so a 3.5 BHK gets a different fallback area than a 3 BHK. Lives
    here (not inventory.py) so both inventory.py's create_deal_from_inventory
    and this module's own pre_evaluate self-heal can import it without a
    circular import (inventory.py already imports pre_evaluate from here)."""
    if not bhk_name:
        return None
    match = re.match(r"\s*(\d+(?:\.\d+)?)", bhk_name)
    if not match:
        return None
    return float(match.group(1))


async def _bhk_default_carpet_sqft(session: AsyncSession, bhk_value: float | None) -> float | None:
    """Look up the Ops-editable BHK-default fallback table (added 2026-08-08
    — see PropguruBhkDefaultSize). Only ever consulted when neither the
    mirror nor a confident enrichment scrape has a real area — the exact gap
    that once left a property with carpet_area_sqft=None entirely and a
    silent ₹0 base_price (the Amoda 2 / OWNER2403 incident)."""
    if bhk_value is None:
        return None
    row = (
        await session.execute(
            select(PropguruBhkDefaultSize).where(PropguruBhkDefaultSize.bhk_value == bhk_value)
        )
    ).scalar_one_or_none()
    return row.default_carpet_sqft if row else None


# Found live 2026-08-08 (Birla Navya Amoda 2, unit 2403) — the price
# calculation itself was internally consistent (score_factor, BRE, X/Y/Z
# ordering all correct) but wildly disconnected from reality: base_price came
# from a locality market comp seeded from a single sample property (that
# property's OWN asking price ÷ an assumed area placeholder, design doc §11
# Phase 4), reapplied against a separately-estimated carpet area — producing
# a Y ~2.3x the seller's real known asking price. propguru_verifier.py's
# _check_price_anchor now flags this class of problem going forward (see
# PRICE_ANCHOR_MISMATCH); the two functions below are the DISPLAY-only
# counterpart, purely for the "ⓘ" price-breakdown modal so an analyst can see
# the real-world anchors (seller asking price, scraped listing ranges)
# alongside the computed price, not just trust the formula blindly. Display-
# only and independent of propguru_verifier's own text-message version —
# never used to gate or change the actual price (CLAUDE.md hard stop #3 is
# about the PRICING FORMULA specifically; this never recomputes it).
_INR_AMOUNT_RE = re.compile(r"₹?\s*([\d,]+(?:\.\d+)?)\s*(cr|crore|l|lac|lakh)\b", re.IGNORECASE)
_INR_UNIT_MULTIPLIER = {"cr": 1e7, "crore": 1e7, "l": 1e5, "lac": 1e5, "lakh": 1e5}


def _parse_inr_range(raw: str | None) -> dict[str, Any] | None:
    """Pure — best-effort parse of a scraped range string like '₹1.04 Cr -
    ₹4.83 Cr' into {low, high, raw} (plain rupees). Returns None on anything
    unparseable — never guesses a number from text it can't confidently read."""
    if not raw:
        return None
    values: list[float] = []
    for match in _INR_AMOUNT_RE.finditer(raw):
        try:
            number = float(match.group(1).replace(",", ""))
        except ValueError:
            continue
        values.append(number * _INR_UNIT_MULTIPLIER[match.group(2).lower()])
    if not values:
        return None
    return {"low": round(min(values), 2), "high": round(max(values), 2), "raw": raw}


# Found live 2026-08-08 — a real MySQL-mirrored inventory
# (initial_customer_asking_price) had a value of literally ₹25, a CRM
# data-entry artifact, not a real price. Comparing Y against it produced a
# "625,799% above asking" ratio — technically correct arithmetic, but
# actively confusing rather than informative. No genuine Indian residential
# unit is priced below this floor, so a value under it is treated as
# implausible/garbage, the same "don't trust obviously-bad data" discipline
# used throughout this codebase (e.g. §31's found="" guardrail).
_MIN_PLAUSIBLE_ASKING_PRICE = 100_000.0


def _compute_price_anchor_comparison(
    price_ceiling_y: float | None, asking_price: float | None
) -> dict[str, Any] | None:
    """Pure — structured comparison of Y against the seller's real known
    asking price, for display. Returns None when there's no real anchor to
    compare against (never fabricates one) or the asking price itself is
    implausibly low (a data-entry artifact, not a real price)."""
    if (
        not price_ceiling_y
        or price_ceiling_y <= 0
        or not asking_price
        or asking_price < _MIN_PLAUSIBLE_ASKING_PRICE
    ):
        return None
    ratio = price_ceiling_y / asking_price
    if ratio > 1.5:
        verdict = "above_asking"
    elif ratio < 0.5:
        verdict = "below_asking"
    else:
        verdict = "in_range"
    return {"asking_price": asking_price, "ratio": round(ratio, 3), "verdict": verdict}


# ── Serializers ────────────────────────────────────────────────────────────────


def _report_out(r: PropguruEvaluationReport) -> dict[str, Any]:
    return {
        "id": str(r.id),
        "deal_id": str(r.deal_id),
        "version": r.version,
        "status": r.status,
        "market_rate_per_sqft": r.market_rate_per_sqft,
        "base_price": r.base_price,
        "score_factor": r.score_factor,
        "price_premium_pct": r.price_premium_pct,
        "price_floor_x": r.price_floor_x,
        "price_ceiling_y": r.price_ceiling_y,
        "listing_price_z": r.listing_price_z,
        "final_price": r.final_price,
        "confidence": r.confidence,
        "agent_reasoning": r.agent_reasoning,
        "analyst_notes": r.analyst_notes,
        "approved_by": r.approved_by,
        "approved_at": r.approved_at.isoformat() if r.approved_at else None,
        "verification_retries": r.verification_retries,
        "grader_flags": r.grader_flags or [],
        "model_grader_retries": r.model_grader_retries,
        "created_at": r.created_at.isoformat(),
        "updated_at": r.updated_at.isoformat(),
    }


def _score_out(
    s: PropguruEvaluationScore, criterion: PropguruEvaluationCriteria | None = None
) -> dict[str, Any]:
    entry: dict = {
        "id": str(s.id),
        "report_id": str(s.report_id),
        "criterion_id": str(s.criterion_id),
        "score": s.score,
        "found": s.found,
        "raw_value": s.raw_value,
        "source": s.source,
        "notes": s.notes,
        "source_url": s.source_url,
        "source_title": s.source_title,
        "source_excerpt": s.source_excerpt,
        "created_at": s.created_at.isoformat(),
        "updated_at": s.updated_at.isoformat(),
    }
    if criterion:
        entry["criterion"] = {
            "criterion_code": criterion.criterion_code,
            "name": criterion.name,
            "category": criterion.category,
            "weight": criterion.weight,
            "scoring_type": criterion.scoring_type,
        }
    return entry


# ── Score validation ───────────────────────────────────────────────────────────


def _validate_score(score: float | None, scoring_type: str, code: str = "") -> None:
    """Raise 422 if score is outside the valid range for the criterion type.
    A None score (found=false — design doc §32) has nothing to validate;
    range checks only apply to a genuinely found value."""
    if score is None:
        return
    loc = f" for {code}" if code else ""
    if scoring_type == "boolean":
        if score not in (0.0, 1.0):
            raise HTTPException(
                status_code=422,
                detail=f"Boolean criterion{loc} requires 0 (absent) or 1 (present), got {score}. "
                f"Do not use a scale — this is a yes/no field.",
            )
    elif scoring_type in ("scale_1_5", "proximity_km"):
        if not (1.0 <= score <= 5.0):
            raise HTTPException(
                status_code=422,
                detail=f"Criterion{loc} ({scoring_type}) score must be between 1 and 5, got {score}.",
            )


def _normalize_score_write(score: float | None, found: bool) -> tuple[float | None, bool]:
    """Pure — the code-level guardrail behind design doc §32, mirroring
    inventory.py's _normalize_enrichment_write exactly. A caller (agent or
    otherwise) claiming found=true with no score is contradictory — treat it
    as found=false instead of trusting the flag blindly, the same lesson
    already learned the hard way for enrichment (an agent once called that
    endpoint with found=true, value="" — the same failure shape would happen
    here as found=true, score=None if not guarded against explicitly)."""
    if score is None:
        return None, False
    return score, found


# ── Pydantic schemas ───────────────────────────────────────────────────────────


class ApproveRequest(BaseModel):
    final_price: float | None = None
    analyst_notes: str | None = None
    approved_by: str = "analyst"


class RejectRequest(BaseModel):
    reason: str | None = None


class CreateReportRequest(BaseModel):
    deal_id: str
    version: int = 1


class SaveScoreRequest(BaseModel):
    criterion_id: str
    score: float | None = None
    # False = genuinely attempted, no supporting data found — a real
    # exclusion, not a skip (design doc §32). score is ignored/forced to
    # None when found=false; see _normalize_score_write.
    found: bool = True
    raw_value: str | None = None
    source: str = "agent"
    notes: str | None = None
    # Evidence for the value — same shape as inventory enrichment's own
    # source_url/title/excerpt (design doc — "show the source as evidence").
    source_url: str | None = None
    source_title: str | None = None
    source_excerpt: str | None = None


class UpdateScoreRequest(BaseModel):
    score: float | None = None
    found: bool = True
    raw_value: str | None = None
    source: str = "analyst"
    notes: str | None = None
    source_url: str | None = None
    source_title: str | None = None
    source_excerpt: str | None = None


class UpdateFinalPriceRequest(BaseModel):
    final_price: float
    analyst_notes: str | None = None


class RefineRequest(BaseModel):
    refinement_request: str
    requested_by: str = "analyst"


class UpdateStatusRequest(BaseModel):
    status: str


class SetBasePriceRequest(BaseModel):
    market_rate_per_sqft: float
    base_price: float


# ── Report endpoints ───────────────────────────────────────────────────────────


@router.post("/evaluations", status_code=201)
async def create_evaluation_report(
    req: CreateReportRequest,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Create a new draft evaluation report for a deal."""
    try:
        did = uuid.UUID(req.deal_id)
        deal = (
            await session.execute(select(PropguruDeal).where(PropguruDeal.id == did))
        ).scalar_one_or_none()
    except ValueError:
        deal = (
            await session.execute(select(PropguruDeal).where(PropguruDeal.deal_code == req.deal_id))
        ).scalar_one_or_none()
    if not deal:
        raise HTTPException(status_code=404, detail=f"Deal '{req.deal_id}' not found")

    report = PropguruEvaluationReport(
        deal_id=deal.id,
        version=req.version,
        status="draft",
    )
    session.add(report)
    await session.commit()
    await session.refresh(report)
    return _report_out(report)


@router.post("/deals/{deal_id}/pre-evaluate", status_code=201)
async def pre_evaluate(
    deal_id: str,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Pre-populate an evaluation report with deterministic scores before the agent pipeline runs.

    Creates the report, sets market_rate + base_price from the market comp DB, and scores
    only the PROPERTY criteria (CRIT-021 Floor, CRIT-022 Facing, CRIT-023 Age — from real
    property columns) and as many LOCATION criteria (CRIT-011..020) as possible from real
    geocoded distances (Phase 8, design doc §5.3/§9.3). Since design doc §32, every one of
    these criteria gets an explicit row — a real score when the underlying data exists, or a
    found=False exclusion when it genuinely doesn't (never a fabricated neutral default).
    AMENITY (CRIT-001..010), CRIT-024/025, and SOCIETY (CRIT-026..030) are no longer
    defaulted here at all — they're owned entirely by the amenity/facility derive agents.
    Returns report_id and context for propguru-scorer, which only handles CRIT-019 (bus
    connectivity) now.
    """
    # ── Resolve deal + property ────────────────────────────────────────────────
    try:
        uid = uuid.UUID(deal_id)
        deal = (
            await session.execute(select(PropguruDeal).where(PropguruDeal.id == uid))
        ).scalar_one_or_none()
    except ValueError:
        deal = (
            await session.execute(select(PropguruDeal).where(PropguruDeal.deal_code == deal_id))
        ).scalar_one_or_none()
    if not deal:
        raise HTTPException(status_code=404, detail=f"Deal '{deal_id}' not found")

    prop = (
        await session.execute(
            select(PropguruProperty).where(PropguruProperty.id == deal.property_id)
        )
    ).scalar_one_or_none()
    if not prop:
        raise HTTPException(status_code=404, detail="Property not found for this deal")

    # Carpet-area self-heal (2026-08-08) — same pattern as the geocoding
    # self-heal further below: a property created before the BHK-default
    # fallback existed (or whose mirror/enrichment genuinely never had a
    # real area) can still be missing carpet_area_sqft entirely. Retried
    # every pre_evaluate call, cheap once it succeeds (the column is simply
    # already set and this is skipped) — never overwrites a real value.
    if not prop.carpet_area_sqft and prop.source_inventory_id:
        ref_for_area = (
            await session.execute(
                select(PropguruInventoryReference).where(
                    PropguruInventoryReference.inventory_id == prop.source_inventory_id
                )
            )
        ).scalar_one_or_none()
        if ref_for_area:
            fallback_sqft = ref_for_area.unit_size_sqft
            source = "mirror"
            if not fallback_sqft:
                fallback_sqft = await _bhk_default_carpet_sqft(
                    session, _bhk_value_from_bhk_name(ref_for_area.bhk_name)
                )
                source = "bhk_default"
            if fallback_sqft:
                prop.carpet_area_sqft = fallback_sqft
                prop.carpet_area_source = source

    # ── Fetch all active criteria keyed by criterion_code ─────────────────────
    all_criteria = (
        (
            await session.execute(
                select(PropguruEvaluationCriteria).where(
                    PropguruEvaluationCriteria.is_active == True
                )
            )
        )
        .scalars()
        .all()
    )
    criteria_by_code = {c.criterion_code: c for c in all_criteria}

    # ── Market comp lookup ─────────────────────────────────────────────────────
    comp = (
        await session.execute(
            select(PropguruMarketComp).where(PropguruMarketComp.locality == prop.locality)
        )
    ).scalar_one_or_none()

    fallback_used = False
    if comp:
        market_rate = comp.avg_price_per_sqft
        market_source = comp.data_source or "db"
        market_trend = comp.price_trend_6m_pct
        market_txn_count = comp.transaction_count_6m
    else:
        market_rate = 10000.0
        market_source = "fallback"
        market_trend = None
        market_txn_count = None
        fallback_used = True

    # A missing carpet_area_sqft must NOT silently become base_price=0 — that
    # produced a report that "completed" with a plausible-looking high
    # confidence but a meaningless ₹0 X/Y/Z (found live, 2026-08-08, on a
    # manually-added property whose carpet area was never set). base_price
    # stays None here; calculate_price refuses to compute a price from it,
    # and trigger_evaluation's mandatory gate below now blocks earlier still.
    base_price = round(market_rate * prop.carpet_area_sqft, 2) if prop.carpet_area_sqft else None

    # ── Create or reuse the draft report ───────────────────────────────────────
    # This endpoint is now called two ways: standalone (a "Prepare for
    # Evaluation" UI action that only wants the deterministic scores + a
    # report_id, so the Vastu/Reputation manual scorers can run before any AI
    # cost is spent — see design doc §11 Phase 10 deviation #1) and bundled
    # inside trigger_evaluation (deals.py), which always calls this right
    # before queuing the AI pipeline. Without reuse, the bundled call would
    # create a SECOND report and silently orphan any Vastu/Reputation scores
    # added against the first one. Reusing the deal's existing draft report
    # (and skipping criteria that already have a score) makes both callers,
    # and repeated "Prepare" clicks, idempotent.
    existing_report = (
        await session.execute(
            select(PropguruEvaluationReport)
            .where(PropguruEvaluationReport.deal_id == deal.id)
            .where(PropguruEvaluationReport.status == "draft")
            .order_by(desc(PropguruEvaluationReport.created_at))
            .limit(1)
        )
    ).scalar_one_or_none()

    if existing_report:
        report = existing_report
        report.market_rate_per_sqft = market_rate
        report.base_price = base_price
        already_scored_codes = {
            row[0]
            for row in (
                await session.execute(
                    select(PropguruEvaluationCriteria.criterion_code)
                    .join(
                        PropguruEvaluationScore,
                        PropguruEvaluationScore.criterion_id == PropguruEvaluationCriteria.id,
                    )
                    .where(PropguruEvaluationScore.report_id == report.id)
                )
            ).all()
        }
        # Design doc §39 follow-up: the "skip already-scored criteria" reuse
        # above was built when geocoding was a single, never-retried attempt
        # at deal intake (Phase 8) — a found=false LOCATION row was
        # permanently correct once written, so skipping it forever on re-runs
        # was harmless. §39 made geocoding retried on every pre_evaluate call,
        # so a stale found=false LOCATION row can now become wrong the moment
        # coordinates are successfully backfilled — without this, the retry
        # below geocodes the property and finds real POIs, but the scores
        # never get written because their codes are already "scored" (with
        # nothing). Only clears agent-sourced, found=false LOCATION rows —
        # never touches a found=true score or an analyst-entered one.
        stale_location_rows = (
            await session.execute(
                select(PropguruEvaluationScore, PropguruEvaluationCriteria.criterion_code)
                .join(
                    PropguruEvaluationCriteria,
                    PropguruEvaluationScore.criterion_id == PropguruEvaluationCriteria.id,
                )
                .where(PropguruEvaluationScore.report_id == report.id)
                .where(PropguruEvaluationCriteria.criterion_code.in_(_LOCATION_DISTANCE_CODES))
                .where(PropguruEvaluationScore.found.is_(False))
                .where(PropguruEvaluationScore.source == "agent")
            )
        ).all()
        for stale_row, stale_code in stale_location_rows:
            already_scored_codes.discard(stale_code)
            await session.delete(stale_row)
        if stale_location_rows:
            await session.flush()
    else:
        report = PropguruEvaluationReport(
            deal_id=deal.id,
            version=1,
            status="draft",
            market_rate_per_sqft=market_rate,
            base_price=base_price,
        )
        session.add(report)
        already_scored_codes: set[str] = set()
    await session.flush()  # populate report.id before scoring

    # ── Deterministic scoring helpers ──────────────────────────────────────────
    is_house = prop.property_type == "independent_house"
    scored: list[dict] = []

    async def _save(
        code: str,
        score: float | None,
        raw: str,
        notes: str,
        found: bool = True,
        source_url: str | None = None,
        source_title: str | None = None,
    ) -> None:
        """Deterministic scoring helper — design doc §32. Every criterion
        pre_evaluate is responsible for gets EXACTLY one row: either a real
        score (found=True) or an explicit found=False exclusion, never a
        silently-skipped gap. Fabricated neutral defaults for genuinely
        missing data are gone — see _normalize_score_write for the guardrail
        against a caller claiming found=True with score=None.

        source_url/source_title: an evidence link for the caller's raw
        value, e.g. a maps pin for a geocoded LOCATION criterion — shown as
        "Source" on the evaluation page. Only meaningful when found=True;
        never stored otherwise (a not-found row has nothing to point at)."""
        if code in already_scored_codes:
            return
        crit = criteria_by_code.get(code)
        if not crit:
            return
        effective_score, effective_found = _normalize_score_write(score, found)
        _validate_score(effective_score, crit.scoring_type, code)
        already_scored_codes.add(code)
        session.add(
            PropguruEvaluationScore(
                report_id=report.id,
                criterion_id=crit.id,
                score=effective_score,
                found=effective_found,
                raw_value=raw,
                source="agent",
                notes=notes,
                source_url=source_url if effective_found else None,
                source_title=source_title if effective_found else None,
            )
        )
        scored.append({"code": code, "score": effective_score, "found": effective_found})

    # ── PROPERTY criteria (CRIT-021 to CRIT-023 only — design doc §32) ────────
    # CRIT-024 (parking) and CRIT-025 (power backup) moved entirely to
    # propguru-society-facility-scorer, which actually has a way to find real
    # data for them (web search) rather than a fabricated neutral default.
    #
    # CRIT-021 Floor Level
    if is_house:
        # A real, known fact (property_type IS known) drives this, not a guess
        # for missing data — floor level genuinely doesn't apply to a
        # standalone house. Kept found=True, same reasoning as amenity's
        # "not mentioned = confirmed absent" carve-out (design doc §32).
        await _save(
            "CRIT-021",
            3.0,
            "independent_house",
            "N/A for independent house — real rule, not missing data",
        )
    elif prop.floor_number is None:
        await _save("CRIT-021", None, "unknown", "No floor_number on property record", found=False)
    else:
        fn = prop.floor_number
        tf = prop.total_floors or 0
        if fn <= 1:
            floor_score = 2.0
        elif fn <= 5:
            floor_score = 3.0
        elif fn <= 10:
            floor_score = 4.0
        else:
            floor_score = 5.0
        if tf > 0 and fn == tf:
            floor_score = max(1.0, floor_score - 1.0)
        await _save("CRIT-021", floor_score, f"floor {fn} of {tf}", f"Rule-based: floor {fn}/{tf}")

    # CRIT-022 Facing
    if not prop.facing:
        await _save("CRIT-022", None, "unknown", "No facing value on property record", found=False)
    else:
        facing_map = {
            "east": 5.0,
            "north": 4.0,
            "north_east": 3.0,
            "northeast": 3.0,
            "west": 3.0,
            "south": 2.0,
        }
        # A real facing value exists even if it's not one of the mapped
        # directions (e.g. south_west) — neutral fallback for that case is a
        # real-data judgment call, not a stand-in for missing data.
        facing_score = facing_map.get(prop.facing.lower(), 3.0)
        await _save(
            "CRIT-022",
            facing_score,
            prop.facing,
            f"Facing {prop.facing} → score {facing_score}",
        )

    # CRIT-023 Property Age
    if prop.building_age_years is None:
        await _save(
            "CRIT-023", None, "unknown", "No building_age_years on property record", found=False
        )
    else:
        age = prop.building_age_years
        if age <= 2:
            age_score = 5.0
        elif age <= 5:
            age_score = 4.0
        elif age <= 10:
            age_score = 3.0
        elif age <= 20:
            age_score = 2.0
        else:
            age_score = 1.0
        await _save(
            "CRIT-023", age_score, f"{age} years", f"Building age {age}yr → score {age_score}"
        )

    # CRIT-001..010 (amenity), CRIT-024/025 (parking/power backup), and
    # CRIT-026..030 (society) are no longer defaulted here at all (design doc
    # §32) — they're 100% owned by propguru-amenity-scorer and
    # propguru-society-facility-scorer, which can actually search for real
    # data instead of fabricating a neutral value. The mandatory gate (Phase
    # C) ensures those agents run before evaluation proceeds.

    # ── LOCATION criteria (CRIT-011 to CRIT-020) ───────────────────────────────
    # Deterministic distance scoring when geocoded coordinates exist (Phase 8,
    # design doc §5.3/§9.3). CRIT-019 (Bus Connectivity) is scale_1_5, not
    # distance-based, and is never scored here — always propguru-scorer's job
    # (a real context classification, not a numeric guess). Since design doc
    # §32, propguru-scorer no longer guesses distances for the other 9 — any
    # LOCATION criterion not covered by a real geocoded POI hit is explicitly
    # excluded (found=False) right here, rather than left for an LLM to
    # invent a plausible-sounding km figure.
    # NOTE: this call can take 60-120+ seconds when coordinates are present —
    # it queries a free, public OSM Overpass endpoint (no API key, no cost)
    # across 9 POI categories with fair-use pacing between calls. See design
    # doc §11 Phase 8 for the measured latency trade-off and why this isn't
    # cached across re-evaluations of the same property (consistent with the
    # same trade-off already accepted for Vastu scoring in Phase 0).
    # (_LOCATION_DISTANCE_CODES is now a module-level constant, defined above
    # near MAX_PREMIUM_PCT — also reused by the stale-row-clearing logic above.)
    # Design doc §39 — geocoding at deal intake (create_deal_from_inventory)
    # is a single, fail-open, never-retried attempt (Phase 8) — a property
    # whose intake-time geocode failed used to stay ungeocoded forever, with
    # all 9 LOCATION criteria permanently excluded ("no geocoded
    # coordinates") even though the locality/city clearly exists and would
    # geocode fine on its own. Retried here, every time pre_evaluate runs
    # (idempotent, cheap when it's already succeeded — lat/long are simply
    # already set and this whole block is skipped), using the same
    # progressively-coarser fallback cascade as intake. Only possible for
    # inventory-sourced properties (source_inventory_id set) — a manually-
    # created property has no locality/society reference row to look up.
    if prop.latitude is None and prop.longitude is None and prop.source_inventory_id:
        ref_for_geo = (
            await session.execute(
                select(PropguruInventoryReference).where(
                    PropguruInventoryReference.inventory_id == prop.source_inventory_id
                )
            )
        ).scalar_one_or_none()
        if ref_for_geo:
            try:
                # Verified society-location cache first (production-accuracy
                # fix), falling through to the automated cascade only when
                # no analyst has verified this society's location yet.
                coords, precision = await resolve_location(
                    session,
                    ref_for_geo.society_name,
                    ref_for_geo.micro_market_name,
                    ref_for_geo.locality_name,
                    ref_for_geo.city_name,
                )
                if coords:
                    prop.latitude, prop.longitude = coords
                    prop.geocode_precision = precision
            except Exception:
                pass  # fail-open — never let a geocoding retry block pre_evaluate

    location_scored_codes: list[str] = []
    if prop.latitude is not None and prop.longitude is not None:
        try:
            location_results = await score_location_criteria(prop.latitude, prop.longitude)
        except Exception:
            location_results = {}
        # Proximity-accuracy fix — read the PERSISTED precision on the
        # property record, not a local variable only set when THIS call
        # happened to do the geocoding. A property whose coordinates were
        # set by a prior /regeocode call or a manual correction still needs
        # its approximate-precision caveat shown here, on every future
        # pre_evaluate call, not just the one call that originally geocoded it.
        precision_note = (
            f" (approximate — geocoded at {prop.geocode_precision} level, not building-exact)"
            if prop.geocode_precision
            and prop.geocode_precision not in ("society", "manual", "verified")
            else ""
        )
        for code, result in location_results.items():
            await _save(
                code,
                result["score"],
                result["raw_value"],
                f"Deterministic (geocoded, Phase 8): {result['raw_value']}{precision_note}",
                source_url=result.get("source_url"),
                source_title=result.get("source_title"),
            )
            location_scored_codes.append(code)
        for code in _LOCATION_DISTANCE_CODES:
            if code not in location_scored_codes:
                await _save(
                    code, None, "not found", "No POI found nearby (geocoded search)", found=False
                )
    else:
        for code in _LOCATION_DISTANCE_CODES:
            await _save(
                code,
                None,
                "unknown",
                "Property has no geocoded coordinates (attempted, no address string resolved)",
                found=False,
            )

    await session.commit()
    await session.refresh(report)

    # ── Build scorer context ───────────────────────────────────────────────────
    market_summary = {
        "locality": prop.locality,
        "market_rate_per_sqft": market_rate,
        "base_price": base_price,
        "base_price_lakhs": round(base_price / 100_000, 2) if base_price else None,
        "price_trend_6m_pct": market_trend,
        "transaction_count_6m": market_txn_count,
        "data_source": market_source,
        "fallback_used": fallback_used,
    }

    return {
        "report_id": str(report.id),
        "deal_id": str(deal.id),
        "deal_code": deal.deal_code,
        "property_summary": f"{prop.bedrooms}BHK, {prop.carpet_area_sqft} sqft, {prop.locality}, {prop.city}",
        "locality": prop.locality,
        "city": prop.city,
        "latitude": prop.latitude,
        "longitude": prop.longitude,
        "property_type": prop.property_type,
        "reused_existing_report": existing_report is not None,
        "pre_scored_count": len(scored),
        "pre_found_count": sum(1 for s in scored if s["found"]),
        "pre_excluded_count": sum(1 for s in scored if not s["found"]),
        "pre_scored_criteria": [s["code"] for s in scored],
        "location_precomputed_codes": location_scored_codes,
        "market_summary": market_summary,
        "message": f"Pre-evaluation complete: {len(scored)} PROPERTY/LOCATION criteria attempted "
        f"({len(location_scored_codes)} location criteria found via geocoded distance; the rest "
        f"excluded — no real data found). propguru-scorer handles CRIT-019 (bus connectivity) "
        f"only; enrichment + the amenity/facility/vastu/reputation derive agents own the rest.",
    }


@router.get("/deals/{deal_id}/evaluation")
async def get_latest_evaluation(
    deal_id: str,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Get the most recent evaluation report for a deal."""
    try:
        uid = uuid.UUID(deal_id)
        deal = (
            await session.execute(select(PropguruDeal).where(PropguruDeal.id == uid))
        ).scalar_one_or_none()
    except ValueError:
        deal = (
            await session.execute(select(PropguruDeal).where(PropguruDeal.deal_code == deal_id))
        ).scalar_one_or_none()
    if not deal:
        raise HTTPException(status_code=404, detail=f"Deal '{deal_id}' not found")

    report = (
        await session.execute(
            select(PropguruEvaluationReport)
            .where(PropguruEvaluationReport.deal_id == deal.id)
            .order_by(desc(PropguruEvaluationReport.created_at))
            .limit(1)
        )
    ).scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail="No evaluation report found for this deal")
    return _report_out(report)


@router.get("/evaluations/{report_id}")
async def get_evaluation_report(
    report_id: str,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Get full evaluation report."""
    try:
        rid = uuid.UUID(report_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid report_id")
    report = (
        await session.execute(
            select(PropguruEvaluationReport).where(PropguruEvaluationReport.id == rid)
        )
    ).scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail=f"Evaluation report '{report_id}' not found")
    return _report_out(report)


@router.get("/evaluations/{report_id}/scores")
async def get_evaluation_scores(
    report_id: str,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Get all scores for a report, grouped by category."""
    try:
        rid = uuid.UUID(report_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid report_id")

    report = (
        await session.execute(
            select(PropguruEvaluationReport).where(PropguruEvaluationReport.id == rid)
        )
    ).scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail=f"Report '{report_id}' not found")

    scores = (
        (
            await session.execute(
                select(PropguruEvaluationScore).where(PropguruEvaluationScore.report_id == rid)
            )
        )
        .scalars()
        .all()
    )

    # Enrich each score with criterion info
    enriched = []
    for s in scores:
        crit = (
            await session.execute(
                select(PropguruEvaluationCriteria).where(
                    PropguruEvaluationCriteria.id == s.criterion_id
                )
            )
        ).scalar_one_or_none()
        enriched.append(_score_out(s, crit))

    # Group by category — order determines display order in the UI
    categories = ["amenity", "location", "property", "society", "vastu", "reputation"]
    grouped = {cat: [] for cat in categories}
    for item in enriched:
        cat = (item.get("criterion") or {}).get("category", "")
        if cat in grouped:
            grouped[cat].append(item)
        else:
            grouped.setdefault("other", []).append(item)

    return {
        "report_id": report_id,
        "total_scored": len(enriched),
        "score_factor": report.score_factor,
        "price_floor_x": report.price_floor_x,
        "price_ceiling_y": report.price_ceiling_y,
        "listing_price_z": report.listing_price_z,
        "final_price": report.final_price,
        "groups": grouped,
    }


# ── Score write endpoints (used by agents + refinement) ───────────────────────


@router.post("/evaluations/{report_id}/scores", status_code=201)
async def save_evaluation_score(
    report_id: str,
    req: SaveScoreRequest,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Save or update a single criterion score."""
    try:
        rid = uuid.UUID(report_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid report_id")

    report = (
        await session.execute(
            select(PropguruEvaluationReport).where(PropguruEvaluationReport.id == rid)
        )
    ).scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail=f"Report '{report_id}' not found")

    try:
        cid = uuid.UUID(req.criterion_id)
    except ValueError:
        crit_lookup = (
            await session.execute(
                select(PropguruEvaluationCriteria).where(
                    PropguruEvaluationCriteria.criterion_code == req.criterion_id
                )
            )
        ).scalar_one_or_none()
        if not crit_lookup:
            raise HTTPException(status_code=404, detail=f"Criterion '{req.criterion_id}' not found")
        cid = crit_lookup.id

    # Validate score against criterion type before writing
    crit = (
        await session.execute(
            select(PropguruEvaluationCriteria).where(PropguruEvaluationCriteria.id == cid)
        )
    ).scalar_one_or_none()
    effective_score, effective_found = _normalize_score_write(req.score, req.found)
    if crit:
        _validate_score(effective_score, crit.scoring_type, crit.criterion_code)

    # Upsert: update existing score if present
    existing = (
        await session.execute(
            select(PropguruEvaluationScore).where(
                PropguruEvaluationScore.report_id == rid,
                PropguruEvaluationScore.criterion_id == cid,
            )
        )
    ).scalar_one_or_none()

    if not effective_found and existing and existing.found:
        # Never let a "not found this time" write downgrade a criterion that
        # was already genuinely found — same anti-regression guardrail as
        # inventory.py's enrichment save (design doc §30/§32). A no-op.
        return _score_out(existing)

    # A "not found" row shouldn't carry a stale/misleading source pointing
    # at a search that didn't actually answer the question — same discipline
    # as inventory.py's enrichment save.
    effective_source_url = req.source_url if effective_found else None
    effective_source_title = req.source_title if effective_found else None
    effective_source_excerpt = req.source_excerpt if effective_found else None

    if existing:
        existing.score = effective_score
        existing.found = effective_found
        existing.raw_value = req.raw_value
        existing.source = req.source
        existing.notes = req.notes
        existing.source_url = effective_source_url
        existing.source_title = effective_source_title
        existing.source_excerpt = effective_source_excerpt
        existing.updated_at = datetime.now(UTC)
        await session.commit()
        await session.refresh(existing)
        return _score_out(existing)
    else:
        score = PropguruEvaluationScore(
            report_id=rid,
            criterion_id=cid,
            score=effective_score,
            found=effective_found,
            raw_value=req.raw_value,
            source=req.source,
            notes=req.notes,
            source_url=effective_source_url,
            source_title=effective_source_title,
            source_excerpt=effective_source_excerpt,
        )
        session.add(score)
        await session.commit()
        await session.refresh(score)
        return _score_out(score)


@router.patch("/evaluations/{report_id}/scores/{score_id}")
async def update_score(
    report_id: str,
    score_id: str,
    req: UpdateScoreRequest,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Update a specific score (used by refinement canvas)."""
    try:
        rid = uuid.UUID(report_id)
        sid = uuid.UUID(score_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid report_id or score_id")

    score = (
        await session.execute(
            select(PropguruEvaluationScore).where(
                PropguruEvaluationScore.id == sid,
                PropguruEvaluationScore.report_id == rid,
            )
        )
    ).scalar_one_or_none()
    if not score:
        raise HTTPException(status_code=404, detail="Score not found")

    # Validate before writing
    crit = (
        await session.execute(
            select(PropguruEvaluationCriteria).where(
                PropguruEvaluationCriteria.id == score.criterion_id
            )
        )
    ).scalar_one_or_none()
    # No anti-downgrade guardrail here (unlike save_evaluation_score) — this
    # endpoint is the analyst-initiated refine/correction path (source
    # defaults to "analyst"); an analyst deliberately marking a criterion
    # excluded overrides a prior agent finding by design, not by accident.
    effective_score, effective_found = _normalize_score_write(req.score, req.found)
    if crit:
        _validate_score(effective_score, crit.scoring_type, crit.criterion_code)

    score.score = effective_score
    score.found = effective_found
    if req.raw_value is not None:
        score.raw_value = req.raw_value
    score.source = req.source
    if req.notes:
        score.notes = req.notes
    # A new source_url/title/excerpt in the request is used as-is. Otherwise,
    # an analyst override (source changing to "analyst") clears the OLD
    # agent-sourced evidence rather than leaving it attached to a value it
    # no longer describes — e.g. an agent's "Fortis Hospital" citation would
    # be misleading left in place once an analyst overrides the distance
    # from a site visit instead.
    if req.source_url is not None or req.source_title is not None or req.source_excerpt is not None:
        score.source_url = req.source_url
        score.source_title = req.source_title
        score.source_excerpt = req.source_excerpt
    elif req.source == "analyst":
        score.source_url = None
        score.source_title = None
        score.source_excerpt = None
    score.updated_at = datetime.now(UTC)
    await session.commit()
    await session.refresh(score)
    return _score_out(score, crit)


# ── Price calculation ──────────────────────────────────────────────────────────


@router.post("/evaluations/{report_id}/calculate-price")
async def calculate_price(
    report_id: str,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Compute score_factor + X/Y/Z prices from current scores and save to report.

    Y (ceiling) uses the exact same formula the old single recommended_price
    did. X (floor) and Z (listing) are derived from Y — see FLOOR_MARGIN_PCT /
    RESALE_MARGIN_PCT above and design doc §7.2."""
    try:
        rid = uuid.UUID(report_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid report_id")

    report = (
        await session.execute(
            select(PropguruEvaluationReport).where(PropguruEvaluationReport.id == rid)
        )
    ).scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail=f"Report '{report_id}' not found")

    scores = (
        (
            await session.execute(
                select(PropguruEvaluationScore).where(PropguruEvaluationScore.report_id == rid)
            )
        )
        .scalars()
        .all()
    )

    if not scores:
        raise HTTPException(
            status_code=422,
            detail="No scores saved yet. Save at least one score before calculating price.",
        )
    if not any(s.found and s.score is not None for s in scores):
        # Every criterion attempted so far was genuinely excluded (found=false)
        # — design doc §32's true-exclusion model means there is nothing to
        # build a price on yet, distinct from "nothing attempted at all" above.
        raise HTTPException(
            status_code=422,
            detail="No criteria with real supporting data yet — every attempted criterion was "
            "excluded (no data found). Cannot calculate a price from zero real data points.",
        )
    if not report.base_price or report.base_price <= 0:
        # Found live 2026-08-08: a property with no carpet_area_sqft made
        # pre_evaluate's base_price silently 0 (market_rate × 0), and this
        # function used to just multiply that 0 through to X/Y/Z, producing a
        # report that "completed" with a plausible high confidence but a
        # meaningless ₹0 price. base_price is now the single required input
        # this function refuses to fabricate around — same discipline as the
        # "no criteria with real data" guard just above.
        raise HTTPException(
            status_code=422,
            detail="Cannot calculate a price — base_price is missing or zero for this report "
            "(the property likely has no carpet_area_sqft set, so market_rate × area = ₹0). "
            "Set carpet_area_sqft via PATCH /properties/{property_id}, then re-run "
            "pre-evaluate before calculating price.",
        )

    # ── BRE (Phase 6, design doc §6) — build the condition-evaluation context
    # from whatever's available: report + the linked inventory (if this deal
    # was created from one, Phase 3). Missing fields evaluate to "not met",
    # never an error — see propguru_bre.rule_condition_met.
    bre_context: dict[str, Any] = {"base_price": report.base_price}
    deal_for_bre = (
        await session.execute(select(PropguruDeal).where(PropguruDeal.id == report.deal_id))
    ).scalar_one_or_none()
    if deal_for_bre and deal_for_bre.property_id:
        prop_for_bre = (
            await session.execute(
                select(PropguruProperty).where(PropguruProperty.id == deal_for_bre.property_id)
            )
        ).scalar_one_or_none()

        # Area-grain reputation scores (Phase 9, design doc §5.3/§7.2) — Ops-
        # managed city/locality master data, looked up by name (not FK-linked
        # to the property) so BRE rules can condition on them alongside the
        # inventory-derived fields below. Missing rows leave these keys absent
        # from bre_context, which rule_condition_met already treats as "not
        # met" (fail-open, same as every other optional BRE field).
        if prop_for_bre and prop_for_bre.city:
            city_score_row = (
                await session.execute(
                    select(PropguruCityScore).where(
                        PropguruCityScore.city_name == prop_for_bre.city
                    )
                )
            ).scalar_one_or_none()
            if city_score_row:
                bre_context.update(
                    {
                        "city_score": city_score_row.city_score,
                        "weather_score": city_score_row.weather_score,
                    }
                )
        if prop_for_bre and prop_for_bre.locality:
            # locality_name alone isn't unique across cities (the table's real
            # key is locality_name + city_name) — filter by both when the
            # property has a city, to avoid MultipleResultsFound.
            locality_q = select(PropguruLocalityScore).where(
                PropguruLocalityScore.locality_name == prop_for_bre.locality
            )
            if prop_for_bre.city:
                locality_q = locality_q.where(PropguruLocalityScore.city_name == prop_for_bre.city)
            locality_score_row = (await session.execute(locality_q)).scalars().first()
            if locality_score_row:
                bre_context.update(
                    {
                        "locality_score": locality_score_row.locality_score,
                        "pet_friendly_index": locality_score_row.pet_friendly_index,
                    }
                )

        if prop_for_bre and prop_for_bre.source_inventory_id:
            ref_for_bre = (
                await session.execute(
                    select(PropguruInventoryReference).where(
                        PropguruInventoryReference.inventory_id == prop_for_bre.source_inventory_id
                    )
                )
            ).scalar_one_or_none()
            if ref_for_bre:
                bre_context.update(
                    {
                        "society_age_years": ref_for_bre.society_age_years,
                        "is_duplicate": ref_for_bre.is_duplicate,
                        "valuation_blocked_reason": ref_for_bre.valuation_blocked_reason,
                        "inventory_status_name": ref_for_bre.inventory_status_name,
                        "initial_customer_asking_price": ref_for_bre.initial_customer_asking_price,
                        "total_floor": ref_for_bre.total_floor,
                        "floor_number": ref_for_bre.floor_number,
                        # Added 2026-08-08 (design doc §35's mirror columns
                        # were never wired into bre_context before) — real,
                        # deterministic legal/registry facts, not scored by
                        # any existing criterion, so a BRE rule on these
                        # doesn't double-count anything score_factor already
                        # weighs in. Missing/null values evaluate to "not
                        # met" (fail-open), same as every other bre_context
                        # field — see propguru_bre.rule_condition_met.
                        "registry_status_name": ref_for_bre.registry_status_name,
                        "registry_maxima": ref_for_bre.registry_maxima,
                        "last_registry_year": ref_for_bre.last_registry_year,
                    }
                )

    active_bre_rules = (
        (await session.execute(select(PropguruBreRule).where(PropguruBreRule.is_active == True)))
        .scalars()
        .all()
    )
    bre_matched = match_rules(active_bre_rules, bre_context)
    all_fired_rules: list[Any] = [r for rules in bre_matched.values() for r in rules]

    # Fetch criteria weights
    weighted_sum = 0.0
    total_weight = 0.0
    for s in scores:
        # True exclusion (design doc §32) — a found=false row (or, defensively,
        # any row with no score) contributes nothing to the price. This is the
        # entire mechanism: score_factor becomes a weighted average over only
        # the criteria that had real supporting data.
        if not s.found or s.score is None:
            continue
        crit = (
            await session.execute(
                select(PropguruEvaluationCriteria).where(
                    PropguruEvaluationCriteria.id == s.criterion_id
                )
            )
        ).scalar_one_or_none()
        if crit:
            normalized = normalize_score(s.score, crit.scoring_type)
            # BRE score-scoped rules (scope="score:<CRITERION_CODE>") adjust the
            # normalized value before it feeds into the weighted sum. This is
            # the per-criterion BRE lookup design doc §32 asked to make real —
            # the mechanism already existed, this loop is where it fires.
            score_scope_rules = bre_matched.get(f"score:{crit.criterion_code}")
            if score_scope_rules:
                normalized = min(
                    1.0, max(0.0, apply_value_adjustments(normalized, score_scope_rules))
                )
            weighted_sum += crit.weight * normalized
            total_weight += crit.weight

    score_factor = weighted_sum / total_weight if total_weight > 0 else 0.0
    price_premium_pct = score_factor * MAX_PREMIUM_PCT

    # base_price is guaranteed > 0 here — the guard above already 422s otherwise.
    base_price = report.base_price
    price_ceiling_y = base_price * (1 + price_premium_pct)
    price_ceiling_y = apply_value_adjustments(price_ceiling_y, bre_matched.get("price_y", []))
    # X (floor) anchored to Y, not base_price directly, so X <= Y holds by
    # construction. Z (listing) is a separate resale estimate, not part of the
    # acquisition negotiation Y/X represent — see RESALE_MARGIN_PCT above.
    price_floor_x = price_ceiling_y * (1 - FLOOR_MARGIN_PCT)
    price_floor_x = apply_value_adjustments(price_floor_x, bre_matched.get("price_x", []))
    price_floor_x = min(price_floor_x, price_ceiling_y)  # BRE must never push X above Y
    listing_price_z = price_ceiling_y * (1 + RESALE_MARGIN_PCT)
    listing_price_z = apply_value_adjustments(listing_price_z, bre_matched.get("price_z", []))
    listing_price_z = max(listing_price_z, price_ceiling_y)  # Z must never fall below Y

    # Determine confidence based on coverage — recalibrated (design doc §32)
    # from "how many criteria have ANY row (including excluded ones)" to "what
    # share of the total possible WEIGHT is backed by real (found=true) data."
    # Weight-based rather than count-based because a missing high-weight
    # criterion should hurt confidence more than a missing low-weight one.
    # `total_weight` here is already the sum of found=true criteria weights,
    # computed in the loop above.
    all_criteria_count = (
        (
            await session.execute(
                select(PropguruEvaluationCriteria).where(
                    PropguruEvaluationCriteria.is_active == True
                )
            )
        )
        .scalars()
        .all()
    )
    total_active_weight = sum(c.weight for c in all_criteria_count)
    coverage = total_weight / total_active_weight if total_active_weight > 0 else 0.0

    if coverage >= 0.9 and score_factor >= 0.6:
        confidence = "high"
    elif coverage >= 0.7:
        confidence = "medium"
    else:
        confidence = "low"
    confidence = apply_confidence_override(confidence, bre_matched.get("confidence", []))

    report.score_factor = round(score_factor, 4)
    report.price_premium_pct = round(price_premium_pct * 100, 2)
    report.price_floor_x = round(price_floor_x, 2)
    report.price_ceiling_y = round(price_ceiling_y, 2)
    report.listing_price_z = round(listing_price_z, 2)
    report.confidence = confidence
    report.updated_at = datetime.now(UTC)

    # Recompute the audit trail fresh every time (this is a trace of the
    # CURRENT calculation, not an immutable historical log — see
    # PropguruBreRuleApplication docstring).
    await session.execute(
        delete(PropguruBreRuleApplication).where(PropguruBreRuleApplication.report_id == rid)
    )
    for rule in all_fired_rules:
        session.add(
            PropguruBreRuleApplication(
                report_id=rid,
                rule_id=rule.id,
                rule_code=rule.rule_code,
                condition_snapshot=condition_snapshot(rule, bre_context),
                effect_applied=effect_summary(rule),
            )
        )

    await session.commit()
    await session.refresh(report)

    found_count = sum(1 for s in scores if s.found and s.score is not None)
    excluded_count = len(scores) - found_count
    return {
        "report_id": report_id,
        "score_factor": report.score_factor,
        "price_premium_pct": report.price_premium_pct,
        "base_price": report.base_price,
        "price_floor_x": report.price_floor_x,
        "price_ceiling_y": report.price_ceiling_y,
        "listing_price_z": report.listing_price_z,
        "confidence": report.confidence,
        "found_criteria": found_count,
        "excluded_criteria": excluded_count,
        "total_criteria": len(all_criteria_count),
        "coverage_pct": round(coverage * 100, 1),
        "bre_rules_applied": [effect_summary(r) for r in all_fired_rules],
    }


@router.get("/evaluations/{report_id}/price-breakdown")
async def get_price_breakdown(
    report_id: str,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """The "ⓘ" detail view (design doc §32) — exactly how X/Y/Z were derived,
    criterion by criterion. Pure read/display assembly over data
    calculate_price already persisted — it does NOT recompute score_factor or
    the prices (no 4th copy of the pricing formula, per CLAUDE.md hard stop
    #3); normalize_score() is called only to show each row's normalized
    contribution for display.
    """
    try:
        rid = uuid.UUID(report_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid report_id")

    report = (
        await session.execute(
            select(PropguruEvaluationReport).where(PropguruEvaluationReport.id == rid)
        )
    ).scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail=f"Report '{report_id}' not found")

    # Real-world price anchors (found live 2026-08-08 — see the module-level
    # comment above _parse_inr_range for the incident this fixes): the
    # seller's known asking price plus any already-scraped 99acres/housing.com
    # listing ranges, shown alongside the computed price so a wildly-wrong
    # base_price/market-rate input is visible immediately, not just inferred
    # from a plausible-looking but disconnected number.
    prop_for_anchors = (
        await session.execute(
            select(PropguruProperty)
            .join(PropguruDeal, PropguruDeal.property_id == PropguruProperty.id)
            .where(PropguruDeal.id == report.deal_id)
        )
    ).scalar_one_or_none()
    asking_price: float | None = None
    listing_ranges: dict[str, Any] = {}
    if prop_for_anchors and prop_for_anchors.source_inventory_id:
        ref_for_anchors = (
            await session.execute(
                select(PropguruInventoryReference).where(
                    PropguruInventoryReference.inventory_id == prop_for_anchors.source_inventory_id
                )
            )
        ).scalar_one_or_none()
        if ref_for_anchors:
            asking_price = ref_for_anchors.initial_customer_asking_price
        listing_rows = (
            (
                await session.execute(
                    select(PropguruInventoryEnrichment).where(
                        PropguruInventoryEnrichment.inventory_id
                        == prop_for_anchors.source_inventory_id,
                        PropguruInventoryEnrichment.field_name.in_(
                            ["housing_listing_range", "acre_99_listing_range"]
                        ),
                        PropguruInventoryEnrichment.found == True,
                    )
                )
            )
            .scalars()
            .all()
        )
        for row in listing_rows:
            parsed = _parse_inr_range(row.value)
            if parsed:
                key = "housing_com" if row.field_name == "housing_listing_range" else "acres_99"
                listing_ranges[key] = parsed
    price_anchors = {
        "asking_price": asking_price,
        "comparison": _compute_price_anchor_comparison(report.price_ceiling_y, asking_price),
        "listing_ranges": listing_ranges,
    }

    # Market-rate provenance (user request 2026-08-08) — is base_price built
    # on a diversely-researched, verified rate, or still an unverified
    # placeholder (design doc §11 Phase 4)? Shown explicitly rather than
    # leaving the analyst to infer trustworthiness from the number alone.
    market_rate_info: dict[str, Any] | None = None
    if prop_for_anchors and prop_for_anchors.locality:
        comp_for_display = (
            await session.execute(
                select(PropguruMarketComp).where(
                    PropguruMarketComp.locality == prop_for_anchors.locality
                )
            )
        ).scalar_one_or_none()
        if comp_for_display:
            market_rate_info = {
                "locality": comp_for_display.locality,
                "avg_price_per_sqft": comp_for_display.avg_price_per_sqft,
                "min_price_per_sqft": comp_for_display.min_price_per_sqft,
                "max_price_per_sqft": comp_for_display.max_price_per_sqft,
                "verified": comp_for_display.verified,
                "sources_consulted": comp_for_display.sources_consulted,
                "data_source": comp_for_display.data_source,
            }

    # Carpet-area provenance — "mirror" (real data) vs. "bhk_default" (the
    # 2026-08-08 fallback table) vs. "analyst" (manual correction), so a
    # BHK-default-derived price is never mistaken for one built on a
    # confirmed real area.
    carpet_area_info = (
        {
            "carpet_area_sqft": prop_for_anchors.carpet_area_sqft,
            "source": prop_for_anchors.carpet_area_source,
        }
        if prop_for_anchors
        else None
    )

    scores = (
        (
            await session.execute(
                select(PropguruEvaluationScore).where(PropguruEvaluationScore.report_id == rid)
            )
        )
        .scalars()
        .all()
    )
    all_criteria = (
        (
            await session.execute(
                select(PropguruEvaluationCriteria).where(
                    PropguruEvaluationCriteria.is_active == True
                )
            )
        )
        .scalars()
        .all()
    )
    criteria_by_id = {c.id: c for c in all_criteria}

    applications = (
        (
            await session.execute(
                select(PropguruBreRuleApplication).where(
                    PropguruBreRuleApplication.report_id == rid
                )
            )
        )
        .scalars()
        .all()
    )
    # Resolve each application's rule scope (rule_id -> PropguruBreRule.scope)
    # so per-criterion applications (scope="score:<CODE>") can be attached to
    # their criterion row below, distinct from price/confidence-level ones.
    rule_ids = [a.rule_id for a in applications if a.rule_id]
    rules_by_id = {}
    if rule_ids:
        rules_by_id = {
            r.id: r
            for r in (
                await session.execute(
                    select(PropguruBreRule).where(PropguruBreRule.id.in_(rule_ids))
                )
            )
            .scalars()
            .all()
        }

    def _app_out(a: PropguruBreRuleApplication) -> dict[str, Any]:
        return {
            "rule_code": a.rule_code,
            "condition_snapshot": a.condition_snapshot,
            "effect_applied": a.effect_applied,
        }

    # "What was ignored" for BRE (user request 2026-08-08) — every ACTIVE
    # rule that was evaluated but did NOT match, so an analyst can see not
    # just what adjusted the price but what was checked and found not
    # applicable. Computed as the complement of "rules with an application
    # row for this report" against "all active rules" — application rows
    # are recomputed fresh on every calculate_price call (design doc §6.4),
    # so this is always in sync with the report's current state without
    # rebuilding bre_context here (which would risk a second, drifting copy
    # of calculate_price's own context-assembly logic).
    all_active_rules = (
        (await session.execute(select(PropguruBreRule).where(PropguruBreRule.is_active == True)))
        .scalars()
        .all()
    )
    fired_rule_ids = {a.rule_id for a in applications if a.rule_id}
    bre_rules_not_matched = [
        {
            "rule_code": r.rule_code,
            "name": r.name,
            "scope": r.scope,
            "condition_field": r.condition_field,
            "condition_operator": r.condition_operator,
            "condition_value": r.condition_value,
        }
        for r in all_active_rules
        if r.id not in fired_rule_ids
    ]

    apps_by_score_scope: dict[str, list[dict]] = {}
    apps_by_price_scope: dict[str, list[dict]] = {
        "price_x": [],
        "price_y": [],
        "price_z": [],
        "confidence": [],
    }
    for a in applications:
        rule = rules_by_id.get(a.rule_id) if a.rule_id else None
        scope = rule.scope if rule else None
        if scope and scope.startswith("score:"):
            apps_by_score_scope.setdefault(scope[len("score:") :], []).append(_app_out(a))
        elif scope in apps_by_price_scope:
            apps_by_price_scope[scope].append(_app_out(a))

    # Every score row, whether found=true (contributed) or found=false
    # (excluded) — each criterion appears exactly once even if it never got a
    # score row at all (never attempted), so the analyst can see the full
    # 34-criteria picture, not just what happened to be saved.
    scored_by_criterion_id = {s.criterion_id: s for s in scores}
    rows: list[dict[str, Any]] = []
    for crit in all_criteria:
        s = scored_by_criterion_id.get(crit.id)
        if s is None:
            rows.append(
                {
                    "criterion_code": crit.criterion_code,
                    "name": crit.name,
                    "category": crit.category,
                    "weight": crit.weight,
                    "scoring_type": crit.scoring_type,
                    "attempted": False,
                    "found": False,
                    "score": None,
                    "normalized": None,
                    "contribution_pct": None,
                    "raw_value": None,
                    "source": None,
                    "source_url": None,
                    "source_title": None,
                    "notes": None,
                    "bre_applications": [],
                }
            )
            continue
        contributed = bool(s.found) and s.score is not None
        normalized = normalize_score(s.score, crit.scoring_type) if contributed else None
        rows.append(
            {
                "criterion_code": crit.criterion_code,
                "name": crit.name,
                "category": crit.category,
                "weight": crit.weight,
                "scoring_type": crit.scoring_type,
                "attempted": True,
                "found": bool(s.found),
                "score": s.score,
                "normalized": round(normalized, 4) if normalized is not None else None,
                "contribution_pct": round(crit.weight * normalized, 4)
                if normalized is not None
                else None,
                "raw_value": s.raw_value,
                "source": s.source,
                "source_url": s.source_url,
                "source_title": s.source_title,
                "notes": s.notes,
                "bre_applications": apps_by_score_scope.get(crit.criterion_code, []),
            }
        )
    rows.sort(key=lambda r: (-r["weight"], r["criterion_code"]))

    found_count = sum(1 for r in rows if r["found"])
    excluded_count = sum(1 for r in rows if r["attempted"] and not r["found"])
    never_attempted_count = sum(1 for r in rows if not r["attempted"])

    return {
        "report_id": report_id,
        "market_rate_per_sqft": report.market_rate_per_sqft,
        "carpet_area_sqft": prop_for_anchors.carpet_area_sqft if prop_for_anchors else None,
        "base_price": report.base_price,
        "score_factor": report.score_factor,
        "price_premium_pct": report.price_premium_pct,
        "price_floor_x": report.price_floor_x,
        "price_ceiling_y": report.price_ceiling_y,
        "listing_price_z": report.listing_price_z,
        "confidence": report.confidence,
        "found_criteria": found_count,
        "excluded_criteria": excluded_count,
        "never_attempted_criteria": never_attempted_count,
        "total_criteria": len(all_criteria),
        "criteria": rows,
        "price_bre_applications": apps_by_price_scope,
        "bre_rules_not_matched": bre_rules_not_matched,
        "price_anchors": price_anchors,
        "market_rate_info": market_rate_info,
        "carpet_area_info": carpet_area_info,
    }


@router.get("/evaluations/{report_id}/bre-applications")
async def get_bre_applications(
    report_id: str,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """List which BRE rules fired on this report's last calculate_price run —
    the plain-English trace behind the evaluation page's Price Adjustments
    panel (design doc §6.3 / §12.3)."""
    try:
        rid = uuid.UUID(report_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid report_id")

    applications = (
        (
            await session.execute(
                select(PropguruBreRuleApplication)
                .where(PropguruBreRuleApplication.report_id == rid)
                .order_by(PropguruBreRuleApplication.created_at)
            )
        )
        .scalars()
        .all()
    )
    return [
        {
            "rule_code": a.rule_code,
            "condition_snapshot": a.condition_snapshot,
            "effect_applied": a.effect_applied,
        }
        for a in applications
    ]


# ── Approve / Reject ───────────────────────────────────────────────────────────


@router.patch("/evaluations/{report_id}/approve")
async def approve_evaluation(
    report_id: str,
    req: ApproveRequest,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Analyst approves the evaluation. Sets deal stage to evaluation_done."""
    try:
        rid = uuid.UUID(report_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid report_id")

    report = (
        await session.execute(
            select(PropguruEvaluationReport).where(PropguruEvaluationReport.id == rid)
        )
    ).scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail=f"Report '{report_id}' not found")

    if report.status == "approved":
        raise HTTPException(status_code=409, detail="Report is already approved")

    now = datetime.now(UTC)
    report.status = "approved"
    report.final_price = req.final_price or report.price_ceiling_y
    report.analyst_notes = req.analyst_notes
    report.approved_by = req.approved_by
    report.approved_at = now
    report.updated_at = now

    # Advance deal stage and set acquisition price
    deal = (
        await session.execute(select(PropguruDeal).where(PropguruDeal.id == report.deal_id))
    ).scalar_one_or_none()
    if deal:
        deal.stage = "evaluation_done"
        deal.target_acquisition_price = report.final_price
        deal.updated_at = now

    # Mark any pending AgentAction pointing to this approval URL as approved
    action_url = f"/api/v1/propguru/evaluations/{report_id}/approve"
    pending_actions = (
        (
            await session.execute(
                select(AgentAction)
                .where(AgentAction.status == "pending_review")
                .where(AgentAction.approval_action["url"].astext == action_url)
            )
        )
        .scalars()
        .all()
    )
    for action in pending_actions:
        action.status = "approved"
        action.decided_at = now
        action.decided_by = req.approved_by
        action.decision_note = req.analyst_notes

    await session.commit()
    await session.refresh(report)
    return {
        "report_id": report_id,
        "status": report.status,
        "final_price": report.final_price,
        "deal_stage": deal.stage if deal else None,
        "approved_by": report.approved_by,
        "approved_at": report.approved_at.isoformat(),
    }


@router.patch("/evaluations/{report_id}/reject")
async def reject_evaluation(
    report_id: str,
    req: RejectRequest,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Analyst rejects the evaluation — deal stays at evaluation_pending for re-run."""
    try:
        rid = uuid.UUID(report_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid report_id")

    report = (
        await session.execute(
            select(PropguruEvaluationReport).where(PropguruEvaluationReport.id == rid)
        )
    ).scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail=f"Report '{report_id}' not found")

    now = datetime.now(UTC)
    report.status = "rejected"
    report.analyst_notes = req.reason
    report.updated_at = now

    # Reset deal to lead so the analyst can trigger a fresh evaluation
    deal = (
        await session.execute(select(PropguruDeal).where(PropguruDeal.id == report.deal_id))
    ).scalar_one_or_none()
    if deal and deal.stage == "evaluation_pending":
        deal.stage = "lead"
        deal.updated_at = now

    await session.commit()
    return {
        "report_id": report_id,
        "status": "rejected",
        "deal_stage": deal.stage if deal else None,
        "reason": req.reason,
    }


# ── Final price override ───────────────────────────────────────────────────────


@router.patch("/evaluations/{report_id}/base-price")
async def set_base_price(
    report_id: str,
    req: SetBasePriceRequest,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Set market_rate_per_sqft and base_price on the report."""
    try:
        rid = uuid.UUID(report_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid report_id")

    report = (
        await session.execute(
            select(PropguruEvaluationReport).where(PropguruEvaluationReport.id == rid)
        )
    ).scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail=f"Report '{report_id}' not found")

    report.market_rate_per_sqft = req.market_rate_per_sqft
    report.base_price = req.base_price
    report.updated_at = datetime.now(UTC)
    await session.commit()
    await session.refresh(report)
    return _report_out(report)


@router.patch("/evaluations/{report_id}/final-price")
async def update_final_price(
    report_id: str,
    req: UpdateFinalPriceRequest,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Set a manual final price override on the report (used by refinement canvas)."""
    try:
        rid = uuid.UUID(report_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid report_id")

    report = (
        await session.execute(
            select(PropguruEvaluationReport).where(PropguruEvaluationReport.id == rid)
        )
    ).scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail=f"Report '{report_id}' not found")

    report.final_price = req.final_price
    if req.analyst_notes:
        report.analyst_notes = req.analyst_notes
    report.updated_at = datetime.now(UTC)
    await session.commit()
    await session.refresh(report)
    return _report_out(report)


_ALLOWED_STATUS_TRANSITIONS = {
    "draft": {"pending_review"},
    "pending_review": {"draft", "approved", "rejected"},
}


@router.patch("/evaluations/{report_id}/status")
async def update_report_status(
    report_id: str,
    req: UpdateStatusRequest,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Internal: update evaluation report status (used by the evaluator agent after creating the HITL action)."""
    try:
        rid = uuid.UUID(report_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid report_id")

    report = (
        await session.execute(
            select(PropguruEvaluationReport).where(PropguruEvaluationReport.id == rid)
        )
    ).scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail=f"Report '{report_id}' not found")

    allowed = _ALLOWED_STATUS_TRANSITIONS.get(report.status, set())
    if req.status not in allowed:
        raise HTTPException(
            status_code=422,
            detail=f"Cannot transition report from '{report.status}' to '{req.status}'",
        )

    report.status = req.status
    await session.commit()
    await session.refresh(report)
    return _report_out(report)


@router.post("/evaluations/{report_id}/refine", status_code=202)
async def trigger_refinement(
    report_id: str,
    req: RefineRequest,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Trigger the AI refinement agent to update specific scores based on analyst feedback."""
    try:
        rid = uuid.UUID(report_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid report_id")

    report = (
        await session.execute(
            select(PropguruEvaluationReport).where(PropguruEvaluationReport.id == rid)
        )
    ).scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail=f"Report '{report_id}' not found")

    if report.status == "approved":
        raise HTTPException(status_code=422, detail="Cannot refine an approved evaluation")

    agent_result = await session.execute(
        select(Agent).where(Agent.name == "propguru-evaluation-refiner")
    )
    agent = agent_result.scalar_one_or_none()
    if not agent:
        raise HTTPException(
            status_code=404,
            detail="Agent 'propguru-evaluation-refiner' not found. Seed it first via /api/v1/agents.",
        )
    if not agent.is_active:
        raise HTTPException(
            status_code=403,
            detail="Agent 'propguru-evaluation-refiner' is not active. Activate it from the Agents dashboard.",
        )

    extra_context = {
        "report_id": str(report.id),
        "deal_id": str(report.deal_id),
        "refinement_request": req.refinement_request,
    }
    run = AgentRun(
        agent_id=agent.id,
        status="pending",
        input={
            "message": f"Refine evaluation report {report_id}: {req.refinement_request[:100]}",
            "extra_context": extra_context,
        },
    )
    session.add(run)
    await session.commit()
    await session.refresh(run)

    try:
        from fde_agent.queue.tasks import run_agent_task

        run_agent_task.delay(
            str(run.id),
            "propguru-evaluation-refiner",
            req.refinement_request,
            extra_context,
        )
    except Exception:
        pass

    return {
        "run_id": str(run.id),
        "report_id": str(report.id),
        "status": "queued",
        "message": "Refinement agent started — poll /api/v1/runs/{run_id} for status",
    }


@router.get("/evaluations/{report_id}/action")
async def get_evaluation_action(
    report_id: str,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Return the most recent pending AgentAction for this evaluation report.

    Used by the evaluation UI to obtain the action_id before opening the
    conversational refine canvas (which operates on actions, not reports).
    Returns 404 if no pending_review action exists for this report.
    """
    try:
        rid = uuid.UUID(report_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid report_id")

    report = (
        await session.execute(
            select(PropguruEvaluationReport).where(PropguruEvaluationReport.id == rid)
        )
    ).scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail=f"Report '{report_id}' not found")

    action = (
        await session.execute(
            select(AgentAction)
            .where(AgentAction.approval_action["url_params"]["report_id"].as_string() == report_id)
            .where(AgentAction.status == "pending_review")
            .order_by(desc(AgentAction.created_at))
            .limit(1)
        )
    ).scalar_one_or_none()

    if not action:
        raise HTTPException(
            status_code=404,
            detail="No pending approval action found for this report. The evaluation may not have completed or was already decided.",
        )

    return {
        "action_id": str(action.id),
        "status": action.status,
        "title": action.title,
        "enable_refinement": True,
    }


# ── Verification loop ─────────────────────────────────────────────────────────


class GraderResultRequest(BaseModel):
    verification_retries: int
    grader_flags: list[str] = []
    model_grader_retries: int = 0


@router.post("/evaluations/{report_id}/grader-result")
async def save_grader_result(
    report_id: str,
    req: GraderResultRequest,
    session: AsyncSession = Depends(get_session),
    _: str = Depends(verify_api_key),
):
    """Persist grader verdicts to the evaluation report (called by the verifier node)."""
    try:
        rid = uuid.UUID(report_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid report_id")

    report = (
        await session.execute(
            select(PropguruEvaluationReport).where(PropguruEvaluationReport.id == rid)
        )
    ).scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail=f"Report '{report_id}' not found")

    report.verification_retries = req.verification_retries
    report.grader_flags = req.grader_flags or []
    report.model_grader_retries = req.model_grader_retries
    await session.commit()
    await session.refresh(report)
    return {
        "report_id": report_id,
        "verification_retries": report.verification_retries,
        "grader_flags": report.grader_flags,
        "model_grader_retries": report.model_grader_retries,
    }
