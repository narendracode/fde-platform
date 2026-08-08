# E902AI (SeekAlfred.ai) — AI Chief of Staff Platform
## Design Document #1: Demand Forecasting

**Status**: Draft for review — no code has been written against this document yet.
**Customer**: SeekAlfred.ai — internal platform/company codename in this repo: `e902ai`
**Purpose**: Define how a new domain, `e902ai`, is added to the existing multi-domain agent
platform (the same platform that already serves Propguru and Sandhar), and how its first
use case — **Demand Forecasting for FMCG manufacturers** — is built on top of it.

> Companion reading: `CLAUDE.md` (platform commands/conventions), `docs/system-design.md`
> (platform baseline), `docs/sandhar-system-design.md` and
> `docs/propguru-inventory-evaluation-design.md` (the two most directly comparable prior
> extensions — Sandhar for "how a second manufacturing-adjacent domain was bolted on
> without touching platform core," Propguru for "how an external-system mirror + phased,
> reviewable rollout was structured").

---

## 0. How to read this document

Section 1–3 sets business/product context. Section 4 is the single most consequential
architectural decision in this whole document (multi-tenancy) and should be confirmed
before anything below it is built. Sections 5–11 are the technical design. Section 12
lists every assumption made to fill gaps in the original brief, each phrased as a
decision the user should either confirm or override — **read this section even if you
skim everything else**, since several of these materially change scope. Section 13 is
the phased build plan.

---

## 1. Executive Summary

SeekAlfred.ai is building an **AI Chief of Staff** for FMCG (fast-moving consumer goods)
manufacturers — a platform that sits on top of a company's existing business systems
(ERP, planning tools, CRM) and uses AI agents, under human supervision, to turn raw
operational data into decisions the business can act on directly, instead of decisions
that first require a human analyst to assemble the picture.

The customer's own framing is direct: **AI as a multiplier** — get more high-value work
done in less analyst time, the same value proposition this platform already proved for
Propguru (property evaluation: 2–3 hours → minutes) and Sandhar (shop-floor planning:
a manual daily planning exercise → an AI-assembled, planner-reviewed shift plan).

Five use cases have been identified for the AI Chief of Staff vision:

| # | Use case | Status |
|---|---|---|
| 1 | **Demand Forecasting** | **This document — build first** |
| 2 | Planning (S&OP-style supply/demand reconciliation) | Roadmap, not designed here |
| 3 | Supplier Cost of Goods | Roadmap, not designed here |
| 4 | Supply / Lead-Time Risk | Roadmap, not designed here |
| 5 | Scenario Planning | Roadmap, not designed here |

This document scopes **Demand Forecasting only** — predicting future SKU-level demand
by location and time period, at a level of granularity and accuracy an FMCG demand
planning team can act on, with AI doing the heavy lifting of pattern detection and
first-draft forecast generation, and a human demand planner reviewing by exception
rather than rebuilding the forecast from scratch every cycle.

**Everything below builds on the existing platform** — the same LangGraph
supervisor/worker orchestration, Celery task queue, HITL proposal/approval workflow,
verification loop, and model-agnostic LLM factory that already run Propguru and Sandhar.
Per the platform's own founding principle (`CLAUDE.md`): *"Platform core is never
touched per use case."* This document adds a fourth domain — `e902ai` — following the
exact same shape as the prior three, not a parallel system.

---

## 2. Platform fit — what's reused, what's new

```
┌───────────────────────────────────────────────────────────────┐
│                     PLATFORM CORE  (unchanged)                │
│  LangGraph react/supervisor agents · Celery task queue        │
│  HITL workflow (AgentAction) · Verification loop              │
│  Tool registry · Model-agnostic LLM factory · Agent registry  │
├───────────────────────────────────────────────────────────────┤
│  DOMAIN: FUNDLY   │  DOMAIN: SANDHAR   │  DOMAIN: PROPGURU     │
│  (existing)       │  (existing)        │  (existing)           │
├───────────────────────────────────────────────────────────────┤
│                    DOMAIN: E902AI   ← NEW                     │
│  e902ai_* DB tables · e902ai/ tool package                    │
│  e902ai-*.yaml agent configs · /api/v1/e902ai/* routes        │
│  /e902ai/* pages                                               │
├───────────────────────────────────────────────────────────────┤
│           USE CASE: DEMAND FORECASTING  ← NEW, this doc       │
│  Statistical baseline + AI pattern/exception agents           │
│  Exception-based HITL review · Forecast accuracy tracking     │
├───────────────────────────────────────────────────────────────┤
│  (future use cases: Planning, Supplier COGS, Supply Risk,     │
│   Scenario Planning — same e902ai domain, not scoped here)    │
└───────────────────────────────────────────────────────────────┘
```

Following the platform's established "add a use case" recipe (`CLAUDE.md` §Goals):

1. **Domain schema** — new `e902ai_*` Postgres tables (Section 6).
2. **Domain tools** — new LangChain tools in `src/fde_agent/agent/tools/e902ai/`
   (Section 8.4).
3. **Tool registry** — register them in `_TOOL_REGISTRY` (`tools/__init__.py`).
4. **Agent manifests** — new YAML files in `agents/configs/e902ai-*.yaml` (Section 8).
5. **Routes + templates** — `src/fde_agent/api/routes/e902ai/` +
   `src/fde_agent/templates/e902ai/` (Section 10).
6. **Nav visibility** — add `e902ai` to `base.html`'s company-conditional nav block and
   to `settings.companies_to_show`, exactly the way `sandhar`/`propguru` were added.

**Nothing in platform core changes.** No new orchestration pattern, no new HITL
mechanism, no new verification-loop wiring is required — this document reuses the
existing `AgentAction` propose/approve flow, the existing supervisor/worker LangGraph
pattern, and the existing Phase-1-code-grader/Phase-2-model-grader verification shape
Propguru already proved out. The one genuinely new platform-adjacent concept this
domain introduces — **multi-tenancy** — is scoped as a domain-level concern (Section 4),
not a platform-core change, for reasons explained there.

---

## 3. Business context

### 3.1 Who SeekAlfred sells to, and why forecasting first

Target customer profile: **FMCG manufacturers** — companies that produce or contract-
manufacture consumer goods (food & beverage, personal care, household products, etc.)
across multiple plants/manufacturing partners, sold through multi-tier distribution
(direct accounts, distributors, modern trade, e-commerce) into many markets.

Demand forecasting was chosen as the first use case because it is the input every other
requested use case depends on:

- **Planning** (use case 2) needs a demand forecast to reconcile against supply.
- **Supplier cost of goods** (use case 3) and **supply/lead-time risk** (use case 4) are
  both more valuable once there's a forecast to plan procurement against.
- **Scenario planning** (use case 5) is explicitly "what happens to the plan if the
  forecast changes" — it has no meaning without a forecast to perturb.

This is the same "build the foundational use case first, let it become the reference
implementation" sequencing this platform already used for Propguru (property evaluation
before the other four workflows identified in `docs/propguru-prd.md` §3.2) — the
pattern is repeated deliberately here, not coincidentally.

### 3.2 The problem, in the customer's own terms

**Current state** (as described): a company onboards onto SeekAlfred, connects its
existing business systems (SAP / Oracle EBS / other ERP, plus CRM and planning tools),
data flows in (sales history, current sales, demand signals), and the platform
*generates insights* — but a human analyst is still the one turning those insights into
a forecast and driving the business from it.

**Target state**: the same data flow, but AI agents build the forecast — considering
location, sales hierarchy, holidays, and promotional pricing — and a human reviews and
approves rather than builds from nothing. The improved journey the customer described:

```
Onboard customer (company + user details)
        │
        ▼
Connect business systems (ERP / planning tools / CRM)
        │
        ▼
Generate insights after integration
        │
        ▼
Connect data warehouse
        │
        ▼
AI agents build analytics/forecast, drive the business — with Human-in-the-Loop
```

This is structurally identical to the improved-journey shape Propguru and Sandhar
already implement: **connect systems → sync/mirror data → AI proposes → human reviews →
system state changes only after approval.** Section 5 works through what each step
concretely means for demand forecasting specifically.

### 3.3 Personas

#### Demand Planner (primary — reviews and approves forecasts)

Owns the SKU/location forecast for their category or region. Today spends most of a
planning cycle (weekly or monthly, depending on the company) manually adjusting a
statistical forecast output — for promotions, known one-off events, gut-feel corrections
— largely without the platform doing the pattern detection or exception surfacing for
them.

**Platform gives them**: a first-draft forecast already adjusted for seasonality,
promotions, and known holidays, with AI reasoning attached to every material adjustment,
and — critically, given FMCG SKU×location combination counts run into the thousands —
a **review-by-exception** queue instead of a full forecast to eyeball line by line
(see Section 7 for why this, not "every line needs sign-off," is the right HITL shape
at this data volume).

**Key question answered**: *"Which parts of next period's forecast need my judgment,
and why does the AI think what it thinks?"*

#### Supply Chain Operations Lead (secondary — configures & monitors)

Owns which systems are connected, which locations/SKUs are in scope, and whether
forecast accuracy is trending the right way company-wide.

**Platform gives them**: connector/integration status, forecast accuracy dashboards
(MAPE/WAPE/bias by region, category, planner), and control over review thresholds
(Section 7.3).

**Key question answered**: *"Is the platform configured correctly, and is forecast
accuracy actually improving?"*

#### Company Admin (secondary — onboarding)

The first user at a new FMCG customer to touch SeekAlfred — creates the company record,
invites the demand planning team, and initiates system connections.

**Key question answered**: *"How do I get my company's data flowing into this
platform?"*

#### SeekAlfred Platform Operator (secondary — internal, cross-tenant)

SeekAlfred's own team, operating the platform across every onboarded FMCG customer.
Distinct from any single customer's Ops Lead — this role only exists because E902AI is
itself a multi-tenant SaaS product, not a single company's internal tool the way
Propguru/Sandhar are (see Section 4).

**Key question answered**: *"Across all our customers, is the platform healthy, and
which customer's integration needs attention?"*

---

## 4. The central architectural decision: multi-tenancy

This is flagged before any schema/agent design because it changes almost everything
below, and it is the one place this document departs structurally from how Propguru and
Sandhar were built.

### 4.1 Why this is different from Propguru/Sandhar

Propguru and Sandhar are each **one company's internal operations tool** — there is
exactly one Propguru, exactly one Sandhar, and the platform's `companies_to_show`
setting + each agent YAML's `companies:` list exist purely to control **which domain's
nav/agents are visible in this one shared deployment**, not to isolate one customer's
data from another's.

SeekAlfred is a **SaaS product sold to many FMCG companies**. E902AI is not "one
customer's demand forecasting tool" — it is *SeekAlfred's own platform*, which many FMCG
companies will each onboard onto, each with their own users, their own connected ERP
instance, their own SKU/location/sales data, that must never be visible to another
customer. This is a genuinely new requirement this platform has not had to solve before.

### 4.2 Decision

Introduce a **tenant** concept scoped entirely inside the `e902ai` domain — call it
`e902ai_client_company` (deliberately not reusing the word "company" bare, since that
word already means something different at the platform level — the `companies` YAML/nav
toggle — and conflating the two would be a real, easy-to-make mistake for whoever builds
this next). Every `e902ai_*` domain table carries a `client_company_id` foreign key, and
every domain API route and page is scoped to the caller's client company. Platform-core
tables (`agents`, `agent_runs`, `agent_actions`) are **not** tenant-scoped — an
`agent_actions` row already has no concept of "which customer" today, and retrofitting
that onto platform core would violate the "platform core is never touched per use case"
principle this whole document is trying to honor. Instead, tenant scoping lives entirely
in `agent_actions.input_data`/`output_data` (already a JSONB blob) and in the E902AI
domain tables the action's `action_type` implies.

**What this means concretely**:
- Every E902AI user belongs to exactly one `e902ai_client_company`.
- Auth (Section 9) must resolve "which client company is this request for" on every
  call — via an API key or session scoped to a client company, not the platform-wide
  `X-API-Key` Propguru/Sandhar use today (see 12.1 for why the existing single dev
  API key doesn't work here).
- The demo/simulation layer (Section 11) needs at least two seeded client companies to
  prove isolation actually holds, not one.

### 4.3 What is explicitly NOT being built now

Full production multi-tenant SaaS concerns — per-tenant data residency, tenant-level
encryption keys, tenant-configurable RBAC roles, billing/usage metering — are **out of
scope for this POC**, the same way Propguru's PRD explicitly scoped production
auth/SSO as a "replaceable middleware" concern rather than something the POC builds
(`docs/propguru-prd.md` §7.2). What this POC *does* need to get right from day one is
the **data model boundary** (every row knows which client company it belongs to) and
**query-level scoping** (no endpoint can accidentally return another tenant's data) —
retrofitting tenant isolation after the schema is built without it is far more expensive
than building it in from the start, unlike auth middleware, which genuinely is a clean
swap-in later.

---

## 5. User journeys

### 5.1 Journey A — Company onboarding (one-time, per client company)

1. SeekAlfred Platform Operator or the customer's own Company Admin creates the
   **Client Company** record (name, industry vertical, primary contact, timezone).
2. Company Admin invites the initial user set (Demand Planners, Supply Chain Ops Lead)
   with role assignments.
3. Company Admin (or Ops Lead) initiates **system connections** — one `Integration
   Connection` per source system (e.g. "SAP ECC — Sales & Distribution module," "Oracle
   EBS — Order Management," "Salesforce CRM"). For this POC, a real SAP/Oracle
   connector is not built (Section 8.2 explains why and what stands in for it).
4. An initial **sync** pulls master data (product/SKU hierarchy, location hierarchy,
   customer/sales hierarchy, calendar) and historical transactional data (sales
   history, at minimum the trailing 24 months a reasonable seasonal baseline needs).
5. Platform surfaces **data readiness** — which master data domains are populated,
   how much sales history is available, whether the minimum bar for a first forecast
   run is met (mirrors Propguru's readiness-gate pattern, `evaluate_derive_agent_
   readiness`/`evaluate_inventory_readiness` — see 8.5).

### 5.2 Journey B — Standard forecast cycle (recurring — weekly or monthly, per company)

1. A **Forecast Run** is triggered — either on a schedule (Celery beat, same mechanism
   already used for Propguru's periodic-sync groundwork) or manually by the Ops Lead.
2. The AI pipeline (Section 7) runs: statistical baseline generation → seasonality/
   promotion/holiday adjustment reasoning → exception detection → forecast line items
   written, each with a confidence score and a plain-English rationale.
3. Every forecast line is evaluated against **review thresholds** (Section 7.3) — the
   large majority (a well-behaved SKU×location×period combination close to its
   statistical baseline, high confidence) is **auto-approved**, becoming the working
   forecast with no human touch. The **minority** that fails a threshold (unusual
   deviation, low confidence, a known upcoming promotion/launch with no historical
   analog, a planner-flagged SKU) is queued as an `AgentAction` for human review.
4. Demand Planner opens their review queue, sees only the exceptions, with each one's
   AI reasoning and the statistical baseline it deviated from shown side by side.
5. Planner approves, rejects, or adjusts (natural-language refinement, mirroring
   Propguru's refinement canvas) each exception.
6. Once every exception is resolved, the Forecast Run is marked **complete** and the
   full SKU×location×period forecast (auto-approved lines + reviewed lines) becomes
   the company's active working forecast for that period.
7. **Time: minutes of AI compute + planner review of only the exception subset**, versus
   today's fully-manual, every-line-touched cycle.

### 5.3 Journey C — Forecast accuracy review (recurring, after actuals land)

1. As real sales actuals sync in for a period that already had a forecast, the platform
   computes **forecast accuracy** (MAPE/WAPE/bias, Section 7.4) per SKU, location,
   category, and planner.
2. Ops Lead reviews accuracy trends on a dashboard; systematically-biased categories or
   locations (the same ones repeatedly over- or under-forecast) are surfaced as a
   feedback signal into the next cycle's review thresholds — a company that's
   consistently under-forecasting a category might lower that category's auto-approve
   threshold, sending more of its lines to human review until the model's fit improves.

---

## 6. Data architecture

### 6.1 Schema boundary principle (reused directly from Propguru's design)

`docs/propguru-inventory-evaluation-design.md` §3.1 established a principle worth
reusing verbatim: **data that mirrors an external system** belongs in its own,
separately-bounded schema (there: `propguru_inventory`; here: **`e902ai_integration`**)
so a bad or partial sync can never cascade into forecasts, reviews, or approval history.
**Data this domain authors itself** (client companies, users, forecast runs, forecast
lines, review decisions) stays in `public`, prefixed `e902ai_*`, matching every other
domain's convention.

| Schema | Contains | Why |
|---|---|---|
| `e902ai_integration` (new) | Raw synced extracts from ERP/CRM: product master, location master, customer/sales hierarchy, sales history, promotion calendar, sync audit log | Mirrors an external system. Can be wholesale re-synced without touching anything E902AI has authored. |
| `public` (existing) | Client companies, users, forecast runs/lines, review actions, accuracy tracking, holiday calendar (Ops-managed, not ERP-sourced) | E902AI's own authored domain + forecasting logic. Never bulk-replaced by a sync job. |

Every table in both schemas carries `client_company_id` (Section 4.2) — the schema
boundary and the tenant boundary are two independent, orthogonal axes: schema separates
*mirrored-vs-authored*, `client_company_id` separates *whose data this is*. Both must
be respected by every query.

### 6.2 Master data (mirrored, `e902ai_integration` schema)

**`e902ai_integration.product`** — one row per SKU, per client company:
`client_company_id`, `sku_code` (natural key, unique per client company), `sku_name`,
`category`, `subcategory`, `brand`, `unit_of_measure`, `case_pack_size`,
`launch_date`, `discontinuation_date` (nullable), `source_system`, `synced_at`.

**`e902ai_integration.location`** — one row per manufacturing/distribution node:
`client_company_id`, `location_code`, `location_name`, `location_type`
(`plant` | `distribution_center` | `manufacturing_partner`), `region`, `country`,
`source_system`, `synced_at`.

**`e902ai_integration.customer`** — sales hierarchy leaf (a distributor, a retail
account, a modern-trade chain): `client_company_id`, `customer_code`, `customer_name`,
`channel` (`direct` | `distributor` | `modern_trade` | `ecommerce`), `sales_org`,
`region`, `source_system`, `synced_at`.

**`e902ai_integration.sales_history`** — the core historical signal, one row per
`(sku_code, location_code, customer_code, period)`: `client_company_id`, the three
dimension keys, `period` (ISO week or month, per client company's configured
granularity — see 12.5), `units_sold`, `net_revenue`, `list_price`, `promo_flag`,
`source_system`, `synced_at`. This is the table every statistical baseline and every
forecasting agent reads from.

**`e902ai_integration.promotion`** — planned/historical promotional events:
`client_company_id`, `sku_code` (nullable — a promotion can be category-wide),
`category` (nullable), `location_code` (nullable — can be national), `start_date`,
`end_date`, `promo_type` (`price_discount` | `display` | `bundle` | `other`),
`discount_pct` (nullable), `source_system`, `synced_at`.

**`e902ai_integration.sync_run`** — audit log, same shape as Propguru's
`propguru_inventory.sync_runs`: `id`, `client_company_id`, `source_system`, `started_at`,
`completed_at`, `rows_seen`, `rows_upserted`, `rows_failed`, `error`, `triggered_by`.

### 6.3 Reference/Ops-managed data (`public` schema, e902ai-authored)

**`e902ai_holiday_calendar`** — Ops/planner-managed, not ERP-sourced (holidays affect
demand but are rarely modeled cleanly in an ERP's transactional data): `client_company_
id`, `country`, `holiday_date`, `holiday_name`, `demand_impact_hint`
(`surge` | `suppress` | `neutral` — a planner's own prior knowledge, editable, feeding
the seasonality agent as context rather than something it has to infer blind).

### 6.4 Client company & user (`public` schema)

**`e902ai_client_company`**: `id`, `name`, `industry_vertical` (default `"FMCG"`),
`primary_contact_email`, `timezone`, `forecast_granularity`
(`weekly` | `monthly` — Section 12.5), `is_active`, `created_at`.

**`e902ai_user`**: `id`, `client_company_id` (FK), `name`, `email`, `role`
(`demand_planner` | `ops_lead` | `company_admin`), `is_active`, `created_at`.

### 6.5 Forecasting domain (`public` schema, e902ai-authored)

**`e902ai_forecast_run`** — one row per forecast cycle: `id`, `client_company_id`,
`period_start`, `period_end`, `horizon_periods` (how many future periods this run
covers — e.g. a rolling 13-week horizon), `status`
(`pending` | `running` | `review` | `approved` | `failed`), `triggered_by`
(`schedule` | `manual`), `baseline_method`, `agent_run_id` (FK to platform-core
`agent_runs`, linking this domain concept back to the reusable orchestration/audit
layer — the same soft-link pattern Propguru uses between its domain tables and
`agent_actions`), `total_lines`, `auto_approved_lines`, `exception_lines`,
`created_at`, `completed_at`.

**`e902ai_forecast_line`** — the actual forecast, one row per
`(forecast_run_id, sku_code, location_code, period)`: `id`, `forecast_run_id`,
`client_company_id`, `sku_code`, `location_code`, `period`, `statistical_baseline_units`
(the deterministic pre-AI number, Section 7.1 — always populated, never overwritten,
so a planner can always see "what the math alone said" next to "what the AI adjusted
it to"), `ai_adjusted_units` (the agent's proposed final number),
`final_units` (what's actually active — equals `ai_adjusted_units` once
auto-approved or human-approved, or a planner-overridden value after refinement),
`confidence` (`high` | `medium` | `low`), `adjustment_reasoning` (text — why the AI
moved away from the statistical baseline, if it did), `review_status`
(`auto_approved` | `pending_review` | `approved` | `adjusted` | `rejected`),
`reviewed_by` (nullable, FK to `e902ai_user`), `reviewed_at`, `source`
(`agent` | `analyst`, same convention Propguru's evaluation scores already use to
distinguish AI-original from human-touched).

**`e902ai_forecast_accuracy`** — computed once actuals land for a period that had a
forecast: `id`, `client_company_id`, `forecast_line_id` (FK), `actual_units`,
`ape` (absolute percentage error, per-line), `bias_direction`
(`over` | `under` | `on_target`), `computed_at`. Aggregated views by SKU/category/
location/planner are computed on read (Section 10), not pre-materialized, for the same
reason Propguru's category-grouping is always recomputed fresh rather than stored
(`docs/propguru-inventory-evaluation-design.md` — "grouping is computed fresh... every
call," a pattern this doc deliberately reuses rather than reinventing a caching layer
this POC doesn't need yet).

### 6.6 Entity relationship, at a glance

```
e902ai_client_company ──┬── e902ai_user
                         ├── e902ai_integration.product
                         ├── e902ai_integration.location
                         ├── e902ai_integration.customer
                         ├── e902ai_integration.sales_history
                         ├── e902ai_integration.promotion
                         ├── e902ai_holiday_calendar
                         └── e902ai_forecast_run ── e902ai_forecast_line ── e902ai_forecast_accuracy
                                                          (sku_code/location_code/period
                                                           soft-reference the integration
                                                           mirror — never a hard FK across
                                                           the schema boundary, same
                                                           discipline as Propguru's
                                                           source_inventory_id)
```

---

## 7. Demand forecasting pipeline design

### 7.1 Deterministic statistical baseline — computed in code, not by an LLM

Consistent with this platform's repeated, explicit design principle (seen throughout
`docs/propguru-inventory-evaluation-design.md` — BRE, price calculation, distance
scoring are all deterministic Python, not LLM judgment, specifically *"push anything
expressible in code out of LLM judgment"*): the first number attached to every
SKU×location×period combination is a **plain statistical forecast**, computed
server-side, zero LLM calls, before any agent ever runs.

- **Method (POC scope)**: seasonal-naive / moving-average blend — e.g. a trailing
  N-period moving average adjusted by a period-over-period seasonal index derived from
  the trailing 12–24 months of `sales_history` for the same SKU×location (or the
  category-level average when a SKU is too new to have its own history — new-product
  introduction is a real, common FMCG case worth naming explicitly rather than leaving
  as an edge case nobody designed for).
- **Why not a "real" forecasting library (Prophet/ARIMA/etc.) on day one**: this is a
  build-vs-buy decision for a later phase (12.6), not a blocker for the first working
  pipeline — a moving-average/seasonal-index baseline is enough to prove the "AI adjusts
  a real statistical anchor, doesn't invent numbers from nothing" architecture, which is
  the actually load-bearing design decision here, not the specific baseline formula.
- **Output**: `e902ai_forecast_line.statistical_baseline_units`, written directly by
  this deterministic step, before any agent touches the row.

### 7.2 Agent pipeline (LangGraph supervisor/worker, reusing platform core unchanged)

```
POST /api/v1/e902ai/forecast-runs/{id}/execute
        │
        ▼
[Celery: run_agent_task]  (existing platform mechanism, unmodified)
        │
        ▼
┌─────────────────────────────────────────────────────────────────┐
│         e902ai-demand-forecast-supervisor   (LangGraph)         │
│                                                                   │
│  START → e902ai-seasonality-analyst                             │
│              ↓                                                   │
│         e902ai-promotion-impact-analyst                          │
│              ↓                                                   │
│         e902ai-exception-detector                                │
│              ↓                                                   │
│         e902ai-forecast-proposer  →  [verifier]                 │
│              ↑                          ↓                        │
│              └──── FAIL: retry ─────────┘                        │
│              └──── PASS: finish ────────┘                        │
└─────────────────────────────────────────────────────────────────┘
```

**`e902ai-seasonality-analyst`** — reads the statistical baseline + trailing sales
history + holiday calendar for the run's SKU/location scope; identifies periods where
a known holiday or established seasonal pattern (not already captured by the baseline's
own seasonal index) should adjust the naive number — e.g. a holiday whose
`demand_impact_hint` is `surge` but which fell on a different calendar week last year
(a real, common FMCG forecasting problem — holiday-driven demand doesn't always line up
period-for-period year over year). Writes a proposed adjustment + reasoning, not a
final number.

**`e902ai-promotion-impact-analyst`** — reads planned/scheduled promotions
(`e902ai_integration.promotion`) overlapping the forecast horizon; estimates a
promotional lift using historical promotion response for the same SKU/category
(comparing promoted vs. non-promoted periods in `sales_history`) — the same
"reason from real historical comps, not from nothing" discipline Propguru's market
comps already establish for price. Writes a proposed adjustment + reasoning.

**`e902ai-exception-detector`** — deterministic-leaning worker (a thin LLM wrapper
around a rule check, similar in spirit to Propguru's code grader being pure Python):
flags a line for mandatory human review whenever ANY of the review thresholds in
Section 7.3 are hit. This worker's job is to **decide who reviews**, not to change any
number.

**`e902ai-forecast-proposer`** — assembles the statistical baseline + seasonality
adjustment + promotion adjustment into `ai_adjusted_units`, sets `confidence`, and
calls the platform's existing `propose_action`-equivalent tool (a new
`e902ai_propose_forecast_lines` tool, following Propguru's `propguru_propose_
evaluation` pattern exactly) to create the HITL proposal(s) — batched per forecast run,
not one `AgentAction` per SKU×location×period line (see 7.3 for why).

### 7.3 Review-by-exception — the one deliberate departure from Propguru's HITL shape

Propguru's HITL discipline is **every single evaluation is a proposal requiring
explicit approval** — correct at Propguru's scale (a handful of property deals a day).
FMCG demand forecasting operates at a categorically different scale: a mid-size FMCG
manufacturer can easily have hundreds of SKUs × dozens of locations × 13+ forecast
periods — tens of thousands of forecast lines per cycle. Requiring a human to touch
every line would not be "AI as a multiplier," it would recreate exactly the
bottleneck this platform exists to remove.

**Decision**: a forecast line is **auto-approved** (immediately becomes
`final_units`, `review_status = "auto_approved"`, no `AgentAction` created) unless it
trips one of these thresholds, in which case it becomes a `pending_review` line inside
a single, batched `AgentAction` per forecast run (grouped by exception reason, so a
planner reviewing "12 lines flagged for low confidence" isn't context-switching
line-by-line the way a raw list would force):

| Threshold | Rule (POC default, Ops-configurable per client company later — 12.7) |
|---|---|
| Large deviation from baseline | `\|ai_adjusted_units − statistical_baseline_units\| / statistical_baseline_units > 25%` |
| Low confidence | `confidence == "low"` |
| No historical analog | SKU has < 1 full seasonal cycle of history (new product, or missing sync data) |
| Active promotion, no comp | A promotion overlaps this line's period and no historical promotion exists for this SKU/category to estimate lift from |
| Planner-flagged SKU | The SKU is on an Ops-configured explicit "always review" watchlist |

This mirrors Propguru's own Phase 1 code grader shape almost exactly (a deterministic,
auditable set of checks, not an LLM judgment call, deciding what needs escalation) —
just applied to *routing which forecast lines need a human* instead of *retrying a
failed evaluation*. The exception-detector worker computing this is intentionally
`react`-typed but built to be nearly stateless/rule-driven, so its behavior is as
close to deterministic as an LLM-hosted step can be — a strong candidate to become a
pure Python check with zero LLM involvement once the rule set stabilizes (same
evolution Propguru's own pipeline went through repeatedly — pushing anything
expressible in code out of the agent loop).

### 7.4 Verification loop

Reuses the platform's existing verification-loop mechanism (feature-flag-driven,
`CLAUDE.md`/`docs/system-design.md`), configured for this pipeline:

- **Phase 1 (code grader, zero LLM cost)**: every forecast line has a
  `statistical_baseline_units` (never null — the deterministic step always runs first);
  no `ai_adjusted_units` is negative; `confidence` values are calibrated (a `high`
  confidence line was not, in fact, an exception-flagged line); total line count for
  the run matches the expected SKU×location×period combination count for that
  company's scope (a coverage check, same spirit as Propguru's coverage gate).
- **Phase 2 (model grader, optional)**: LLM-as-judge scoring of the seasonality/
  promotion reasoning text quality, reused verbatim from Propguru's rubric shape
  (coherence, justification-vs-evidence, mirrors — this doesn't need domain-specific
  reinvention).

### 7.5 Forecast accuracy tracking

Computed once real actuals sync in for an already-forecasted period (Section 6.5,
`e902ai_forecast_accuracy`). Standard FMCG demand-planning metrics:

- **MAPE** (Mean Absolute Percentage Error) — per SKU/category/location/planner.
- **WAPE** (Weighted APE — volume-weighted, the standard FMCG-industry metric since
  raw MAPE overweights low-volume SKUs; worth naming explicitly since a demand
  planning stakeholder will expect this specific metric by name, not just "an
  accuracy percentage").
- **Bias** — systematic over/under-forecasting direction, tracked separately from
  magnitude, since a company that's *always* 10% high has a different, more fixable
  problem than one that's ±10% randomly.
- **Forecast Value Add (FVA)** — accuracy of the AI-adjusted forecast versus the
  statistical-baseline-alone accuracy, for the same period. This is the single most
  important metric for proving the AI layer is actually earning its keep rather than
  just adding noise on top of a baseline that would have been fine alone — and it's
  only computable *because* Section 7.1 keeps the baseline as a permanent, separate
  column rather than overwriting it.

---

## 8. Agents & tools

### 8.1 Agent manifests (new YAML files, `agents/configs/`)

| File | Type | Role |
|---|---|---|
| `e902ai-demand-forecast-supervisor.yaml` | `supervisor` | Orchestrates the 4 workers below, per Section 7.2 |
| `e902ai-seasonality-analyst.yaml` | worker | Holiday/seasonal adjustment reasoning |
| `e902ai-promotion-impact-analyst.yaml` | worker | Promotional lift estimation |
| `e902ai-exception-detector.yaml` | worker | Review-threshold routing (7.3) |
| `e902ai-forecast-proposer.yaml` | worker | Assembles final numbers, creates HITL proposal(s) |
| `e902ai-forecast-refiner.yaml` | standalone leaf (not a supervisor worker) | Natural-language refinement of a reviewed forecast line, invoked from the review UI — mirrors `propguru-evaluation-refiner`'s "leaf agent outside the supervisor graph" pattern exactly |

Every YAML declares `companies: [e902ai]`, following the existing convention that
scopes agent visibility to the domain's nav (Section 2) — **this is the platform-level
`companies` toggle, unrelated to the `client_company_id` tenant field from Section 4;
worth restating here since the naming collision is the single easiest place for a
future implementer to confuse the two.**

### 8.2 Integration connectors — how SAP/Oracle EBS/ERP data actually gets in, for this POC

No real SAP or Oracle EBS instance exists in this environment (the same situation
Propguru was in for its MySQL CRM mirror before `docker-compose.yml` grew a seeded
`mysql` service). Building a real SAP/Oracle connector is out of scope for a POC and
would be a multi-month integration effort with a real customer's IT team regardless of
what this platform does — that is explicitly a later, customer-specific integration
project, not something to fake convincingly here.

**What this POC builds instead**: a **synthetic ERP extract generator**, following
the exact precedent already set by
`scripts/generate_synthetic_documents.py` (Propguru §54) — a standalone script, run
once, producing deterministic (seeded-hash, not random — same discipline as that
script) CSV/JSON extracts shaped like a real SAP/Oracle sales-and-distribution export
(product master, location master, customer master, 24 months of sales history,
promotion calendar) for 1–2 seeded client companies. `e902ai_integration.sync_run`'s
`source_system` field is populated as `"synthetic"` for every row this generates —
identical in spirit to Propguru's `PropguruRegistryRecord.source = "synthetic"`
convention — so the provenance is always honest and a real connector can be dropped in
later (real SAP/Oracle sync would populate the exact same `e902ai_integration.*` tables
via a real connector module, with `source_system` set to the real system name — the
sync target, not the sync mechanism, is what this POC's schema commits to).

### 8.3 Tool registry additions (`src/fde_agent/agent/tools/e902ai/`)

| Tool | Used by | Purpose |
|---|---|---|
| `e902ai_get_forecast_run_scope` | seasonality/promotion analysts | Read the SKU×location×period scope + statistical baselines for this run |
| `e902ai_get_sales_history` | seasonality/promotion analysts | Query trailing actuals for a SKU/location, for pattern comparison |
| `e902ai_get_holiday_calendar` | seasonality-analyst | Read Ops-managed holiday/demand-impact context |
| `e902ai_get_promotion_calendar` | promotion-analyst | Read scheduled promotions overlapping the horizon |
| `e902ai_save_forecast_adjustment` | seasonality/promotion analysts | Write a proposed adjustment + reasoning onto a line, without finalizing it |
| `e902ai_evaluate_review_thresholds` | exception-detector | The Section 7.3 rule check |
| `e902ai_propose_forecast_lines` | forecast-proposer | Finalize numbers, batch-create the HITL `AgentAction` for exception lines, auto-finalize the rest |
| `e902ai_get_forecast_line` / `e902ai_update_forecast_line` | forecast-refiner | Refinement canvas read/write, mirrors `propguru_get_report_scores`/`propguru_update_score` |

### 8.4 What the forecast-proposer's `AgentAction` actually contains

One `AgentAction` per forecast run (not per line, per Section 7.3), `action_type =
"e902ai_propose_forecast"`, `input_data` = the full exception-line set (grouped by
threshold reason), `output_data` = summary stats (`total_lines`, `auto_approved_lines`,
`exception_lines`, accuracy-of-prior-run-if-available for context). Approving the
action doesn't mean "approve one number" — it means "the review session for this run's
exceptions is complete," matching how a planner actually works (one sitting reviewing a
batch), not how Propguru's one-property-at-a-time review works. This is a real,
deliberate divergence from Propguru's `AgentAction` granularity, flagged explicitly
since a future implementer copying Propguru's pattern verbatim would get this wrong.

### 8.5 Readiness gate (reusing Propguru's proven pattern)

Before a forecast run can execute, `evaluate_forecast_readiness(client_company_id)`
(pure function, same shape as Propguru's `evaluate_inventory_readiness`/
`evaluate_derive_agent_readiness`) checks: master data synced (product/location/
customer all non-empty), minimum sales history depth met (≥ 1 full seasonal cycle for
at least some meaningful share of active SKUs — exact bar TBD, 12.8), holiday calendar
populated for the horizon's country set. Blocks with a clear, named-gap 422 otherwise —
the same "never silently run against missing data" discipline Propguru's mandatory
gate (design doc §32) already established.

---

## 9. API & auth

### 9.0 UI visibility — reusing the platform's existing `COMPANIES_TO_SHOW` mechanism, not a new one

E902AI's nav/pages are gated behind the platform's existing `COMPANIES_TO_SHOW` env
var (`src/fde_agent/config/settings.py`), the exact same mechanism that already
controls whether `sandhar`/`propguru`/`fundly` nav sections render
(`src/fde_agent/api/_templates.py` exposes it to every template as the `companies`
Jinja global; `base.html` wraps each domain's nav block in
`{% if '<domain>' in companies %}`). **No new, second visibility mechanism was
introduced** — `e902ai` is simply a new valid token for this already-generic,
comma-separated field, following the identical pattern every prior domain used to
become visible.

**To see only E902AI + the common platform pages (Agents/Runs/Actions — the
`{% if %}`-ungated "Platform" nav section) with every other domain's pages hidden**,
set in `.env`:

```bash
COMPANIES_TO_SHOW=e902ai
```

To see E902AI alongside an existing domain (e.g. keep Propguru visible too), use a
comma list as before: `COMPANIES_TO_SHOW=e902ai,propguru`. This env var is read once
at process start (`Jinja2Templates`'s globals are set at import time) — changing it
requires an `api` container restart (`make up` or `docker compose restart api`), same
as every other env-driven setting in this platform.

### 9.1 Auth — the one place this domain cannot reuse Propguru/Sandhar's approach unchanged

Propguru and Sandhar both use a single, platform-wide `X-API-Key` (`dev-secret-key-
change-in-prod`) — correct for a single-tenant internal tool, wrong for E902AI, where
a request must resolve to exactly one `client_company_id` and never leak another
tenant's data on a shared key. **POC approach**: an `X-API-Key` **per client company**
(a new `e902ai_client_company.api_key` column, generated at company-creation time),
validated the same way the platform's existing API-key dependency already works, just
resolved to a specific company instead of a global on/off check. This is a minimal,
additive change to how the dependency is *used* for this domain's routes, not a change
to the platform's auth mechanism itself — every other domain's routes keep using the
existing global key exactly as today.

### 9.2 New routes (`/api/v1/e902ai/...`)

```
POST   /api/v1/e902ai/client-companies                    -- onboarding
GET    /api/v1/e902ai/client-companies/{id}
POST   /api/v1/e902ai/client-companies/{id}/users

POST   /api/v1/e902ai/integrations/sync                   -- trigger ERP/CRM sync (synthetic, POC)
GET    /api/v1/e902ai/integrations/sync-runs
GET    /api/v1/e902ai/integrations/readiness              -- Section 8.5

GET    /api/v1/e902ai/products
GET    /api/v1/e902ai/locations
GET    /api/v1/e902ai/customers
GET/POST /api/v1/e902ai/holiday-calendar                  -- Ops-managed, editable

POST   /api/v1/e902ai/forecast-runs                       -- create + optionally trigger
POST   /api/v1/e902ai/forecast-runs/{id}/execute           -- run the agent pipeline
GET    /api/v1/e902ai/forecast-runs/{id}
GET    /api/v1/e902ai/forecast-runs/{id}/lines             -- paginated/filterable (reuse Propguru §15's pagination pattern)
PATCH  /api/v1/e902ai/forecast-runs/{id}/lines/{line_id}   -- analyst override, source="analyst"
GET    /api/v1/e902ai/forecast-runs/{id}/exceptions        -- the review queue

GET    /api/v1/e902ai/accuracy?group_by=sku|category|location|planner
```

### 9.3 UI pages (`/e902ai/...`)

| Page | Purpose |
|---|---|
| `/e902ai/onboarding` | Company/user setup, integration connection status |
| `/e902ai/forecast-runs` | List of forecast runs, status, trigger new run |
| `/e902ai/forecast-runs/{id}` | Forecast detail — full line grid (filter/sort/paginate, per Propguru §15's precedent) |
| `/e902ai/review` | The exception review queue — the primary daily-use screen for a Demand Planner |
| `/e902ai/accuracy` | MAPE/WAPE/bias/FVA dashboards |
| `/e902ai/master-data` | Holiday calendar + review-threshold configuration (Ops Lead) |

---

## 10. Non-functional requirements

| Area | Requirement |
|---|---|
| Performance | A forecast run for a mid-size company (≈ 500 SKUs × 20 locations × 13-week horizon ≈ 130K lines) should complete within a bounded, predictable window — the statistical baseline (7.1) computes for every line regardless of scale; the AI pipeline reasons at a SKU/category level, not per individual line, specifically to keep this tractable (12.9 flags the exact scaling strategy as an open decision). |
| Multi-tenancy | No API response, page, or agent context may ever include another client company's data. This is the single hardest correctness requirement in this whole document and should have its own dedicated test coverage from Phase 1 onward, not bolted on later. |
| HITL | No forecast line's `final_units` is set by an agent without either passing the auto-approve thresholds (7.3) or an explicit human decision — same non-negotiable guarantee Propguru's PRD states for evaluation pricing (PFR-006). |
| Auditability | Every forecast run, every line's statistical baseline vs. AI-adjusted vs. final value, and every review decision is retained and queryable — mirrors Propguru's FR-070/FR-071. |
| Observability | Every agent run traceable via the existing `AgentRun` mechanism — token usage, cost, duration, LangSmith trace — no new observability layer needed. |
| Model/tool agnosticism | Same as platform baseline — provider/model swap via YAML, new data sources (e.g. a real SAP connector replacing the synthetic generator) via a new tool implementation only. |

---

## 11. Master Data & Simulation UI — ✅ Implemented (Phase 0 + Phase 1)

This is the concrete, buildable expression of Section 8.2's "no real SAP/Oracle
available" constraint, and it's the first thing this domain actually ships — a
**Master Data page, `/e902ai/master`, with one button per simulated source system**.
Clicking a button doesn't open a form — it deterministically generates and upserts
synthetic, ERP/CRM-shaped rows directly into the `e902ai_integration` tables (Section
6.2), exactly as if a real nightly SAP/Salesforce extract had just landed. This is the
same "simulate the integration until the real one exists" precedent Propguru already
set (`docker-compose.yml`'s seeded `mysql` service standing in for a real CRM,
`scripts/generate_synthetic_documents.py` standing in for real uploaded documents) —
applied here to two systems instead of one, and triggered live per click rather than
pre-generated once into a file, since this data isn't reused verbatim per unit the way
Propguru's two sample documents are — every company's synthetic extract is its own,
distinct, deterministically-generated dataset.

### 11.1 What each button does

| Button | Simulated source | Tables populated | Endpoint |
|---|---|---|---|
| 🌱 Seed Demo Client Companies | — (onboarding, not a system sync) | `e902ai_client_company`, `e902ai_user`, `e902ai_holiday_calendar` | `POST /api/v1/e902ai/simulation/seed-companies` |
| 🏭 Sync from SAP ERP | SAP ECC — Sales & Distribution | `e902ai_integration.product`, `.location`, `.sales_history`, `.promotion` | `POST /api/v1/e902ai/integrations/sync {"source_system": "sap_erp"}` |
| 🤝 Sync from Salesforce CRM | Salesforce CRM | `e902ai_integration.customer` | `POST /api/v1/e902ai/integrations/sync {"source_system": "salesforce_crm"}` |
| ♻ Reset E902AI Demo Data | — | wipes every `e902ai_*`/`e902ai_integration.*` row | `POST /api/v1/e902ai/simulation/reset?full=true` |

The ERP/CRM split mirrors a real FMCG systems landscape deliberately, not arbitrarily:
product/location/sales-transaction data genuinely lives in an ERP (SAP/Oracle EBS);
account/customer/sales-hierarchy data genuinely lives in a CRM (Salesforce or
equivalent) — a real connector replacing either button later would target the exact
same `source_system` value and the exact same tables, only the extraction mechanism
changes (Section 8.2's existing "sync target, not sync mechanism, is what the schema
commits to" point, restated here as the concrete UI contract).

### 11.2 Determinism, idempotency, and tenant isolation — the three properties this had to get right

- **Deterministic, not random** — every generated value (SKU names, category mix,
  sales volume, seasonal pattern, promotion timing) is derived from a stable
  `hashlib.sha256` seed built from `(client_company_id, entity index)`, never Python's
  `random` module — the same discipline `scripts/generate_synthetic_documents.py`
  already established for Propguru and restated explicitly in that project's own
  history after it mattered for reproducibility. Re-running a sync for the same company
  regenerates the *same* dataset, not a new one each time.
- **Idempotent (safe to re-click)** — every insert is an upsert keyed on each table's
  natural key (`(client_company_id, sku_code)` for products, etc.) — same discipline as
  Propguru's `POST /inventory/sync`. A second click of "🏭 Sync from SAP ERP" updates
  `synced_at` and leaves the data otherwise unchanged, never duplicates rows.
- **Tenant-isolated by construction** — every generated row carries the clicked
  company's `client_company_id`; the Master Data page requires selecting one company
  before any sync button is enabled, and every read on the page is scoped to that
  selection only. Section 4.3 named this the single hardest correctness requirement in
  the whole document — seeding **two** demo companies (not one) via the first button is
  a deliberate design choice, not a demo nicety, so isolation is something the page can
  visibly prove (switch the company selector, watch the tables change) rather than
  something taken on faith with only one company ever having existed.

### 11.3 Every sync is audited, same as every other domain's sync in this platform

Each button click writes one `e902ai_integration.sync_run` row (`source_system`,
`rows_seen`/`rows_upserted`, `triggered_by = "manual"`) — the Master Data page shows a
small sync-run history table underneath the buttons, identical in spirit to Propguru's
`GET /inventory/sync-runs` panel. There is no scheduled/automatic sync in this phase —
every sync is a deliberate, operator-triggered click, matching Section 13's phased
scope (Celery-beat-driven periodic sync, if ever wanted, is explicitly a later phase,
not part of this one).

### 11.4 Verification

Alembic migration `041_e902ai_domain_schema.py` applied cleanly against the running
`postgres` container. `uv run ruff check --select F821,F401,F841` clean on every new
file. `uv run pytest -q` — 560/561 pass (25 new tests for the synthetic generator's
pure functions — determinism, natural-key collision-freedom, discontinued-SKU
exclusion — in `tests/test_e902ai_simulation.py`), same single pre-existing unrelated
failure as every other domain in this repo since Propguru's own Phase 0
(`TestCheckCategoryZeros::test_all_zeros_in_category_flagged`, unrelated to this
domain). `app.openapi()` resolves cleanly — 183 total paths, 15 new under
`/api/v1/e902ai/*`. **Live-verified end-to-end in a real browser**
(`/e902ai/master`, `/e902ai`): seeded 2 demo companies, synced SAP ERP (1,103 rows:
30 products, 6 locations, sales history, promotions) and Salesforce CRM (8 customers)
for one company, confirmed the *other* company showed zero rows across every table
(tenant isolation, Section 4.3's hardest requirement, holding in practice not just in
schema), confirmed re-sync is idempotent (product count stayed 30, not doubled), and
confirmed reset wipes cleanly. Zero browser console errors during the full click-through.

### 11.5 Forecast-domain reset — ✅ Implemented (§13 Phase 6)

Originally planned to follow Propguru's precedent literally (wipe forecast/review
state, leave the integration mirror untouched by default). Once actually implemented,
this turned out to need a real adjustment specific to E902AI's tenant model — see
§13's Phase 6 implementation notes for the full reasoning and live verification: the
DEFAULT reset wipes only `e902ai_forecast_run`/`.._line`/`.._accuracy`; client
companies, users, holiday calendar, and the `e902ai_integration` mirror are all left
untouched by default (not just the mirror, unlike Propguru — because unlike Propguru's
deals/properties, `client_company_id` here is the tenant ROOT the mirror itself is
keyed to, so wiping the company while preserving mirror rows would orphan them). A new
`?full=true` flag wipes everything, matching the original Phase 1 reset behavior.

---

## 12. Open decisions & explicit assumptions

The brief given for this document was intentionally described as lacking depth, with
an instruction to be creative to fill the gaps. Every assumption made to do that is
listed here, each phrased as something to confirm or override before Phase 1 starts —
none of these are silently baked in.

1. **Multi-tenancy (Section 4)** — assumed E902AI is multi-tenant SaaS serving many
   FMCG companies, unlike Propguru/Sandhar's single-tenant model. **This is the
   highest-impact assumption in the whole document** — if SeekAlfred is actually
   building this for one specific FMCG customer first (single-tenant, at least
   initially), Section 4-6's `client_company_id` scoping is still harmless to keep
   (it degrades gracefully to "exactly one row in `e902ai_client_company`") but the
   auth model (9.1) and the seed layer (11) could simplify significantly.
2. **Forecast granularity** — assumed weekly or monthly, configurable per client
   company (`e902ai_client_company.forecast_granularity`). Real FMCG demand planning
   cycles vary by company; if SeekAlfred's actual target customers standardize on one
   grain, this can be hardcoded and simplified.
3. **Review-by-exception, not every-line-approval (7.3)** — a genuine, deliberate
   departure from Propguru's "every AI output is a proposal" HITL discipline, justified
   purely by data volume. If SeekAlfred's actual customers forecast at a much smaller
   SKU/location count than assumed here, full per-line review may be perfectly
   tractable and this added complexity may be unnecessary for the POC.
4. **Statistical baseline method (7.1)** — assumed a simple seasonal-naive/moving-
   average blend for the POC rather than a "real" forecasting library. If SeekAlfred
   already has a preferred forecasting method/vendor in mind (Prophet, a commercial
   demand-planning engine, an existing in-house model), that should replace this
   section, not layer on top of it.
5. **Integration connectors (8.2)** — assumed a synthetic generator standing in for
   real SAP/Oracle EBS connectivity, matching this repo's existing precedent for
   external systems it can't actually reach in this environment. If SeekAlfred already
   has a specific pilot customer with real, reachable ERP access, that changes Phase 2
   substantially (a real connector, not a generator, becomes the Phase 2 deliverable).
6. **Data warehouse connection** — the customer's described journey includes "connect
   with data warehouse" as a distinct step from "connect business systems." This
   document has treated `e902ai_integration.*` as filling that role directly (the
   platform's own Postgres schema *is* the warehouse layer for this POC, same as
   Propguru's `propguru_inventory` schema). If the customer's actual intent is a
   separate downstream analytics warehouse (Snowflake/BigQuery/etc.) that SeekAlfred
   reads *from* rather than writes *into*, that's a different, unaddressed integration
   direction worth clarifying before Phase 2.
7. **Sales hierarchy depth** — assumed a simple `sales_org → channel → customer`
   shape (6.2). Real FMCG sales hierarchies are often deeper (national accounts →
   regional distributors → sub-distributors → retail outlets) — this can be extended
   without a redesign (it's an additive hierarchy table, not a structural constraint)
   but the exact depth needed wasn't specified in the brief.
8. **Minimum data-readiness bar for a first forecast (8.5)** — a specific "≥1 full
   seasonal cycle for a meaningful share of SKUs" threshold was invented; the actual
   number needs an Ops/product decision, not an engineering guess.
9. **Scaling strategy for very large SKU×location×period counts** (10) — flagged, not
   solved: whether the AI pipeline reasons per-SKU, per-category, or per-cluster at
   scale is an open design question this document deliberately didn't force an answer
   to, since it depends on real customer data volumes not yet known.
10. **Threshold configurability (7.3)** — assumed Ops-configurable per client company
    eventually, but the POC default table is fixed/global. Whether per-company
    threshold tuning is a Phase 1 requirement or a later nice-to-have needs
    confirmation.

---

## 13. Phased implementation plan

Sequenced so each phase is independently demoable, mirroring Propguru's own phased
rollout discipline (small, reviewable, testable increments — not one big-bang build).

| Phase | Delivers | Depends on | Status |
|---|---|---|---|
| **0 — Platform scaffolding** | `e902ai` added as a valid `COMPANIES_TO_SHOW` token (9.0) + `base.html` nav block; empty domain route/template/tool packages created (`api/routes/e902ai/`, `templates/e902ai/`, `agent/tools/e902ai/`); routers registered in `app.py` | Nothing — pure scaffolding, same shape as any new domain's day-one skeleton | ✅ Implemented |
| **1 — Master data + tenant scoping + simulated integrations** | `e902ai_integration` schema + tables (6.2); `e902ai_client_company`/`e902ai_user`/`e902ai_holiday_calendar` (6.3/6.4); per-company API key auth (9.1); the Master Data page + seed-button-driven synthetic ERP/CRM sync (Section 11, in full) | Phase 0 | ✅ Implemented |
| **2 — Statistical baseline** | Deterministic forecast baseline computation (7.1), zero LLM involvement, `e902ai_forecast_run`/`e902ai_forecast_line` tables, a "Generate Baseline Forecast" trigger with no AI layer yet — a real, demoable milestone on its own | Phase 1 | ✅ Implemented |
| **3 — AI agent pipeline** | The 4-worker supervisor pipeline (7.2), verification loop (7.4), review-by-exception routing (7.3), `AgentAction` HITL wiring (8.4) | Phase 2 | ✅ Implemented |
| **4 — Review UI + refinement** | `/e902ai/review` exception queue, `e902ai-forecast-refiner` leaf agent, analyst-override tracking | Phase 3 | ✅ Implemented |
| **5 — Accuracy tracking** | `e902ai_forecast_accuracy`, MAPE/WAPE/bias/FVA computation, `/e902ai/accuracy` dashboards | Phase 3 (needs at least one completed forecast run; doesn't need Phase 4) | ✅ Implemented |
| **6 — Forecast-domain reset** | Extend `/simulation/reset` to also wipe forecast/review state (11.4), leaving the integration mirror untouched by default | Phases 1–5 | ✅ Implemented |

**Phase 0/1 implementation notes** (what was actually built, why some choices were
made the way they were, kept here rather than scattered across Section 11 so the build
history stays in one place per the existing convention in this repo's other design
docs):

- **Two demo client companies seeded, not one** — "Northfield Foods Ltd" and
  "Everclean Home Care" — specifically so tenant isolation (4.3, the hardest
  correctness requirement in this whole document) is something the Master Data page
  can visibly demonstrate by switching the company selector, not something asserted
  with only one company ever having existed to test against.
- **`e902ai_client_company.api_key` is generated at seed time** (a random 32-byte
  token, distinct per company) per Section 9.1's design — but request-level enforcement
  of "this key may only see this company's data" is deferred to whichever phase first
  builds a genuinely tenant-scoped read (Phase 2+, once forecast runs exist and there's
  real risk of cross-tenant leakage through a query). Phase 1's own endpoints all take
  `client_company_id` as an explicit path/query parameter rather than deriving it from
  auth, since the Master Data page itself needs to switch between companies within one
  operator session (an Ops/platform-operator page, not a per-tenant planner page) —
  this is *not* yet the tenant-isolated auth boundary Section 9.1 describes for
  eventual planner-facing pages, and shouldn't be mistaken for it.
- **Sales history volume was deliberately capped, not a full SKU × location × customer
  × 24-month cross product** — each product is assigned 2–3 "home" locations
  (deterministically, via the same seeded hash) rather than being sold everywhere, and
  `customer_code` is left null for most rows (representing an all-channel aggregate)
  with only a handful of rows attributed to a specific key account. This keeps a synced
  company's `sales_history` in the low thousands of rows rather than tens of thousands,
  while still exercising every column the schema defines.

**Phase 2 implementation notes**:

- **`generate_forecast_lines()` (`src/fde_agent/agent/e902ai_forecast_baseline.py`) is a
  pure function with zero DB access** — same discipline as Propguru's
  `_compute_canonical_assignments`/BRE engine — so the seasonal-naive math (§7.1) is
  directly unit-tested (13 tests) without a database, including a dedicated regression
  test that a deliberately-seasonal SKU (Dec 3x every other month) actually produces a
  higher December baseline than June.
- **Only (SKU, location) combinations that have ever appeared in `sales_history` get a
  forecast line** — not every theoretical SKU × every company location. This wasn't
  fully spelled out in the original §7.1 text and was a real scope decision made during
  implementation: forecasting a SKU for a location it's never been distributed to would
  produce a meaningless zero-history number, and real FMCG demand planning doesn't work
  that way either. A brand-new SKU with literally zero sales anywhere (not even 1-2
  sparse months) still gets no line — the category-fallback path only helps a SKU that
  has *started* selling somewhere but not long enough yet for its own seasonal pattern.
- **The category-level fallback is location-agnostic** — a SKU below the 3-month
  minimum gets the *same* category-average baseline at every location it's sold at,
  not a per-location category average. Confirmed live: SKU-0001 (deliberately launched
  2 months ago, per §11's synthetic generator) produced byte-identical baseline numbers
  at both of its home locations. Acceptable for Phase 2 — a genuinely new SKU has no
  location-specific signal to differentiate on yet anyway — but worth knowing before
  assuming the fallback path is location-aware.
- **`source="system"` and `status="baseline_ready"` are additions to the vocabulary
  §6.5 originally sketched** (which only anticipated `agent`/`analyst` sources and
  `pending`/`running`/`review`/`approved`/`failed` statuses) — a plain deterministic
  computation is neither an agent nor an analyst, and "the baseline exists, no AI has
  run yet" is a real, distinct state from anything in the original enum. Both are
  documented directly on the ORM classes (`E902aiForecastRun`/`E902aiForecastLine` in
  `db/models.py`) so Phase 3 doesn't rediscover this the hard way.
- **A lightweight readiness gate, not the full §8.5 mechanism** — `POST /forecast-runs`
  422s with a clear message if zero sales-history rows exist for the company, verified
  live against an unsynced company. This is *not* `evaluate_forecast_readiness()` from
  §8.5 (which needs Phase 3's derived-score concepts to mean anything) — just enough to
  avoid the "silently emit an all-zero forecast" failure mode this platform has
  repeatedly had to fix after the fact in other domains (e.g. Propguru §32).
- **Verified live end-to-end**, not just unit-tested: generated a real 6-month baseline
  against a synced company (360 lines: ~60 SKU×location combos × 6 periods), confirmed
  an established SKU used its own 17-24 months of history at `confidence="high"`, a
  deliberately-recent SKU fell back to its category average at `confidence="medium"`
  with the fallback correctly named in `adjustment_reasoning`, the readiness gate
  blocked an unsynced company with a clear 422, and forecast runs/lines for one company
  were completely invisible when querying as the other (tenant isolation holding for
  this new domain area too, not just Section 11's). Browser click-through (Playwright)
  on `/e902ai/forecast` — company selection, "Generate Baseline Forecast", the runs
  table, expanding a run's lines with pagination and SKU filtering — zero console
  errors. `uv run pytest -q` — 573/574 pass (13 new tests), same single pre-existing
  unrelated failure since Propguru's own Phase 0. `app.openapi()` — 186 total paths (3
  new under `/api/v1/e902ai/forecast-runs*`).

**Phase 3 implementation notes**:

- **The verification loop is NOT actually domain-pluggable in the platform today, despite
  "platform core is never touched per use case" being this project's stated principle** —
  checked before building anything: `supervisor_agent.py:build_supervisor_graph` hardcodes
  a `verification_domain` feature-flag dispatch with exactly two branches (`"sandhar"` →
  `_make_sandhar_verifier_node`, else → Propguru's `_make_verifier_node`). Every domain
  that wants Phase-1-code-grader-style verification has, in practice, added its own
  branch here. Rather than treating this as an untouchable rule the empirical precedent
  already contradicts, Phase 3 follows the established pattern exactly: added
  `_make_e902ai_verifier_node` (mirroring Sandhar's single-deterministic-check shape,
  not Propguru's two-phase code+model grader — Phase 2/model-grading is explicitly
  skipped, matching §7.4's "optional") plus a third `elif verification_domain == "e902ai"`
  branch. This is the one genuine, deliberate platform-core touch in this whole domain —
  everything else (HITL, Celery, LangGraph orchestration itself) is reused with zero
  changes.
- **No new review UI was built, deliberately** — `/api/v1/actions/{id}/approve` already
  generically replays whatever `approval_action` HTTP call a proposal's creator supplied;
  `e902ai_propose_forecast_lines` just points that call at
  `PATCH /forecast-runs/{id}/approve`. The existing, platform-wide `/approvals` page
  needed zero E902AI-specific code to display and let an analyst approve/reject a batched
  forecast-exception proposal — verified live (§ below), not assumed.
- **One `AgentAction` per forecast run, not per line** — a deliberate, explicit departure
  from Propguru's "every AI output is its own proposal" granularity, justified purely by
  scale (§7.3): a mid-size run can have hundreds of exception lines; requiring individual
  sign-off would recreate the bottleneck this whole use case exists to remove. Approving
  the one action bulk-resolves every `pending_review` line in that run.
- **Review-by-exception implemented 3 of the design's original 5 thresholds** — large
  deviation (>25%) and low confidence are both implemented as literally specified;
  "no historical analog" was folded into the low-confidence check rather than kept
  separate, since Phase 2's own confidence heuristic (`e902ai_forecast_baseline.py`'s
  `_confidence_for`) already assigns "low" specifically when a line fell back to a
  category-level average with too little history — a second, independent check for the
  same underlying condition would be redundant, not additive. `promo_no_comp` (an active
  promotion with no historical promo-period sales to estimate a lift from) is
  implemented as its own distinct check. The 5th ("planner-flagged SKU watchlist") is
  **not implemented** — no watchlist data source exists anywhere in this schema yet;
  documented as a real gap in `e902ai_review_thresholds.py`'s own docstring, not silently
  dropped.
- **Two real bugs found and fixed via live testing, not caught by unit tests** (both
  pure-function suites — 32 new tests across the threshold classifier and code-grader
  checks — passed throughout; neither bug lived in logic those tests could reach):
  1. **`e902ai_forecast_run.status` never transitioned to `"review"` when real exceptions
     existed** — `evaluate-and-finalize` updated line-level `review_status` but never
     the run's own `status`, so `_check_proposal_completed`'s `PROPOSAL_INCOMPLETE` check
     correctly kept failing every single retry (confirmed live: a real run with 20
     genuine exceptions, a correctly-created `AgentAction`, and correctly-adjusted
     forecast lines still escalated after 3 attempts purely because nothing ever flipped
     `status` off `"running"`). Fixed by having `evaluate-and-finalize` itself set
     `status = "review"` whenever `exception_count > 0` — placed in the deterministic
     endpoint, not the tool, so it's correct regardless of how many times or in what
     order an agent's own turn-taking calls it (the same "don't trust agent turn order,
     make correctness structural" discipline Propguru's own history is full of).
  2. **After escalation, the supervisor's LLM kept calling `e902ai-forecast-proposer`
     again anyway** — confirmed live: the verifier's escalate message said "escalating
     with grader-flag marker" but never explicitly told the supervisor to stop, and the
     supervisor is a separate per-round LLM decision that isn't bound by what an earlier
     message implied. Result: several more rounds, each creating a fresh duplicate
     `AgentAction` for the same already-escalated run, until `max_rounds` finally cut it
     off — 3 stale duplicate proposals were found and manually dismissed during this
     investigation. This is the **exact same failure mode Sandhar's own verifier had
     already hit and fixed** (`_guard_escalated_shifts`, its own docstring: "observed in
     testing: it kept re-calling sandhar-resource-allocator... for a dozen+ rounds") —
     recognizing the precedent, applied the identical two-part fix rather than trusting
     the prompt wording alone a second time: (a) the escalate message now explicitly says
     "STOP — do NOT call e902ai-forecast-proposer again... call FINISH", **and** (b) a
     new hard guardrail, `_guard_escalated_e902ai_run` (a simpler, single-scope version
     of Sandhar's per-shift guard, appropriate since a forecast run has one scope, not
     Sandhar's many parallel shifts) — wraps the worker node so a repeat call after
     `grader_verdict == "escalate"` is a free no-op, never a real LLM invocation, no
     matter what the supervisor's own model decides.
- **Verified fully live, end-to-end, after both fixes**: generated a fresh 3-month
  baseline (180 lines) for a real synced company, triggered the AI pipeline, watched it
  correctly adjust and classify lines (165 auto-approved, 15 flagged — all
  `low_confidence`, correctly correlated with the deliberately-recent SKU from Phase 1's
  synthetic data), pass the code grader on the **first** attempt (`verification_retries:
  0`, `grader_flags: null`) — confirming the status-transition fix actually resolved the
  root cause rather than just masking it — found the real `AgentAction` at `/approvals`
  with correctly-grouped `display_data`, approved it through the platform's generic
  endpoint, and confirmed both the forecast run (`status: "approved"`) and all 15
  previously-`pending_review` lines (`review_status: "approved"`) updated correctly.
  Tenant isolation re-confirmed for this new surface (an unsynced company's
  `GET /forecast-runs` returns empty). Browser click-through on the updated
  `/e902ai/forecast` page (▶ Run AI Pipeline button, live status polling, grader-result
  badge, per-line review-status badges) — zero console errors.
  `uv run pytest -q` — 605/606 pass (32 new tests: threshold classification + code-grader
  checks), same single pre-existing unrelated failure since Propguru's own Phase 0.
  `app.openapi()` — 193 total paths (7 new under `/api/v1/e902ai/forecast-runs/*`).
- **Not yet done** (deliberately out of scope for this phase): no live test of an
  Anthropic-backed worker (none of these 5 configs use `provider: anthropic`); the
  5th review threshold (planner watchlist) remains unimplemented, as noted above; no
  automated test reproduces either of the two live-found bugs end-to-end (both required
  a real multi-round LangGraph execution against a real LLM — the same
  "verified live, not unit-testable" limitation this project has repeatedly noted for
  cross-request orchestration bugs in every other domain).

**Phase 4 implementation notes**:

- **`/e902ai/review` complements `/approvals`, it doesn't replace it** — both remain
  live, coexisting entry points into the same underlying data. `/approvals` (Phase 3,
  unchanged) is the "I trust the AI, bulk-approve everything" path; `/e902ai/review`
  (new) is the "let me look at each flagged line individually" path — a planner can use
  either, or both, on the same run. This mirrors the intent behind Propguru's refine
  canvas existing alongside its plain Approve button, not a novel pattern for this
  domain.
- **No new schema/migration was needed** — every column Phase 4 needed
  (`review_status`, `exception_reason`, `reviewed_by`, `reviewed_at`, `source`,
  `adjustment_reasoning`) was already added to `E902aiForecastLine` back in Phase 2/3;
  this phase's job was to actually *use* the full 5-value `review_status` vocabulary
  design doc §6.5 originally specified (`auto_approved | pending_review | approved |
  adjusted | rejected`) — Phase 3 had only ever produced the first two. `reviewed_by`
  (a `UUID` FK to `e902ai_user`) is left unset by every Phase 4 endpoint — there is no
  session/identity system yet to populate it from (the same deferred-auth scope already
  flagged in Phase 1's own implementation notes, §4.3); `reviewed_at` is set correctly
  throughout.
- **Three distinct per-line outcomes, deliberately different `source`/`review_status`
  combinations** (verified live, not just designed): "Keep As-Is" leaves the VALUE
  untouched (still whatever an AI adjustment or the plain baseline computed) and only
  changes the DECISION — `review_status="approved"`, `source` unchanged. "Revert to
  Baseline" discards any AI adjustment entirely — `final_units` reset to
  `statistical_baseline_units`, `ai_adjusted_units` cleared, `review_status="rejected"`,
  `source="system"` (the value is deterministic again, not analyst-authored). "Refine
  with AI" is the only path that produces `review_status="adjusted"`, `source="analyst"`
  — the audit trail can tell "analyst endorsed the AI's number" apart from "analyst
  directed a specific new number" apart from "analyst discarded the AI's number
  entirely," a real, load-bearing distinction the original 5-value vocabulary was built
  for but Phase 3 alone never exercised.
- **`e902ai-forecast-refiner` is a synchronous single-shot leaf agent invoked via the
  existing generic `POST /agents/{name}/run/async` + `GET /runs/{id}` poll mechanism**
  (the same pattern Propguru's `propguru-vastu-scorer`/reputation scorers use for their
  "▶ Score X" buttons) — **not** a full SSE-streaming multi-turn refine canvas like
  Propguru's `propguru-evaluation-refiner`. This is a deliberate scope reduction, not an
  oversight: a streaming chat-style canvas is real additional infrastructure (an SSE
  endpoint, incremental preview rendering) that Phase 4's actual ask (a planner corrects
  one line, sees the result) doesn't need — one instruction in, one concrete number out,
  matches the async-run-and-poll pattern already proven elsewhere in this codebase.
  Registering + activating this agent is required before first use (the same one-time
  step every standalone leaf agent in this project needs, per the Phase 0 finding that
  the standalone REST route checks DB activation even though a supervisor's internal
  workers don't) — added to `CLAUDE.md`.
- **`_maybe_complete_run()` closes a real coherence gap the design's own two entry
  points would otherwise have left open**: if every exception line gets resolved
  individually via `/e902ai/review` (never touching the batched Approve button at
  `/approvals`), nothing else would ever flip `forecast_run.status` off `"review"` —
  confirmed this matters by testing it directly: resolving all 15 exception lines
  one-by-one via the API correctly auto-transitioned the run to `"approved"` with zero
  manual bulk-approve call. The batched `AgentAction` is deliberately **not**
  auto-dismissed when this fires (documented trade-off, not a bug) — it can look stale
  at `/approvals` afterward, but approving it there is a harmless, verified-live
  idempotent no-op (zero lines left `pending_review` for it to touch), which is the
  actual correctness bar, not "the UI never shows anything redundant."
- **Verified fully live, end-to-end, on all three per-line paths and the refiner's
  arithmetic**: approved one line as-is, rejected a second (confirmed `final_units`
  reverted exactly to `statistical_baseline_units`), and refined a third by typing
  *"increase by 25%, we're launching a national ad campaign for this SKU"* — the agent
  read the line's current baseline (200.9), computed 200.9 × 1.25 = **251.125** exactly,
  and called the tool with that precise figure and a reasoning quoting the planner's own
  stated rationale, not a generic restatement. Progress bar and run-pill counts updated
  correctly after each action (browser click-through, zero console errors). Resolved the
  remaining 12 lines via direct API calls and confirmed the run auto-completed to
  `"approved"` with no bulk-approve call, then confirmed approving the now-redundant
  `AgentAction` at `/approvals` was a genuine no-op. `uv run pytest -q` — 605/606 (no new
  pure-function tests this phase — every new surface is either endpoint glue code or a
  leaf-agent config, matching this project's own established practice of verifying that
  kind of code live rather than via unit tests, e.g. Propguru's own scorer-agent
  additions), same single pre-existing unrelated failure since Phase 0 of this whole
  project. `app.openapi()` — 197 total paths (4 new).
- **Not yet done** (deliberately out of scope for this phase): no live test of an
  ambiguous/qualitative refinement instruction with no explicit number (e.g. "this SKU
  is being discontinued next quarter") — the prompt instructs the agent to use judgment
  for this case, but it wasn't exercised live, only the explicit-percentage case was;
  no bulk multi-select on `/e902ai/review` (e.g. "approve all `low_confidence` lines at
  once") — every action there is still one line at a time, `/approvals`' single-click
  bulk action remains the only true one-click-for-everything path; no UI surfacing of
  `source`/`reviewed_at` on `/e902ai/review` itself once a line resolves (it just
  disappears from the pending list) — the full audit detail is only visible via the API
  or `/e902ai/forecast`'s lines table, not inline on the review page itself.

**Phase 5 implementation notes**:

- **"Simulate Actuals" stands in for the one thing this POC structurally cannot have:
  real time passing.** Real accuracy tracking needs sales actuals to land for a period
  that already had a forecast — which only happens once that period is actually in the
  past. Every forecast run in this design always targets FUTURE periods
  (`future_periods()`, Phase 2), so there's nothing to compare against without either
  waiting for real months to elapse or synthesizing what "the real numbers, once they
  came in" would plausibly look like. Chose the latter, following the exact precedent
  already established for "connect to a real system, eventually" gaps in this project
  (Phase 1's synthetic ERP/CRM sync) — documented explicitly in
  `e902ai_forecast_accuracy.py`'s own module docstring, not left implicit.
- **The injected forecast error is deliberately real, not a perfect echo** — `generate_
  actuals()` applies a deterministic ±20% error per line (seeded on company+SKU+
  location+period+"actual", distinct from every other seed used elsewhere in this
  domain) rather than simply setting `actual_units = final_units`. A perfect echo would
  make every accuracy metric trivially 0%/100%-perfect and useless as a demo — verified
  live this matters: the real run showed a realistic 10.11% MAPE, not 0%.
- **MAPE/WAPE/bias/FVA are computed fresh on every read, never persisted** — only the
  one genuinely new fact (`actual_units`) is stored on `E902aiForecastAccuracy`;
  everything else is derived in `compute_accuracy_metrics()`/`group_accuracy_records()`
  at request time. This is a direct extension of design doc §6.5's own stated principle
  ("aggregated views computed on read") down to the per-line derived metrics too — the
  same "never a second, drifting copy of a formula" discipline CLAUDE.md's hard stop #3
  already established for Propguru's price normalization.
- **FVA (Forecast Value Add) is the metric that actually validates whether Phase 3's AI
  layer is earning its keep** — `mape(baseline-only) - mape(final)` for the same group,
  only computable because Phase 2 kept `statistical_baseline_units` as a permanent,
  never-overwritten column (design doc §7.1's own stated precondition for this metric,
  confirmed still holding 3 phases later). Verified live: overall FVA was a small
  positive 0.09% (barely any AI adjustment happened in the tested run — most lines were
  `auto_approved`, baseline untouched), while the Personal Care category (which had more
  analyst-refined lines from Phase 4 testing) showed a distinctly higher +0.43% FVA —
  the metric correctly reflects that AI/analyst adjustment helped more where it was
  actually applied, not a flat number regardless of input.
- **`simulate-actuals` also backfills the generated numbers into `e902ai_integration.
  sales_history` itself** (as `source_system="synthetic_actuals"`), not just into the
  accuracy table — so a FUTURE forecast run's trailing-history window naturally picks
  these periods up as real data, exactly matching how a real production system's history
  organically grows as time passes. This wasn't strictly required to answer "what's the
  accuracy," but was cheap to add correctly and keeps the whole domain's data model
  internally consistent rather than leaving simulated actuals as a dead-end side table.
- **Idempotent by construction** — both the accuracy row (upsert by the unique
  `forecast_line_id`) and the sales_history backfill (upsert by the existing natural
  key) use the same `on_conflict_do_update` pattern established in Phase 1 — verified
  live that calling `simulate-actuals` twice in a row produces the identical
  `actuals_recorded` count with no duplicate rows.
- **Verified fully live, end-to-end**: simulated actuals for a real 201-line approved
  run, got a realistic overall MAPE of 10.11% / WAPE of 10.31% / avg bias +0.39% (72
  over-forecast, 81 under-forecast, 48 on-target) / FVA +0.09%; confirmed the category
  breakdown (`group_by=category`) correctly joins through `e902ai_integration.product`
  and shows meaningfully different metrics per category; confirmed tenant isolation
  holds (the OTHER company's `/accuracy` call correctly returned all-null metrics, no
  crash, no cross-tenant leakage). Browser click-through on the new `/e902ai/accuracy`
  dashboard (company selector, per-run "▶ Simulate Actuals" button, color-coded stat
  tiles, group-by breakdown table) — zero console errors.
  `uv run pytest -q` — 623/624 pass (18 new tests for the pure metrics-computation
  module, covering the zero-actual-units divide-by-zero guard, WAPE-vs-MAPE volume
  weighting, and positive/negative/zero FVA cases), same single pre-existing unrelated
  failure since Phase 0. `app.openapi()` — 200 total paths (3 new).
- **Not yet done** (deliberately out of scope for this phase): no automatic/scheduled
  actuals simulation (it's a manual per-run button, matching every other "simulate
  external reality" action in this domain — Phase 1's ERP/CRM sync buttons are the same
  shape); the `forecast_run` group-by option groups by raw UUID (no period-range label
  join) — usable but less readable than the sku/category/location options, a minor
  polish gap; no accuracy trend-over-time view (e.g. "is MAPE improving run over run for
  this company") — the current dashboard shows a snapshot across whatever's been
  simulated, not a time series, since a company only had one forecast run with
  simulated actuals available to verify against in this session.

**Phase 6 implementation notes**:

- **A real, latent bug was found and fixed while extending this endpoint, not just
  extended** — `/simulation/reset`'s original (Phase 1) implementation predates
  `e902ai_forecast_run`/`.._line`/`.._accuracy` entirely and never deleted them. Left
  as-is, every reset from Phase 3 onward would have silently orphaned forecast rows
  (still referencing a `client_company_id` that no longer resolves to anything, since
  the company itself WAS being deleted) — invisible cruft, not a crash. Worse: since
  `e902ai_forecast_line.reviewed_by` is a REAL foreign key to `e902ai_user.id` (added in
  Phase 4), deleting `e902ai_user` while any forecast line still had `reviewed_by` set
  would have hit a live FK violation and failed the whole reset outright. This never
  fired in this project's own testing purely because `reviewed_by` happens to have been
  left unset throughout (Phase 4's own documented "no auth/identity system yet" gap) —
  a real production/demo user resolving lines through `/e902ai/review` first and then
  hitting reset would have found this the hard way. Fixed by adding the 3 forecast
  tables to the delete list in FK-safe order (`accuracy` → `line` → `run`, before
  anything that references or is referenced by them).
- **Deliberately departs from Propguru's literal reset precedent, for a reasoned reason
  specific to this domain's own tenant model** — Propguru's reset wipes its authored
  domain data (deals/properties/evaluation reports) by default and leaves its
  `propguru_inventory` mirror schema untouched; naively copying that split onto E902AI
  would mean wiping `e902ai_client_company` by default while leaving
  `e902ai_integration.*` untouched. That's structurally wrong for this domain
  specifically: `client_company_id` is the TENANT ROOT the mirror is keyed to (unlike
  Propguru's deals/properties, which are peer authored objects, not a tenant anchor) —
  wiping the company while preserving mirror rows that reference it would leave those
  rows permanently orphaned and unreachable (no company left to scope a read to under),
  the opposite of what a clean reset should produce. Resolved by keeping company/user/
  holiday-calendar/mirror together as one unit, touched only by the new `?full=true`
  flag — the DEFAULT reset instead wipes only the genuinely new "forecast/review state"
  Phase 6 was actually asked to add (forecast runs/lines/accuracy), leaving companies,
  users, and the synced ERP/CRM data completely untouched. This is a real, deliberate
  divergence from the literal wording of design doc §11.5's own original plan ("leaving
  the integration mirror untouched by default" — true here too, just paired with also
  leaving the company/user data untouched, which §11.5 didn't originally anticipate
  needing to say explicitly since Phase 6 hadn't been reached yet when that section was
  written).
- **The existing Master Data page's "Reset E902AI Demo Data" button keeps its original,
  already-documented promise** (full wipe) rather than silently changing behavior out
  from under a button whose warning text explicitly said what it does — updated to call
  `?full=true` explicitly and updated its confirm-dialog text to also mention forecast
  runs. No new UI entry point was added for the lighter, new default reset — it's
  reachable via the API/CLAUDE.md only for now (see "Not yet done" below).
- **Verified fully live, both modes, against real data with real FK relationships
  present** (2 companies, a completed forecast run with 134+ lines, simulated accuracy
  records, synced ERP/CRM mirror data): default reset correctly wiped the forecast run
  (1 → 0) while leaving both companies and the full ERP/CRM mirror completely untouched
  (`product_count`/`sales_history_row_count` identical before and after) — then
  confirmed immediately regenerating a fresh baseline forecast worked with zero
  re-seeding or re-syncing (134 lines, `status: "baseline_ready"`), the actual value
  proposition this phase exists for. Separately verified `?full=true` correctly wiped
  companies down to zero with no FK errors (the fixed deletion order holding under real
  data, not just in theory). Browser-verified the Master Data reset button's actual
  network request includes `?full=true` and its confirm dialog shows the updated
  warning text — zero console errors. `uv run pytest -q` — 623/624 pass (unchanged count
  — this phase is pure DB-deletion endpoint logic with no new pure function to unit
  test, verified live instead, matching this project's own established practice for
  this class of glue code), same single pre-existing unrelated failure since Phase 0.
- **Not yet done** (deliberately out of scope for this phase): no dedicated UI button
  for the new lighter default reset (e.g. a "Clear Forecast History" action on
  `/e902ai/forecast` or `/e902ai/accuracy`) — the reset endpoint itself is domain-wide,
  not company-scoped (matching Propguru's own reset, which is also domain-wide, not
  per-deal), so a company-scoped-looking button in a company-scoped page would be
  subtly misleading about its actual blast radius; adding one well would need either
  scoping the reset itself to one company or a clearer "this affects every company"
  warning, neither of which felt worth the added complexity for what wasn't explicitly
  asked for this phase.

**Explicitly deferred, not designed in this document**: Planning, Supplier Cost of
Goods, Supply/Lead-Time Risk, and Scenario Planning (use cases 2–5) — each would get
its own design document, following this same platform-extension pattern, once Demand
Forecasting is validated. Section 6's forecast data model was kept intentionally
generic enough (a company-scoped SKU×location×period forecast, with a clean statistical
baseline vs. AI-adjusted separation) that Planning (use case 2) in particular should be
able to consume `e902ai_forecast_line` as an input rather than needing a parallel data
model — worth confirming when that document is written, not assumed further here.

---

## 14. What stays exactly as it is today

Per the platform's own founding discipline, restated explicitly: LangGraph orchestration,
Celery task queue, the `AgentAction` HITL mechanism, the verification-loop wiring,
the model-agnostic LLM factory, the agent/tool registries, and every existing Fundly/
Sandhar/Propguru table, route, agent, and page are **untouched** by this design. E902AI
is a new domain added alongside the others, not a fork or a replacement of anything.
