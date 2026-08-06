"""Google Search grounding via Gemini — Propguru inventory enrichment
(design doc §52).

WHY THIS EXISTS
The existing enrichment path (propguru-enrichment-scraper, a ReAct agent on
GPT-4o calling web_search + propguru_fetch_page_content) works but is
several LLM/tool round-trips per field and can miss facts a plain search
snippet truncates past (§49/§50). Gemini's Search-grounding tool lets the
model search Google and READ the indexed pages itself, inside one API
call — user-confirmed (comparing directly against a reference script using
the same mechanism) that this finds real facts the DuckDuckGo/Tavily path
was missing for this exact domain (Indian real-estate listings).

ARCHITECTURE — a single deterministic extraction call, not an agent
Deliberately NOT wired in as a `type: react` LangChain agent — Gemini's
grounding tool is a Gemini-exclusive capability with no portable LangChain
abstraction as reliable as calling the `google-genai` SDK directly (this
mirrors the reference script this was adapted from, which bypasses any
agent framework for the same reason). `temperature=0`, one call per
inventory (not per field — all ATTEMPT fields requested together, since
they're all facts about the SAME property), structured JSON output parsed
in pure Python. Consistent with this codebase's own repeated pattern of
moving anything expressible deterministically out of open-ended agent
loops (§34, §36, §50).

SAFETY — the guardrails already built for the search-agent path apply here
UNCHANGED. This module returns the exact {value, confidence, source_url,
source_title, source_excerpt} shape save_inventory_enrichment already
expects — the caller (queue/tasks.py) feeds every result through the SAME
POST /inventory/{id}/enrichment endpoint, so §42's domain check, §43/§45/
§49's society-match check (including roman-numeral matching), and §51's
pending-review queue all apply exactly as they do for agent-sourced facts.
This module NEVER writes to the database directly and never bypasses
those checks.

FAIL-OPEN — this is a first-pass ADDITION, not a replacement. If
GOOGLE_API_KEY is unset, the SDK is missing, or the call errors, the caller
falls straight through to the existing OpenAI-agent search path — the
platform's already-established graceful-degradation pattern (Mappls-
before-Overpass, Brave/DuckDuckGo-then-Tavily).

CONFIG
  * ``GOOGLE_API_KEY`` — the Gemini key. Absent -> is_enabled() False.
  * ``GROUNDING_MODEL`` — optional model override (default a current Gemini).
  * ``GROUNDING`` — set to "off"/"0"/"false"/"no" to force-disable even when
    a key is present.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

from fde_agent.config.settings import settings


class GroundingError(RuntimeError):
    """Raised when grounded enrichment is misconfigured or the model call fails."""


# A current, widely-available Gemini model that supports the Search tool.
DEFAULT_MODEL = "gemini-2.5-flash"


def is_enabled() -> bool:
    """True when a Gemini key is configured and grounding isn't force-disabled."""
    import os

    if (os.getenv("GROUNDING") or "").strip().lower() in ("off", "0", "false", "no"):
        return False
    return bool(settings.google_api_key)


# ---------------------------------------------------------------------------
# Prompt — extraction ONLY, one call covers every requested field at once
# (they're all facts about the same property, so one grounded call is both
# cheaper and faster than N field-scoped ones).
# ---------------------------------------------------------------------------

_PROMPT_TEMPLATE = """You are a real-estate DATA EXTRACTOR. Use Google Search to find \
information about ONE SPECIFIC property and extract ONLY facts explicitly \
stated on real, specific web pages you can cite. Do NOT guess, estimate, or \
infer a value that isn't explicitly stated somewhere you found and can quote.

Subject property:
  Society/Project: {society}
  Micro-market: {micro_market}
  Locality: {locality}
  City: {city}

CRITICAL — society/project name matching:
Real Indian residential developments often have several sibling projects or \
phases under the SAME shared brand name (e.g. a project named "X Amoda 2" \
has sibling projects like "X Avik" or a same-named project in a different \
sector). A page that only mentions the shared brand WITHOUT the full \
distinguishing name above ("{society}") is NOT an acceptable source for a \
fact about THIS specific property — treat that field as not found rather \
than using a same-brand-but-different-project source. A roman-numeral \
phase in a source (e.g. "Amoda II") is equivalent to an arabic digit in the \
subject name above (e.g. "Amoda 2") — treat these as the same, not a mismatch.

For EACH of the following fields, search and find its explicit value if a \
specific, citable page states it. Field definitions:
{field_block}

Return ONLY a JSON object (no markdown code fences, no prose before or \
after) with EXACTLY one key per field name listed above. For a field you \
found, its value must be an object with these exact keys:
  "value": the fact as plain text, matching the field's expected format \
(a count, a compass direction, a price range, an area, etc — see the field \
definition above for the exact expected type)
  "confidence": a number 0.0-1.0, honest — a specific number from a clear, \
matching source might be 0.6-0.9; a vague or indirect source should be lower
  "source_url": the exact URL of the page you read this fact on
  "source_title": the exact page title as shown in Google's search results
  "source_excerpt": a literal, VERBATIM quote (not a paraphrase, not your \
own summary) of the sentence(s) that state this fact — and if the URL/title \
alone don't already name "{society}" specifically, this excerpt should also \
include the nearby text that confirms the page is genuinely about this \
specific property, not just the shared brand

For a field you could not find a specific, citable answer for, set its \
value to the JSON literal null (not an empty object, not a guess, not an \
empty string).

Example shape for two fields (illustrative structure only — do not copy \
these example values):
{{"total_floor": {{"value": "4", "confidence": 0.85, \
"source_url": "https://example.com/listing", \
"source_title": "Example Society Listing Page", \
"source_excerpt": "The building has a basement, stilt, and 4 floors above."}}, \
"unit_size_id": null}}
"""


def _build_field_block(field_names: list[str], field_descriptions: dict[str, str]) -> str:
    lines = []
    for f in field_names:
        desc = field_descriptions.get(f, "")
        lines.append(f"  - {f}: {desc}" if desc else f"  - {f}")
    return "\n".join(lines)


def _build_prompt(
    subject: dict[str, Any], field_names: list[str], field_descriptions: dict[str, str]
) -> str:
    return _PROMPT_TEMPLATE.format(
        society=subject.get("society_name") or "",
        micro_market=subject.get("micro_market_name") or "",
        locality=subject.get("locality_name") or "",
        city=subject.get("city_name") or "",
        field_block=_build_field_block(field_names, field_descriptions),
    )


# ---------------------------------------------------------------------------
# Model call (real Gemini) — isolated behind a seam so parsing is testable
# without a network call, same discipline as the reference script this was
# adapted from.
# ---------------------------------------------------------------------------


def _default_generate(prompt: str, *, model: str, timeout: int) -> str:
    key = settings.google_api_key
    if not key:
        raise GroundingError("Grounding is not configured — set GOOGLE_API_KEY.")
    try:
        from google import genai
        from google.genai import types
    except Exception as exc:  # noqa: BLE001 — SDK missing/broken
        raise GroundingError(f"google-genai SDK unavailable: {exc}") from exc

    # Timeout unit is MILLISECONDS. Without this the call rides the SDK's
    # own default deadline; a slow grounding call (live search + reading
    # several pages) can then fail with a deadline error before returning.
    client = genai.Client(
        api_key=key,
        http_options=types.HttpOptions(timeout=timeout * 1000),
    )
    config = types.GenerateContentConfig(
        tools=[types.Tool(google_search=types.GoogleSearch())],
        temperature=0,
    )
    last_err: Exception | None = None
    for _ in range(3):
        try:
            response = client.models.generate_content(
                model=model,
                contents=prompt,
                config=config,
            )
            return response.text or ""
        except Exception as exc:  # noqa: BLE001 — surface any transport/model failure
            last_err = exc
    raise GroundingError(f"Gemini grounding call failed: {last_err}") from last_err


# ---------------------------------------------------------------------------
# Parsing — model text -> per-field fact dicts, tolerant of markdown fences.
# ---------------------------------------------------------------------------

_JSON_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)


def _extract_json_object(text: str) -> dict:
    """Pull the JSON object out of the model text, tolerating ``` fences /
    prose. Grounded responses sometimes wrap the JSON in markdown or add a
    sentence before/after it. Anything unparseable yields {} — a bad
    extraction must never crash the pipeline, it just contributes nothing."""
    if not text:
        return {}
    stripped = text.strip()
    try:
        data = json.loads(stripped)
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        pass
    m = _JSON_OBJECT_RE.search(stripped)
    if not m:
        return {}
    try:
        data = json.loads(m.group(0))
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _fact_to_result(raw: Any) -> dict | None:
    """Pure — normalizes one field's raw grounded fact into the exact shape
    save_inventory_enrichment's guardrails already expect (value/confidence/
    source_url/source_title/source_excerpt/source_type/found). Returns None
    for a null/empty/malformed fact — nothing to save, the caller simply
    leaves that field for the existing search-agent fallback to attempt."""
    if not isinstance(raw, dict):
        return None
    value = raw.get("value")
    if value in (None, "", {}):
        return None
    confidence = raw.get("confidence")
    if not isinstance(confidence, (int, float)):
        confidence = None
    return {
        "value": str(value),
        "confidence": float(confidence) if confidence is not None else None,
        "source_url": raw.get("source_url") or None,
        "source_title": raw.get("source_title") or None,
        "source_excerpt": raw.get("source_excerpt") or None,
        "source_type": "google_grounding",
        "found": True,
    }


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def _noop_progress(stage: str, detail: str = "") -> None:
    pass


def discover_enrichment_facts(
    subject: dict[str, Any],
    field_names: list[str],
    field_descriptions: dict[str, str],
    *,
    model: str | None = None,
    timeout: int = 90,
    _generate: Callable[..., str] | None = None,
    progress: Callable[..., None] | None = None,
) -> dict[str, dict]:
    """Acquire enrichment facts for `subject` via Gemini + Google Search
    grounding, in ONE call covering every field in `field_names`.

    Returns {field_name: result} for only the fields a citable answer was
    found for — result is shaped exactly like what
    propguru_save_inventory_enrichment's tool/endpoint already accepts, so
    the caller can feed it straight through unchanged.

    Args:
        subject: dict with society_name/micro_market_name/locality_name/
            city_name (matches PropguruInventoryReference's resolved
            fields).
        field_names: the enrichment field names to ask about this call.
        field_descriptions: field_name -> human description (reuses
            ENRICHMENT_FIELD_DESCRIPTIONS from inventory.py).
        model: Gemini model id; defaults to GROUNDING_MODEL env or
            DEFAULT_MODEL.
        timeout: per-call timeout (seconds).
        _generate: test seam — a callable (prompt, *, model, timeout) -> str
            returning the model's raw text. Defaults to the real Gemini call.
        progress: optional callback (stage, detail) -> None.

    Raises:
        GroundingError: if unconfigured, or the model call fails after
            retries. Callers should catch this and fall through to the
            existing search path (fail-open) rather than letting it abort
            the whole enrichment run.
    """
    import os

    emit = progress or _noop_progress
    if not subject.get("society_name"):
        raise GroundingError("Subject has no society_name — cannot build a grounding query.")
    if not field_names:
        return {}

    model = model or os.getenv("GROUNDING_MODEL") or DEFAULT_MODEL
    generate = _generate or _default_generate

    emit("prompt", f"society={subject.get('society_name')!r} fields={field_names}")
    prompt = _build_prompt(subject, field_names, field_descriptions)

    emit("model_call", f"model={model} timeout={timeout}s — searching Google + reading pages…")
    text = generate(prompt, model=model, timeout=timeout)
    emit("model_done", f"received {len(text)} chars of model text")

    raw = _extract_json_object(text)
    emit("parsed", f"extracted {len(raw)} raw JSON key(s) from the response")

    results: dict[str, dict] = {}
    for field in field_names:
        result = _fact_to_result(raw.get(field))
        if result is None:
            emit("fact_dropped", f"{field}: not found / unparseable")
            continue
        emit(
            "fact_kept",
            f"{field}: {result['value']!r} (confidence={result['confidence']}) "
            f"{result['source_url']}",
        )
        results[field] = result
    emit("done", f"{len(results)} usable fact(s) from {len(field_names)} requested field(s)")
    return results
