# Project

Multi-domain AI agent platform POC. Architecture: **Platform Core → Domain → Use Case**.

- **Platform Core** — LangGraph react agents, Celery task queue, HITL workflow, tool registry, model-agnostic LLM factory
- **Domains** — Propguru (real-estate), Sandhar (manufacturing), Pharma/Fundly (demos)
- **Use Cases** — Propguru: property acquisition evaluation (4-agent pipeline, 30-criteria scoring, refinement canvas)

Stack: FastAPI + SQLAlchemy (async) + PostgreSQL + Redis + Celery | Jinja2 + HTMX-style partials | `uv` | Docker Compose

App: `http://localhost:8000` — API docs: `/docs` — Default API key: `dev-secret-key-change-in-prod`

# Goals

Build a modular, model-agnostic, tool-agnostic agent platform where new use cases can be added by:
1. Creating domain DB tables + SQLAlchemy models
2. Writing LangChain tools in `src/fde_agent/agent/tools/<domain>/`
3. Registering tools in `_TOOL_REGISTRY` (`tools/__init__.py`)
4. Writing agent YAML manifests in `agents/configs/`
5. Adding FastAPI routes + Jinja2 templates

Platform core (LangGraph, Celery, HITL, verification loop) is never touched per use case.

Propguru evaluation pipeline is the **reference implementation** for the platform pattern, not the product itself.

# Commands

```bash
make up          # Build + start all services (api, worker, postgres, redis, mysql, jaeger, adminer)
make migrate     # Run Alembic migrations
make seed        # Seed agent configs into DB (also runs automatically on every `make up`)

# Propguru: reset + reseed evaluation data (wipes reports + scores, keeps HITL history).
# Seed syncs MySQL inventories and derives market comps/area scores from a
# representative sample — as of design doc §22, it creates ZERO properties or
# deals; promote inventories into deals manually via "+ Create Deal" on
# /propguru/inventory (or POST .../inventory/{id}/create-deal). Reset leaves
# propguru_inventory.* untouched by default; pass ?resync=true to also wipe
# and re-pull the mirror.
curl -s -X POST http://localhost:8000/api/v1/propguru/simulation/reset \
  -H "X-API-Key: dev-secret-key-change-in-prod" | python3 -m json.tool
curl -s -X POST http://localhost:8000/api/v1/propguru/simulation/seed \
  -H "X-API-Key: dev-secret-key-change-in-prod" | python3 -m json.tool

# Activate evaluation supervisor (also activates sub-agents)
curl -s -X POST http://localhost:8000/api/v1/agents/propguru-evaluation-supervisor/activate \
  -H "X-API-Key: dev-secret-key-change-in-prod" | python3 -m json.tool

# One-time: register + activate the standalone Vastu scorer (no longer a supervisor
# sub-agent — see docs/propguru-inventory-evaluation-design.md §11 Phase 0). Without
# this, the "Score Vastu Compliance" button on the evaluation page works once, then
# 403s until activated (agents.py auto-registers as inactive on first run).
curl -s -X POST http://localhost:8000/api/v1/agents/register \
  -H "X-API-Key: dev-secret-key-change-in-prod" -H "Content-Type: application/json" \
  -d '{"config_name": "propguru-vastu-scorer"}'
curl -s -X PATCH http://localhost:8000/api/v1/agents/propguru-vastu-scorer/activate \
  -H "X-API-Key: dev-secret-key-change-in-prod" | python3 -m json.tool

# One-time: same register + activate step for the enrichment scraper (Phase 7).
# Without this, the "▶ Enrich" button on the Inventory page works once, then 403s.
curl -s -X POST http://localhost:8000/api/v1/agents/register \
  -H "X-API-Key: dev-secret-key-change-in-prod" -H "Content-Type: application/json" \
  -d '{"config_name": "propguru-enrichment-scraper"}'
curl -s -X PATCH http://localhost:8000/api/v1/agents/propguru-enrichment-scraper/activate \
  -H "X-API-Key: dev-secret-key-change-in-prod" | python3 -m json.tool

# One-time: same register + activate step for the 3 reputation scorers (Phase 9
# — CRIT-032/033/034). Without this, the "▶ Score <Builder|Society|Water>
# Reputation" buttons on the evaluation page each work once, then 403.
for agent in propguru-builder-scorer propguru-society-scorer propguru-water-scorer; do
  curl -s -X POST http://localhost:8000/api/v1/agents/register \
    -H "X-API-Key: dev-secret-key-change-in-prod" -H "Content-Type: application/json" \
    -d "{\"config_name\": \"$agent\"}"
  curl -s -X PATCH "http://localhost:8000/api/v1/agents/$agent/activate" \
    -H "X-API-Key: dev-secret-key-change-in-prod" | python3 -m json.tool
done

# One-time: same register + activate step for the 2 amenity/facility research
# scorers (design doc §27 — pre_evaluate has no data source for these 17
# criteria and always defaulted them to a conservative guess; these agents
# fill them via web search). Without this, the "🔎 Research ... via Web"
# buttons on the evaluation page each work once, then 403.
for agent in propguru-amenity-scorer propguru-society-facility-scorer; do
  curl -s -X POST http://localhost:8000/api/v1/agents/register \
    -H "X-API-Key: dev-secret-key-change-in-prod" -H "Content-Type: application/json" \
    -d "{\"config_name\": \"$agent\"}"
  curl -s -X PATCH "http://localhost:8000/api/v1/agents/$agent/activate" \
    -H "X-API-Key: dev-secret-key-change-in-prod" | python3 -m json.tool
done

# Trigger evaluation for a deal
curl -s -X POST "http://localhost:8000/api/v1/propguru/deals/{deal_id}/evaluate" \
  -H "X-API-Key: dev-secret-key-change-in-prod" | python3 -m json.tool

# List deals
curl -s http://localhost:8000/api/v1/propguru/deals \
  -H "X-API-Key: dev-secret-key-change-in-prod" | python3 -m json.tool

# PATCH a property
curl -s -X PATCH "http://localhost:8000/api/v1/propguru/properties/{id_or_code}" \
  -H "X-API-Key: dev-secret-key-change-in-prod" -H "Content-Type: application/json" \
  -d '{"address_line1": "New Address", "locality": "Koramangala"}'

# Propguru channel partners (design doc §13): read LIVE from MySQL `channel_partners`
# on every call — no local mirror/sync step, unlike inventories. Requires MySQL to be
# reachable (fails with 503, not empty/200, if it isn't — see CLAUDE.md gotcha below).
curl -s "http://localhost:8000/api/v1/propguru/channel-partners" \
  -H "X-API-Key: dev-secret-key-change-in-prod" | python3 -m json.tool

# Propguru inventory mirror (Phase 1 — docs/propguru-inventory-evaluation-design.md §11):
# manual read-only sync from MySQL `inventories` into Postgres propguru_inventory.reference.
# Also available as a "Sync from CRM" button on the /propguru/inventory page.
curl -s -X POST http://localhost:8000/api/v1/propguru/inventory/sync \
  -H "X-API-Key: dev-secret-key-change-in-prod" -H "Content-Type: application/json" -d '{}' \
  | python3 -m json.tool
curl -s http://localhost:8000/api/v1/propguru/inventory \
  -H "X-API-Key: dev-secret-key-change-in-prod" | python3 -m json.tool

# Propguru inventory list — paginated/filtered/sorted (added 2026-07-31, design doc §15).
# Response is {items, total, page, page_size, total_pages, filter_options}, not a bare
# array. Default view is canonical rows only; sort_by is an allowlist
# (synced_at|inventory_id|asking_price|city|status|society_age_years).
curl -s "http://localhost:8000/api/v1/propguru/inventory?page=1&page_size=25&city=Bengaluru&sort_by=asking_price&sort_dir=desc" \
  -H "X-API-Key: dev-secret-key-change-in-prod" | python3 -m json.tool

# Propguru inventory automated pipeline (Phase 10): same sync endpoint, but pass
# auto_pipeline:true to also queue enrichment for every newly-canonical inventory
# this call pulled in — no manual "Enrich" clicks needed. Requires
# propguru-enrichment-scraper to already be registered+activated (see below);
# skips (does not fail the sync) if it isn't. Also a checkbox on the
# /propguru/inventory page ("Auto-enrich new inventories").
curl -s -X POST http://localhost:8000/api/v1/propguru/inventory/sync \
  -H "X-API-Key: dev-secret-key-change-in-prod" -H "Content-Type: application/json" \
  -d '{"auto_pipeline": true}' | python3 -m json.tool

# Propguru inventory -> deal intake (Phase 3): promote a canonical inventory into a
# propguru_deals + propguru_properties row. Idempotent. 422s if the inventory isn't
# the canonical submission for its unit. Also available as "+ Create Deal" on the
# /propguru/inventory page.
curl -s -X POST "http://localhost:8000/api/v1/propguru/inventory/{inventory_id}/create-deal" \
  -H "X-API-Key: dev-secret-key-change-in-prod" | python3 -m json.tool

# Propguru BRE rules (Phase 6): list/create conditional pricing/confidence rules.
# Applied automatically inside calculate-price — see the report's bre_rules_applied
# field or GET .../bre-applications for the plain-English trace of what fired.
# Also editable via the "⚖️ BRE Rules" tab on /propguru/rules (design doc §14) —
# curl below is for scripting; the UI is the normal way to manage these now.
curl -s http://localhost:8000/api/v1/propguru/bre-rules \
  -H "X-API-Key: dev-secret-key-change-in-prod" | python3 -m json.tool
```

Run Python/tests inside container: `uv run python ...` / `uv run pytest ...`

# Code Style / Conventions

- **Async everywhere** — all routes use `async/await` with `AsyncSession` from `get_session` dependency
- **`uv` not pip** — never use `pip install` or `poetry`; always `uv run` inside container
- **PATCH pattern** — Pydantic model + `model_dump(exclude_none=True)` for partial updates; never overwrite unset fields
- **ID lookup** — try `uuid.UUID(id_or_code)` first, fall back to code field (e.g. `DEAL-001`)
- **Score write** — always fetch the criterion row BEFORE writing a score (validation requires criterion type)
- **Agents** — YAML manifests in `agents/configs/`. Loaded fresh from disk on every task run. DB `agents` table is metadata only.
- **Tools** — registered in `_TOOL_REGISTRY` dict in `tools/__init__.py` at process start. Never stored in DB.
- **Async vs sync agent runs** — `POST /run/async` + `run_agent_task.delay()` for all domain pipelines (Celery). `POST /run` (sync) blocks the HTTP thread and is unused in production.
- **Refinement** runs synchronously inside the HTTP request as a streaming SSE response — not via Celery.

@docs/propguru-prd.md
@docs/propguru-system-design.md
@docs/propguru-inventory-evaluation-design.md

# Hard stops

1. **Boolean scores are strictly `0.0` or `1.0`** — `evaluation.py:_validate_score` rejects anything else with HTTP 422. Storing `3.0` for a boolean criterion causes >100% category scores.
2. **`/simulation/reset` wipes evaluation data** — drops all `propguru_evaluation_reports` and `propguru_evaluation_scores` rows. `agent_actions` and `propguru_refine_sessions` are preserved.
3. **Normalization must match in all three places** — `evaluation.py:calculate_price`, `pages.py` refine preview partial, and any future display logic must use the same formula per scoring type (`boolean`: clamp 0–1, `scale_1_5`: `(s-1)/4`, `proximity_km`: `s/5`). Since Phase 5 (design doc §7), `calculate_price` is also the single place `price_floor_x`/`price_ceiling_y`/`listing_price_z` are computed — `recommended_price` no longer exists (renamed to `price_ceiling_y`).
4. **`await` chains in JS** — `selectDeal()` and `renderReport()` are async. Missing `await` causes race conditions where `scrollIntoView` or canvas open fires before the report renders.

# Known gotchas / issues

- **Celery worker doesn't hot-reload** — code changes to tools or agent task logic require `make up` (container restart), not just saving the file.
- **OpenAI structured output** — requires `method="function_calling"` in `with_structured_output()`; the default JSON mode fails for complex nested schemas.
- **Deal stuck in `evaluation_pending`** — if a Celery task crashes mid-run, the deal stage is not rolled back automatically. Reset via `/simulation/reset` + `/simulation/seed` or manually patch the deal stage.
- **Vastu (CRIT-031) is scored on demand, not automatically** — `propguru-vastu-scorer` was pulled out of the evaluation supervisor's worker list (see docs/propguru-inventory-evaluation-design.md §11 Phase 0) to save tokens, since Vastu compliance doesn't change between evaluation attempts. Click "Score Vastu Compliance" on the evaluation page before running "Evaluate" if you want it included; if skipped, the report still passes verification with 30/31 criteria (the code grader's coverage threshold already tolerates one missing criterion).
- **Fixed 2026-07-31 (design doc §29)**: `propguru-vastu-scorer` used to ask a clarifying question ("Could you please provide the facing direction?") and produce *no score at all* whenever `facing` was missing from context — the agent runs unattended via Celery, so there was never anyone to answer, and the run would "succeed" from the platform's point of view while silently leaving CRIT-031 unscored. Every other derived-score agent (`propguru-builder-scorer`/`-society-scorer`/`-water-scorer`/`-amenity-scorer`/`-society-facility-scorer`) already had an explicit "if no data found, save a neutral 3.0 default" instruction — vastu was the one written before that convention existed (Phase 0, the oldest of these agents) and never got it. Fixed by adding the same explicit branch: missing `facing` → immediately save `3.0` with `raw_value="facing not yet enriched — neutral default applied"` and notes pointing at running enrichment for `exit_facing_id`, no question asked, no run left empty-handed. If you add a 7th derived-scorer agent later, give it this same explicit "missing input → documented neutral default, never ask" branch from the start — don't rely on "always assign a score" alone being followed without a concrete fallback spelled out, since that's exactly the gap that let this bug through the first time.
- **Enrichment (Phase 7) silently falls back to a mock search if `TAVILY_API_KEY` isn't set** — `web_search` (the tool `propguru-enrichment-scraper` uses) returns a clearly-labeled mock string rather than erroring when the key is absent. The agent *should* recognize this as non-informative and skip saving fields, but this hasn't been verified against a live LLM in this environment — if enrichment runs are saving suspicious/generic values, check `TAVILY_API_KEY` is actually configured before assuming the agent is hallucinating.
- **Enrichment never overwrites an analyst-verified field** — once a field is marked `verified_by_analyst=true` (via `PATCH .../enrichment/{field_name}/verify`), subsequent scrapes for that field are a silent no-op. This is deliberate (same HITL discipline as `source="analyst"` scores) but means re-running enrichment after manually correcting a field will not "fix" it back to a scraped value — you'd need to re-verify with a new value instead.
- **Fixed 2026-07-31, confirmed via a live run**: `propguru-enrichment-scraper` used to describe its workflow as two separate global passes — "step 2: search every missing field" then "step 3: save every field you found an answer for" — and the model followed that structure literally: it ran all 12-13 `web_search` calls, then jumped straight to writing a final summary claiming fields were "found and saved," without ever calling `propguru_save_inventory_enrichment` even once. The Inventory page showed "0 fields" for an inventory the worker log claimed was fully enriched. The system prompt now interleaves search-then-save-immediately per field (see the YAML's step 2a/2b/2c) and `max_iterations` was bumped 20→60 (LangGraph's `recursion_limit` counts graph steps, not tool calls — ~27 tool calls needs much more than 20 steps of headroom once saves are properly interleaved; 20 may have been silently constraining behavior even before this specific symptom). Re-verified live: a re-run against the same inventory produced 8 real `propguru_save_inventory_enrichment` calls and the field count updated correctly. **If you see an enrichment run's final text claim fields were "saved" but the Inventory page still shows 0, check the run's `tool_calls` via `GET /api/v1/runs/{run_id}` (or `GET /api/v1/runs?agent_name=propguru-enrichment-scraper` to find the run_id from the Celery task_id in the worker log) for actual `propguru_save_inventory_enrichment` calls before assuming the save endpoint is broken — it almost certainly means the agent narrated a save it never made, not that the write path failed** (the write path itself was independently verified working via a direct curl in this same investigation).
- **`propguru-enrichment-scraper` never fetches 99acres/housing.com HTML directly** — only `web_search` (Tavily). Site-specific scraping is deliberately deferred pending the ToS review in design doc §9.2/§5.2 — don't add a direct-fetch tool for those domains without resolving that first.
- **`propguru_inventory.enrichment` rows now have a `found` flag** (design doc §30, added 2026-07-31) — `found=true` means a real value was scraped; `found=false` means the field was genuinely searched for and nothing specific turned up (a persisted attempt, not a skip); no row at all means never attempted. The Inventory detail modal shows all 14 enrichable fields with this 3-state status now, not just the ones that happened to succeed. `found=false` rows are excluded from every "N fields enriched"/readiness count (`enrichment_stats` in `list_inventory`, the builder-fallback query, the Phase 10 readiness gate in `deals.py`) — only genuinely-found fields count toward completeness. **A `found=false` write can never downgrade an existing `found=true` row** — a flaky re-run that fails to re-find something already known is a no-op, never a regression. **Hard guardrail, not just a prompt instruction**: `_normalize_enrichment_write()` in `inventory.py` forces `found=false` whenever `value` is empty/whitespace, regardless of what the caller's `found` argument said — caught live the same day when `propguru-enrichment-scraper`, despite an explicit prompt instruction to call with `found=false` and no value when nothing was found, instead sometimes called with the default `found=true` and `value=""`. Relying on the prompt alone wasn't robust enough; this makes it correct by construction regardless of what any caller (agent or otherwise) actually passes.
- **`propguru-enrichment-scraper` now retries `found=false` fields on every re-run, and gets 2 search attempts per field instead of 1** — re-running enrichment is expected to sometimes find things a prior run missed (search results/ranking aren't perfectly stable run to run); this is now explicit and tracked via `found`, not a mysterious inconsistency. `max_iterations` bumped 60→100 and `timeout_seconds` 180→240 accordingly — every field now always gets a save call (found or not) plus up to 2 searches, roughly doubling the previous worst-case tool-call count.
- **Two separate "BRE" designs exist in this repo, only one is built** — `propguru_bre_rules`/`propguru_bre_rule_applications` (Propguru-specific conditional X/Y/Z adjustments, `src/fde_agent/agent/propguru_bre.py`) is implemented per `docs/propguru-inventory-evaluation-design.md` §6/§11 Phase 6, by explicit user decision to keep it separate. `docs/bre-design.md` (generic company-scoped parameter/lookup store) remains unimplemented and was deliberately NOT merged with it — don't assume `get_bre_rule`/`lookup_bre` exist.
- **BRE rule audit trail is recomputed fresh on every `calculate_price` call, not an append-only log** — `propguru_bre_rule_applications` rows for a report are deleted and re-inserted each time, so it always reflects the current calculation, not history. If you need historical BRE decisions, they don't exist yet.
- **BRE `set_confidence` rules can only lower confidence, never raise it** — `apply_confidence_override` always takes the most conservative (lowest) of the computed confidence and any matched `set_confidence` effects. A rule can't override a computed "low" up to "high."
- **`propguru-data-collector.yaml` is intentionally left alone, do not delete or repurpose it without checking `docs/bre-design.md` first** — that doc already earmarks it for a future `lookup_bre` integration. The inventory-evaluation design doc originally suggested repurposing it for Phase 3 deal intake; that was reversed once this conflict was found (see design doc §5.1).
- **Geocoding + distance scoring (Phase 8) use free, keyless OSM services (Nominatim + Overpass) — no API key, no docker-compose service, but real latency and availability trade-offs**: geocoding at deal intake (`create_deal_from_inventory`) is cheap (~1-2s). Distance scoring inside `pre_evaluate` is NOT — it was measured taking 60-120+ seconds for one property (9 POI categories against a shared public Overpass instance), a meaningful fraction of the 5-minute pipeline budget (NFR-001). This is accepted, not a bug — see design doc §11 Phase 8 for the trade-off discussion and why it isn't cached across re-evaluations (same reasoning already applied to Vastu scoring, Phase 0).
- **Overpass (`overpass-api.de`) rejects requests without an explicit `User-Agent` header — returns HTTP 406, not a rate-limit error.** Both `geocode_address` and `find_nearest_poi` in `src/fde_agent/agent/propguru_geo.py` send one (`GEOCODING_USER_AGENT` env var, defaults to a placeholder); don't strip it if refactoring this code, the failure mode looks unrelated to the actual cause (it reads like a content-negotiation problem, not a missing-header problem).
- **`propguru-scorer` must never re-score a LOCATION criterion that already has a value** — since Phase 8, `pre_evaluate` may have already deterministically scored some of CRIT-011..020 from real geocoded distances. The agent checks via `propguru_get_report_scores` before scoring anything (see its prompt) — if you see it overwriting a "Deterministic (geocoded, Phase 8)" score with a worse guess, the prompt instruction was probably not followed; that's an LLM behavior issue to investigate live, not a code bug (this couldn't be verified against a real LLM call in this environment).
- **Inventory sync recomputes duplicate/canonical status for ALL synced rows on every sync, not just the ones just pulled** — a duplicate submission for a unit can arrive in a later sync than its sibling, so `POST /inventory/sync` re-derives `is_canonical` across the whole `propguru_inventory.reference` table each time (see docs/propguru-inventory-evaluation-design.md §11 Phase 2). Cheap at ~700 rows; revisit if the mirror grows large.
- **`/simulation/seed` now depends on MySQL being reachable, but fails open** — it syncs `propguru_inventory.reference` and derives market comps/area scores from a sample of canonical inventories (no longer deals — see §22 above). If MySQL/`fde_reader` isn't ready yet, seeding still succeeds for evaluation criteria/BRE rules but reports a `warning` field about the empty sample — check the seed response, not just its HTTP status, if market comps seem to be missing after `make up`.
- **Demo scenarios (`s1-normal`/`s2-luxury`/`s3-missing-data`) no longer create a second deal** — they pick and highlight one of the already-seeded inventory-sourced deals by relative price/age instead (one inventory is always exactly one deal, design doc §3.4). `PROP-001`/`DEAL-S1`-style hardcoded codes from before Phase 4 no longer exist.
- **MySQL read-only user (`fde_reader`) only gets created on a fresh `mysql_data` volume** — `mysql-readonly-user.sql` runs via `docker-entrypoint-initdb.d`, which MySQL only executes on first container init. If you already had the `mysql` container running before this user existed, either `docker compose down -v` and re-run `make up` (re-imports `crm.sql` from scratch — fine, it's read-only reference data) or run the two `CREATE USER`/`GRANT` statements from that file manually via `docker compose exec mysql mysql -uroot -p...`. Without it, `MYSQL_URL` in `api`/`worker` will fail to authenticate.
- **Evaluation criteria are full CRUD now (design doc §26, added 2026-07-31)** — `POST/PUT/DELETE /api/v1/propguru/evaluation-criteria` (+ existing `GET`), a "+ Add Criterion" button and per-row Edit/Delete links on `/propguru/rules`. `category` and `scoring_type` are validated against fixed allowlists (`master.py`'s `VALID_CRITERIA_CATEGORIES`/`VALID_SCORING_TYPES`) — a genuinely new category needs code changes in several other places too (`propguru_verifier.OPTIONAL_CATEGORIES`, `evaluation.py`'s scores-grouping list, `rules.html`/`evaluation.html`'s category labels/badges) or it'll silently mis-render, same failure class as the reputation-grouping bug fixed the same day. `criterion_code` and `scoring_type` are immutable after creation (same discipline as `PropguruBreRule.scope`) — delete and recreate if either was wrong. **`DELETE` only succeeds if zero `propguru_evaluation_scores` rows reference the criterion** (409 otherwise, pointing at `is_active=false` instead) — this is a real guard, not just UI-level; it's what keeps a delete from ever orphaning a past report's audit trail. New criteria flow into `calculate_price`/`pre_evaluate`/the code grader/`propguru_get_criteria` automatically — no other code change needed for a new criterion to actually count once created.
- **`criterion_code`/`rule_code` are auto-assigned, not manually entered** (design doc §26.4, added 2026-07-31) — the Add Criterion / Add BRE Rule modals' Code fields are always disabled, showing a client-side preview only; the create payload never includes the code at all, so the server (`_next_sequential_code` in `master.py`, next `<PREFIX>-NNN` after the current max) is what actually assigns it. Both `CreateCriterion.criterion_code` and `CreateBreRule.rule_code` stay optional at the API level (not removed) — a scripted caller can still pass an explicit code and it's honored, only the UI stopped exposing that as an option. `CRIT-` and `BRE-` sequences are independent of each other.
- **There is no `DELETE /bre-rules/{id}` endpoint** — only `GET`/`POST`/`PUT` have ever existed for BRE rules (§6.4). A BRE rule created by mistake (e.g. while testing) can only be deactivated (`is_active=false` via `PUT`), never hard-deleted — unlike evaluation criteria, which do support a guarded hard delete (see above).
- **Amenity/Property/Society criteria have a web-research option now, but it's opt-in and doesn't gate anything** (design doc §27, added 2026-07-31) — `pre_evaluate` still always defaults CRIT-001..010 (amenity) and CRIT-024..030 (parking/power/security/type/lift/water/maintenance) to a conservative guess (0.0 or 3.0, raw_value "unknown"/neutral) with zero data source, same as before. Two new standalone leaf agents (`propguru-amenity-scorer`, `propguru-society-facility-scorer`) can replace those guesses via `web_search`, triggered by a "🔎 Research ... via Web" button that's **always shown** on the Amenity/Property/Society category blocks on `/propguru/evaluation` — unlike the vastu/reputation `MANUAL_SCORERS` buttons, which only show while a criterion has literally never been scored, these criteria are always pre-scored (with a placeholder) so there's no "unscored" state to gate on; the button is framed as "research/refresh," safe to click repeatedly. Both agents check `propguru_get_report_scores` first and skip any criterion already `source="analyst"` — an analyst's manual correction is never overwritten by a re-run, verified live (see §27). Neither agent is wired into `evaluate_inventory_readiness()`/the Phase 10 readiness gate or the code grader's coverage check — clicking "Evaluate" without ever running these still works exactly as before, same accepted gap as vastu/reputation before it.
- **"vastu" and "reputation" categories are exempt from the code grader's category zero-out check, but NOT from the coverage count** — `propguru_verifier.OPTIONAL_CATEGORIES = {"vastu", "reputation"}` stops CRIT-031..034 from tripping `CATEGORY_ZEROED` when unscored (the expected default), but `_check_coverage` still counts them against the total active-criteria pool. `MIN_COVERAGE`/`HIGH_CONF_MIN_COVERAGE` were bumped from 29/28 (out of 31) to 32/31 (out of 34) when CRIT-032/033/034 were added, preserving the same ~2-criterion missing budget — in practice this means an evaluation still needs nearly all of vastu + the 3 reputation criteria manually scored before "Evaluate" to pass coverage, even though they're individually optional for the zero-out check. If more optional categories are added later, bump these two constants again in the same proportion, and update the fixtures in `tests/test_propguru_verifier.py` (`FAKE_CRITERIA`/`FAKE_GROUPS_FULL`) to match — a stale fixture with too few criteria will make `test_clean_report_passes` fail even though nothing is actually broken (this happened once while building Phase 9).
- **`propguru_city_scores`/`propguru_locality_scores` (Phase 9) are looked up by name, not FK-linked to `propguru_properties`** — `calculate_price`'s BRE context join matches on `PropguruProperty.city`/`.locality` string equality against `city_name`/`locality_name`. A locality name typo or casing mismatch between the property record and the score table silently means no row is found (fail-open, same as every other optional BRE field) rather than an error — check for an exact string match if a BRE rule conditioned on `city_score`/`locality_score` isn't firing as expected.
- **Fixed 2026-07-31**: `GET /evaluations/{report_id}/scores`'s category-grouping `categories` list (`evaluation.py`) never included `"reputation"` when CRIT-032/033/034 were added in Phase 9 — any reputation score (builder/society/water) silently landed in an `"other"` bucket the frontend never reads, so `evaluation.html` kept showing "▶ Score Builder/Society/Water Reputation" as if unscored even after a manual scorer run had genuinely saved a score (confirmed live: `propguru_save_evaluation_score` succeeded and the row existed in Postgres with `category="reputation"`, but `GET .../scores`'s `groups.reputation` came back empty). This is a read-time grouping bug only — no data was lost or needs backfilling, since grouping is computed fresh from each `PropguruEvaluationCriteria.category` on every call. Fixed by adding `"reputation"` to the categories list.
- **The 3 reputation scorer agents (`propguru-builder-scorer`/`-society-scorer`/`-water-scorer`) default to a neutral 3.0 score, not a skip, when their web search finds nothing** — unlike enrichment (Phase 7), which leaves a field null when unconfident. This is deliberate (CRIT-032/033/034 are `scale_1_5` weighted criteria, not free-text fields — a null score would just look like "not yet scored" and keep blocking coverage), but means a 3.0 for builder/society/water reputation may mean "genuinely average" or "nothing found," and the two aren't distinguishable from the score alone — check `raw_value`/`notes` on the score row for which case applies.
- **The Phase 10 readiness gate on `POST /deals/{id}/evaluate` is non-blocking by default** — `evaluate_inventory_readiness()` (`inventory.py`) always runs for inventory-linked deals and its result is always returned as `readiness` in the response, but evaluation proceeds regardless unless the caller explicitly passes `{"strict_readiness": true}`. This is deliberate: `/simulation/seed` never auto-enriches (see below), so a hard-block-by-default would make every seeded demo deal's "▶ Evaluate" button fail out of the box. The UI (`deals.html`/`evaluation.html`) shows a warning toast when `readiness.ready` is false but never blocks the click itself — pass `strict_readiness` only from a caller that actually wants a hard 422.
- **`evaluate_inventory_readiness()` only checks what's computable before a deal exists — enrichment presence + staleness (`ENRICHMENT_STALENESS_DAYS = 90`)** — it does NOT check qualitative derived scores (vastu/builder/society/water). Those are scored per evaluation *report* (Phase 0/9), which doesn't exist until `pre_evaluate` creates one, so there's no way to verify them before a deal is created under the current architecture. This is a real gap between design doc §12.1's aspirational "step 3 derived scores, before any deal/report exists" checklist and what Phases 0/9 actually built — don't assume the readiness badge or gate reflects vastu/reputation completeness, only enrichment.
- **The "derive scores" step lives on the Evaluation page, gated behind a report existing — use "▶ Prepare for Evaluation" first, not "▶ Evaluate"** (design doc §22/23, added 2026-07-31). The Vastu/Reputation "▶ Score X" buttons (`MANUAL_SCORERS` in `evaluation.html`) only render once `GET /deals/{id}/evaluation` returns 200, i.e. once a `propguru_evaluation_reports` row exists — and the only endpoint that creates one is `pre_evaluate`. A lead-stage deal's empty state now offers **"▶ Prepare for Evaluation"** (calls `POST /deals/{id}/pre-evaluate` directly, no AI pipeline, no Celery task) specifically to unlock those buttons cheaply; the report panel then shows a **"▶ Run AI Evaluation"** button (hides Approve/Reject/Refine, since `price_ceiling_y` is still null) to proceed to the actual `trigger_evaluation` pipeline once desired. `pre_evaluate` is idempotent per deal now — it reuses the deal's existing `status="draft"` report and skips criteria that already have a score, rather than creating a second report — so calling it standalone via "Prepare" and then later (bundled) via "▶ Evaluate"/"▶ Run AI Evaluation" is safe and never orphans manually-added Vastu/Reputation scores. Before this fix, `pre_evaluate` always inserted a brand-new report on every call, so preparing derived scores ahead of "Evaluate" would have silently lost them the moment "Evaluate" ran (it always called `pre_evaluate` again internally).
- **`POST /inventory/sync` never auto-enriches unless `auto_pipeline: true` is explicitly passed** — and `/simulation/seed` never passes it, by design (auto-enrichment costs real LLM/web-search calls per inventory and would make `make up`/reset slower, costlier, and dependent on API keys just to seed demo data). If you want the automated pipeline (Phase 10, design doc §5.1.1) to actually run, either check "Auto-enrich new inventories" before clicking "Sync from CRM" on the Inventory page, or pass `auto_pipeline: true` to the sync endpoint directly — and make sure `propguru-enrichment-scraper` is registered+activated first (see the one-time step above), since auto-enrich silently no-ops (doesn't fail the sync) if it isn't.
- **There is still no Celery beat schedule for periodic MySQL sync** — Phase 10 only chains *sync → enrichment* (a new canonical inventory pulled in by a sync call automatically gets enrichment queued, if `auto_pipeline` was set); it does not add automatic, unattended periodic syncing from MySQL itself. `POST /inventory/sync` remains a manually (or externally cron-)triggered call, same as since Phase 1.
- **Channel partners have NO local mirror — every read hits MySQL live** (design doc §13) — unlike `propguru_inventory.reference`, there is no `propguru_inventory.channel_partners` table and no sync job. `GET /channel-partners` queries MySQL's `channel_partners` table directly, every call. If MySQL is unreachable this returns a 503 (not an empty list or a 200) — check MySQL connectivity first if the Master Data page's Channel Partners tab or the "+ New Deal" modal's CP dropdown come up empty/erroring.
- **`propguru_channel_partners` (Postgres) still exists, but only as an FK-anchor cache, not a source of truth** — `propguru_deals.sourcing_cp_id` is a Postgres FK, so `get_or_create_cp_anchor()` (`master.py`) snapshots a MySQL CP into this table the first time a deal references it (`cp_code = "CP-<mysql_id>"`). That snapshot is never refreshed automatically — if the CRM record changes later, the anchor goes stale until someone calls `PUT /channel-partners/{id}` by hand. `GET /channel-partners` (listing) never reads this table at all; only a deal's already-linked CP display (`_deal_out`/`_enrich_deal`) does.
- **`POST /channel-partners` (create) no longer exists** — removed when channel partners became a live MySQL view, since there's nothing meaningful to "create" locally with an arbitrary `cp_code`. New anchor rows are only ever created implicitly, by `get_or_create_cp_anchor`, when a deal actually references a real MySQL CP. `PUT /channel-partners/{id}` still works, for correcting an existing anchor's snapshotted fields.
- **Channel partner `cp_type` (sourcing/distribution/both) is derived, not stored** — MySQL's `channel_partners.structure` (Individual/Company) is an unrelated field (legal entity type, not partner directionality) and is never used for this. `cp_type` is computed from whether a CP appears on `inventories.sourcing_channel_partner_id`, `.selling_channel_partner_id`, or both, across the whole table (`_cp_roles` in `master.py`) — a CP never referenced by any inventory defaults to `"sourcing"`.
- **`commission_pct` is always `None` for MySQL-sourced channel partners** — no equivalent field exists in `channel_partners`. Same documented-gap pattern as `bedrooms`/`carpet_area_sqft` on inventory-sourced properties (Phase 3) — don't treat a null commission as a data bug.
- **A BRE rule's `scope` can't be changed after creation** — `UpdateBreRule` (`master.py`) has no `scope` field, only `PUT`-able fields (condition/effect/priority/active). The Master Data "⚖️ BRE Rules" tab's edit modal enforces this by disabling the scope dropdown in edit mode (design doc §14.1) — if a rule needs a different scope, create a new one instead of trying to repurpose an existing `rule_code`.
- **`GET /api/v1/propguru/inventory` no longer returns a bare array** (design doc §15) — it returns `{items, total, page, page_size, total_pages, filter_options}`. Only `inventory.html` consumed this endpoint when the shape changed, so nothing else broke, but if you add a new caller, don't assume the old bare-array shape. Default view is canonical rows only (one per real unit) — pass `include_duplicates=true` for every row, or `duplicate_group_key=<key>` to fetch one unit's full duplicate set (used by the list page's "N duplicates — show" link, fetched on demand rather than preloaded).
- **`builder` is now an enrichable field** (design doc §16, added 2026-07-31) — `propguru-enrichment-scraper` treats it the same as `total_floor`/`sunlight_score`: search only if the mirror's own `builder` field is missing/empty (an empty string counts as missing, not "already known" — confirmed live on a real inventory where MySQL's `inventory_societies.builder` was `""`). A saved builder enrichment lands in `propguru_inventory.enrichment` (field_name="builder"), same as any other scraped field.
- **Fixed 2026-07-31 (design doc §28)**: `builder`/`facing` enrichment now DOES propagate onto `propguru_properties` — the line above used to say it didn't, and `propguru-builder-scorer` was silently defaulting to "builder unknown" on any deal created before its enrichment finished. `_backfill_property_from_enrichment` (`inventory.py`) fires from two places: `POST /inventory/{id}/enrichment` (covers enrichment-after-deal-creation) and `create_deal_from_inventory` (covers enrichment-before-deal-creation). Gap-fill only — never overwrites a property column that's already set. `facing` is backfilled from the `exit_facing_id` enrichment field via `_normalize_facing`, a **strict-match-only** normalizer (exact tokens `east`/`north`/`south`/`west`/`north_east`/`northeast` after stripping case/hyphens/"facing" suffix) — anything ambiguous is left unmapped rather than guessed, since a wrong `facing` would silently mis-score CRIT-022 and feed `propguru-vastu-scorer` a wrong value with no indication anything's off. **Caught during implementation**: an already-`verified_by_analyst` enrichment field hits `save_inventory_enrichment`'s pre-existing "protected — no-op" early return before ever reaching new code — the backfill call had to be added to *both* branches (the no-op return and the normal write), since propagating an already-verified value to the property is exactly as safe as propagating a fresh one. If you touch this endpoint again, remember both paths need to stay in sync.
- **`GET /inventory` (list) and `GET /inventory/{id}` (detail) both apply a builder-enrichment display fallback** (design doc §19, added 2026-07-31) — if `reference.builder` is empty, the response's `builder` field falls back to a scraped `builder` enrichment value if one exists, tagged via `builder_source: "mirror" | "enrichment"`. This is read-time only — `reference.builder` itself is never written to. If you add a new consumer of either endpoint's `builder` field, check `builder_source` before treating the value as a confirmed CRM fact.
- **`/propguru/evaluation` no longer has its own deal list** (design doc §17, added 2026-07-31) — it used to render a full duplicate of `/propguru/deals`' pipeline table (its own stage filter tabs, its own "▶ Evaluate" button per row) above the single-deal report. Slimmed down to a pure single-deal detail view, reachable only via `?deal_id=` (which `/deals`' "View Report" links already used). If you're adding a new place that should link to a specific deal's evaluation report, always include `?deal_id=`; there is no "browse all reports" affordance left on this page — that's `/deals`' job.
- **`/propguru/inventory` now has a per-item detail modal** (design doc §18, added 2026-07-31) — click any Inventory ID to open it. Shows every mandatory/mirrored field plus the full enrichment table (value, confidence, source, "Verify"/"Correct" actions calling the existing `PATCH .../enrichment/{field_name}/verify` endpoint) in one place — previously only reachable via a raw `curl` to `GET /inventory/{id}`. "Verify" confirms the scraped value as-is; "Correct" prompts for a replacement value and saves that instead — both lock the field against future scrapes (`verified_by_analyst=true`), same as the pre-existing backend behavior.
- **`GET /inventory` supports `has_deal=true|false`** (design doc §20, added 2026-07-31) — filters to canonical inventories that have/haven't been promoted into a `propguru_deals` row. Also a dropdown on the Inventory page's filter bar. Use `has_deal=false` to find real, un-dealt inventories to promote via "+ Create Deal" — **as of §22, that's now the *only* way any deal ever gets created; `/simulation/seed` creates zero deals.**
- **`_select_seed_sample` only picks inventories with CRM status `"Submitted"`** (design doc §21, added 2026-07-31) — `_SEEDABLE_INVENTORY_STATUSES` in `simulation.py`. As of §22 this sample is no longer promoted into deals at all (see below) — it's used only to derive market comps/area scores for a representative locality set. The status filter still matters for that: market comps shouldn't be derived from `Lost`/`Rejected` submissions either.
- **`/simulation/seed` and `/simulation/reset` create ZERO properties/deals** (design doc §22, added 2026-07-31) — this changed from the original Phase 4 design, which auto-promoted a small sample into demo deals. Deal creation is now always manual: "+ Create Deal" on `/propguru/inventory` (row-level or the detail modal, §18), or `POST /inventory/{inventory_id}/create-deal` directly. Seed still creates evaluation criteria, BRE demo rules, and syncs the inventory mirror + derives market comps/area scores from it — just never a property or a deal. `/simulation/scenario/{id}` still works exactly as before (it picks among *existing* deals by price/age, never created its own) — but now 404s with a clear message if you haven't manually created any deals yet.
- **The old "Master Data" page is now "Evaluation Rules" at `/propguru/rules`** (design doc §25, added 2026-07-31) — renamed since, after §22/§24 removed Properties/Market Comps/Channel Partners, all that's left is Evaluation Criteria + BRE Rules, and "Master Data" no longer described the page. `/propguru/master` (the old URL) no longer exists — there is no redirect, it 404s. The backend route file `src/fde_agent/api/routes/propguru/master.py` (channel-partners/evaluation-criteria/bre-rules/city-locality-scores endpoints, all under `/api/v1/propguru/...`) keeps its old filename — only the page route/template/nav label changed, not the API.
- **Evaluation Rules (`/propguru/rules`) no longer has Properties or Market Comps tabs** (design doc §22, added 2026-07-31) — removed as pure-display, no-edit-capability UI that duplicated data already visible on the Deals page, Evaluation report, or the Inventory detail modal. `GET/PATCH /properties`, `GET /market-comps` all still exist on the backend unchanged (still curl-accessible, market comps still feed `calculate_price`) — this was a UI-only simplification, not a data/API removal.
- **Evaluation Rules (`/propguru/rules`) no longer has a Channel Partners tab either** (design doc §24, added 2026-07-31) — same UI-only removal pattern as Properties/Market Comps. `GET/PUT /channel-partners*` are all still live on the backend, unchanged — the Deals page's "+ New Deal" modal still calls `GET /channel-partners?status=active` directly for its CP dropdown, and `get_or_create_cp_anchor` still works exactly as before. The page is now 2 tabs (Evaluation Criteria, BRE Rules).
