"""Vision-based extraction from unit floor plan / society layout plan
documents (design doc §54).

WHY THIS EXISTS
Customer intelligence (direct feedback, 2026-08-06): 6 enrichment fields are
fundamentally unreliable to find via web search, in most cases simply
unavailable online at all — balcony_facing_id, exit_facing_id,
last_registry_year, registry_maxima, registry_status_id, sunlight_score.
The real, authoritative sources are the unit's own floor plan (balcony
facing, sunlight direction), the society's layout plan (exit facing), and
a registry database (the other 3 — see propguru_registry_records, looked
up directly by inventory.py, no vision call involved for those).

ARCHITECTURE — a single deterministic vision call per document, not an
agent. Same pattern as propguru_grounding.py (§52): temperature=0, direct
OpenAI SDK call (this project's primary LLM provider — unlike grounding,
there is no provider-exclusive capability forcing a different choice here;
GPT-4o's vision input handles this natively), structured JSON output
parsed in pure Python. Consistent with this codebase's repeated "push
extraction determinism out of agent loops" pattern (§34, §36, §50, §52).

A REAL, HONEST LIMITATION, established live against the actual sample
documents (design doc §54.2): a typical UNIT floor plan has no north arrow
of its own — it shows relative room/balcony layout, not absolute compass
direction. Deriving an absolute facing requires combining it with
`orientation_hint` (the unit's known compass orientation, e.g. from a sales
handover document or tower-position convention) — without a hint, this
module honestly returns null rather than guessing. The SOCIETY plan, by
contrast, typically does have a north arrow and marked entry/exit points,
so exit-facing extraction from it doesn't need a hint (though one is still
accepted, to help identify the SPECIFIC tower on a large multi-tower site).

SAFETY — extracted facts flow through the SAME save_inventory_enrichment
guardrail chain as any other source (§42/§43/§45/§49/§51) once handed to
the caller — this module only extracts, never saves, and never claims a
fact it can't ground in the image + provided context.
"""

from __future__ import annotations

import base64
import json
import mimetypes
import re
from typing import Any

from fde_agent.config.settings import settings


class VisionExtractionError(RuntimeError):
    """Raised when document-vision extraction is misconfigured or the model call fails."""


DEFAULT_MODEL = "gpt-4o"


def is_enabled() -> bool:
    return bool(settings.openai_api_key)


def _image_to_data_url(local_path: str) -> str:
    mime = mimetypes.guess_type(local_path)[0] or "image/jpeg"
    with open(local_path, "rb") as f:
        encoded = base64.b64encode(f.read()).decode("ascii")
    return f"data:{mime};base64,{encoded}"


_JSON_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)


def _extract_json_object(text: str) -> dict:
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


def _call_vision_model(prompt: str, image_data_urls: list[str], *, model: str, _client=None) -> str:
    if _client is None:
        if not settings.openai_api_key:
            raise VisionExtractionError("Document vision is not configured — set OPENAI_API_KEY.")
        import openai  # lazy import, same pattern as propguru_verifier's model grader

        _client = openai.OpenAI(api_key=settings.openai_api_key)

    content: list[dict] = [{"type": "text", "text": prompt}]
    for url in image_data_urls:
        content.append({"type": "image_url", "image_url": {"url": url}})

    try:
        response = _client.chat.completions.create(
            model=model,
            max_tokens=700,
            temperature=0,
            messages=[{"role": "user", "content": content}],
        )
    except Exception as exc:  # noqa: BLE001 — surface any transport/model failure
        raise VisionExtractionError(f"Vision model call failed: {exc}") from exc
    return response.choices[0].message.content or ""


_UNIT_FLOOR_PLAN_PROMPT = """You are a real-estate DATA EXTRACTOR analyzing a unit FLOOR PLAN image.

The floor plan shows this unit's room layout, including balcony positions.
IMPORTANT: a typical unit floor plan has NO north arrow or absolute compass
reference of its own — it only shows the RELATIVE arrangement of rooms and
balconies to each other and to the unit's entrance.

Orientation context for this specific unit (may be empty):
{orientation_hint}

Field definitions:
- balcony_facing_id: the compass direction (East/West/North/South/
  North-East/North-West/South-East/South-West) the PRIMARY balcony faces —
  prefer the master bedroom's balcony if there are several, or the largest
  one. This is a compass DIRECTION, not a room name.
- sunlight_score: a short, plain-language description of the natural
  sunlight character this unit gets (e.g. "Good morning sun", "Afternoon
  sun, west-facing", "Bright through midday") — derived from the balcony
  facing direction above, using standard Northern-Hemisphere sun-path
  reasoning (east = morning sun, west = afternoon/evening sun, south =
  most sun through the day, north = least direct sun).

RULES:
- If the orientation context above is empty or does not give you enough
  information to determine an ABSOLUTE compass direction, you MUST NOT
  guess one — set both fields' "value" to null. The floor plan image alone
  (relative layout only, no north arrow) is not sufficient by itself.
- If you DO have enough context, briefly state your reasoning connecting
  the floor plan's relative layout to the orientation context in "notes".
- confidence should be honest — this is inherently a derived/reasoned
  answer, not something read verbatim off a label, so it should rarely
  exceed 0.7-0.8 even when the reasoning is solid.

Return ONLY a JSON object, no markdown fences, no prose:
{{"balcony_facing_id": {{"value": "<direction or null>", "confidence": <0.0-1.0 or null>, "notes": "<brief reasoning>"}},
  "sunlight_score": {{"value": "<description or null>", "confidence": <0.0-1.0 or null>, "notes": "<brief reasoning>"}}}}
"""

_SOCIETY_LAYOUT_PLAN_PROMPT = """You are a real-estate DATA EXTRACTOR analyzing a SOCIETY/SITE LAYOUT PLAN image.

This plan shows the overall site — building/tower blocks, roads, amenities,
and (if present) a north arrow and marked entry/exit gate(s).

Society/project name: {society_name}
Specific tower/building context for this unit (may be empty): {tower_hint}

Field definition:
- exit_facing_id: the compass direction (East/West/North/South/North-East/
  North-West/South-East/South-West) the society's MAIN entry/exit gate
  generally faces, determined from the plan's own north arrow and the
  gate's position relative to it. If a specific tower is identified in the
  tower hint above and the plan lets you determine THAT tower's own
  entrance-facing direction specifically, prefer that over the overall
  site's main gate; otherwise the overall site's main gate direction is an
  acceptable answer — note in "notes" which one you used.

RULES:
- Only answer if the plan actually shows a north arrow (or other clear
  compass reference) AND a marked entry/exit point — if either is missing,
  set "value" to null rather than guessing.
- confidence should be honest.

Return ONLY a JSON object, no markdown fences, no prose:
{{"exit_facing_id": {{"value": "<direction or null>", "confidence": <0.0-1.0 or null>, "notes": "<brief reasoning>"}}}}
"""


def extract_unit_floor_plan_facts(
    image_path: str,
    orientation_hint: str = "",
    *,
    model: str | None = None,
    _client=None,
) -> dict[str, dict[str, Any]]:
    """Analyzes a unit floor plan image (+ optional orientation_hint) and
    returns {"balcony_facing_id": {...}, "sunlight_score": {...}} for
    whichever fields a confident answer was possible for. A field is
    omitted (not included in the returned dict) if the model returned
    null for it."""
    model = model or DEFAULT_MODEL
    prompt = _UNIT_FLOOR_PLAN_PROMPT.format(orientation_hint=orientation_hint or "(none provided)")
    text = _call_vision_model(
        prompt, [_image_to_data_url(image_path)], model=model, _client=_client
    )
    raw = _extract_json_object(text)
    results: dict[str, dict[str, Any]] = {}
    for field in ("balcony_facing_id", "sunlight_score"):
        entry = raw.get(field)
        if not isinstance(entry, dict) or entry.get("value") in (None, "", {}):
            continue
        confidence = entry.get("confidence")
        results[field] = {
            "value": str(entry["value"]),
            "confidence": float(confidence) if isinstance(confidence, (int, float)) else None,
            "notes": entry.get("notes") or None,
        }
    return results


def extract_society_layout_plan_facts(
    image_path: str,
    society_name: str,
    tower_hint: str = "",
    *,
    model: str | None = None,
    _client=None,
) -> dict[str, dict[str, Any]]:
    """Analyzes a society layout plan image and returns
    {"exit_facing_id": {...}} if a confident answer was possible."""
    model = model or DEFAULT_MODEL
    prompt = _SOCIETY_LAYOUT_PLAN_PROMPT.format(
        society_name=society_name or "(unknown)", tower_hint=tower_hint or "(none provided)"
    )
    text = _call_vision_model(
        prompt, [_image_to_data_url(image_path)], model=model, _client=_client
    )
    raw = _extract_json_object(text)
    results: dict[str, dict[str, Any]] = {}
    entry = raw.get("exit_facing_id")
    if isinstance(entry, dict) and entry.get("value") not in (None, "", {}):
        confidence = entry.get("confidence")
        results["exit_facing_id"] = {
            "value": str(entry["value"]),
            "confidence": float(confidence) if isinstance(confidence, (int, float)) else None,
            "notes": entry.get("notes") or None,
        }
    return results
