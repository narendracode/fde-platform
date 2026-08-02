"""Web search tool — merges DuckDuckGo + Tavily (if configured), else a mock
(design doc §46/§47/§48).

DuckDuckGo (via the `ddgs` package) requires no API key, so it's always
tried — this replaced an earlier Brave Search integration once the user
found Brave now requires a paid plan (Brave was never live-verified in this
environment for that reason). When TAVILY_API_KEY is ALSO configured, its
results are interleaved with DuckDuckGo's rather than only used as a
failover — a live investigation (design doc §48) found DuckDuckGo
"succeeding" with an irrelevant result (e.g. a sibling-project page later
correctly rejected by the enrichment guardrails) looked identical to a
real failure from this function's caller's point of view, so Tavily was
never actually being used even though it was configured and paid for.
Merging gives the caller more source diversity per query without loosening
any downstream accuracy check. Falls through to a mock only if every
configured provider fails.
"""

from langchain_core.tools import tool

from fde_agent.config.settings import settings


def _duckduckgo_results(query: str, max_results: int) -> list[dict]:
    from ddgs import DDGS  # type: ignore[import]

    results = DDGS().text(query, max_results=max_results)
    return [
        {
            "title": r.get("title", "Untitled"),
            "url": r.get("href", ""),
            "description": r.get("body", ""),
        }
        for r in results
    ]


def _tavily_results(query: str, max_results: int) -> list[dict]:
    from tavily import TavilyClient  # type: ignore[import]

    client = TavilyClient(api_key=settings.tavily_api_key)
    response = client.search(query, max_results=max_results)
    return [
        {
            "title": r.get("title", "Untitled"),
            "url": r.get("url", ""),
            "description": r.get("content", ""),
        }
        for r in response.get("results", [])
    ]


def _interleave_dedup(a: list[dict], b: list[dict], limit: int) -> list[dict]:
    """Alternates a/b, dropping duplicate URLs, capped at `limit` total —
    keeps combined-provider responses roughly the same size/token cost as a
    single-provider one instead of doubling it."""
    out: list[dict] = []
    seen_urls: set[str] = set()
    i = j = 0
    while len(out) < limit and (i < len(a) or j < len(b)):
        if i < len(a):
            r = a[i]
            i += 1
            url = r.get("url", "")
            if not url or url not in seen_urls:
                if url:
                    seen_urls.add(url)
                out.append(r)
                if len(out) >= limit:
                    break
        if j < len(b):
            r = b[j]
            j += 1
            url = r.get("url", "")
            if not url or url not in seen_urls:
                if url:
                    seen_urls.add(url)
                out.append(r)
    return out[:limit]


def _format_results(results: list[dict]) -> str:
    if not results:
        return "No results found."
    lines = [f"[{r['title']}]({r['url']})\n{r['description']}" for r in results]
    return "\n\n---\n\n".join(lines)


def _mock_search(query: str) -> str:
    return (
        f"[Mock search result for: '{query}']\n"
        "No search provider is available (DuckDuckGo failed and no TAVILY_API_KEY is configured).\n"
        "For the POC this placeholder confirms the tool is wired correctly."
    )


@tool
def web_search(query: str, max_results: int = 5) -> str:
    """Search the web for up-to-date information.

    Args:
        query: The search query.
        max_results: Maximum number of results to return (default 5).
    """
    ddg_results: list[dict] = []
    ddg_failed = False
    try:
        ddg_results = _duckduckgo_results(query, max_results)
    except Exception:
        ddg_failed = True  # fall through — never surface a DDG-specific error to the agent

    tavily_results: list[dict] = []
    if settings.tavily_api_key:
        try:
            tavily_results = _tavily_results(query, max_results)
        except Exception:
            pass  # DDG results (if any) still stand; a Tavily failure alone never blanks the response

    combined = _interleave_dedup(ddg_results, tavily_results, max_results)
    if combined:
        return _format_results(combined)
    if ddg_failed and not tavily_results and not settings.tavily_api_key:
        return _mock_search(query)
    return "No results found."
