# Business Rule Engine (BRE) — Schema Design

**Status**: Design review  
**Scope**: Generic, company-scoped parameter store + domain lookup tables  
**Does NOT cover**: Full rule DSL, expression trees, condition chaining

---

## 1. Problem Statement

Several business-critical values are currently hardcoded in Python source files or agent YAML prompts:

| What | Where it lives today | Risk |
|---|---|---|
| `MAX_PREMIUM_PCT = 0.35` | `evaluation.py` | Code deploy to change price ceiling |
| `MIN_COVERAGE = 29` | `propguru_verifier.py` | Code deploy to change QA threshold |
| `HIGH_CONF_MIN_COVERAGE = 28` | `propguru_verifier.py` | Code deploy |
| `HIGH_CONF_SCORE_FACTOR = 0.60` | `propguru_verifier.py` | Code deploy |
| `fallback_market_rate = ₹10,000/sqft` | `propguru-market-analyst.yaml` prompt | Prompt redeploy |
| Floor level scoring map | `propguru-data-collector.yaml` prompt | Prompt redeploy |
| Facing direction scoring map | `propguru-data-collector.yaml` prompt | Prompt redeploy |
| Building age scoring map | `propguru-data-collector.yaml` prompt | Prompt redeploy |

The goal is to move these into PostgreSQL so that the Ops team can update them via UI without a code or config deployment, and so agents can fetch them at runtime as part of their tool calls.

---

## 2. Design Principles

1. **Generic at company level** — every rule is scoped to `company`. Propguru rules never bleed into Sandhar.
2. **Plug-and-play at agent/tool level** — agents declare `bre` in their YAML memory config; a `get_bre_rule` tool fetches values at runtime.
3. **Two complementary tables, not one monolithic one** — scalar parameters (floats, ints, strings) go in `bre_rules`; structured lookup maps (range → score) go in `bre_lookup_entries` under a named `bre_lookup_maps` parent.
4. **No DSL or expression engine** — rules are data values, not executable expressions. Computation stays in code; configuration moves to DB.
5. **Versioned + auditable** — every rule carries `version` and `updated_by`. Rule history is preserved, not overwritten.
6. **Fail-safe** — tools always accept a `default` fallback so the pipeline never blocks if a rule key is missing.

---

## 3. Schema

### 3.1 `bre_rules` — Scalar Parameters

Stores single-value configuration parameters: floats, ints, booleans, short strings.

```
bre_rules
─────────────────────────────────────────────────────────────────────
id              UUID        PK
company         VARCHAR(50)             -- "propguru" | "sandhar" | "fundly"
domain          VARCHAR(50)             -- "evaluation" | "verification" | "market"
rule_key        VARCHAR(100)            -- "max_premium_pct"
value_type      VARCHAR(20)             -- "float" | "int" | "boolean" | "string"
value           TEXT        NOT NULL    -- stored as string, cast on read
description     TEXT                    -- human-readable explanation of what this controls
unit            VARCHAR(30) NULLABLE    -- "fraction" | "count" | "inr_per_sqft" | "score"
min_value       FLOAT       NULLABLE    -- optional validation bound
max_value       FLOAT       NULLABLE    -- optional validation bound
version         INTEGER     DEFAULT 1   -- increments on every update
is_active       BOOLEAN     DEFAULT true
updated_by      VARCHAR(100) NULLABLE
created_at      TIMESTAMPTZ
updated_at      TIMESTAMPTZ

UNIQUE(company, domain, rule_key)
```

**Index**: `(company, domain, rule_key)` — primary lookup pattern for the tool.

---

### 3.2 `bre_lookup_maps` — Named Lookup Table Registry

Parent table that names a lookup map. One row per map.

```
bre_lookup_maps
─────────────────────────────────────────────────────────────────────
id              UUID        PK
company         VARCHAR(50)             -- "propguru"
domain          VARCHAR(50)             -- "evaluation"
map_key         VARCHAR(100)            -- "facing_score" | "floor_score" | "age_score"
description     TEXT
match_type      VARCHAR(20)             -- "exact" | "range"
                                        -- exact: input matches entry_key directly
                                        -- range: input is numeric, matched against range_min/range_max
input_type      VARCHAR(20)             -- "string" | "float" | "int"
output_type     VARCHAR(20)             -- "float" | "int" | "string"
fallback_value  TEXT        NULLABLE    -- returned when no entry matches
is_active       BOOLEAN     DEFAULT true
version         INTEGER     DEFAULT 1
updated_by      VARCHAR(100) NULLABLE
created_at      TIMESTAMPTZ
updated_at      TIMESTAMPTZ

UNIQUE(company, domain, map_key)
```

---

### 3.3 `bre_lookup_entries` — Individual Lookup Rows

Child rows of `bre_lookup_maps`. Each row is one entry in the lookup table.

```
bre_lookup_entries
─────────────────────────────────────────────────────────────────────
id              UUID        PK
map_id          UUID        FK → bre_lookup_maps

-- For match_type = "exact"
entry_key       VARCHAR(200) NULLABLE   -- "East" | "North" | "south_facing"

-- For match_type = "range"
range_min       FLOAT       NULLABLE    -- inclusive lower bound
range_max       FLOAT       NULLABLE    -- exclusive upper bound (NULL = no upper bound)

-- Result
output_value    TEXT        NOT NULL    -- the score/value to return
label           VARCHAR(200) NULLABLE   -- human-readable label e.g. "Highly auspicious"
sort_order      INTEGER     DEFAULT 0
is_active       BOOLEAN     DEFAULT true

-- Optional filter: entry only applies when property_type matches
property_type_filter VARCHAR(30) NULLABLE  -- NULL = applies to all | "apartment" | "independent_house"

created_at      TIMESTAMPTZ
updated_at      TIMESTAMPTZ
```

---

## 4. Seed Data — What Moves from Code to DB

### 4.1 `bre_rules` — Propguru Evaluation

| company | domain | rule_key | value | value_type | unit | description |
|---|---|---|---|---|---|---|
| propguru | evaluation | max_premium_pct | 0.35 | float | fraction | Max price uplift above base price (score_factor × this) |
| propguru | evaluation | fallback_market_rate_inr_sqft | 10000 | float | inr_per_sqft | Used when no locality comp found |
| propguru | evaluation | fallback_confidence | low | string | — | Confidence level when fallback rate is used |
| propguru | verification | min_coverage_required | 29 | int | count | Criteria scored required to pass Phase 1 grader |
| propguru | verification | high_conf_min_coverage | 28 | int | count | Min scored criteria for "high" confidence |
| propguru | verification | high_conf_min_score_factor | 0.60 | float | fraction | Min score_factor for "high" confidence |
| propguru | verification | max_price_deviation_pct | 0.50 | float | fraction | Max allowed deviation of recommended_price from base_price |

### 4.2 `bre_lookup_maps` + `bre_lookup_entries` — Propguru Scoring Maps

**Map: `facing_score`** (`match_type=exact`, `input_type=string`, `output_type=float`)

| entry_key | output_value | label |
|---|---|---|
| East | 5 | Best solar exposure |
| North | 4 | Good natural light |
| North-East | 4 | Vastu-auspicious |
| West | 3 | Neutral |
| South | 2 | Least preferred |
| North-West | 3 | Neutral |
| South-East | 3 | Neutral |
| South-West | 2 | Least preferred |

**Map: `floor_score`** (`match_type=range`, `input_type=float`, `output_type=float`)

| range_min | range_max | output_value | label | property_type_filter |
|---|---|---|---|---|
| 0 | 2 | 2 | Ground / 1st — less preferred | apartment |
| 2 | 6 | 3 | 2nd–5th — mid-range | apartment |
| 6 | 11 | 4 | 6th–10th — preferred | apartment |
| 11 | NULL | 5 | 11th+ — premium high floor | apartment |
| 0 | NULL | 3 | N/A for independent house | independent_house |

Note: Top-floor penalty (−1) remains in code logic since it requires knowing `total_floors`.

**Map: `building_age_score`** (`match_type=range`, `input_type=float`, `output_type=float`)

| range_min | range_max | output_value | label |
|---|---|---|---|
| 0 | 3 | 5 | 0–2 years — near new |
| 3 | 6 | 4 | 3–5 years — recent |
| 6 | 11 | 3 | 6–10 years — mid-age |
| 11 | 21 | 2 | 11–20 years — older |
| 21 | NULL | 1 | 20+ years — aging |

---

## 5. Tool Interface — Agent Integration

### Tool: `get_bre_rule`

```
get_bre_rule(company, domain, rule_key, default=None) → scalar value (cast to correct type)
```

Used by agents and platform code to fetch scalar parameters at runtime.

Example agent calls:
- `get_bre_rule("propguru", "evaluation", "max_premium_pct")` → `0.35`
- `get_bre_rule("propguru", "verification", "min_coverage_required")` → `29`
- `get_bre_rule("propguru", "evaluation", "fallback_market_rate_inr_sqft")` → `10000.0`

### Tool: `lookup_bre`

```
lookup_bre(company, domain, map_key, input_value, property_type=None) → output value or fallback
```

Used by agents to resolve scoring maps at runtime.

Example agent calls:
- `lookup_bre("propguru", "evaluation", "facing_score", "East")` → `5.0`
- `lookup_bre("propguru", "evaluation", "floor_score", 7, property_type="apartment")` → `4.0`
- `lookup_bre("propguru", "evaluation", "building_age_score", 8)` → `3.0`

Both tools are registered in `_TOOL_REGISTRY` and declared in agent YAMLs exactly like any other tool. No special wiring needed.

---

## 6. Agent YAML Declaration

```yaml
tools:
  - get_bre_rule
  - lookup_bre
  - propguru_save_evaluation_score

memory:
  bre:
    company: propguru
    domain: evaluation
```

The `memory.bre` block is optional metadata for the supervisor — it tells it which company/domain context this worker operates in. The tool itself accepts explicit arguments, so this is for documentation/routing only.

---

## 7. Platform vs. Domain Boundary

| Layer | What it owns |
|---|---|
| **Platform** | `bre_rules`, `bre_lookup_maps`, `bre_lookup_entries` tables; `get_bre_rule` and `lookup_bre` tools; BRE CRUD API; BRE admin UI page |
| **Propguru domain** | Seed data rows for `propguru` company; `propguru-data-collector` YAML updated to call `lookup_bre` instead of hardcoded maps |
| **Sandhar / other domains** | Own seed rows under their `company` value; same tools, zero platform changes |

Adding a new company's rules = inserting rows. No code change, no migration.

---

## 8. API Surface (BRE CRUD)

```
GET    /api/v1/bre/{company}/rules                   -- list all scalar rules for a company
POST   /api/v1/bre/{company}/rules                   -- create rule
GET    /api/v1/bre/{company}/rules/{domain}/{key}    -- get single rule
PATCH  /api/v1/bre/{company}/rules/{domain}/{key}    -- update value (increments version)
DELETE /api/v1/bre/{company}/rules/{domain}/{key}    -- soft-delete (is_active=false)

GET    /api/v1/bre/{company}/lookups                 -- list all lookup maps
GET    /api/v1/bre/{company}/lookups/{domain}/{map}  -- get map with all entries
POST   /api/v1/bre/{company}/lookups                 -- create map
PUT    /api/v1/bre/{company}/lookups/{domain}/{map}/entries  -- replace all entries for a map
```

A simple admin page at `/bre` follows the same pattern as `/stores` — table view of rules per company, inline edit for values, lookup map editor with a row-per-entry table.

---

## 9. What This Does NOT Cover

- **Formula execution**: The price formula (`base × (1 + factor × pct)`) stays in `evaluation.py`. Only the `pct` constant moves to BRE. The formula shape itself is not parameterised.
- **Condition trees / rule chaining**: No `if X then Y else Z` logic. Each rule is a single value or a lookup entry.
- **Cross-rule dependencies**: Rules don't reference other rules. Dependency resolution is not needed.
- **Real-time rule invalidation**: Tools fetch from DB on each call. No cache invalidation problem — DB is the source of truth. (A short-lived in-memory cache with TTL ~60s is fine for performance but is an implementation detail, not a design concern.)

---

## 10. Open Questions for Review

1. **Top-floor penalty** — currently applied as `floor_score - 1` when `floor == total_floors`. Should this be a separate `bre_rule` (e.g. `top_floor_penalty = -1`) or stay in code? Argument for BRE: ops can set it to 0 if the building is a penthouse target market.

2. **Normalization formulas** — `(score-1)/4` for `scale_1_5` and `score/5` for `proximity_km` are also hardcoded. These could become BRE lookup maps keyed by `scoring_type`. Is that worth the added indirection, or is the formula stable enough to stay in code?

3. **Rule versioning strategy** — current design increments `version` in-place and stores `updated_by`. Should old values be preserved in a `bre_rules_history` table for full audit trail, or is the current value + version number sufficient?

4. **Lookup map editing UX** — `PUT .../entries` replaces all entries atomically (simpler). Alternative is individual `POST/PATCH/DELETE` per entry. Which is easier for the Ops team to use?

5. **Caching** — for agents that call `get_bre_rule` or `lookup_bre` inside a pipeline, should the tool cache results within the lifetime of a single agent run to avoid repeated DB round-trips? Or is DB latency acceptable given pipeline run time is 3–5 minutes?
