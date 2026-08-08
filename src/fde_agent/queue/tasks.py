"""Celery tasks for async agent execution."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from celery.utils.log import get_task_logger
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from fde_agent.agent.react_agent import run_agent
from fde_agent.config.loader import load_agent_config
from fde_agent.config.settings import settings
from fde_agent.db.models import (
    AgentRun,
    E902aiForecastRun,
    MemoryChunk,
    MemoryDocument,
    PropguruDeal,
    PropguruInventoryEnrichment,
    PropguruInventoryReference,
)
from fde_agent.queue.celery_app import celery_app

logger = get_task_logger(__name__)

# Celery tasks run synchronously, so we use a sync SQLAlchemy engine
_sync_engine = create_engine(settings.database_url_sync, pool_pre_ping=True)


def _find_known_page_content(
    location_query_prefix: str, society_name: str | None
) -> tuple[str | None, str | None]:
    """Design doc §50 — finds and fetches the property's own exact-match
    listing page ONCE, deterministically, before the per-field loop starts,
    rather than leaving each field's agent call to independently
    (re-)discover and choose whether to trust it. Confirmed live this was
    a real gap: given the identical search results across multiple fields
    of the same property, the model inconsistently picked between the
    exact-match source and a weaker, non-specific one depending on the
    field. Returns (url, page_text) — either may be None if no exact-match
    URL was found, or a matching URL was found but couldn't be fetched
    (bot-blocked, blocked domain, network error) — both are fail-open, the
    per-field agent calls fall back to their own search/fetch either way.
    """
    try:
        # Lazy imports — same pattern as the rest of this module's
        # cross-package lazy imports, avoids a module-load-time circular
        # import between queue/tasks.py and the tools packages.
        from fde_agent.agent.tools.propguru.enrichment import (
            _FETCH_BLOCKED_DOMAINS,
            propguru_fetch_page_content,
        )
        from fde_agent.agent.tools.search import (
            _duckduckgo_results,
            _interleave_dedup,
            _tavily_results,
        )
        from fde_agent.api.routes.propguru.inventory import _find_exact_match_url

        try:
            ddg_results = _duckduckgo_results(location_query_prefix, 10)
        except Exception:
            ddg_results = []
        tavily_results: list = []
        if settings.tavily_api_key:
            try:
                tavily_results = _tavily_results(location_query_prefix, 10)
            except Exception:
                tavily_results = []
        combined = _interleave_dedup(ddg_results, tavily_results, 15)

        url = _find_exact_match_url(society_name, combined, _FETCH_BLOCKED_DOMAINS)
        if not url:
            return None, None

        fetched = propguru_fetch_page_content.func(url)
        if fetched.lstrip().startswith("{"):
            # A JSON {"error": ...} response — fetch failed (bot-blocked,
            # network error). Still return the URL so field context at
            # least carries it, page_content stays None so per-field agent
            # calls know not to expect it.
            return url, None
        return url, fetched
    except Exception:
        logger.exception("known-page-content pre-fetch failed, continuing without it")
        return None, None


def _get_sync_session() -> Session:
    return Session(_sync_engine)


@celery_app.task(
    name="fde_agent.queue.tasks.run_agent_task",
    bind=True,
    max_retries=2,
    default_retry_delay=10,
)
def run_agent_task(
    self,
    run_id: str,
    agent_name: str,
    user_message: str,
    thread_id: str | None = None,
    extra_context: dict | None = None,
) -> dict:
    """Execute an agent run and persist results to the DB.

    Called via .delay() or .apply_async() from the API layer.
    """
    with _get_sync_session() as session:
        run: AgentRun | None = session.get(AgentRun, uuid.UUID(run_id))
        if run is None:
            raise ValueError(f"AgentRun {run_id} not found")

        run.status = "running"
        run.started_at = datetime.now(UTC)
        session.commit()

    try:
        config = load_agent_config(agent_name)
        result = run_agent(
            config=config,
            user_message=user_message,
            thread_id=thread_id,
            extra_context=extra_context,
        )

        with _get_sync_session() as session:
            run = session.get(AgentRun, uuid.UUID(run_id))
            if run:
                run.status = "completed"
                run.output = {
                    "text": result["output"],
                    "tool_calls": result["tool_calls"],
                    "sub_agents": result.get("sub_agents", []),
                }
                run.thread_id = result["thread_id"]
                run.input_tokens = result["input_tokens"]
                run.output_tokens = result["output_tokens"]
                run.cost_usd = result.get("cost_usd", 0.0)
                run.langsmith_run_id = result.get("langsmith_run_id")
                run.langsmith_trace_url = result.get("langsmith_trace_url")
                run.otel_trace_id = result.get("otel_trace_id")
                run.otel_trace_url = result.get("otel_trace_url")
                run.completed_at = datetime.now(UTC)
                session.commit()

        return result

    except Exception as exc:
        logger.exception("Agent run %s failed: %s", run_id, exc)
        is_final_failure = self.request.retries >= self.max_retries
        with _get_sync_session() as session:
            run = session.get(AgentRun, uuid.UUID(run_id))
            if run:
                run.status = "failed"
                run.error = str(exc)
                run.completed_at = datetime.now(UTC)
                # On final failure, unlock the deal so the user can re-trigger evaluation
                if is_final_failure:
                    deal_id_str = (run.input or {}).get("extra_context", {}).get("deal_id")
                    if deal_id_str:
                        deal = session.get(PropguruDeal, uuid.UUID(deal_id_str))
                        if deal and deal.stage == "evaluation_pending":
                            deal.stage = "lead"

                    # E902AI: mark the forecast run failed so it stops
                    # showing as "running" forever and can be re-executed
                    # (design doc §13 Phase 3) — same "unlock on final
                    # failure" pattern as the Propguru deal above.
                    forecast_run_id_str = (
                        (run.input or {}).get("extra_context", {}).get("forecast_run_id")
                    )
                    if forecast_run_id_str:
                        forecast_run = session.get(
                            E902aiForecastRun, uuid.UUID(forecast_run_id_str)
                        )
                        if forecast_run and forecast_run.status == "running":
                            forecast_run.status = "failed"
                            forecast_run.error = str(exc)
                session.commit()
        raise self.retry(exc=exc)


@celery_app.task(
    name="fde_agent.queue.tasks.run_enrichment_fields_task",
    bind=True,
    max_retries=1,
    default_retry_delay=10,
)
def run_enrichment_fields_task(self, run_id: str, inventory_id: str) -> dict:
    """Deterministic per-field enrichment orchestration (design doc §33.6).

    A single propguru-enrichment-scraper agent run used to be asked to
    process all 14 fields itself, via its own multi-turn ReAct planning —
    repeatedly, unpredictably, it batched all its web_search calls before
    any of its saves, despite an explicit prompt instruction not to (root
    cause: the model's own turn-by-turn planning can still choose to search
    everything before saving anything, even with parallel tool calls
    disabled at the API level — see design doc §33 for the full incident).

    This task removes that judgment call from the LLM entirely: it computes
    the ATTEMPT field list itself (reusing the same pure
    _compute_enrichment_todo the agent used to have to trust), then calls
    run_agent() once per field — a fresh, single-field-scoped conversation
    with no other fields in its context to "plan around." Each field's
    result (real or synthetic tool_calls list) is concatenated onto ONE
    parent AgentRun record so GET /api/v1/runs/{run_id} still shows one
    complete picture and the existing UI polling is unchanged.

    A single field's failure never aborts the rest — logged and skipped,
    matching the fail-open discipline used throughout this codebase's BRE/
    geocoding integrations.
    """
    with _get_sync_session() as session:
        run: AgentRun | None = session.get(AgentRun, uuid.UUID(run_id))
        if run is None:
            raise ValueError(f"AgentRun {run_id} not found")
        run.status = "running"
        run.started_at = datetime.now(UTC)
        session.commit()

    try:
        # Lazy import — same established pattern inventory.py already uses in
        # reverse (it lazily imports run_agent_task from this module) to
        # avoid a module-load-time circular import between the two.
        from fde_agent.api.routes.propguru.inventory import (
            ALL_ENRICHMENT_FIELDS,
            ENRICHMENT_FIELD_DESCRIPTIONS,
            _apply_builder_enrichment_fallback,
            _build_location_query_prefix,
            _compute_enrichment_todo,
            _enrichment_out,
            _reference_out,
        )

        config = load_agent_config("propguru-enrichment-scraper")

        with _get_sync_session() as session:
            ref = session.execute(
                select(PropguruInventoryReference).where(
                    PropguruInventoryReference.inventory_id == inventory_id
                )
            ).scalar_one_or_none()
            if ref is None:
                raise ValueError(f"Inventory '{inventory_id}' not found in the synced mirror")
            enrichment_rows = (
                session.execute(
                    select(PropguruInventoryEnrichment).where(
                        PropguruInventoryEnrichment.inventory_id == inventory_id
                    )
                )
                .scalars()
                .all()
            )
            detail = _reference_out(ref)
            detail["enrichment"] = {e.field_name: _enrichment_out(e) for e in enrichment_rows}
            # Design doc §51 — a per-field list of source URLs an analyst has
            # already explicitly REJECTED, so the agent doesn't waste a
            # search+guardrail cycle re-proposing the identical source (the
            # save endpoint would silently re-reject it anyway, but avoiding
            # the wasted call is worth doing here since the data's already
            # in hand).
            rejected_urls_by_field = {
                e.field_name: e.rejected_source_urls
                for e in enrichment_rows
                if e.rejected_source_urls
            }
            _apply_builder_enrichment_fallback(
                detail, detail["enrichment"].get("builder", {}).get("value")
            )
            todo = _compute_enrichment_todo(detail)
            # Design doc §36 — built ONCE, deterministically, in Python rather
            # than left for the agent to recombine society_name/micro_market_name/
            # locality_name/city_name into a query prefix itself on every
            # invocation. Live evidence: two back-to-back runs for the same
            # inventory produced different query strings for the same field
            # ("...Greater Noida toilet details" vs "...Greater Noida West
            # toilet details" — the model dropped "West" from locality_name
            # on one run but not the other), and that wording difference
            # alone was enough to change Tavily's results from nothing useful
            # to a real answer. A single field-scoped agent call has no other
            # fields to vary against, but free-text recomposition of the same
            # inputs is still a second source of run-to-run variance — this
            # removes it by handing over one exact, ready-to-use string.
            # Word-deduplicated (design doc §44) — two of these four fields
            # can describe genuinely overlapping ground (e.g. a locality
            # name that repeats the micro-market name), which otherwise
            # produces a redundant, search-quality-degrading query.
            location_query_prefix = _build_location_query_prefix(
                ref.society_name, ref.micro_market_name, ref.locality_name, ref.city_name
            )
            base_field_context = {
                "location_query_prefix": location_query_prefix,
                "society_name": ref.society_name or "",
                "micro_market_name": ref.micro_market_name or "",
                "locality_name": ref.locality_name or "",
                "city_name": ref.city_name or "",
                "acres_99_listing_url": ref.acres_99_listing_url or "",
            }

        attempt_fields = [f for f in ALL_ENRICHMENT_FIELDS if todo.get(f) == "ATTEMPT"]

        combined_tool_calls: list = []

        # Design doc §54 — document/registry pre-pass, tried FIRST, before
        # even grounding/web-search, per direct customer intelligence: 6
        # specific fields (balcony_facing_id, exit_facing_id, sunlight_score,
        # registry_status_id, registry_maxima, last_registry_year) are
        # fundamentally unreliable to find via web search — "in most cases we
        # can't even get it." The real, authoritative sources are the unit's
        # own floor plan document, the society's layout plan document, and a
        # registry database, all populated at sync time (see
        # propguru_synthetic_documents.py) from a one-time-generated manifest
        # standing in for what would be real uploaded documents/a real
        # registry feed in production. A field this pre-pass doesn't own
        # (returns nothing for) falls straight through to grounding/web
        # search below exactly as if this block didn't exist — this is a
        # narrow, additive pre-pass, not a replacement for the existing
        # pipeline. Every result is fed through the EXACT SAME
        # propguru_save_inventory_enrichment guardrail chain any other source
        # uses (see the new _SOCIETY_MATCH_EXEMPT_SOURCE_TYPES exemption in
        # inventory.py — these 3 source_types are correct by construction via
        # a direct DB lookup, not a search result, so the society-match text
        # guardrail rightly no-ops for them).
        if attempt_fields:
            try:
                from fde_agent.agent.propguru_document_enrichment import (
                    resolve_document_and_registry_fields,
                )
                from fde_agent.agent.tools.propguru.enrichment import (
                    propguru_save_inventory_enrichment,
                )

                with _get_sync_session() as doc_session:
                    doc_results = resolve_document_and_registry_fields(
                        doc_session, inventory_id, ref.society_name, attempt_fields
                    )
                for field, result in doc_results.items():
                    combined_tool_calls.append(
                        {
                            "name": "propguru_resolve_document_or_registry_field",
                            "args": {
                                "inventory_id": inventory_id,
                                "field_name": field,
                                "source_type": result["source_type"],
                                "found": result["found"],
                            },
                        }
                    )
                    save_response = propguru_save_inventory_enrichment.func(
                        inventory_id=inventory_id,
                        field_name=field,
                        value=result.get("value"),
                        confidence=result.get("confidence"),
                        source_url=result.get("source_url") or "",
                        source_title=result.get("source_title") or "",
                        source_excerpt=result.get("notes") or "",
                        source_type=result["source_type"],
                        found=result["found"],
                    )
                    combined_tool_calls.append(
                        {
                            "name": "propguru_save_inventory_enrichment",
                            "args": {
                                "inventory_id": inventory_id,
                                "field_name": field,
                                "found": result["found"],
                                "source_type": result["source_type"],
                                "_via": "document_registry_prepass",
                                "_result": save_response,
                            },
                        }
                    )
            except Exception:
                logger.exception(
                    "Document/registry pre-pass failed for %s, continuing with "
                    "grounding/web-search fallback",
                    inventory_id,
                )

            # Re-derive the ATTEMPT list — anything this pre-pass just
            # resolved (found=true or a conclusive found=false) is no longer
            # ATTEMPT; anything it doesn't own (no document/registry row for
            # this inventory) falls through to grounding/web-search below,
            # unchanged.
            with _get_sync_session() as session:
                enrichment_rows = (
                    session.execute(
                        select(PropguruInventoryEnrichment).where(
                            PropguruInventoryEnrichment.inventory_id == inventory_id
                        )
                    )
                    .scalars()
                    .all()
                )
                detail["enrichment"] = {e.field_name: _enrichment_out(e) for e in enrichment_rows}
                _apply_builder_enrichment_fallback(
                    detail, detail["enrichment"].get("builder", {}).get("value")
                )
                todo = _compute_enrichment_todo(detail)
            attempt_fields = [f for f in ALL_ENRICHMENT_FIELDS if todo.get(f) == "ATTEMPT"]

        # Design doc §52 — Gemini + Google Search grounding pre-pass, tried
        # NEXT (after the §54 document/registry pre-pass above; fail-open:
        # any failure here is logged and swallowed, falling straight through
        # to the existing per-field OpenAI-agent loop below exactly as if
        # this block didn't exist). User-confirmed this finds real facts for
        # this domain (Indian real-estate listings) that the DuckDuckGo/
        # Tavily search-agent path (§46-§50) was missing. One grounded call
        # covers every remaining ATTEMPT field at once (they're all facts
        # about the same property) rather than one call per field. Every
        # result is fed through the propguru_save_inventory_enrichment tool —
        # the EXACT SAME code path an agent-sourced save uses — so every
        # guardrail (§42/§43/§45/§49) and the §51 pending-review queue apply
        # completely unchanged; nothing here bypasses them.
        #
        # combined_tool_calls is declared above, before the §54 pre-pass, so
        # every source's calls land in the SAME AgentRun.output.tool_calls
        # list the per-field agent loop appends to below — a direct
        # google-genai SDK call isn't a LangChain tool call, so without this
        # it would be invisible to GET /api/v1/runs/{run_id}, breaking this
        # project's own "always check real tool_calls, never trust
        # narration" discipline for the pieces of this pipeline that aren't
        # agent-framework tool calls.
        if attempt_fields:
            try:
                from fde_agent.agent.propguru_grounding import (
                    discover_enrichment_facts,
                )
                from fde_agent.agent.propguru_grounding import (
                    is_enabled as grounding_is_enabled,
                )
                from fde_agent.agent.tools.propguru.enrichment import (
                    propguru_save_inventory_enrichment,
                )

                if grounding_is_enabled():
                    subject = {
                        "society_name": base_field_context["society_name"],
                        "micro_market_name": base_field_context["micro_market_name"],
                        "locality_name": base_field_context["locality_name"],
                        "city_name": base_field_context["city_name"],
                    }
                    combined_tool_calls.append(
                        {
                            "name": "propguru_google_grounding_search",
                            "args": {"subject": subject, "field_names": list(attempt_fields)},
                        }
                    )
                    grounded = discover_enrichment_facts(
                        subject, attempt_fields, ENRICHMENT_FIELD_DESCRIPTIONS
                    )
                    for field, result in grounded.items():
                        save_response = propguru_save_inventory_enrichment.func(
                            inventory_id=inventory_id,
                            field_name=field,
                            value=result["value"],
                            confidence=result["confidence"],
                            source_url=result["source_url"] or "",
                            source_title=result["source_title"] or "",
                            source_excerpt=result["source_excerpt"] or "",
                            source_type=result["source_type"],
                            found=True,
                        )
                        combined_tool_calls.append(
                            {
                                "name": "propguru_save_inventory_enrichment",
                                "args": {
                                    "inventory_id": inventory_id,
                                    "field_name": field,
                                    "value": result["value"],
                                    "confidence": result["confidence"],
                                    "source_url": result["source_url"],
                                    "source_title": result["source_title"],
                                    "source_type": result["source_type"],
                                    "found": True,
                                    "_via": "google_grounding",
                                    "_result": save_response,
                                },
                            }
                        )
            except Exception:
                logger.exception(
                    "Grounding pre-pass failed for %s, continuing with the normal "
                    "search-agent enrichment path",
                    inventory_id,
                )

            # Re-derive the ATTEMPT list — anything grounding just resolved
            # (found=true) or queued for pending review (§51) is no longer
            # ATTEMPT; anything it missed (or if grounding isn't configured
            # at all) falls through to the per-field agent loop below,
            # unchanged.
            with _get_sync_session() as session:
                enrichment_rows = (
                    session.execute(
                        select(PropguruInventoryEnrichment).where(
                            PropguruInventoryEnrichment.inventory_id == inventory_id
                        )
                    )
                    .scalars()
                    .all()
                )
                detail["enrichment"] = {e.field_name: _enrichment_out(e) for e in enrichment_rows}
                _apply_builder_enrichment_fallback(
                    detail, detail["enrichment"].get("builder", {}).get("value")
                )
                todo = _compute_enrichment_todo(detail)
            attempt_fields = [f for f in ALL_ENRICHMENT_FIELDS if todo.get(f) == "ATTEMPT"]

        # Design doc §50 — found and fetched ONCE here (a network call,
        # skipped entirely if grounding above already resolved every field),
        # then handed to every remaining per-field agent call below as
        # read-only context — see _find_known_page_content's own docstring
        # for why this moved out of per-field LLM judgment entirely.
        if attempt_fields:
            known_page_url, known_page_content = _find_known_page_content(
                location_query_prefix, base_field_context["society_name"]
            )
            base_field_context["known_page_url"] = known_page_url or ""
            base_field_context["known_page_content"] = known_page_content or ""
        else:
            base_field_context["known_page_url"] = ""
            base_field_context["known_page_content"] = ""

        summary_lines: list[str] = []
        total_input_tokens = 0
        total_output_tokens = 0
        total_cost = 0.0

        for field in attempt_fields:
            field_context = {
                "inventory_id": inventory_id,
                "field_name": field,
                # Design doc §37 — explicit, disambiguating definition of what
                # this field means and what unit/format it should be in.
                # Without this, the agent has to guess purely from the bare
                # field_name string — confirmed live that it once saved a
                # SQFT value into acre_99_listing_range (a PRICE field) as a
                # result of exactly that ambiguity.
                "field_description": ENRICHMENT_FIELD_DESCRIPTIONS.get(field, ""),
                "rejected_source_urls": ", ".join(rejected_urls_by_field.get(field, [])),
                **base_field_context,
            }
            try:
                result = run_agent(
                    config=config,
                    user_message=f"Enrich the '{field}' field for this inventory record.",
                    extra_context=field_context,
                )
                combined_tool_calls.extend(result.get("tool_calls", []))
                total_input_tokens += result.get("input_tokens", 0) or 0
                total_output_tokens += result.get("output_tokens", 0) or 0
                total_cost += result.get("cost_usd", 0.0) or 0.0
                saved = any(
                    tc.get("name") == "propguru_save_inventory_enrichment"
                    for tc in result.get("tool_calls", [])
                )
                summary_lines.append(
                    f"- {field}: {'attempted, see save call above' if saved else 'ERROR — agent never called the save tool'}"
                )
            except Exception as field_exc:
                logger.exception(
                    "Enrichment field '%s' failed for inventory %s: %s",
                    field,
                    inventory_id,
                    field_exc,
                )
                summary_lines.append(f"- {field}: ERROR — {field_exc}")

        skipped_fields = [f for f in ALL_ENRICHMENT_FIELDS if todo.get(f, "").startswith("SKIP")]

        output_text = (
            f"Deterministic per-field enrichment (design doc §33.6): "
            f"{len(attempt_fields)} field(s) attempted, {len(skipped_fields)} already known and skipped.\n\n"
            + "\n".join(summary_lines)
        )

        with _get_sync_session() as session:
            run = session.get(AgentRun, uuid.UUID(run_id))
            if run:
                run.status = "completed"
                run.output = {
                    "text": output_text,
                    "tool_calls": combined_tool_calls,
                    "sub_agents": [],
                }
                run.input_tokens = total_input_tokens
                run.output_tokens = total_output_tokens
                run.cost_usd = total_cost
                run.completed_at = datetime.now(UTC)
                session.commit()

        return {
            "output": output_text,
            "tool_calls": combined_tool_calls,
            "attempted_fields": attempt_fields,
            "skipped_fields": skipped_fields,
        }

    except Exception as exc:
        logger.exception("Enrichment orchestration %s failed: %s", run_id, exc)
        is_final_failure = self.request.retries >= self.max_retries
        with _get_sync_session() as session:
            run = session.get(AgentRun, uuid.UUID(run_id))
            if run:
                run.status = "failed"
                run.error = str(exc)
                if is_final_failure:
                    run.completed_at = datetime.now(UTC)
                session.commit()
        if is_final_failure:
            raise
        raise self.retry(exc=exc)


@celery_app.task(
    name="fde_agent.queue.tasks.embed_document_task",
    bind=True,
    max_retries=2,
    default_retry_delay=30,
)
def embed_document_task(
    self,
    document_id: str,
    store_id: str,
    chunk_size: int = 512,
    chunk_overlap: int = 64,
    embedding_model: str = "text-embedding-3-small",
) -> dict:
    """Chunk and embed an approved memory document, writing vectors to memory_chunks."""
    with _get_sync_session() as session:
        doc: MemoryDocument | None = session.get(MemoryDocument, uuid.UUID(document_id))
        if doc is None:
            raise ValueError(f"MemoryDocument {document_id} not found")
        if not doc.raw_content:
            return {"status": "skipped", "reason": "no content"}

        # Delete existing chunks (re-indexing support)
        session.query(MemoryChunk).filter(MemoryChunk.document_id == doc.id).delete()
        session.commit()

        # Chunk text (~4 chars per token)
        char_size = chunk_size * 4
        char_overlap = chunk_overlap * 4
        text = doc.raw_content
        raw_chunks: list[str] = []
        start = 0
        while start < len(text):
            end = min(start + char_size, len(text))
            chunk = text[start:end].strip()
            if chunk:
                raw_chunks.append(chunk)
            if end == len(text):
                break
            start = end - char_overlap

        if not raw_chunks:
            return {"status": "skipped", "reason": "no chunks produced"}

        # Embed all chunks in one API call (batch)
        try:
            from openai import OpenAI

            oai = OpenAI()
            emb_resp = oai.embeddings.create(
                model=embedding_model,
                input=raw_chunks,
            )
            embeddings = [item.embedding for item in sorted(emb_resp.data, key=lambda x: x.index)]
        except Exception as exc:
            logger.exception("Embedding API failed for document %s: %s", document_id, exc)
            raise self.retry(exc=exc)

        # Insert chunks with embeddings
        for idx, (chunk_text, embedding) in enumerate(zip(raw_chunks, embeddings)):
            chunk = MemoryChunk(
                document_id=doc.id,
                store_id=uuid.UUID(store_id),
                chunk_index=idx,
                content=chunk_text,
                token_count=len(chunk_text) // 4,
                embedding=embedding,
            )
            session.add(chunk)
        session.commit()

        logger.info(
            "Embedded document %s: %d chunks written to store %s",
            document_id,
            len(raw_chunks),
            store_id,
        )
        return {"status": "completed", "chunks_written": len(raw_chunks)}
