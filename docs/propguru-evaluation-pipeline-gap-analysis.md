# Propguru Evaluation Pipeline — Mental Model vs. Implementation

**Status**: Analysis only — nothing in this document has been implemented or changed. Written for review; use it to decide what (if anything) should be fixed.
**Date**: 2026-07-31
**Scope**: The end-to-end path from a MySQL inventory record to an approved evaluation, and specifically how missing/present data and BRE rules interact with the X/Y/Z price calculation.

---

## 1. The model being checked

The user's description of the pipeline, verbatim:

1. Inventory (one or many duplicates in MySQL) →
2. Deal (selected one record copied into Postgres) →
3. Data enrichment from the web →
4. Derive other details from the deal details, used in evaluation →
5. Evaluate (refer to evaluation criteria and BRE) →
6. Approve / Reject / Refine with AI

And the core claim: for each evaluation criterion, there is supporting data (entered by the user, enriched, or derived). BRE is looked up for that corresponding criterion and applied. X, Y, Z are calculated accordingly.

- If the data (primary/enriched/derived) is **not there**, that criterion **can't be considered**.
- If the data **is there**, it's mapped into the score/unit the criterion expects, and BRE is applied on top.

---

## 2. Verdict

The six-stage *sequence* is directionally correct. Three things about how those stages actually behave don't match:

1. **Enrichment and "derive" are optional, decoupled, manually-triggered side steps — not mandatory, ordered stages of the pipeline.** A deal can be evaluated with zero enrichment and most derive steps never run.
2. **"If data isn't there, the criterion can't be considered" is only true in one narrow case: a derive step that was *never triggered* at all.** Once a derive step *runs*, it essentially always produces a score anyway, substituting a documented neutral/conservative default — and that default participates fully in the price calculation, indistinguishably from a confidently-known value.
3. **BRE is not a universal per-criterion lookup.** The mechanism supports scoping a rule to one criterion (`score:<CRITERION_CODE>`), but every rule that actually exists today is scoped to price or confidence, never to an individual criterion.

---

## 3. Step-by-step comparison

### Step 1 → 2: Inventory → Deal

**Matches the model.** `propguru_inventory.reference` mirrors MySQL `inventories` (`src/fde_agent/api/routes/propguru/inventory.py`, Phase 1 of the design doc). Duplicate submissions of the same physical unit (`society_name_id` + `society_tower_id` + `flat_number`) are resolved by `_compute_canonical_assignments` — lowest asking price among complete, non-blocked candidates wins `is_canonical`. Only a canonical row can be promoted via `create_deal_from_inventory`, which creates `propguru_properties` + `propguru_deals`.

**One correction**: this promotion is always **manual** — `POST /inventory/{id}/create-deal` / the "+ Create Deal" button. `/simulation/seed` deliberately creates zero deals (design doc §22) — there is no automatic step 1 → 2 transition.

### Step 3: Data enrichment from the web

Exists (`propguru-enrichment-scraper`, design doc Phase 7) but is **not required or ordered**. It's a standalone leaf agent (design doc §5.1.1), fully decoupled from evaluation — it can run before *or* after deal creation, or never. It writes to `propguru_inventory.enrichment` (14 tracked fields: `toilet_id`, `covered_parking`, `open_parking`, `registry_status_id`, `unit_size_id`, `builder`, `exit_facing_id`, `balcony_facing_id`, `total_floor`, `sunlight_score`, `last_registry_year`, `registry_maxima`, `housing_listing_range`, `acre_99_listing_range`), keyed by inventory, not by deal or report.

**Gap**: of those 14 fields, only `builder` and `exit_facing_id` (→ `propguru_properties.facing`) actually flow into evaluation, via `_backfill_property_from_enrichment` in `inventory.py` (design doc §28). Confirmed directly — the two agents that score the categories where the other 12 fields would logically apply have no way to read them:

```
agents/configs/propguru-amenity-scorer.yaml           tools: [web_search, propguru_get_report_scores, propguru_save_evaluation_score]
agents/configs/propguru-society-facility-scorer.yaml  tools: [web_search, propguru_get_report_scores, propguru_save_evaluation_score]
```

Neither has `propguru_get_inventory_details` (the tool that would let it see enrichment). So CRIT-024 "Covered Parking" runs its own **independent, duplicate** web search rather than ever reading the `covered_parking` value Phase 7 enrichment may already have found for the same inventory. Enrichment and derivation are two parallel, disconnected data-gathering mechanisms today, bridged only for builder/facing.

### Step 4: "Derive other details from the deal, used in evaluation"

This is several independent mechanisms, not one step:

| Mechanism | Trigger | Criteria covered |
|---|---|---|
| `pre_evaluate` (deterministic) | Automatic — fires on "Prepare for Evaluation" or "Evaluate" | CRIT-021–023 (floor/facing/age from real property data), CRIT-011–020 where geocoding succeeds |
| `propguru-vastu-scorer` | **Manual** — "Score Vastu Compliance" button | CRIT-031 |
| `propguru-builder-scorer` / `-society-scorer` / `-water-scorer` | **Manual** — one button each | CRIT-032 / CRIT-033 / CRIT-034 |
| `propguru-amenity-scorer` | **Manual** — "Research Amenities via Web" | CRIT-001–010 |
| `propguru-society-facility-scorer` | **Manual** — "Research ... via Web" | CRIT-024–030 |

None of the manual ones run automatically as part of "Evaluate." A report can pass verification and reach the analyst inbox with several of these categories still sitting on their neutral placeholder, never having been researched.

### Step 5: Evaluate (criteria + BRE)

Also two steps in the current UI, not one: **"Prepare for Evaluation"** (`pre_evaluate`, deterministic, free) and **"Run AI Evaluation"** (`propguru-evaluation-supervisor` → `propguru-scorer` fills remaining LOCATION gaps → `propguru-evaluator` calls `calculate_price`). Sitting between the evaluator finishing and the analyst ever seeing the report is a **2-phase verification loop** (deterministic code grader, then an LLM model grader, `propguru_verifier.py`) with automatic retry/escalation. This loop isn't mentioned in the six-step model but is a real, automatic part of this stage.

### Step 6: Approve / Reject / Refine with AI

**Matches exactly.** Standard HITL flow (`AgentAction` proposals, the refine canvas). No differences found here.

---

## 4. The core claim: "data → score/unit → BRE lookup → X/Y/Z"

### What `calculate_price` actually does

`src/fde_agent/api/routes/propguru/evaluation.py`, function `calculate_price` (line 765):

1. Fetches every `PropguruEvaluationScore` row that **exists** for the report:
   ```python
   scores = select(PropguruEvaluationScore).where(PropguruEvaluationScore.report_id == rid)
   ```
   (lines 587–593 for the equivalent read elsewhere; same pattern at 888–890 inside `calculate_price` itself.)
2. For each row, normalizes by `scoring_type`: boolean → clamp to [0,1]; `scale_1_5` → `(score − 1) / 4`; `proximity_km` → `score / 5`.
3. Applies any BRE rule scoped to `score:<that criterion's code>` to the normalized value.
4. Accumulates `weight × normalized` into `score_factor = weighted_sum / total_weight`.
5. `price_ceiling_y`, `price_floor_x`, `listing_price_z` are all derived from `score_factor` and `base_price`, then adjusted by any `price_x`/`price_y`/`price_z`-scoped BRE rules; confidence is set last, adjustable only downward by `confidence`-scoped rules.

### "If data isn't there, the criterion can't be considered"

**True in exactly one sense**: a criterion with **zero score rows** is genuinely excluded from both the numerator and denominator of `score_factor` — the loop above only ever sees rows that exist. This happens when a derive step was **never triggered**.

**Not true once a derive step actually runs.** In practice, every derive mechanism in this system is written to *always* produce a score, substituting a clearly-flagged conservative default rather than leaving the criterion empty:

- `pre_evaluate` defaults AMENITY (CRIT-001–010) to `0.0` ("No") with `raw_value="unknown"` when there's no data source for them.
- Same function defaults CRIT-024 (Parking) / CRIT-027 (Society Type) / CRIT-029 (Water Quality) / CRIT-030 (Maintenance) to neutral `3.0`, and CRIT-025 (Power Backup) / CRIT-026 (Gated Security) to `0.0`.
- `propguru-vastu-scorer` defaults CRIT-031 to `3.0` with an explicit "facing not yet enriched" note when facing is missing, rather than leaving it unscored (fixed 2026-07-31 — it used to ask a clarifying question and produce nothing at all).
- `propguru-builder-scorer` / `-society-scorer` / `-water-scorer` all default to neutral `3.0` when their web search finds nothing (documented gotcha in `CLAUDE.md`).
- `propguru-amenity-scorer` / `-society-facility-scorer` are explicitly instructed: "always assign a score... unsure means 0.0."

**Corrected statement**: missing data almost never excludes a criterion once its derive step has run. It produces a deliberately conservative score that counts *fully and indistinguishably* in the weighted average and the price math — the only place the distinction survives is `raw_value` / `notes` / `source` on the score row, which the Evaluation page displays but which `calculate_price` itself does not treat any differently.

Real exclusion only happens for a criterion whose derive step the analyst never clicked at all. Even then, it's bounded: the code grader's coverage check (`MIN_COVERAGE = 32/34` criteria) tolerates roughly 2 such gaps before blocking or retrying the evaluation — so in practice almost everything ends up scored, one way or another, before a report can be approved.

### "Lookup into the BRE for that corresponding criteria"

The mechanism exists — a `PropguruBreRule` can be scoped to `score:<CRITERION_CODE>` — but is **unused in the current seed data**. All 3 seeded rules (`src/fde_agent/api/routes/propguru/simulation.py`, `_BRE_RULES`):

| Rule | Scope | Effect |
|---|---|---|
| BRE-001 Aging building caution | `price_y` | `society_age_years > 20` → −5% |
| BRE-002 Valuation blocked caution | `confidence` | `valuation_blocked_reason is not null` → force `low` |
| BRE-003 CRM-flagged duplicate caution | `confidence` | `is_duplicate` → force `medium` |

None is scoped to an individual criterion's score. So today, "evaluate a criterion, then look up its BRE rule" doesn't actually happen for any real criterion — BRE only ever adjusts the final price bounds or confidence directly, once per report. This is a matter of what's *configured* (an Ops user could author a `score:CRIT-XXX` rule at any time via the BRE Rules tab on `/propguru/rules`), not a code limitation — but describing BRE as a "per-criterion lookup" overstates what's actually wired up in practice right now.

---

## 5. Summary table

| Your model | Implementation | Match? |
|---|---|---|
| Inventory → Deal is a clean, one-directional copy | Same, but always a manual promotion (no auto-create) | Mostly |
| Enrichment happens after deal creation, before derivation | Enrichment is unordered relative to deal creation, and optional | No |
| Enriched data feeds derivation | True for `builder`/`facing` only; the other 12 enriched fields are never read by any scorer | Partially |
| Derivation happens for every criterion as part of the pipeline | Only floor/facing/age/some-location is automatic; Vastu/Reputation/Amenity/Facility all need a manual click each | No |
| Evaluate is one step, referencing criteria + BRE | Two steps (Prepare, then Run AI Evaluation) plus a 2-phase verification/retry loop | Partially |
| Missing data → criterion excluded | Only true if the derive step was *never run*; a run that finds nothing still produces a scored default | No |
| BRE is looked up per criterion | Mechanism supports it; zero seeded rules actually use it — all 3 target price/confidence | No |
| X/Y/Z computed from weighted, BRE-adjusted scores | Accurate as described | Yes |
| Approve/Reject/Refine with AI | Accurate as described | Yes |

---

## 6. Candidate follow-ups (not decided, not implemented)

Flagging these as things worth a decision, not proposing to build any of them yet:

1. **Should enrichment data actually feed the amenity/facility derive-agents?** Right now `covered_parking`, `open_parking`, `registry_status_id`, `unit_size_id`, `toilet_id`, etc. are scraped once by enrichment and then scraped *again, independently* by the derive-agents that score the criteria those facts would answer. Giving those agents the `propguru_get_inventory_details` tool (already built for the enrichment agent) would let them skip a search when the answer is already known, and keep the two mechanisms from disagreeing with each other.
2. **Should the manual derive steps (Vastu/Reputation/Amenity/Facility) be foldable into "Evaluate" itself**, at least as an opt-in "run everything" button, rather than requiring N separate clicks before a report reflects real research? This is a deliberate design choice already made (design doc §5.1.1, for token-cost and latency reasons) — worth re-confirming it's still the right tradeoff now that there are 6 separate manual scorers instead of 1.
3. **Should any BRE rules actually be authored against `score:<CRITERION_CODE>`?** The mechanism has existed since Phase 6 but has zero real examples — if per-criterion adjustments are part of the intended business logic, they need to be written, not just theoretically supported.
4. **Should the readiness gate reflect derive-step completeness, not just enrichment?** `evaluate_inventory_readiness()` only checks enrichment presence/staleness — it has never checked whether Vastu/Reputation/Amenity/Facility were ever run (a known, documented gap since Phase 10). An analyst can approve a report where most qualitative categories are still on their neutral default with no gate flagging it, only the raw_value text on each row.
