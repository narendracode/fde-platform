# Propguru Inventory-Driven Evaluation — Design Document

**Status**: Draft for review — no code has been written against this document yet.
**Purpose**: Define how the Propguru evaluation use case is enhanced to source real inventory data from the production MySQL dump, enrich it via web scraping, compute derived scores, apply a Business Rule Engine (BRE), and produce an `X` / `Y` / `Z` price output — replacing the current single `recommended_price` and the hardcoded seed data.

---

## 1. Grounding: what exists today

Before proposing anything new, here is the current state, verified against the actual codebase (not just the PRD docs):

- **Databases**: `docker-compose.yml` already runs a `mysql:8.4` service seeded from `crm.sql` (a real Django-CRM production dump, ~2MB, 3457 lines, checked into the repo root). **No application code touches MySQL today** — no driver dependency, no connection string, no tool. It is provisioned but dormant infrastructure.
- **`inventories` table** (MySQL) is confirmed to exist with the columns the requirements describe, plus a lot more: pricing (`customer_asking_price`, `sourcing_price`, `cost_to_company`, `selling_price`, `listing_price_to_sell`), lifecycle (`inventory_status_id`, `occupancy_status_id`, `selling_date`, `sourcing_date`, `days_to_close`), RM/CP assignment FKs, and — notably — it **already has a `sunlight_score` and `sourcing_score` integer column**. It does **not** carry address/locality/city directly; that comes through `society_name_id → inventory_societies (builder, age, locality_id, acres_99_listing_url) → localities → micro_markets → cities → states/countries`. There is no lat/long anywhere in this chain.
- **`inventory_societies`** already stores `builder`, `age`, and — very usefully — an `acres_99_listing_url` per society. This gives the scraping agent a direct URL instead of a blind search for most societies.
- **PII risk**: the MySQL dump's `customers` table contains PAN numbers, bank account/IFSC, mobile numbers, ID proofs, and addresses. This is real production PII, not synthetic data. Any sync or seed pipeline must never touch customer/financial tables and must be scoped to an explicit column whitelist on `inventories` (+ read-only lookup tables for locality/builder). This is a hard constraint, not a nice-to-have.
- **Postgres domain model** (`src/fde_agent/db/models.py`): `propguru_properties`, `propguru_deals`, `propguru_channel_partners`, `propguru_evaluation_criteria`, `propguru_evaluation_reports`, `propguru_evaluation_scores`, `propguru_market_comps` — all in the default `public` schema. **No Postgres migration in this repo has ever used a non-`public` schema** — this will be a first.
- **Pipeline reality vs. YAML on disk**: the live pipeline is only 3 agents deep — `propguru-scorer` → `propguru-vastu-scorer` → `propguru-evaluator`. `propguru-data-collector.yaml` and `propguru-market-analyst.yaml` still exist as files but are **orphaned** — their jobs (attribute pre-scoring, base-price setting) were absorbed into a deterministic FastAPI endpoint, `POST /deals/{deal_id}/pre-evaluate`, which scores CRIT-021..030 and CRIT-001..010 with plain Python rules (floor bucket, facing lookup, age bucket) and falls back to hardcoded neutral defaults (e.g. `3.0`, `0.0`) wherever the property record has no source column for that criterion (parking, power backup, gated security — exactly the gap the MySQL inventory data can fill).
- **The Vastu commit (`f6a7863`) is the reusable pattern** for adding a new scored dimension without touching core tables: add one row to `propguru_evaluation_criteria`, add one leaf `react` agent with 1-2 tools, wire it into the supervisor's worker list. Zero schema migration was needed for CRIT-031. This is the cheapest, lowest-blast-radius way to add most of the new "derived score" fields the requirements ask for.
- **`calculate_price`** (`evaluation.py`): `score_factor = Σ(weight·normalize(score)) / Σ(weight)`; `recommended_price = base_price × (1 + score_factor × 0.35)`; confidence is `high` if `coverage≥0.9 and score_factor≥0.6`, `medium` if `coverage≥0.7`, else `low`. This exact normalize+weighted-average logic is duplicated in three places today (`evaluation.py`, `pages.py` refine preview, and implicitly in the code grader) — already flagged as a hard-stop in `CLAUDE.md`. Any redesign must keep this a **single source of truth**, not a fourth copy.

---

## 2. Scope of this enhancement

1. Mirror the MySQL `inventories` table (and the minimum lookup chain needed for locality/builder) into a **dedicated Postgres schema**, isolated from both the MySQL prod source and Propguru's own authored domain tables.
2. Add an **enrichment stage** (web / 99acres / housing.com scraping) that fills in the columns the requirements list as scrapeable, with per-field provenance and confidence — never silently overwriting mandatory CRM data.
3. Add a **derived-scoring stage** for the ~15 new score types requested (vastu-style qualitative scores, deterministic distance scores, and city/locality-level reference scores).
4. Introduce a **Business Rule Engine (BRE)**: a data-driven, Ops-managed table of conditional adjustments (percentage or absolute) that apply to specific scores or directly to price bounds.
5. Replace the single `recommended_price` output with **X (floor) / Y (ceiling) / Z (listing price)**, and propagate that change through calculation, refine-preview, and verification.
6. Replace the hardcoded seed data (`_PROPERTIES`, `_deals` in `simulation.py`) with a realistic sample **derived from actual (PII-scrubbed) inventory records**, and clean up the now-fully-dead agent configs.

Explicitly **out of scope** for this document: actual BRE rule content (business-authored, TBD), actual scraping implementation/vendor choice, and any code.

---

## 3. Data architecture

### 3.1 Schema boundary principle

The user's requirement — "maintain a reference of inventory in separate schema so that it doesn't override prod/staging data" — is interpreted as a **bounded-context boundary**, not just a naming convention:

| Schema | Contains | Why |
|---|---|---|
| `propguru_inventory` (new) | Raw mirror of MySQL `inventories` (+ minimal locality/builder lookups), scraped enrichment, sync audit log | Data that **mirrors an external system**. It can be wholesale truncated and re-synced at any time without touching anything Propguru has authored. Its lifecycle is owned by the sync job, not by analysts. |
| `public` (existing) | `propguru_properties`, `propguru_deals`, `propguru_evaluation_*`, `propguru_market_comps`, new `propguru_bre_rules`, new city/locality reference tables | Propguru's own authored domain + evaluation logic. Owned by the application/Ops, changed by analyst/ops action, never bulk-replaced by a sync job. |

This is a stronger boundary than "just don't run migrations against MySQL" — it means a bug or a bad re-sync in the mirror layer can never cascade into evaluation reports, scores, or deal history, because those live in a different schema with only a soft reference column between them (`propguru_properties.source_inventory_id`), not a hard FK with cascade delete.

### 3.2 New tables (conceptual — column lists, not DDL)

**`propguru_inventory.reference`** — 1 row per MySQL `inventories.inventory_id`. Whitelisted mandatory + supporting columns only (never customer/financial tables):
`inventory_id` (unique, natural key), `inventory_name`, `inventory_description`, `flat_number`, `floor_number`, `total_floor`, `initial_customer_asking_price`, `poc_type_id` (+ resolved label), `society_name_id` (+ resolved `society_name`, `builder`, `society_age_years`, `acres_99_listing_url`), `society_tower_id`, `locality_name`, `micro_market_name`, `city_name`, `inventory_status_id` (+ label), `is_duplicate`, `valuation_blocked_reason`, `mysql_updated_at`, `synced_at`, `sync_status`.

Note the resolved locality/city/builder fields are denormalized in at sync time (joined once from `inventory_societies → localities → micro_markets → cities`) so downstream agents never need to reach further into the mirror than this one table.

Additional columns for duplicate resolution (see §3.5): `duplicate_group_key`, `is_canonical`, `canonical_inventory_id`, `canonical_selected_at`, `canonical_selection_reason`.

**`propguru_inventory.enrichment`** — one row per `(inventory_id, field_name)`, not one wide row per inventory. This makes provenance explicit and lets partial enrichment happen incrementally:
`inventory_id`, `field_name` (e.g. `toilet_id`, `sunlight_score`, `housing_listing_range`, `balcony_facing_id`, `total_floor`), `value` (text — cast at read time), `confidence` (0-1), `source_url`, `source_type` (`99acres` | `housing` | `web_search` | `mysql_native` — see 3.3), `scraped_at`, `verified_by_analyst` (bool), `verified_at`.

**`propguru_inventory.sync_runs`** — audit log for the MySQL→Postgres sync job, mirroring the platform's existing `agent_runs` observability pattern: `id`, `started_at`, `completed_at`, `rows_seen`, `rows_upserted`, `rows_failed`, `error`, `triggered_by` (`schedule` | `manual` | `single_inventory`).

**`public.propguru_bre_rules`** (stays in `public` — see 3.1 rationale): `rule_code`, `name`, `description`, `scope` (`score:<criterion_code>` | `price_x` | `price_y` | `price_z` | `confidence`), `condition` (structured — field/operator/value or small expression; see §5.2), `effect_type` (`pct` | `absolute` | `set_confidence`), `effect_value`, `priority`, `is_active`, `created_by`, `created_at`, `updated_at`. Managed via the same Ops master-data UI pattern already used for criteria weights (NFR-040).

**`public.propguru_bre_rule_applications`** — audit trail, one row per rule that fired on a given report: `report_id`, `rule_code`, `condition_snapshot`, `effect_applied`, `created_at`. This is what lets an analyst see *why* X/Y/Z came out the way they did — critical since BRE output directly changes money.

**`public.propguru_locality_scores`** / **`public.propguru_city_scores`** (new, small reference tables, same spirit as `propguru_market_comps`): city/locality-level scores that don't vary per property — `city_score`, `weather_score` at city grain; `locality_score`, `pet_friendly_index` at locality grain if these are genuinely area-level rather than per-society. Ops-managed, not agent-computed per deal.

### 3.3 MySQL → Postgres sync mechanism

**Decision: no agent or tool ever queries MySQL directly.** All reads happen in one dedicated sync module, on a read-only MySQL connection, writing only into `propguru_inventory.reference`. This is the strongest way to honor "MySQL is read only, no write operation is to be performed" — it also means MySQL credentials/exposure are confined to one component instead of scattered across tool code.

- **Trigger modes** (hybrid, matching the existing `make seed` / `/simulation/seed` on-demand pattern already in this repo):
  - Scheduled batch sync (Celery beat — Celery is already in the stack) — incremental, comparing `inventories.updated_at` against `synced_at`.
  - On-demand full or single-inventory sync via an admin API route (`POST /api/v1/propguru/inventory/sync`, optional `inventory_id` param) — for when Ops wants to pull a specific new listing immediately rather than waiting for the next scheduled run.
- Sync is an **upsert by natural key** (`inventory_id`), never a delete-and-reload of the whole mirror — so a partial MySQL outage never wipes reference data Propguru is actively working against.
- New dependency needed: an async MySQL driver (e.g. `aiomysql`) plus a `MYSQL_URL` env var — currently absent from `pyproject.toml` and docker-compose's `api`/`worker` service env blocks (confirmed neither service is wired to MySQL today).

### 3.4 Linking inventory to the existing domain model

`propguru_properties` gains one new column: `source_inventory_id` (nullable, references `propguru_inventory.reference.inventory_id` — cross-schema FK is fine within one Postgres instance, but treated as a **soft reference** at the application layer so a re-sync never risks touching `propguru_properties` rows). `propguru_deals` continues to reference `propguru_properties` exactly as today — deal lifecycle (`lead → evaluation_pending → ...`) is unchanged; only the origin of the property record changes, from "manually seeded" to "created from a synced inventory record."

**Cardinality — confirmed**: one `inventory_id` → one `propguru_deals` row. There is no independent Propguru-side deal lifecycle running in parallel to the CRM's inventory concept — an inventory *is* the deal, once it's the canonical submission for its unit (see §3.5).

### 3.5 Duplicate resolution (`is_duplicate` handling)

The same physical unit can be submitted by multiple channel partners, each landing as a separate MySQL `inventory_id` with `is_duplicate` set on the extras. Propguru selects exactly one submission per unit to evaluate — "ideally the one with the lowest asking price and having accurate details" — so the sync/intake layer needs its own deterministic canonicalization step rather than relying on the raw `is_duplicate` flag alone (that flag says *that* a row is a duplicate, not *which* row in the group should win).

**Unit identity (natural key)**: `(society_name_id, society_tower_id, flat_number)` — the same three fields already used to identify a specific unit. All `propguru_inventory.reference` rows sharing this key form one `duplicate_group_key`.

**Canonical selection rule** (computed at sync time, per group):
1. **Hard filter** — drop candidates missing any mandatory field (§4) or flagged `valuation_blocked_reason` — "accurate details" is operationalized as mandatory-field completeness, not a fuzzy judgment call.
2. **Tiebreak** — among the remaining valid candidates, the row with the lowest `initial_customer_asking_price` is marked `is_canonical = true`; all others in the group get `is_canonical = false` and `canonical_inventory_id` pointing at the winner.
3. `canonical_selection_reason` records the audit trail (e.g. *"lowest asking price ₹85L among 3 candidates; excluded INV-1044 for missing floor_number"*) — same auditability discipline as the BRE (§6).

**Only canonical rows are eligible to be promoted into `propguru_deals`** (stage 1 of §5.1 reads `is_canonical = true` rows only). Non-canonical rows stay in the mirror for traceability (an analyst can see every raw submission for a unit and why one was chosen) but never get their own deal/property/report.

**Re-evaluation safety**: canonical selection is only (re-)computed for duplicate groups that **do not yet have a promoted deal**. If a new duplicate submission arrives for a unit that already has a deal in progress (any stage past `lead`), it is not auto-swapped in — it's logged and surfaced to Ops for manual review, since silently reassigning the canonical inventory out from under an in-flight or approved evaluation would invalidate scores/reports already tied to the old one.

---

## 4. Field taxonomy

| Type | Fields (as given) | Where it lives | How it's populated |
|---|---|---|---|
| **Mandatory** | `inventory_name`, `inventory_description`, `flat_number`, `floor_number`, `initial_customer_asking_price`, `poc_type_id`, `society_name_id`, `society_tower_id` | `propguru_inventory.reference` | MySQL sync (read-only mirror) |
| **Scraped** | `toilet_id`, `last_registry_year`, `housing_listing_range`, `acre_99_listing_range`, `sunlight_score`, `open_parking`, `covered_parking`, `unit_size_id`, `registry_maxima`, `registry_status_id`, `exit_facing_id`, `balcony_facing_id`, `total_floor` | `propguru_inventory.enrichment` | Enrichment agent (web/99acres/housing.com), with fallback to MySQL native value when already present (e.g. `sunlight_score`, `total_floor` already exist as real MySQL columns — treat MySQL as authoritative and only scrape when null; see §6.1) |
| **Derived scores** | vastu, society, builder, water, weather, city, locality, distance-to-{station, airport, mall, school, hospital, police}, pet-friendly, club house | `propguru_evaluation_criteria` + `propguru_evaluation_scores` (per-deal, weighted into `score_factor`) **or** `propguru_locality_scores` / `propguru_city_scores` (area-grain reference data, not per-deal) | Mix of deterministic Python, POI/maps API, and RAG-backed LLM scorer (vastu pattern) — see §6.2 |
| **BRE output** | Conditional +/- adjustments to any score or directly to X/Y/Z | `propguru_bre_rules` (config) + `propguru_bre_rule_applications` (audit) | Deterministic rule engine, not an LLM |

A field appears in exactly one of these buckets — this avoids the ambiguity of, say, `sunlight_score` being both "already in MySQL" and "requested as scraped": since it's a real MySQL column, it's mandatory-sourced with scraping only as a gap-filler when MySQL has it null (many inventory rows likely will, since it may be a newer CRM field not backfilled for older listings).

---

## 5. Pipeline redesign

### 5.1 Stage-to-agent mapping

The existing platform already trends toward **less LLM, more deterministic server logic** for anything expressible in code (see `pre_evaluate` absorbing `data-collector`/`market-analyst`). This design continues that trend rather than reversing it — new LLM agents are added only where genuine judgment over unstructured content is required, and per §5.1.1 below, even those are kept **out of the live, per-evaluation agentic loop**.

| Lifecycle stage (as described) | Implementation | LLM needed? | Trigger |
|---|---|---|---|
| 1. Read mandatory fields | Sync job (§3.3) + a plain deterministic **`create-deal`** endpoint (creates the draft property/deal from a canonical inventory row — see §11 Phase 3; deliberately not an agent, and deliberately not `propguru-data-collector`, see the note below) | No | Manual "Sync now" + "Create Deal" (manual mode) → Celery beat schedule (automated mode) — §3.3 |
| 2. Scrape web + 99acres/housing.com | **`propguru-enrichment-scraper`** — standalone leaf agent, not a supervisor worker | Yes — unstructured web content genuinely needs extraction/judgment | Manual "Enrich" button per inventory (manual mode) → auto-fired on new canonical inventory (automated mode) — §5.1.1 |
| 3. Calculate/predict/fill derived data | Deterministic Python for anything with a formula (distance buckets, floor/age/facing — extending `pre_evaluate`, no LLM, no separate trigger needed — runs inline whenever read); qualitative scores (builder/society/water/vastu) via standalone leaf agents, vastu pattern | Only for qualitative/reputation scores | Manual "Score" button per inventory (manual mode) → auto-fired after enrichment completes (automated mode) — §5.1.1 |
| 4. Read the BRE | Deterministic service/tool: `propguru_apply_bre_rules` | No — must be deterministic and auditable since it moves money | Automatic, inside the live evaluation run |
| 5. Calculate final X, Y, Z | Extended `propguru-evaluator` + extended `calculate_price` endpoint | No new LLM logic — existing agent already calls `propguru_calculate_price`; only the endpoint's output shape changes | Automatic, inside the live evaluation run |
| 6. Verify and refine | Existing verification loop (`propguru_verifier.py`) + refine canvas, both extended for 3 numbers and new criteria categories | Existing agents, extended thresholds | Automatic, inside the live evaluation run |

**Revised recommendation (superseded by a discovery during Phase 3 implementation)**: this section originally recommended repurposing `propguru-data-collector.yaml` for stage 1. That's now off the table — `docs/bre-design.md` (a pre-existing, separate design doc in this repo, status "Design review", not yet implemented) already earmarks this exact file for a different future purpose: "`propguru-data-collector` YAML updated to call `lookup_bre` instead of hardcoded [floor/facing/age] maps." Deleting or repurposing it for inventory intake would silently override that separate, already-recorded plan. Phase 3 was implemented as a plain deterministic endpoint instead (see §11 Phase 3), which needed the file for nothing, so this resolved itself without a conflict — but it surfaces a real open item: **there are now two BRE designs in this repo** (this document's §6, Propguru-specific conditional price adjustments; and `docs/bre-design.md`'s generic company-scoped parameter/lookup store) that need reconciling before Phase 6 is implemented. See §9 for this as a tracked open item. `propguru-market-analyst.yaml` is unaffected by this and remains earmarked for Phase 9 repurposing as originally planned.

### 5.1.1 Decoupling enrichment & derived scoring from the live agentic loop

**Decision**: stages 1–3 (MySQL sync, scraping enrichment, derived/qualitative scoring) run entirely **outside** the LangGraph supervisor pipeline, as one-off, explicitly-triggered jobs against a single inventory — not as supervisor workers invoked automatically on every evaluation run. Only stages 4–6 (BRE, price calc, verify/refine) remain in the live, automatic pipeline that fires when an analyst clicks "Evaluate."

**Why this is the right call**:
- **Token cost**: enrichment and derived/qualitative scores are properties of the *unit* (or the *society*, for things like builder/water/vastu score), not of a specific evaluation *run*. Today, wiring `propguru-vastu-scorer` into the supervisor means it re-runs (and re-spends tokens) on every evaluation attempt, every retry from the verification loop, and every re-evaluation after a reset — even though the answer doesn't change. Decoupling means this cost is paid once per unit, not once per run.
- **Latency/reliability**: web scraping is slow and flaky (rate limits, site changes, timeouts). Keeping it out of the synchronous per-evaluation critical path protects the platform's 5-minute evaluation budget (NFR-001) and keeps it from competing with the verification loop's own retry budget.
- **Cost control before it's spent**: a manual button means Ops decides which inventories are worth the scrape/LLM spend *before* running a full evaluation, rather than every draft evaluation silently incurring it.
- **No new platform mechanism required**: the platform already supports exactly this shape — `propguru-evaluation-refiner` is already a leaf agent invoked outside the supervisor graph, and `POST /api/v1/agents/{name}/run` (PFR-012) already exists as a generic one-off trigger. Enrichment and each qualitative scorer register the same way: a normal agent config, simply never added to `propguru-evaluation-supervisor.yaml`'s `workers:` list. The UI "button click" is just a call to this existing endpoint scoped to an `inventory_id`.

**Trigger model** (manual → automatic, with zero pipeline redesign in between):
- **Manual mode (built first)**: an Ops/analyst-facing button per inventory — "Sync from CRM", "Run enrichment", "Run derived scoring" — each a thin API call to `POST /agents/{name}/run` (or the plain sync endpoint for stage 1, which isn't an agent at all).
- **Automated mode (built later — see §11 Phase 8)**: the same endpoints are called by a system trigger instead of a click — e.g. a Celery task fired immediately after a new canonical inventory is synced (§3.5), chaining sync → enrichment → derived scoring automatically. Because the trigger is external to the agent/job itself, this is a caller change only, not a redesign.

**Retrofit note**: `propguru-vastu-scorer` is already a supervisor worker today and falls squarely into "derived/qualitative scoring" under this same reasoning — it should be pulled out of `propguru-evaluation-supervisor.yaml`'s worker list and converted to the same standalone-leaf-agent pattern as part of this work, not left as the one exception. It's re-scored on every evaluation run today for no benefit, since Vastu compliance doesn't change between an evaluation and its retries/refinements.

**Readiness gate**: the live evaluation pipeline must not silently run against missing or stale precomputed data. `pre_evaluate` (or a new pre-flight check ahead of "Evaluate") should verify the canonical inventory has enrichment and derived scores present (and not older than a configurable staleness window) and **block with a clear message** ("Run enrichment and derived scoring first") rather than either failing deep inside the pipeline or silently falling back to neutral defaults for data that was simply never fetched. This keeps the manual/decoupled model honest — it should be visibly a prerequisite, not an invisible gap.

**One further simplification worth considering** (implementation-level, not required for the decoupling itself): since "agentic loop" cost comes from open-ended multi-round ReAct reasoning as much as from raw call volume, the enrichment and qualitative-scorer agents don't need to be full multi-round ReAct loops internally either — a single bounded extraction/scoring call (structured output over retrieved content) is cheaper and more predictable than an agent deciding for itself how many search rounds to take. Worth deciding at implementation time, independent of the decoupling decision above.

### 5.2 Enrichment agent (`propguru-enrichment-scraper`)

- A **standalone leaf agent** (§5.1.1) — not a supervisor worker, invoked one inventory at a time via its own trigger, independent of any evaluation run.
- Given a synced inventory row, for each null/missing scraped field, attempt lookup — starting from `inventory_societies.acres_99_listing_url` when present (a direct link, not a blind search), otherwise a general web search seeded with `society_name + locality + city`.
- Tools needed (new): a search/fetch tool (reusing the harness's existing web-fetch/search pattern, wrapped as a LangChain tool) and `propguru_save_inventory_enrichment(inventory_id, field_name, value, confidence, source_url)`.
- **Never writes to `propguru_inventory.reference`** — always to `.enrichment`, keyed by field, so a low-confidence scrape can be distinguished from and never silently override a real MySQL/CRM value, and an analyst can verify/reject individual fields later (mirrors the existing `source: agent|analyst` pattern on evaluation scores).
- **Legal/ToS flag**: scraping 99acres/housing.com directly may violate their terms of service. Recommend checking for an official data partnership/API before building a scraper against their HTML; in the interim, cap request rate, cache aggressively, and treat scraped `*_listing_range` fields as directional inputs only, never as the sole source for X/Y/Z.
- Confidence-weighted fallback: if a field can't be found, it stays null and flows into scoring as "unknown" (same neutral-default pattern `pre_evaluate` already uses for AMENITY criteria) rather than blocking the pipeline.

### 5.3 Derived scores

Recommend splitting the ~15 requested derived scores by how they're best computed, rather than treating them uniformly:

- **Deterministic distance scores** (train station, airport, mall, school, hospital, police station): reuse the existing `propguru_score_proximity` bucket formula (<0.5km=5 … >3km=1) verbatim, fed by a maps/POI API tool — not an LLM judgment call. **Gap to flag**: neither MySQL nor the current Postgres property model has lat/long populated from the CRM chain (`inventory_societies → localities` has no coordinates); a geocoding step (address/society name → lat/long) is a prerequisite for this whole category and should be scoped explicitly. — ✅ **Implemented 2026-07-30, with one deliberate deviation**: does NOT reuse `propguru_score_proximity`'s flat formula verbatim — that tool applies one band (<0.5/1/2/4km) to every criterion, but each of the 9 actual seeded LOCATION criteria (CRIT-011..018, CRIT-020 — the real seed data has no separate "police station" criterion; that was this section's own illustrative shorthand, not a literal 1:1 spec) documents its OWN distance bands in `simulation.py` (e.g. CRIT-013 Airport: <10km=5...>50km=1). Reusing the flat formula would have scored a 15km airport as "1" when the criterion's own text says "4". Fixed with per-criterion bands in the new scoring module — see §11 Phase 8.
- **Qualitative/reputation scores** (builder score, society score, water score — anything requiring synthesizing opinion/quality from web content): follow the vastu pattern for the agent shape — one new `propguru_evaluation_criteria` row each, one small `react` agent with a `query_semantic_store` + `propguru_save_evaluation_score` toolset — but as a **standalone leaf agent** (§5.1.1), not wired into the supervisor's worker list. `inventory_societies.builder` is already a real column, so "builder score" can start from a known builder name rather than scraping it — likely the cheapest of this group to implement well.
- **Area-grain reference scores** (city score, weather score, locality score, pet-friendly index): these plausibly don't vary per deal within the same city/locality, so treat them as **Ops-managed master data** (`propguru_city_scores` / `propguru_locality_scores`, same spirit as `propguru_market_comps`) rather than agent-computed per evaluation. This avoids 10 deals in the same city each re-deriving an identical "city score" and keeps it auditable/editable by Ops without a model call.
- **Club house / pet-friendly** at the society level are effectively amenity-boolean facts about the specific building — closer to the existing AMENITY criteria category (CRIT-001..010) than to a "derived score"; if scrapeable/known, they belong there as ordinary boolean criteria, not a new category.

All per-deal derived scores that plug into pricing (not the area-grain reference ones) should become new rows in `propguru_evaluation_criteria`, flowing through the **existing, unmodified** weighted `score_factor` machinery — this is deliberate: it means zero changes to `calculate_price`'s core aggregation loop, only to what's fed into it (exactly how CRIT-031 was added with zero schema migration).

### 5.4 Verification loop updates

`propguru_verifier.py`'s code grader needs updates proportional to the new criteria count and the new price shape:
- **Coverage** threshold (currently ≥28/30) needs recalculating against the new total criteria count.
- **Price sanity** ("recommended_price within ±50% of base_price") becomes an **ordering + spread check**: `X ≤ Y ≤ Z`, each within a sane band of `base_price`, plus a sanity check that `Z − Y` (the negotiation buffer) isn't absurdly large or zero.
- **Category zero-out** check extends to every new criteria category (as it already did for `vastu`).
- **Confidence calibration** thresholds (`coverage≥0.9 and score_factor≥0.6 → high`) should be revisited once enrichment introduces partial/low-confidence fields — consider factoring enrichment confidence into the coverage calculation, not just raw score presence (a criterion scored from a 30%-confidence scrape shouldn't count the same as one scored from verified MySQL data).

---

## 6. Business Rule Engine (BRE)

### 6.1 Design intent

The BRE must be **deterministic and fully auditable** — it directly adjusts money (X/Y/Z) and/or individual scores, so it is implemented as backend Python logic invoked as a tool (`propguru_apply_bre_rules`), never as an LLM judgment call. Rules themselves are **data**, not code — stored in `propguru_bre_rules`, editable by Ops through the same master-data UI pattern already used for criteria weights (NFR-040), so adding "if X then adjust Y by Z%" never requires a deployment.

### 6.2 Rule shape

Each rule has:
- **Scope**: what it adjusts — a specific criterion score (`score:CRIT-023`), or directly one of `price_x` / `price_y` / `price_z` / `confidence`.
- **Condition**: a small structured predicate (field, operator, value) evaluated against the inventory reference + enrichment + computed scores available at rule-evaluation time — e.g. `last_registry_year < (current_year - 15)`, `registry_status_id == 'unregistered'`, `inventory_status_id == 'blocked'`. Kept structured (not free-text/expression-eval) to avoid an injection/arbitrary-code-execution surface, and to make rules independently listable/editable in a UI table.
- **Effect**: `pct` (e.g. `-5`) or `absolute` (e.g. `-200000`) or `set_confidence` (e.g. force `low`).
- **Priority**: evaluation order, since rules can compound.

### 6.3 Evaluation order (recommended)

To avoid order-dependent surprises (a −10% rule followed by a +10% rule not returning to the original number), **percentage effects within the same scope are summed, not chained multiplicatively** — e.g. two −5% rules on `price_y` combine to a single −10% adjustment applied once to the pre-BRE value, not two sequential 5% multiplications. Absolute effects are applied after all percentage effects, in priority order. Every rule that fires writes a row to `propguru_bre_rule_applications` so the analyst-facing report can show a plain-English trace ("Y reduced 5% — unregistered property; Y reduced 3% — registry due in <2 years").

### 6.4 Implementation — ✅ Implemented 2026-07-30

**Decision, confirmed via AskUserQuestion before any code was written**: build exactly this section's conditional engine, Propguru-scoped, as its own system — not merged with `docs/bre-design.md`'s separate generic parameter/lookup-map proposal, which remains unimplemented.

**What was built:**
- `alembic/versions/026_propguru_bre.py` + `db/models.py` — `PropguruBreRule` (rule_code, scope, condition_field/operator/value, effect_type/value/confidence, priority, is_active) and `PropguruBreRuleApplication` (audit row per firing, hard FK to both the report and the rule since both live in the same `public` schema — no cross-schema soft-reference concern here, unlike the inventory mirror).
- `src/fde_agent/agent/propguru_bre.py` (new) — the engine itself, deliberately **pure functions with zero DB access**: `rule_condition_met`, `match_rules`, `apply_value_adjustments` (pct summed then absolute, per §6.3), `apply_confidence_override`, plus `condition_snapshot`/`effect_summary` for the audit trail text. Tested directly against plain constructed `PropguruBreRule` instances — 22 unit tests, including a dedicated regression guard for the "summed not chained" pct rule (two −5% rules must give −10% once, not 5% twice — the exact failure mode §6.3 warns against).
- **Wired into `calculate_price` (`evaluation.py`), not a separate agent-invoked tool** — matches §6.1's "Automatic, inside the live evaluation run." Three integration points: (1) score-scoped rules (`scope: "score:<CRITERION_CODE>"`) adjust the normalized score value inside the existing weighted-sum loop, before `score_factor` is computed; (2) `price_x`/`price_y`/`price_z`-scoped rules adjust each value right after its base formula computes it, with defensive clamps (`X` can never end up `> Y`, `Z` can never end up `< Y`, even if a badly-configured rule tries); (3) `confidence`-scoped rules apply last, via `apply_confidence_override`, which always takes the most conservative of the computed confidence and any matched `set_confidence` effects — a rule can lower confidence, never raise it.
- **Condition-evaluation context** is built from whatever's currently available: the report's `base_price`, plus (if the deal was created from an inventory, Phase 3) the linked `PropguruInventoryReference`'s `society_age_years`, `is_duplicate`, `valuation_blocked_reason`, `inventory_status_name`, `initial_customer_asking_price`, `total_floor`, `floor_number`. A missing field (e.g. a Phase 7 enrichment field that doesn't exist yet) evaluates to "condition not met," never an error — fail-open, consistent with the rest of this design.
- **3 demo rules seeded** (`simulation.py` `_BRE_RULES`, hand-authored master data like `_CRITERIA`): aging-building discount (`society_age_years > 20 → price_y -5%`), valuation-blocked caution (`valuation_blocked_reason is not null → confidence = low`), CRM-flagged-duplicate caution (`is_duplicate is true → confidence = medium`). **Deliberately do not use the design's own illustrative examples** (`registry_status_id`, `last_registry_year`) since those are Phase 7 "scraped" fields per the user's own taxonomy and don't exist in the mirror yet — the demo rules use only what Phase 1 already populates. Once Phase 7 lands, rules referencing enrichment fields will work with zero engine changes, since the context dict and condition evaluator are field-name-agnostic.
- **Minimal rule management API** (`master.py`, matching the existing criteria/comps CRUD pattern): `GET/POST /api/v1/propguru/bre-rules`, `PUT /api/v1/propguru/bre-rules/{id}` — no dedicated Ops UI tab yet, per the ships line's own allowance ("a simple API is enough for a POC").
- **Audit trail surfaced to the analyst**: `GET /evaluations/{report_id}/bre-applications` + a new "⚖️ Price Adjustments" panel on `evaluation.html`, shown only when at least one rule fired.
- `agents/configs/propguru-evaluator.yaml` + the `propguru_calculate_price` tool — updated to mention that BRE runs automatically server-side and to pass through `bre_rules_applied` in the tool's JSON response, so the evaluator's reasoning text can (briefly) acknowledge automated adjustments without recomputing or second-guessing them.
- `tests/test_propguru_bre.py` (new) — 22 tests, all passing, covering every operator, the pct-summed-not-chained invariant, the confidence-can-only-lower invariant, and the audit-trail text formatting.

**Implementation findings not obvious from the design alone:**
- **The "automatic, not a tool call" reading of §6.1 was a real interpretive decision, not obvious from the text alone** — §6.1 says BRE is "invoked as a tool (`propguru_apply_bre_rules`)," which could mean a LangChain `@tool` the evaluator calls, or just loose terminology for "a Python function." §5.1's stage table ("Automatic, inside the live evaluation run") settled it: no new agent-facing tool, no YAML tool-list change, no risk of the evaluator forgetting to call it. This kept Phase 6's blast radius far smaller than Phase 5's tool-signature change.
- **Reused `apply_value_adjustments` for both price and score scopes** rather than writing two similar functions — a score's normalized value (0–1) and a price (₹) are different units, but "sum pct effects, then apply absolute effects" is the same operation either way. An `effect_type="absolute"` rule on a score scope would mechanically work (add a raw number to a 0–1 value) even though that's a strange thing to configure — not validated against in this phase, acceptable for a POC where the only seeded rules are pct/set_confidence.
- **Verified no regressions**: `uv run pytest -q` — 107/108 pass (22 new BRE tests plus everything from Phases 0-5), same single pre-existing unrelated failure. Re-verified `app.openapi()` resolves all 152 routes (149 → 152: `bre-applications` GET, `bre-rules` GET/POST, `bre-rules/{id}` PUT).
- **Not yet done** (deliberately out of scope for this phase): no reconciliation with `docs/bre-design.md` (explicitly rejected by the user for now, may resurface later); no validation preventing nonsensical rule configurations (e.g. an `absolute` effect on a `score:` scope, or a `set_confidence` effect on a `price_x` scope) — the engine applies whatever's configured, garbage-in-garbage-out, acceptable given rules are currently only Ops/dev-authored via a simple API, not exposed to untrusted input; no live DB test (same limitation as every prior phase).

---

## 7. X / Y / Z pricing model

### 7.1 Definitions — ✅ confirmed with user 2026-07-30 (see former §7.3)

- **X** — floor: the lowest acquisition price Propguru will accept; a bare-minimum, worst-case number. **Acquisition-side.**
- **Y** — ceiling: the highest acquisition price Propguru is willing to pay; a deal is acceptable anywhere in `[X, Y]`. **Acquisition-side.**
- **Z** — a **separate resale/listing price estimate** — the price Propguru would list the refurbished property at when reselling to an end buyer via the distribution CP. **Not part of the same negotiation as X/Y** — it is a different transaction (the resale leg, not the acquisition leg), not a negotiation buffer layered on top of Y. This resolves cleanly with `docs/propguru-prd.md` Appendix A2's pre-existing "Acquisition Price (X) / Selling Price (Y)" backlog item — this design's Z is the same concept as that item's "Y," just relabeled to avoid a naming collision with this design's own acquisition-side X/Y. Appendix A2 should be treated as superseded by this section, not separately implemented.

### 7.2 Formula (builds directly on the existing, proven `calculate_price` machinery — does not replace it) — ✅ Implemented 2026-07-30

1. `base_price` — unchanged: `market_rate_per_sqft × carpet_area_sqft`, from `propguru_market_comps` (locality now sourced from the synced inventory's resolved locality, not a manually-entered property field).
2. `score_factor` — unchanged formula, but now summed over the expanded criteria set (mandatory + scraped-backed + derived), each normalized exactly as today (`boolean`/`scale_1_5`/`proximity_km`).
3. **`Y` (ceiling) = today's `recommended_price`**, i.e. `base_price × (1 + score_factor × MAX_PREMIUM_PCT)`, then adjusted by any BRE rules scoped to `price_y`. This is a direct rename/repurposing of the existing single output — no new formula risk here.
4. **`X` (floor)** = `Y × (1 − FLOOR_MARGIN_PCT)` by default (`FLOOR_MARGIN_PCT = 0.10`), then adjusted by any BRE rules scoped to `price_x`. Using `Y` as the anchor (rather than deriving X independently from `base_price`) guarantees `X ≤ Y` by construction before BRE rules are applied; BRE rules on `price_x` must be validated to never push `X` above `Y`.
5. **`Z` (resale listing estimate)** = `Y × (1 + RESALE_MARGIN_PCT)` by default (`RESALE_MARGIN_PCT = 0.20`), then adjusted by any BRE rules scoped to `price_z`. Both constants live in `evaluation.py` next to `MAX_PREMIUM_PCT`, Ops-editable candidates for the Phase 6 BRE, not hardcoded forever — but hardcoded module constants for now, consistent with how `MAX_PREMIUM_PCT` already works.
6. `confidence` — unchanged calculation, inputs expanded per §5.4 (not yet — §5.4's expansion needs Phase 7/9 data that doesn't exist yet).

This means: `evaluation.py:calculate_price` is the **single place** where `X`, `Y`, `Z` are computed (extended, not duplicated) — the refine-preview partial in `pages.py` and the code grader read/mirror this same logic, continuing the existing hard-stop discipline rather than adding a fourth silent copy.

### 7.3 ~~Open question~~ — resolved, see §7.1

### 7.4 Schema changes to `propguru_evaluation_reports` — ✅ Implemented

`recommended_price` renamed to `price_ceiling_y` (real rename via `ALTER TABLE ... RENAME COLUMN`, not an aliased/duplicate column, per the original recommendation — this is still a POC with no external consumers of the old field name per FR-072). Added `price_floor_x`, `listing_price_z`. `final_price` unchanged — still means "the analyst-approved final acquisition price," defaults to `price_ceiling_y` on approval unless overridden.

**What was actually built** (this phase touched more files than §7.2/§7.4 alone suggest — it's a cross-cutting rename, not just a schema change):
- `alembic/versions/025_propguru_xyz_pricing.py` (new) — the rename + 2 new columns.
- `src/fde_agent/db/models.py` — `PropguruEvaluationReport.recommended_price` → `price_floor_x` / `price_ceiling_y` / `listing_price_z`.
- `src/fde_agent/api/routes/propguru/evaluation.py` — `calculate_price` rewritten to compute all three; `_report_out` and the scores-by-category endpoint both updated; `approve_evaluation`'s `final_price` default now reads `price_ceiling_y`. New constants `FLOOR_MARGIN_PCT`/`RESALE_MARGIN_PCT` added next to `MAX_PREMIUM_PCT`.
- `src/fde_agent/api/routes/propguru/pages.py` + `templates/propguru/_refine_preview_propguru-evaluation.html` — refine-preview partial now shows X/Y/Z together instead of one price.
- `src/fde_agent/agent/propguru_verifier.py` — `_check_price_sanity` rewritten as an ordering check (`X ≤ price_ceiling_y within ±50% of base_price ≤` sanity, `Z ≥ Y`), not just a single-value band check. Model-grader prompt updated to show all three prices instead of one.
- `src/fde_agent/agent/tools/propguru/evaluation.py` — `propguru_calculate_price` tool returns X/Y/Z; `propguru_propose_evaluation` tool's signature changed from a single `recommended_price: float` param to `price_floor_x`/`price_ceiling_y`/`listing_price_z` — **this is a real LLM-facing contract change**, not just internal plumbing, since the evaluator agent calls this tool directly.
- `src/fde_agent/agent/tools/propguru/refiner.py` — `propguru_get_report_scores` tool output updated to match.
- `agents/configs/propguru-evaluator.yaml`, `propguru-evaluation-supervisor.yaml`, `propguru-evaluation-refiner.yaml` — system prompts updated to reference the new tool parameter names and to explicitly warn the LLM that "Z is a separate resale estimate, never describe it as a discount/premium on the seller's price" — added specifically because the old vs. new Z semantics are easy to conflate and the model has no other way to know the distinction.
- `templates/propguru/evaluation.html` — the old single-number `price-display` hero replaced with a three-item `xyz-display` (Floor / Ceiling·Acquisition / Listing Est.·Resale) plus a one-line caption clarifying Z is a separate transaction, per §12.3.
- `tests/test_propguru_verifier.py` — `_make_report` fixture and all call sites renamed; 3 new tests added for the X≤Y and Z≥Y ordering checks. `tests/test_propguru_model_grader.py` fixture updated.
- `docs/propguru-system-design.md` (the flagship, always-loaded reference doc) — schema table, formula block, and price-sanity check description all updated to match; the other historical docs (`propguru-pre-evaluate-refactor.md`, `bre-design.md`, `propguru-verification-loop.md`, `stores-memory-architecture.md`) were deliberately left as point-in-time artifacts, not updated.
- `CLAUDE.md` hard stop #3 — noted that `calculate_price` is now the single source for all three prices, and that `recommended_price` no longer exists.

**Implementation findings not obvious from the design alone:**
- **This was a genuinely cross-cutting rename, not a contained schema change** — `grep -rl recommended_price` initially hit 14 non-doc files. The design doc's own §7.2/§7.4 undersold the blast radius (it reads like "extend calculate_price and the two mirrors"); in practice the rename reached into LangChain tool signatures the LLM calls directly, three agent YAML prompts, and two test fixture files.
- **The tool signature change for `propguru_propose_evaluation` is a real LLM-facing contract change, not internal refactoring** — renaming a `@tool`-decorated function's parameters changes what the agent must pass at runtime. This required updating `propguru-evaluator.yaml`'s prompt in lockstep, in a way that a pure Python rename never would have required. Verified the new tool schema is correct by importing the tools directly and inspecting `.args` (LangChain auto-generates the schema from the function signature) rather than assuming the rename was cosmetic.
- **A pre-existing hardcoded-constant smell was found and left alone, deliberately** — `propguru_propose_evaluation` used to re-derive `price_premium = score_factor * 35` locally (a second, hardcoded copy of `MAX_PREMIUM_PCT`'s `35`, independent of the real constant in `evaluation.py`). Removed this derived "Price Premium" display row entirely rather than perpetuating a duplicate constant, since the new X/Y/Z display rows already convey the key numbers — simpler than fixing the duplication by threading `price_premium_pct` through as a new parameter for a display row that's now redundant.
- **§7.1's resolution directly reconciles a previously-flagged inconsistency**: this design's Z is the same concept as `docs/propguru-prd.md` Appendix A2's "Selling Price (Y)" backlog item, just relabeled. Appendix A2 should now be considered superseded by this section rather than a separate future backlog item — worth a follow-up edit to the PRD itself if/when someone reviews it, not done here since it's a different document with its own review process.
- **Verified no regressions**: `uv run pytest -q` — 85/86 pass (same single pre-existing unrelated failure as every prior phase), including 3 new ordering-check tests. Re-verified `app.openapi()` still resolves all 149 routes after the rename.
- **Repeated the now-expected formatter import-drop hazard** while editing `evaluation.py`'s constants block and imports — caught immediately since the constants were added with a comment block (not a bare import line), so this phase didn't actually hit the bug; noted here only because it was checked for, not because it recurred.
- **Not yet done** (deliberately out of scope for this phase): no BRE hooks on `price_x`/`price_y`/`price_z` (that's Phase 6, and per §9.7 needs the two-BRE-designs reconciliation first); confidence calculation still uses the old coverage/score_factor inputs only, not the expanded inputs §5.4 describes (those need Phase 7/9 data that doesn't exist yet); no live end-to-end test against a running Postgres (same limitation as every prior phase — verified via unit tests and static wiring checks only).

---

## 8. Seed data replacement & cleanup

### 8.1 Replace hardcoded seeds with a real (scrubbed) sample

`simulation.py`'s `_PROPERTIES` and inline `_deals` lists (currently 10 and 5 hardcoded Python dicts) are replaced by a one-time seed-generation script that:
1. Selects a representative sample of MySQL `inventories` rows (varied cities, price bands, `inventory_status_id`).
2. Runs them through the same sync path as production (`propguru_inventory.reference`), including canonical selection (§3.5) — so seed data and real data take the identical code path, duplicates and all, no seed-only special-casing.
3. Generates `propguru_properties` / `propguru_deals` rows only from `is_canonical = true` rows in that synced sample, via the normal intake flow (§5.1 stage 1), rather than hand-authoring JSON.
4. Cross-references `_MARKET_COMPS` to the localities actually present in the chosen sample (today's 5 hardcoded comps are disconnected from real locality names — this becomes systematically true instead of coincidental).
5. **Never carries any `customers`/financial data** into seed output — the whitelist in §3.2 already structurally prevents this since the reference table has no columns for it.

`_CHANNEL_PARTNERS` and `_CRITERIA` seed lists can stay hand-authored (they're genuinely master data, not inventory-derived).

### 8.2 Reset behavior

`/simulation/reset` currently deletes 7 `public`-schema tables. Recommend it **not** touch `propguru_inventory.*` by default (the mirror is expensive to re-sync and is not evaluation state) — add an explicit `?resync=true` opt-in if a full re-pull is ever wanted, keeping the fast default reset fast.

### 8.3 Cleanup checklist

- ~~Decide fate of `propguru-data-collector.yaml` / `propguru-market-analyst.yaml`~~ — **resolved for `data-collector`**: leave it untouched, it's already earmarked by `docs/bre-design.md` for a different future purpose (see §5.1's revised recommendation). `propguru-market-analyst.yaml` is still earmarked for Phase 9 repurposing as originally planned.
- Update `CLAUDE.md`'s "Normalization must match in all three places" hard-stop to reflect the new X/Y/Z formula locations once implemented.
- Update `docs/propguru-prd.md` Appendix A2 ("Price Range Output: X and Y") — that backlog item's X/Y definitions (acquisition vs. selling price) differ from this document's X/Y/Z (both acquisition-side bounds + listing price); reconcile or explicitly supersede A2 once §7.3 is confirmed.
- Add `MYSQL_URL`/sync credentials to the documented env var table in `docs/propguru-system-design.md` §8.1.

---

## 9. Risks & open items requiring a decision before coding starts

1. ~~**§3.4** — cardinality between MySQL inventory rows and Propguru deals~~ — **resolved**: 1:1, canonical-only (§3.5).
2. **§5.2** — legal review of scraping 99acres/housing.com vs. seeking an official data source/partnership.
3. ~~**§5.3** — geocoding gap~~ — **resolved 2026-07-30**: no lat/long exists in the MySQL chain, but nothing requires it to — geocoded live via OpenStreetMap's free Nominatim service (address/society/locality/city string → lat/long), no API key needed. See §5.3/§11 Phase 8 for what was built and the real latency trade-off this introduced.
4. **§7.3** — confirm the actual negotiation mechanics and audience for X/Y/Z before locking the formula.
5. **PII handling** — formalize the column whitelist for the sync job as an explicit, reviewed allowlist (not a blocklist), given confirmed PAN/bank/mobile data sits a few tables away in the same dump.
6. **§3.5** — the "accurate details" half of the canonical-selection rule is currently operationalized as mandatory-field completeness only; confirm this is sufficient or whether enrichment/scraped-field completeness should also factor into the tiebreak (it currently doesn't, to keep canonical selection computable before enrichment ever runs).
7. ~~**New, found during Phase 3 implementation**~~ — **resolved via AskUserQuestion before Phase 6 was built**: `docs/bre-design.md` is a separate, pre-existing design doc (status "Design review", not yet implemented) defining a generic, company-scoped BRE (scalar parameters + lookup maps, `get_bre_rule`/`lookup_bre` tools) — a different shape from this document's §6 conditional pricing-adjustment engine. User explicitly chose to build §6's conditional engine only, Propguru-scoped, and leave `bre-design.md` as a separate, still-unimplemented proposal — not merged, not reconciled into one system. See §6.4 for what was actually built.

---

## 10. Summary of new components

| Component | Type | New? |
|---|---|---|
| `propguru_inventory` schema (`reference`, `enrichment`, `sync_runs`) | Postgres schema + 3 tables | New |
| MySQL sync job | Celery task + admin route | New |
| `propguru_bre_rules`, `propguru_bre_rule_applications` | Postgres tables (`public`) | New |
| `propguru_locality_scores`, `propguru_city_scores` | Postgres tables (`public`) | New |
| `propguru-enrichment-scraper` | LangGraph react agent, **standalone leaf** — not a supervisor worker (§5.1.1) | New |
| N× qualitative derived-score agents (builder, society, water, …) | LangGraph react agents, vastu pattern, **standalone leaf** — not supervisor workers (§5.1.1) | New (repeat of existing pattern) |
| `propguru-vastu-scorer` | Existing supervisor worker | **Retrofitted** to standalone leaf agent (§5.1.1) |
| Manual trigger buttons/endpoints (sync, enrich, score) | Calls to existing `POST /agents/{name}/run` (PFR-012) + sync endpoint | New UI only — no new platform mechanism |
| Automation trigger (automated mode) | Celery task chaining sync → enrichment → derived scoring on new canonical inventory | New, deferred — same endpoints as manual trigger |
| Readiness/staleness gate | Pre-flight check ahead of "Evaluate" | New |
| Deterministic distance scoring | Extension of `pre_evaluate` + `propguru_geo.py` (Nominatim + Overpass, free/keyless) | Implemented, Phase 8 |
| `propguru_apply_bre_rules` | Deterministic tool/endpoint | New — pending reconciliation with `docs/bre-design.md` (§9.7) |
| `calculate_price` → X/Y/Z | Extended existing endpoint | Modified, not duplicated |
| `create_deal_from_inventory` endpoint | Deterministic endpoint (§11 Phase 3) | New — not an agent, `propguru-data-collector` left untouched (§5.1) |
| `propguru-market-analyst` | Existing orphaned agent | Still earmarked for Phase 9 repurposing |
| `simulation.py` seed data | Existing hardcoded lists | Replaced with inventory-derived generation |

---

## 11. Phased implementation plan

Ordered so each phase is independently shippable and testable — nothing in an earlier phase requires a later phase to exist, and the riskiest/least-certain items (ToS review, geocoding, the X/Y/Z semantics question) are deferred to the phase that actually needs them rather than blocking everything up front. Four phases are called out as **parallel tracks** — they don't depend on each other and can be built in any order, or by different people at the same time, once their own prerequisites (noted per phase) are met.

### Phase 0 — Vastu retrofit (quick win, no dependencies) — ✅ Implemented 2026-07-30

Convert the already-shipped `propguru-vastu-scorer` from a supervisor worker to a standalone leaf agent (§5.1.1), triggered manually instead of running on every evaluation attempt.

- **Ships**: updated `propguru-evaluation-supervisor.yaml` (worker removed), a manual "Score Vastu" trigger calling the existing `POST /agents/{name}/run`.
- **Why first**: it's the cheapest possible way to prove the "standalone leaf agent + manual button" mechanism end-to-end, using an agent that already works — before betting the pattern on brand-new agents in Phases 5–6. Pure token-cost win with near-zero risk since no new agent logic is written.
- **Depends on**: nothing.
- **Test**: existing Vastu scoring still produces the same result, now via manual trigger; evaluation runs faster/cheaper since it's no longer re-scored per attempt.

**What was actually built:**
- `agents/configs/propguru-evaluation-supervisor.yaml` — removed the `propguru-vastu-scorer` worker entry; restored `routing.max_rounds` to `10` (its pre-Vastu value — 2 workers need fewer supervisor round-trips than 3 did); updated `description` and `system_prompt` to explicitly tell the supervisor LLM that Vastu is scored elsewhere and it must not call `propguru-vastu-scorer` itself.
- `src/fde_agent/templates/propguru/evaluation.html` — the Vastu category block, previously omitted entirely when unscored, now renders with a **"▶ Score Vastu Compliance"** button when CRIT-031 has no score yet. New JS (`scoreVastu()`, `pollVastuRun()`) calls `POST /api/v1/agents/propguru-vastu-scorer/run/async` with `extra_context = {report_id, facing, property_type, bedrooms}` (only including the optional fields when actually present — see gotcha below), then polls `GET /api/v1/runs/{run_id}` every 3s and refreshes the scores table on completion. Also corrected the "Evaluate" button's confirmation text, which had drifted out of sync with reality (it referenced 4 pipeline agents including two already-dead ones, `data-collector`/`market-analyst`).
- `CLAUDE.md` — added the one-time `register` + `activate` curl commands for `propguru-vastu-scorer` (Commands section) and a gotcha note (Known gotchas section).

**Implementation findings not obvious from the design alone:**
- **Zero platform code changes were needed for the trigger mechanism itself** — confirmed by tracing `run_agent_task` → `run_agent()` → `config.resolve_context(extra_context)` (`config/loader.py`): this is the same code path regardless of whether an agent is invoked as a supervisor worker or a standalone `/run` call, so `propguru-vastu-scorer`'s existing `inputs:` block (`report_id`, `facing`, `property_type`, `bedrooms`) works unchanged.
- **Activation gotcha (now documented in CLAUDE.md)**: a supervisor's internal worker nodes bypass the `agents` DB table's activation check entirely (`_worker_node_fn` calls `build_agent(config)` directly), which is why `propguru-vastu-scorer` worked fine as a worker despite never being registered in the DB. The standalone REST route (`agents.py: run_agent_async`) does check activation — and its own `_resolve_agent_id` auto-registers a new agent as `is_active=False` on first call. Net effect: the very first "Score Vastu" click succeeds, but every subsequent one 403s until the agent is explicitly registered + activated. This needed a one-time `POST /agents/register` + `PATCH /agents/{name}/activate`, now in CLAUDE.md.
- **A real bug caught before shipping**: the vastu-scorer YAML declares `bedrooms` as `type: integer`. `resolve_context`'s `cast()` calls `int(value)` whenever the key is present in `extra_context` — including an explicit `null`. The first draft of the JS sent `bedrooms: prop.bedrooms || null` unconditionally, which would have crashed every run where a property has no bedroom count with `TypeError: int() argument must be a string...`, not something either the design doc or a supervisor-worker code path would have surfaced (workers never validate inputs this way — see previous point). Fixed by only including `facing`/`property_type`/`bedrooms` in `extra_context` when actually present, letting `resolve_context`'s own "optional, not provided" branch handle the rest.
- **No readiness-gate regression**: confirmed via `propguru_verifier.py` (`MIN_COVERAGE = 29`, `HIGH_CONF_MIN_COVERAGE = 28`, out of 31 active criteria) that a report missing only CRIT-031 (30/31 scored) still clears both the coverage gate and the high-confidence threshold. So skipping "Score Vastu" doesn't trigger pointless verifier retries or a degraded confidence rating — it was already tolerant of exactly this gap, which is what keeps this phase "near-zero risk" as designed. No changes were made to `propguru_verifier.py`.
- **Verified no regressions**: `uv run pytest tests/test_propguru_verifier.py tests/test_propguru_model_grader.py` — 50/51 pass; the one pre-existing failure (`test_all_zeros_in_category_flagged`) is unrelated to this change (confirmed via `git diff --stat` — that test file was never touched).
- **Not yet done** (deliberately out of scope for this phase, revisit if it becomes annoying in practice): no carry-forward of a Vastu score across separate evaluation reports for the same property — each new report still needs its own manual "Score Vastu" click, since scores are keyed by `report_id` and no prior-report lookup exists anywhere in the codebase today (checked `pre_evaluate` and `deals.py`). Fine for Phase 0's stated scope; worth reconsidering if repeat re-evaluations of the same deal turn out to be common.

### Phase 1 — MySQL → Postgres inventory mirror — ✅ Implemented 2026-07-30

- **Ships**: `propguru_inventory` schema, `reference` + `sync_runs` tables, migration; read-only MySQL driver/connection scoped to a strict column whitelist (§3.2 — mandatory `inventories` columns + the `inventory_societies → localities → micro_markets → cities` chain only, never `customers`); manual "Sync now" trigger endpoint.
- **Ships nothing else** — zero change to the existing evaluation pipeline, deals, or properties. Purely additive.
- **Depends on**: nothing.
- **Test**: inspect `propguru_inventory.reference` after a manual sync; confirm row counts, confirm no PII columns present, confirm resolved locality/city/builder fields are correct for a handful of known societies.

**What was actually built:**
- `mysql-readonly-user.sql` (new, repo root) — creates a `fde_reader` MySQL user with `GRANT SELECT` only on `fde_dev.*`, mounted as a second `docker-entrypoint-initdb.d` file. This enforces "MySQL is read-only" at the database layer (the user physically cannot write), not just by application convention.
- `docker-compose.yml` — mounted the new init script; added `MYSQL_URL` (pointing at the `fde_reader` user) to both `api` and `worker` services (worker doesn't use it yet — wired now so Phase 10's automation needs no compose change later); added `mysql: condition: service_healthy` to both services' `depends_on`.
- `pyproject.toml` / `uv.lock` — added `aiomysql>=0.2.0`; ran `uv lock` and `uv sync` and confirmed the package actually installs and imports (not just resolves).
- `src/fde_agent/config/settings.py` — added `mysql_url` setting.
- `src/fde_agent/db/mysql_session.py` (new) — a dedicated async engine/session factory for MySQL, explicitly documented as the only module permitted to open a MySQL connection.
- `src/fde_agent/db/models.py` — added `PropguruInventoryReference` (table `reference`) and `PropguruInventorySyncRun` (table `sync_runs`), both under `__table_args__ = {"schema": "propguru_inventory"}`, matching the §3.1 schema-boundary decision. Column set matches §3.2 exactly (verified programmatically against the migration and the sync code — see below); dedup columns (`duplicate_group_key`, `is_canonical`, etc.) deliberately deferred to the Phase 2 migration, not added as unused columns now.
- `alembic/versions/022_propguru_inventory_schema.py` (new) — `CREATE SCHEMA IF NOT EXISTS propguru_inventory`, then creates both tables in it plus a unique index on `reference.inventory_id` (the natural key the sync upsert conflicts on).
- `src/fde_agent/api/routes/propguru/inventory.py` (new) — the whitelisted SELECT (`inventories` LEFT JOIN `inventory_poc_types`, `inventory_societies`, `localities`, `micro_markets`, `cities`, `inventory_status_types` — never `customers` or `channel_partners`), an upsert-by-`inventory_id` sync function (each row wrapped in its own `begin_nested()` savepoint so one bad row can't poison the whole batch), and three endpoints: `POST /sync` (optional `inventory_id` to sync one record), `GET /` (list), `GET /sync-runs` (audit log, last 20).
- `src/fde_agent/templates/propguru/inventory.html` (new) + nav entry in `base.html` + page route in `pages.py` — a list-only view for now (sync button, last-sync status line, table of mirrored records) per §12.1's phased-rollout note that the detail-view checklist (enrichment/derived-scoring buttons) doesn't apply until Phases 7/9 exist.
- `CLAUDE.md` — added the manual sync curl commands and a gotcha about the MySQL init script only running once (on a fresh `mysql_data` volume) plus the manual fallback for an already-initialized container.

**Implementation findings not obvious from the design alone:**
- **The MySQL schema chain is exactly as researched, and the raw `CREATE TABLE` statements confirmed useful extra detail**: `inventory_societies` already has `builder`, `age`, and `acres_99_listing_url` columns — the exact fields needed, with zero additional lookups, directly from the join. `inventory_poc_types.name` and `inventory_status_types.display_name` are the label columns for `poc_type_id`/`inventory_status_id`.
- **Dataset size settled the sync's execution model**: `inventories` has only ~683 rows (`grep -c "^INSERT INTO" crm.sql` on the multi-row dump statement), so the manual sync runs synchronously inside the HTTP request — no Celery needed for Phase 1. This also confirms the design doc's assumption that Celery is only needed starting Phase 10 (scheduled automation), not for correctness at this data scale.
- **Real risk caught and mitigated, not just noted**: rather than only documenting "never write to MySQL" as a code convention (as the original design phrased it), this phase adds actual DB-level enforcement — a dedicated read-only MySQL user that cannot write even if a future bug tried to. This is a stronger guarantee than the design doc originally called for and was implemented because the marginal cost was low (one extra init SQL file).
- **A verified gap, not resolved in this phase**: `docker-entrypoint-initdb.d` scripts only execute against a fresh (empty) MySQL data volume. If a `mysql` container from a prior `make up` already exists, adding `mysql-readonly-user.sql` alone won't create the user — this needed a documented manual fallback (now in CLAUDE.md) rather than a silent assumption that it "just works" on existing environments.
- **Verified end-to-end wiring, not just file creation**: ran `uv run python -c "from fde_agent.api.app import app; app.openapi()"` and confirmed all three new API routes plus the new page route actually resolve in the FastAPI schema — this caught a real bug (see next point) that `py_compile` alone would have missed.
- **A formatter (isort/ruff, run via a PostToolUse hook) silently dropped a new import** the first time the router was registered in `app.py` — it reformatted a multi-name `from ... import (...)` block into one-import-per-line style and lost the newly added name entirely, which would have been a silent `NameError` at container startup if not caught by actually importing `app.py` after editing (not just checking `py_compile`, which doesn't execute module-level code that references the missing name inside a function body — in this case the `NameError` was at import time via `app.include_router(...)`, so `py_compile` genuinely wouldn't have caught it; only actually importing the module did). Fixed immediately; worth remembering for later phases that also touch `app.py`'s import block.
- **Verified no regressions**: `uv run pytest -q` — 50/51 pass, same single pre-existing unrelated failure as Phase 0.
- **Not yet done** (deliberately out of scope for this phase): no duplicate resolution (Phase 2), no deal/property linkage (Phase 3), no UI detail view beyond the list (Phases 7/9). The list view currently shows every synced row including duplicates — that's expected until Phase 2 adds the canonical/duplicate-group UI treatment described in §12.1.

### Phase 2 — Duplicate resolution (canonicalization) — ✅ Implemented 2026-07-30

- **Ships**: `duplicate_group_key`, `is_canonical`, `canonical_inventory_id`, `canonical_selection_reason` columns and the selection logic (§3.5) added to the Phase 1 sync job.
- **Depends on**: Phase 1.
- **Test**: pick a handful of known duplicate groups (same society/tower/flat_number across CPs) in `crm.sql`, confirm the expected row wins canonical status and the reason string is sensible.

**What was actually built:**
- `alembic/versions/023_propguru_inventory_dedup.py` (new) — adds `duplicate_group_key` (indexed), `is_canonical` (default `true` — a solo submission is trivially canonical), `canonical_inventory_id`, `canonical_selected_at`, `canonical_selection_reason` to `propguru_inventory.reference`.
- `src/fde_agent/db/models.py` — same 5 columns added to `PropguruInventoryReference`.
- `src/fde_agent/api/routes/propguru/inventory.py` — added `_group_key` (natural key: `society_name_id` + `society_tower_id` + normalized `flat_number`), `_mandatory_fields_missing` (checks the §4 mandatory-field list, plus `valuation_blocked_reason`), and `_compute_canonical_assignments` — deliberately written as a **pure function** (no DB access) that groups a plain list of `PropguruInventoryReference` instances and mutates the dedup fields in place. `_run_sync` calls it after the upsert loop, against a fresh `select()` of *all* reference rows (not just the ones just synced) — see the CLAUDE.md gotcha this added, since a duplicate sibling can arrive in a later sync than its group-mate.
- `_reference_out` extended to serialize the 5 new fields; `GET /api/v1/propguru/inventory` now returns them.
- `src/fde_agent/templates/propguru/inventory.html` — the list view now groups rows by `duplicate_group_key`; only the canonical row shows per unit, with an expandable "▸ N duplicates for this unit — show" link revealing the excluded rows and the `canonical_selection_reason`, per §12.1.
- `tests/test_propguru_inventory.py` (new) — 13 unit tests directly exercising `_compute_canonical_assignments` with plain constructed `PropguruInventoryReference` instances (no DB, no MySQL): singleton → trivially canonical; lowest price wins among valid candidates; a cheaper-but-incomplete candidate is correctly excluded even though it's cheapest; a `valuation_blocked_reason` candidate is excluded; all-candidates-incomplete → none canonical; and an "unrelated units don't interfere" test (a much cheaper inventory in a different society/unit must not affect a price comparison it isn't part of). All 13 pass.

**Implementation findings not obvious from the design alone:**
- **The "pure function" split (decided during implementation, not specified in the design)** was the key enabler for actually verifying this phase's correctness in this environment — there is still no live MySQL/Postgres available here, so without separating `_compute_canonical_assignments` from the DB-querying `_run_sync`, none of the dedup logic could have been exercised at all. This is a pattern worth repeating for Phase 3+ business logic: keep the decision-making pure and DB-touching wrappers thin.
- **A real correctness bug the "unrelated units" test caught during test-writing** (not in the shipped code — caught before it existed, but worth recording as a reminder of what could go wrong here): `min(candidates, key=...)` over the *wrong* iterable (e.g. all rows instead of one group's members) would silently produce a "cheapest inventory across the entire mirror wins," not "cheapest within this unit's duplicate group." The test explicitly constructs a much-cheaper inventory in a different society to guard against ever regressing into that bug.
- **`0` is not `None`**: `floor_number=0` (a valid ground floor) must not be treated as a missing mandatory field just because it's falsy. `_mandatory_fields_missing` explicitly checks `in (None, "")`, not `if not value` — verified with a dedicated test (`test_zero_floor_number_not_flagged_missing`).
- **Verified no regressions**: `uv run pytest -q` — 63/64 pass (the 13 new tests plus everything from Phases 0-1), same single pre-existing unrelated failure as before. Re-verified the FastAPI app still imports and all routes resolve via `app.openapi()`.
- **Not yet done** (deliberately out of scope for this phase): the "re-evaluation safety" rule from §3.5 (freeze canonical selection once a deal is promoted) is **not implemented** — `propguru_deals` has no `source_inventory_id` link to check against until Phase 3 exists, so canonical assignment is recomputed unconditionally on every sync for now. This is called out explicitly in the code's docstring so Phase 3 doesn't silently forget to add the freeze check. Also not done: no live test against real `crm.sql` duplicate groups (still no MySQL available in this environment) — the unit tests substitute for this by exercising the exact same logic against synthetic data shaped like the real schema.

### Phase 3 — Inventory → deal/property intake — ✅ Implemented 2026-07-30

- **Ships**: `source_inventory_id` column on `propguru_properties`; repurposed `propguru-data-collector` (or a plain deterministic endpoint) that creates a draft property + deal + evaluation report from a canonical inventory row, manually triggered ("Create deal from inventory").
- **Depends on**: Phase 1, 2.
- **Test**: pick a canonical inventory, create a deal from it, confirm the rest of the app (deal pipeline, evaluation trigger) treats it exactly like any deal created today.

**What was actually built (deviates from the ships line in two deliberate ways — see notes below):**
- `alembic/versions/024_propguru_property_source_inventory.py` (new) — adds `source_inventory_id` (String(50), indexed, no FK constraint — a soft reference per §3.4) to `propguru_properties`.
- `src/fde_agent/db/models.py` — same column added to `PropguruProperty`.
- `src/fde_agent/api/routes/propguru/inventory.py` — new `POST /{inventory_id}/create-deal` endpoint, plus `_property_code_for`/`_deal_code_for`/`_address_line1_for` pure helpers (deliberately separated from the route so they're independently testable, same discipline as Phase 2's `_compute_canonical_assignments`). Rejects non-canonical inventories with a 422 pointing at the canonical winner (enforces §3.5's "only canonical rows are eligible to be promoted"). Idempotent: a second call for the same inventory returns the existing property/deal (`already_existed: true`) instead of creating a duplicate — this is what backs the "View Deal →" vs. "Create Deal" UI distinction from §12.1.
- `GET /api/v1/propguru/inventory` extended to join against `propguru_properties`/`propguru_deals` and return `linked_deal_id`/`linked_deal_code` per row, so the UI knows which inventories already have a deal.
- `src/fde_agent/templates/propguru/inventory.html` — canonical rows now show either a **"+ Create Deal"** button or a **"View Deal →"** link (to `/propguru/evaluation?deal_id=...`, matching the exact link convention already used on `deals.html`, not a new one); non-canonical duplicate rows show neither, since they can't be promoted.
- `tests/test_propguru_inventory.py` — 6 new unit tests for the pure helpers (deterministic code generation, a column-length guard, and 3 address-fallback cases), all passing (19/19 in the file).

**Two deliberate deviations from the original "Ships" line, decided during implementation:**
1. **Not `propguru-data-collector`, and it's deliberately left untouched** — while implementing this, I found `docs/bre-design.md` (a separate, pre-existing design doc in this repo, not something this document originally knew about) already earmarks that exact file for a different future purpose: updating its prompt to call a `lookup_bre` tool instead of hardcoded scoring maps. Repurposing or deleting it for deal intake would have silently overridden that separate, already-recorded plan. Going with "a plain deterministic endpoint" (the ships line's own stated alternative) sidestepped the conflict entirely, and is more consistent with this document's own repeated preference for deterministic code over agents wherever no judgment is required. See §9.7 for the resulting open item (two BRE designs now need reconciling before Phase 6).
2. **No evaluation report is created at intake time** — the ships line said "creates a draft property + deal + evaluation report," describing the original vision from when a single agent did all three steps together as part of the live pipeline. Since deal creation is now a separate, upstream, manually-triggered action (decoupled from evaluation entirely, consistent with §5.1.1's philosophy), creating a report before an analyst has even asked to evaluate would be premature. Reports are still created lazily by the existing `pre_evaluate` endpoint when "Evaluate" is clicked on the Deals page — exactly the same as for any deal today, inventory-sourced or not.

**Other implementation findings:**
- **Verified `property_code`/`deal_code` fit the schema's String(30) limit against real data**, not just assumption: extracted actual `inventory_id` values from `crm.sql` (`grep`/regex over the raw INSERT statements) and confirmed max length 8 chars (e.g. `KHFN0376`, `10000001`) — so `PROP-{inventory_id}`/`DEAL-{inventory_id}` never come close to truncating. A unit test (`test_property_and_deal_codes_fit_column_limit`) guards the assumption going forward regardless.
- **Property fields left unpopulated are a direct, faithful consequence of the user's own mandatory-field list**, not an oversight: `bedrooms` (would need `bhk_id`, not in the mandatory whitelist), `carpet_area_sqft`/`facing` (would need `unit_size_id`/`balcony_facing_id`, both explicitly categorized as *scraped* fields by the user, i.e. Phase 7's job), and `latitude`/`longitude` (the geocoding gap already flagged in §9.3) are all `None` on intake-created properties until later phases fill them in. `property_type` defaults to `"apartment"` since inventories are unit/flat records with no independent_house signal available yet.
- **Verified no regressions**: `uv run pytest -q` — 69/70 pass (6 new Phase 3 tests plus everything from Phases 0-2), same single pre-existing unrelated failure. Re-verified the FastAPI app imports and all 5 inventory routes resolve via `app.openapi()`.
- **A repeat of the Phase 1 import-dropping bug, caught the same way**: the formatter hook stripped newly-added imports (`HTTPException`, `PropguruDeal`, `PropguruProperty`) from `inventory.py` twice in a row — once when they were added with no usage yet in the file, and once more even after usage was added in the same edit. Fixed both times by re-editing the import block directly and re-verifying via an actual Python import (not just `py_compile`, which won't catch a `NameError` that only fires when the missing name is referenced). This is now a expected, repeating hazard in this environment worth checking after every edit that touches an import block, not just a one-off surprise from Phase 1.
- **Not yet done** (deliberately out of scope for this phase): no live test creating an actual deal against a running Postgres (still no live DB in this environment — verification relied on unit-testing the pure helpers plus `app.openapi()` wiring checks, same limitation as Phases 1-2). Also not done: CP (channel partner) linkage on the created deal — `sourcing_channel_partner_id` exists in the MySQL `inventories` row but resolving it would require joining `channel_partners`, a table this document's own PII whitelist deliberately excludes without further review (§9.5); `sourcing_cp_id` is left `None` on inventory-created deals for now.

### Phase 4 — Seed data replacement & cleanup — ✅ Implemented 2026-07-30

- **Ships**: `simulation.py`'s hardcoded `_PROPERTIES`/`_deals` replaced by a generation script sampling real (PII-scrubbed) canonical inventories through the Phase 1–3 path; `_MARKET_COMPS` cross-referenced to the sampled localities; final disposition of `propguru-market-analyst.yaml` (repurposed in a later phase or deleted if unused by then); `/simulation/reset` updated to leave `propguru_inventory.*` untouched by default (§8.2).
- **Depends on**: Phase 1, 2, 3.
- **Test**: `make seed` produces a realistic, demoable deal pipeline sourced from real inventory data; `/simulation/reset` + `/simulation/seed` round-trip cleanly.

**What was actually built:**
- `_PROPERTIES` and the inline hardcoded `_deals` list (10 fictional properties, 5 fictional deals) are gone entirely, replaced by `_select_seed_sample` and a loop calling the exact same `create_deal_from_inventory` from Phase 3 that production uses — no seed-only special-casing, per §8.1's explicit requirement.
- `_select_seed_sample(refs)` — a pure function picking up to `SEED_SAMPLE_SIZE=12` canonical, valid, non-blocked inventories, capped at `SEED_PER_CITY_CAP=3` per city (sorted by price and strided so the pick spans low/mid/high within each city), for geographic and price-band variety without flooding the demo pipeline with all ~683 mirrored rows.
- `_market_comps_for_sample(sample)` — a pure function deriving one `PropguruMarketComp` row per **locality actually present in the sample** (not fictional names), with `avg_price_per_sqft` estimated from `initial_customer_asking_price / _ASSUMED_AVG_AREA_SQFT` (a documented placeholder — see note below) and `min`/`max` bracketing it at −20%/+25%.
- `_seed_master_data` now: seeds channel partners + criteria (unchanged, hand-authored) → calls `_run_sync` (Phase 1) to sync/refresh the mirror, **fail-open** if MySQL isn't reachable → selects the sample from whatever's in `propguru_inventory.reference` → calls `create_deal_from_inventory` (Phase 3) per sampled row → derives market comps from the sample. Reports an explicit `warning` field (not a silent empty success, not a hard failure) if the sample ends up empty.
- `/simulation/seed` and `/simulation/reset` both gained a `mysql_session` dependency; `/simulation/reset` gained an optional `?resync=true` query param that additionally wipes `propguru_inventory.sync_runs`/`.reference` before reseeding — off by default, per §8.2's "keep the fast default reset fast" recommendation.
- Demo scenarios (`s1-normal`/`s2-luxury`/`s3-missing-data`) were rewritten — the old versions hardcoded `PROP-001`/`PROP-003`/`PROP-010` and created a *second* deal (`DEAL-S1` etc.) reusing that property. Both assumptions broke: those property codes no longer exist, and creating a second deal for an already-deal-bound inventory would violate §3.4's "one inventory = one deal" invariant. Scenarios now dynamically pick and highlight one of the already-seeded deals by relative characteristics (median price / highest price / oldest building) via a 3-way join (`PropguruDeal` → `PropguruProperty` → `PropguruInventoryReference` through `source_inventory_id`), advancing it to `evaluation_pending` rather than creating a duplicate.
- `tests/test_propguru_simulation.py` (new) — 13 unit tests for `_select_seed_sample` and `_market_comps_for_sample`, all passing (82/83 across the whole suite now, same single pre-existing unrelated failure as every prior phase).

**Implementation findings not obvious from the design alone:**
- **The out-of-the-box `make up` → auto-seed flow needed explicit fail-open handling that the design doc didn't call out**: `make seed` runs automatically on every `make up` per `CLAUDE.md`, but a MySQL sync can legitimately fail on a fresh environment (e.g. the `fde_reader` user not yet created — the Phase 1 gotcha). If `_seed_master_data` had hard-failed on a sync error, it would have broken the entire seed step (including channel partners/criteria, which have nothing to do with MySQL) on every fresh `make up` until Ops manually intervened. Structured it instead so channel partners/criteria always seed regardless, the sync is attempted but never fatal, and the response is explicit about what happened (`inventory_sync_note` / `warning` fields) — this is a materially different reliability posture than "generation script" implies on its own.
- **A real invariant conflict caught while reworking demo scenarios, not before**: the original scenario endpoint's behavior (create a second `PropguruDeal` reusing an existing property) directly contradicts §3.4's "one inventory_id → one propguru_deals row" rule that the rest of this design is built on. This wasn't flagged anywhere in the original Phase 4 scope — it surfaced only when actually trying to port the scenario logic forward. Resolved by changing scenario semantics to "select and advance an existing deal" rather than "create another one" — a deliberate, documented behavior change, not an oversight.
- **`avg_price_per_sqft` is honestly an estimate, not real market data, and is labeled as such** (`data_source: "estimated from propguru_inventory mirror..."`) — real area (sqft) lives behind `unit_size_id`, categorized as a *scraped* field in the user's own taxonomy (§4), not available until Phase 7 enrichment. Using a flat assumed area (1000 sqft) to back into a per-sqft figure is a reasonable placeholder for demo variety (better than one flat number across every locality) but should not be mistaken for calibrated market data — flagged explicitly rather than presented as authoritative.
- **`propguru-market-analyst.yaml`'s disposition is unchanged by this phase** — still earmarked for Phase 9 repurposing (per the Phase 3 correction after the `bre-design.md` discovery), not touched here.
- **Verified no regressions**: `uv run pytest -q` — 82/83 pass; re-verified `simulation.py` imports cleanly and all 4 endpoints resolve via `app.openapi()`. Hit the same import-dropping formatter bug from Phases 1 and 3 twice more in this file (`_run_sync`, `create_deal_from_inventory`, `get_mysql_session` all got silently stripped at least once each) — fixed each time by re-editing and re-verifying via an actual module import, not just `py_compile`.
- **Not yet done** (deliberately out of scope for this phase): no live test against a real MySQL/Postgres (still no running instance in this environment — same limitation as every prior phase; verification relied on the 13 new unit tests plus `app.openapi()` wiring checks). Also not done: the seed sample's `property_type` is always `"apartment"` (per Phase 3's own documented gap), so the demo pipeline currently never exercises the `independent_house` scoring path in `pre_evaluate` — this was true of the old s3 scenario too in spirit (it targeted an independent house specifically), so this is a real, if minor, loss of demo coverage worth knowing about, not something this phase attempted to solve.

*— end of the foundational "Track A" chain. Phases 5–7 below are independent of each other and of Track A, except where noted, and can be sequenced in any order relative to Phases 1–4.*

### Phase 5 — X / Y / Z pricing model — Track B, parallelizable with Phases 1–4 — ✅ Implemented 2026-07-30

- **Blocked on**: resolving §7.3 (confirm the actual negotiation mechanics/audience for Z) before formula sign-off — this should be the first thing settled once this phase starts, not discovered mid-build. **Resolved via AskUserQuestion before any code was written** — Z is a separate resale/listing estimate, not an acquisition-side negotiation buffer (§7.1).
- **Ships**: `calculate_price` extended to emit `price_floor_x` / `price_ceiling_y` / `listing_price_z`; refine-preview partial (`pages.py`) and code-grader price-sanity check updated to match (single source of truth preserved, §7.2); `propguru_evaluation_reports` schema migration.
- **Depends on**: nothing from Track A — testable entirely against today's existing deals/criteria, no inventory data required.
- **Test**: run evaluation on an existing seeded deal, confirm `X ≤ Y ≤ Z` and the refine canvas / code grader agree on the same three numbers.

Full implementation write-up (what was actually built, findings, deviations) lives in §7.4 rather than duplicated here, since this phase's real content **is** the §7 pricing-model change — §11's job for this phase is just to record that it's done and point at §7.

### Phase 6 — Business Rule Engine (BRE) — Track B, follows Phase 5 — ✅ Implemented 2026-07-30

- **Ships**: `propguru_bre_rules`, `propguru_bre_rule_applications` tables; deterministic `propguru_apply_bre_rules` tool wired into `calculate_price` after Phase 5's X/Y/Z exists; minimal rule management (direct DB rows or a simple API is enough for a POC — a full Ops UI can follow once rule volume justifies it).
- **Depends on**: Phase 5 (BRE adjusts X/Y/Z, which must exist first).
- **Test**: author 2-3 synthetic rules (e.g. "unregistered property → Y −5%"), confirm they fire correctly and show up in the audit trail against a test report.

Full implementation write-up lives in §6.4 (same pattern as Phase 5/§7.4) — this phase's real content **is** the §6 BRE design, so §11's job here is just to record completion and point at §6.

### Phase 7 — Enrichment scraping agent — Track C, parallelizable with Track B — ✅ Implemented 2026-07-30

- **Ships**: `propguru_inventory.enrichment` table; `propguru-enrichment-scraper` standalone leaf agent (§5.1.1); manual "Enrich" trigger per inventory. Start with generic web search only for fields without a direct source — defer `acres_99_listing_url`/housing.com-specific scraping until the ToS question (§9.2) is resolved, since the society-level URL lookup and generic search cover most fields without touching a specific site's HTML.
- **Depends on**: Phase 1, 2 (needs synced canonical inventories to enrich).
- **Test**: run enrichment manually on a handful of canonical inventories, spot-check scraped fields against source URLs, confirm `.reference` is never written to (only `.enrichment`).

**What was actually built:**
- `alembic/versions/027_propguru_inventory_enrichment.py` + `db/models.py` — `PropguruInventoryEnrichment`, one row per `(inventory_id, field_name)` with a composite unique constraint (upsert key), `value` as free text (cast at read time), `confidence`, `source_url`, `source_type`, and `verified_by_analyst`/`verified_at` for the analyst-override path.
- `src/fde_agent/api/routes/propguru/inventory.py` — 4 new endpoints: `GET /{inventory_id}` (mandatory/mirrored fields + current enrichment state in one call — what the agent's own "get details" tool reads), `GET /{inventory_id}/enrichment` (list), `POST /{inventory_id}/enrichment` (upsert — **protected**: a no-op if the field is already `verified_by_analyst`), `PATCH /{inventory_id}/enrichment/{field_name}/verify` (analyst confirms or corrects a value, locking it against future scrapes). `GET /inventory` (list) extended with an `enrichment_count` per row.
- `src/fde_agent/agent/tools/propguru/enrichment.py` (new) — `propguru_get_inventory_details` (read) + `propguru_save_inventory_enrichment` (write, respects the verified-lock), registered in `_TOOL_REGISTRY`.
- `agents/configs/propguru-enrichment-scraper.yaml` (new) — `type: react`, standalone leaf (not in the supervisor's `workers:` list), tools `[propguru_get_inventory_details, web_search, propguru_save_inventory_enrichment]`. **Reuses the pre-existing generic `web_search` tool** (`src/fde_agent/agent/tools/search.py`, Tavily-backed with a graceful mock fallback) rather than building a new search tool — this is exactly the "harness's existing web-fetch/search pattern" §5.2 asked to reuse, and it was already registered in `_TOOL_REGISTRY`, so zero new search infrastructure was needed.
- `src/fde_agent/templates/propguru/inventory.html` — new "Enrichment" column: a field count + a "▶ Enrich" button per canonical row, wired to `POST /agents/propguru-enrichment-scraper/run/async` + polling `GET /runs/{run_id}`, identical mechanism to Phase 0's "Score Vastu" button.
- `CLAUDE.md` — the same one-time register+activate step Phase 0's Vastu retrofit needed (this is a brand-new agent, so it hits the same "works once, then 403s" gotcha), plus 3 new gotchas specific to this phase (see below).

**The ToS deferral, concretely**: the agent's system prompt explicitly instructs it to use `web_search` only and never fetch/scrape a specific site's HTML directly, even when `inventory_societies.acres_99_listing_url` is known — the URL may inform the search query's wording but is never fetched by the agent's own tools. `source_type` is still allowed to be `"99acres"`/`"housing"` when a `web_search` result happens to point at content Tavily itself indexed from those domains — this is Tavily's crawl, not code in this repo directly scraping those sites, which is the actual distinction the ToS concern is about.

**Implementation findings not obvious from the design alone:**
- **§5.2's "reuse the harness's existing web-fetch/search pattern" already existed as a concrete, working tool** — `web_search` (Tavily-backed, mock fallback when no API key) was already built and registered, for a different original purpose (general-purpose agent tooling). This wasn't discovered until actually going to build a new search tool and finding one already there — worth remembering for future phases that reference "existing patterns" without naming the exact file.
- **A real bug-catching tool discovered mid-phase**: `uv run ruff check --select F821` (undefined-name lint) is a much stronger verification method than the "add usage, then re-check imports" discipline used in every prior phase — it catches a dropped import via static analysis regardless of whether the missing name is ever actually *executed* during a smoke-test import. Running it retroactively across the whole `propguru`-related surface **found that Phase 6 had shipped with `PropguruBreRule` genuinely undefined in both `master.py` and `simulation.py`** — the earlier "verified via `py_compile` + module import" checks for those two files had passed only because neither check exercises the function bodies where the missing name was referenced; the bug was real and would have crashed the first actual call to `create_bre_rule`/`list_bre_rules`/`_seed_master_data`. Fixed both immediately upon discovery (see git history for this phase). **`ruff check --select F821` should be run after every edit that touches an import block, going forward, in addition to (not instead of) `py_compile` and an actual module import** — this is now standard practice for the rest of this project, not just this phase.
- **Property-type default coverage gap, unrelated to enrichment itself but relevant to why this matters**: the seed sample (Phase 4) is 100% `property_type="apartment"` (per Phase 3's documented gap), so nothing in the demo data currently has independent-house-specific enrichment needs — not a Phase 7 problem, just a reminder of an existing, already-documented limitation.
- **Not yet done** (deliberately out of scope for this phase): no live test against a real Tavily/OpenAI connection — verified via YAML/config-loader validation and `build_agent()` actually constructing the full LangGraph tool-bound agent (confirms the whole wiring chain works), not via an actual run. No UI controls yet for the per-field verify/reject action described in §12.1 — the backend endpoint exists (`PATCH .../verify`) but isn't wired into the Inventory page yet, deliberately deferred since Phase 7's own ships line doesn't require it and the doc's own §12.1 treats the full detail-view checklist as an incremental buildout. `total_floor`/`sunlight_score` gap-filling logic is described in the agent's prompt (only search if null) but relies entirely on the LLM checking correctly — not enforced in code, since the tool always accepts whatever field the agent decides to save.

### Phase 8 — Deterministic distance scores + geocoding — Track C, parallelizable with Phase 7 — ✅ Implemented 2026-07-30

- **Blocked on**: §9.3 — no lat/long exists anywhere in the current MySQL chain; this phase must first add a geocoding step (address/society name → lat/long) before any distance scoring can run. **Resolved** — see §9 item 3.
- **Ships**: geocoding on intake (Phase 3) or enrichment (Phase 7); POI/maps tool; distance-to-{station, airport, mall, school, hospital, police} scoring extending `pre_evaluate`'s existing proximity-bucket formula (no LLM).
- **Depends on**: Phase 3 (property record to attach coordinates to).
- **Test**: verify computed distances against manually-checked map distances for a few known addresses. **Done live** — this was the first phase in this project where the working environment actually had outbound network access; see findings below.

**What was actually built:**
- `src/fde_agent/agent/propguru_geo.py` (new) — `haversine_km` (pure), `distance_to_score` (pure, per-criterion bands — see §5.3's deviation note), `geocode_address` (Nominatim, rate-limited to 1 req/sec per its usage policy), `find_nearest_poi` (Overpass, radius-expansion up to 2 attempts per category, capped timeouts), `score_location_criteria` (orchestrates all 9 distance-based LOCATION criteria). Both network functions fail-open (return `None`/skip on any error, never raise) and are deliberately kept separate from the pure functions so the pure logic could be unit-tested without network access.
- **Chose OpenStreetMap's free, keyless Nominatim + Overpass over a paid API** (Google Maps Geocoding/Places) — no new env var, no billing setup, no docker-compose service, consistent with this project's existing "graceful, keyless-friendly" pattern (`web_search`'s Tavily-or-mock fallback). Trade-off: real, measured latency (see findings) and shared-infrastructure reliability that a paid API would avoid.
- **Geocoding wired into `create_deal_from_inventory` (Phase 3)** — one Nominatim call per new property, built from `society_name, locality_name, city_name`, fail-open (property creation always succeeds regardless of geocoding outcome). Cheap (~1-2s) and cached on `PropguruProperty.latitude`/`longitude` (columns already existed, no migration needed).
- **Distance scoring wired into `pre_evaluate` (Phase 1's deterministic pre-scoring endpoint)**, using the property's geocoded coordinates when present — scores whichever of CRIT-011, 012, 013, 014, 015, 016, 017, 018, 020 a POI was found for (CRIT-019 Bus Connectivity is scale_1_5, never distance-based, never scored here).
- `agents/configs/propguru-scorer.yaml` — updated to check `propguru_get_report_scores` first and skip any LOCATION criterion already scored, rather than blindly re-scoring (and potentially overwriting a real GPS measurement with a worse guess) all 10 every time as it did before. Its job shrank from "always score all 10 by estimation" to "fill whatever pre_evaluate's geocoding didn't cover, plus always CRIT-019."
- `tests/test_propguru_geo.py` (new) — 11 unit tests for the pure functions, including a dedicated regression test for the per-criterion-bands fix (`test_airport_uses_its_own_wider_bands_not_the_flat_formula`) and sanity checks against real known city-to-city distances (Bengaluru↔Mumbai ≈ 840km).

**Implementation findings not obvious from the design alone:**
- **This was the first phase in the entire project with real outbound network access in the working environment** — every prior phase's "not yet done: no live test" caveat doesn't apply here. Verified live: geocoding a real address, finding real nearby POIs (hospitals, malls, airports) via Overpass, and running the full 9-category orchestration end-to-end against two real addresses (Whitefield, Bengaluru and Bandra West, Mumbai).
- **A real bug caught by live testing, not by reasoning about the code**: Overpass rejects requests without an explicit `User-Agent` header — returns HTTP 406 (a content-negotiation-shaped error, not an auth or rate-limit error, which is a misleading signal). `geocode_address` already sent a `User-Agent` (Nominatim requires one by policy); `find_nearest_poi`'s Overpass POST initially didn't, and failed silently (fail-open swallowed the 406 as "not found") until directly tested against the live API and cross-checked with an equivalent `curl` call that succeeded — the discrepancy between "curl works, httpx doesn't, same query" was the tell. Fixed by sending the same header on both calls. This class of bug — a fail-open path silently masking a real integration bug as "no data available" — is a general risk of designing for graceful degradation, worth remembering: fail-open is correct behavior for production, but it means a broken integration and a genuine "nothing found" look identical unless you test the success path directly, which is exactly what happened here.
- **A real, measured latency finding that materially affects pipeline timing**: `score_location_criteria` took **109.7 seconds** for one property (Bandra West, Mumbai) — 6 of 9 categories found, 3 not found within the capped search radii. This is a meaningful fraction of the 5-minute full-pipeline budget (NFR-001), coming almost entirely from genuine response latency of the free, shared, public Overpass instance (not from this code's own ~0.5s fair-use pacing delays, which only account for a few seconds of the total). This is presented as an accepted trade-off, not a bug: a paid Maps API would be faster and more predictable, but was deliberately not chosen to avoid new billing/credential setup for a POC. If this becomes a real pain point, the natural fixes are (a) caching distance scores per property so re-evaluations don't repeat the Overpass round-trip (the same "recompute every time" trade-off already accepted for Vastu scoring in Phase 0, and not solved here for the same reason — consistency, not oversight), or (b) switching to a paid, faster POI API later.
- **A real, pre-existing scoring-formula bug found and fixed, not introduced**: see §5.3's deviation note — `propguru_score_proximity`'s flat band formula doesn't match 8 of the 9 LOCATION criteria's own documented per-criterion bands in `simulation.py` (only CRIT-011 Metro's and CRIT-014 School's bands happen to match the flat formula exactly). This was a real inconsistency between the seed data's own text and the scoring tool's actual behavior that predates this phase; fixed here for the new deterministic path only, deliberately leaving `propguru_score_proximity`/`_proximity_score` untouched since the LLM scorer agent still depends on that exact tool as its fallback path.
- **Verified no regressions**: `uv run pytest -q` — 118/119 pass (11 new geo tests plus everything from Phases 0-7), same single pre-existing unrelated failure. `uv run ruff check --select F821` clean across the whole touched surface. Re-verified the new/changed agent YAMLs (`propguru-scorer`, `propguru-evaluation-supervisor`) both load through the real config loader and `build_agent()` successfully.
- **Not yet done** (deliberately out of scope for this phase): no caching of distance scores across re-evaluations of the same property (see latency finding above); no handling for the 3-of-9 "not found" case beyond falling back to the LLM scorer's estimate (acceptable — same graceful-degradation pattern as everywhere else in this design); `CRIT-012` (Highway) uses `highway=motorway_junction` nodes as a proxy for "distance to highway access," not literal nearest-point-on-a-motorway-way (computing true nearest-point-on-a-way distance was judged not worth the added complexity for a junction-node approximation that's directionally correct); no live test from inside the actual Docker containers (`make up`) — verified via direct Python execution in this environment, which has confirmed network access, but Docker's own network configuration (whether outbound HTTPS is unblocked from within the `api`/`worker` containers) was not separately verified, though it almost certainly works since those containers already call OpenAI/Anthropic/Tavily.

### Phase 9 — Qualitative derived-score agents — Track C, follows Phase 7 — ✅ Implemented 2026-07-31

- **Ships**: new `propguru_evaluation_criteria` rows + standalone leaf agents (vastu pattern, per Phase 0's proven mechanism) for builder/society/water score, etc.; area-grain reference tables `propguru_city_scores`/`propguru_locality_scores` as Ops-managed master data (no agent needed for these).
- **Depends on**: Phase 0 (pattern proven), Phase 7 (some scores may want scraped review content as input).
- **Test**: manually trigger each new scorer against a sample inventory, confirm scores land in `propguru_evaluation_scores` and flow into `score_factor` with no changes to `calculate_price`'s aggregation loop.

**What was actually built:**
- `alembic/versions/028_propguru_reputation_scores.py` + `db/models.py` — `builder` column on `propguru_properties`; `PropguruCityScore` (`city_name` unique, `city_score`, `weather_score`, `notes`) and `PropguruLocalityScore` (`locality_name`+`city_name` unique composite, `locality_score`, `pet_friendly_index`, `notes`) — both `public`-schema, Ops-managed master data, same spirit as `propguru_market_comps` (§3.1's schema boundary doesn't apply here — these aren't a mirror of anything external).
- 3 new `propguru_evaluation_criteria` rows in `simulation.py`'s `_CRITERIA` — CRIT-032 Builder Reputation, CRIT-033 Society Reputation, CRIT-034 Water Reliability Reputation, all `category="reputation"`, `scoring_type="scale_1_5"`. Descriptions explicitly distinguish each from an existing deterministic criterion it could be confused with (CRIT-027 Society Type, CRIT-029 Water Supply Quality) — these score *reputation/reliability in practice*, not the on-paper classification.
- `agents/configs/propguru-builder-scorer.yaml`, `-society-scorer.yaml`, `-water-scorer.yaml` (new) — 3 standalone leaf agents, exact vastu pattern (§5.1.1): `type: react`, NOT in the supervisor's `workers:` list, tools `[web_search, propguru_save_evaluation_score]` (reusing Phase 7's `web_search` — no new search tool needed, per §5.3's "builder score... likely the cheapest of this group to implement well" and the same tool-reuse finding from Phase 7). Each defaults to a neutral 3.0 score (not a skip) when search finds nothing specific — deliberately different from Phase 7 enrichment's "leave null if unsure," since these are weighted `scale_1_5` criteria feeding `score_factor`, not free-text fields (see CLAUDE.md gotcha).
- `src/fde_agent/agent/propguru_verifier.py` — fixed a real, pre-existing bug found while building this phase: `_check_category_zeros` was flagging `vastu` as `CATEGORY_ZEROED` on every single evaluation where it hadn't been manually scored first (the expected common case since Phase 0 shipped) — nothing had exercised this path with vastu actually left unscored until reputation's 3-criteria category made the gap obvious while writing tests. Added `OPTIONAL_CATEGORIES = {"vastu", "reputation"}`, excluded from the zero-out check. Separately, `MIN_COVERAGE`/`HIGH_CONF_MIN_COVERAGE` were bumped from 29/28 (of 31) to 32/31 (of 34) to keep the same ~2-criterion missing-budget now that 3 more (optional) criteria exist in the active pool — coverage intentionally still counts optional categories, only the zero-out check exempts them (see CLAUDE.md gotcha for the resulting practical implication).
- `src/fde_agent/api/routes/propguru/inventory.py` — `create_deal_from_inventory` now copies `builder=ref.builder` onto the new `PropguruProperty`, so the mirror's already-known builder name (`inventory_societies.builder`, a real MySQL column since Phase 1) reaches the property record the new agents actually read, instead of staying stranded on the inventory mirror.
- `deals.py`/`master.py` property serializers (`_deal_out`, `_property_out`) and `master.py`'s `UpdateProperty` — extended with `builder`, so it's visible on the Deals page and correctable via the existing property PATCH endpoint (CLAUDE.md's PATCH pattern) if the mirror's value is wrong or missing.
- `src/fde_agent/api/routes/propguru/master.py` — minimal CRUD for the two new area-grain tables (`GET/POST /city-scores`, `PUT /city-scores/{id_or_name}`, `GET/POST /locality-scores`, `PUT /locality-scores/{uuid}`), matching the exact BRE-rules pattern from Phase 6 ("a simple API is enough for a POC" — §11 Phase 6's own allowance, reused verbatim rather than re-litigated).
- `src/fde_agent/api/routes/propguru/evaluation.py` — `calculate_price`'s BRE context-gathering block extended to look up `PropguruCityScore`/`PropguruLocalityScore` by the property's `city`/`locality` string fields (not FK-linked — see CLAUDE.md gotcha) and fold `city_score`/`weather_score`/`locality_score`/`pet_friendly_index` into `bre_context`, so BRE rules (§6) can condition on them with zero engine changes — same "context dict is field-name-agnostic" property already noted in §6.4 for Phase 7 fields. No demo BRE rules were added referencing these fields (same reasoning as §6.4 — rules should reference fields with real demo data behind them; area scores are placeholders until Ops fills them in for real, see next point).
- `simulation.py` — new `_area_scores_for_sample` pure function seeds one placeholder row per city/locality actually present in the seed sample (neutral 3.0 midpoint, `notes` flagging it as a placeholder) — purely so the BRE context lookup above always has *something* to find in the demo, mirroring `_market_comps_for_sample`'s "cross-reference to the sample, not fictional names" discipline (§8.1 point 4) but explicit that, unlike market comps, there's no real signal in the mirror to derive these values from (real ones are an Ops master-data task). `/simulation/reset`'s table-wipe list extended with `propguru_city_scores`/`propguru_locality_scores` — without this a second reset+reseed would hit the tables' unique constraints on re-insert.
- `src/fde_agent/templates/propguru/evaluation.html` — generalized the Phase 0 vastu-only "empty category → show a Score button" special case into a data-driven `MANUAL_SCORERS` map (`{category: [{code, label, agent}]}`) and a `buildManualScorerContext(agentName, reportId, prop)` dispatcher, since reputation has 3 independently-triggerable criteria per category (partial states like "builder scored, society/water not" are now handled — each pending scorer gets its own button, already-scored ones render in the normal table). `scoreVastu`/`pollVastuRun` renamed to generic `runManualScorer`/`pollManualScorerRun`, parameterized by agent name; vastu's behavior is unchanged (it's just `MANUAL_SCORERS.vastu`, a 1-entry array), verified via `node --check` against the extracted inline script.
- `CLAUDE.md` — one-time register+activate commands for the 3 new agents (loop form, since it's 3 near-identical agents rather than 1); 3 new gotchas covering the coverage-vs-zero-out distinction for optional categories, the string-matched (not FK) area-score lookup, and the reputation scorers' neutral-3.0-not-skip default.
- `tests/test_propguru_simulation.py` — 6 new tests for `_area_scores_for_sample` (dedup by city/locality, multi-city span, missing-city/locality skip, neutral-midpoint values, placeholder-flagging notes); 19/19 pass.
- `tests/test_propguru_verifier.py` — 3 new regression tests for the `OPTIONAL_CATEGORIES` fix (vastu never flagged, reputation never flagged, a genuinely-empty *required* category like `society` still is — confirming the exemption is scoped correctly, not a blanket bypass); fixed `_make_groups` to use `setdefault` instead of a fixed 4-key dict so it works for any category name; extended `FAKE_CRITERIA`/`FAKE_GROUPS_FULL` to the realistic 34-criteria "clean report" shape now that CRIT-031..034 are active by default. 37/38 pass in this file (36 new/existing plus the 1 pre-existing unrelated failure).

**Implementation findings not obvious from the design alone:**
- **The category-zero-out bug was real, latent since Phase 0, and only surfaced because this phase forced writing a test that actually left an optional category unscored** — every prior phase's "verified no regressions" ran the existing suite, which happened to never construct a fixture with vastu present-but-empty. This is a caution about the limits of "no regressions" as a verification bar: a full test pass doesn't mean a code path was ever exercised, only that the paths the existing tests *do* exercise didn't change behavior. Worth remembering when adding the next optional category (or anything else `pre_evaluate` doesn't always populate).
- **Bumping `MIN_COVERAGE` immediately broke `test_clean_report_passes`, caught before it shipped, not after** — the fixture (`FAKE_CRITERIA = _make_criteria(30)`, only 30 entries) no longer represented a realistic "fully scored" report once the threshold assumed 34 active criteria. This is exactly the kind of test-fixture drift CLAUDE.md's new gotcha calls out for future criteria additions — recorded there specifically so it isn't rediscovered the hard way next time.
- **`propguru_properties` has no `society_name` column**, only `locality`/`city`/now `builder` — the design doc's own §5.3 assumed society-level context would be available for the society/water scorers, but the actual property model (unchanged since Phase 3, which noted `unit_size_id`/`balcony_facing_id` gaps but not this one) only carries locality+city+address. The society/water scorer prompts were written to work from `locality`+`city`+`address_line1` instead — a reasonable substitute for search-query construction, but a real, previously-undocumented gap between what the design doc implied was available and what the schema actually stores. Not fixed here (would mean threading a resolved society name from the inventory mirror onto `propguru_properties`, a larger change than this phase's scope), but worth flagging for whoever next touches property/society modeling.
- **The reputation scorers' "always assign a score, default to neutral 3.0" behavior is a deliberate divergence from Phase 7 enrichment's "skip if unsure," made explicit in both the agent prompts and a new CLAUDE.md gotcha** — because unlike enrichment's free-text fields (where null safely means "unknown, use fallback logic downstream"), a null CRIT-032/033/034 score just looks identical to "not yet triggered" and keeps blocking coverage indefinitely. This wasn't spelled out in §5.3, which discusses these scorers in the same breath as vastu (which does always assign a score) without addressing what "couldn't find anything" should do for the new ones — resolved here by extending vastu's existing convention rather than inventing a new one.
- **Verified no regressions**: `uv run pytest -q` — 127/128 pass (10 new tests across two files, same single pre-existing unrelated failure as every prior phase). `uv run ruff check --select F821 src/ tests/` clean. Re-verified `app.openapi()` resolves all 159 routes (up from 152 after Phase 7/8 — 4 new city/locality-score routes this phase). Re-verified all 3 new agent YAMLs plus `propguru-vastu-scorer`/`propguru-evaluation-supervisor`/`propguru-scorer` (to confirm the supervisor's worker list and scorer prompt weren't accidentally touched) load through the real config loader and `build_agent()` successfully. Verified the evaluation.html inline script's syntax directly with `node --check` after the `loadScores`/manual-scorer rewrite, since this was the largest single JS change since Phase 0.
- **Not yet done** (deliberately out of scope for this phase): no live LLM/web-search test of the 3 new scorer agents (same limitation as Phase 7's enrichment agent — verified via config-loader/`build_agent()` wiring only, not an actual run); no Ops UI tab for city/locality scores yet (§12.5 describes one; only the minimal API exists, same "simple API is enough for a POC" allowance Phase 6 used); no demo BRE rules reference the new `city_score`/`locality_score`/etc. fields (the 3 existing demo rules still only use Phase 1-era inventory fields — intentionally, since area scores are placeholder data until Ops fills them in for real); the society-name gap noted above is unaddressed.

### Phase 10 — Automation & readiness gate — final phase, depends on everything above

- **Ships**: the automated-mode trigger (§5.1.1) — a Celery task chaining sync → enrichment → derived scoring automatically on new canonical inventory; the readiness/staleness gate blocking "Evaluate" when precomputed data is missing or stale.
- **Depends on**: Phases 1, 2, 7, 9 all existing and stable in manual mode first — automating an unproven pipeline just automates the failures.
- **Test**: drop a new inventory into MySQL, confirm it flows through sync → enrichment → derived scoring → ready-for-evaluation with no manual clicks; confirm the gate correctly blocks evaluation on an inventory that hasn't been through the pipeline yet.

### Suggested sequencing at a glance

```
Phase 0 (Vastu retrofit)              — anytime, no deps
Phase 1 → 2 → 3 → 4                   — Track A, foundational
Phase 5 → 6                           — Track B, parallel to Track A
Phase 7 → 9 (and 8 parallel to 7)     — Track C, needs Phase 1-2 from Track A
Phase 10                              — last, needs 1, 2, 7, 9
```

---

## 12. UI changes, end to end

Grounded in the actual current templates (`src/fde_agent/templates/propguru/`: `dashboard.html`, `deals.html`, `evaluation.html`, `master.html`, `simulation.html`, `_refine_preview_propguru-evaluation.html`) and the sidebar nav in `base.html` (Dashboard → Deals → Evaluation → Master Data → Simulation, all fetch-driven client-side rendering against JSON API endpoints, no server-side Jinja loops for data tables). New UI is additive and follows the same patterns already in place — tabbed sections in `master.html`, a fetch-and-render JS pattern for tables, a `price-display` hero block and `meta-grid` cards in `evaluation.html` — rather than introducing a new UI framework or convention.

### 12.1 New: Inventory page (`/propguru/inventory`)

One new sidebar entry, positioned between **Deals** and **Master Data** (it's upstream of a deal existing at all). Two views:

**List view** — a `master.html`-style table (fetch-rendered) of everything in `propguru_inventory.reference`, with:
- A **"Sync from CRM"** button (Phase 1) — calls the sync endpoint, shows a spinner, then a small result toast ("42 synced, 2 failed") backed by `sync_runs`.
- Duplicate groups **visually collapsed**: only the canonical row shown by default, with a "3 duplicates" expandable link revealing the others and why they lost (`canonical_selection_reason`) — this is the UI surface for §3.5.
- A per-row **readiness badge** (Phase 10, but the badge itself can exist from Phase 1 onward showing partial state): `⚪ Synced` → `🟡 Enriching` → `🟢 Ready to evaluate`, so Ops always knows where an inventory sits in the pipeline without opening it.
- Filters for city/status, matching the existing tab/filter conventions in `master.html` and `deals.html`.

**Detail view** (click a row) — the operational heart of Track A/C, laid out as a step checklist rather than a form, since the stages are now explicitly decoupled (§5.1.1):

```
① Mandatory data          ✅  (from CRM — read-only, mirrors MySQL exactly)
② Enrichment               🟡  8/13 fields found  [Run Enrichment]
③ Derived scores           ⚪  Not started          [Run Derived Scoring]
④ Ready to evaluate        ⚪  blocked on ②③
                                              [Create Deal →]
```
- Each scraped field in step ② shown with its value, confidence %, source URL, and a per-field **"Verify" / "Reject"** action for the analyst — same override discipline as the existing `source: agent|analyst` pattern on evaluation scores.
- Step ③ lists each derived score (builder, society, water, vastu, distance-to-X, …) the same way scores are listed today, before any deal/report exists.
- The **"Create Deal"** button (Phase 3) is disabled until steps ②③ clear the readiness gate (Phase 10) or is allowed with an explicit "proceed anyway, data incomplete" override for early phases before the gate is strict.
- Once a deal exists, this page shows a **"View Deal →"** link instead, so Ops doesn't accidentally create duplicate deals from the same inventory.

This page ships incrementally exactly along the phases: the list view and step ① exist from Phase 1; the "Run Enrichment" button lights up in Phase 7; "Run Derived Scoring" in Phase 9; the strict readiness gate in Phase 10. Nothing about the page's layout changes between phases — buttons just go from disabled/absent to functional.

### 12.2 Changed: Deals page (`deals.html`)

Each deal row gains a small back-link to its source inventory (`INV-1044 ↗`), and the "Evaluate" action, when clicked on a deal whose inventory isn't marked ready (Phase 10), shows a blocking toast — *"Enrichment/derived scoring incomplete — finish on the Inventory page first"* — with a direct link, instead of silently launching the LangGraph pipeline against defaults. Before Phase 10 ships, this is informational only (a warning, not a hard block).

### 12.3 Changed: Evaluation report page (`evaluation.html`)

The single biggest visual change, landing with **Phase 5**:

- The current `price-display` hero (one big number, `id="rpt-price"`, labeled "recommended acquisition price") becomes a **three-point range display** — X (floor) — Y (ceiling) — Z (listing price) — e.g. a horizontal bar with three labeled ticks, X and Y as the acceptable band and Z marked above it as the opening/listing figure. `rpt-premium`/`rpt-score`/`rpt-confidence` meta-cards stay as-is; `rpt-base` stays as-is.
- A new **"Price Adjustments" panel** (Phase 6, BRE) — a simple list, same visual weight as the existing `reasoning-box`, showing each fired BRE rule in plain English with its effect (mirrors how grader flags are already surfaced today): *"Y −5% — unregistered property · Z +8% — standard negotiation buffer."* This is the UI surface for `propguru_bre_rule_applications` and is what makes BRE adjustments legible to an analyst rather than a black-box shift in the numbers.
- The existing per-category score blocks (`category-block`, currently amenity/location/property/society/vastu) gain new categories as they ship (builder, water, society-quality, distance-based) — no structural change, just more blocks, exactly how `vastu` was added.
- Approve/Reject/Refine/Re-run action row is unchanged in shape; "Approve" now locks in `final_price` derived from the analyst's confirmed Y (or X/Y/Z trio, per how §7.4's schema lands) instead of a single number.

### 12.4 Changed: Refine canvas (`_refine_preview_propguru-evaluation.html`)

Same live-recalculation behavior as today, but the preview partial now recomputes and displays X/Y/Z together (never just one), so an analyst adjusting a score sees all three shift in sync — consistent with the single-source-of-truth requirement in §7.2 that this partial must never re-derive the formula independently of `calculate_price`.

### 12.5 New tabs in Master Data (`master.html`)

Two new tabs alongside the existing **Channel Partners / Evaluation Criteria / Properties / Market Comps**, using the exact same tab-switch + fetch-render JS pattern already implemented:
- **⚖️ BRE Rules** (Phase 6) — list/add/edit rows from `propguru_bre_rules` (scope, condition, effect, priority, active toggle). A minimal table editor is enough for the POC; a friendlier condition-builder UI is a later nice-to-have, not a blocker.
- **🌆 City / Locality Scores** (Phase 9) — simple editable table for `propguru_city_scores` / `propguru_locality_scores`, same shape as the existing Market Comps tab.

### 12.6 End-to-end walkthrough (post all phases)

1. Ops opens **Inventory**, clicks **Sync from CRM** — new/updated MySQL inventories appear, duplicates auto-collapsed to one canonical row each.
2. Ops opens a canonical inventory, clicks **Run Enrichment** then **Run Derived Scoring** — badges turn green as each completes; scraped fields can be spot-verified inline.
3. Once ready, Ops clicks **Create Deal** — it appears on the familiar **Deals** page like any deal today, tagged back to its source inventory.
4. Deal Manager clicks **▶ Evaluate** exactly as today — the pipeline is now faster/cheaper since it only runs BRE + price calc + verify (all scoring was precomputed in step 2).
5. Analyst opens the evaluation report, sees the **X–Y–Z range bar** and the **Price Adjustments** panel explaining any BRE-driven shifts, reviews category scores (now including builder/water/society/distance/vastu), and Approves/Refines/Rejects exactly as today.
6. **After Phase 10**: steps 1–2 stop requiring clicks — new inventory flows straight to "ready to evaluate" automatically, and the Inventory page becomes a monitoring/exception view (Ops only opens it when something failed or a duplicate needs a manual override) rather than a per-record action queue.
