"""Unit tests for the platform-wide web_search tool (design doc §46/§47/§48).

Mocks the ddgs DDGS class / tavily client / settings so these never touch
the network. Verifies DuckDuckGo+Tavily interleaved merging, dedup, and the
final mock fallback.
Run with: uv run pytest tests/test_search_tool.py -v
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

from fde_agent.agent.tools.search import (
    _duckduckgo_results,
    _interleave_dedup,
    _mock_search,
    web_search,
)


def _ddg_module(instance):
    return MagicMock(DDGS=lambda: instance)


class TestDuckDuckGoResults:
    def test_parses_real_shaped_response(self):
        fake = MagicMock()
        fake.text.return_value = [
            {"title": "Example Page", "href": "https://example.com/a", "body": "Some text."},
        ]
        with patch.dict("sys.modules", {"ddgs": _ddg_module(fake)}):
            results = _duckduckgo_results("some query", 5)
        assert results == [
            {"title": "Example Page", "url": "https://example.com/a", "description": "Some text."}
        ]

    def test_empty_results_returns_empty_list(self):
        fake = MagicMock()
        fake.text.return_value = []
        with patch.dict("sys.modules", {"ddgs": _ddg_module(fake)}):
            results = _duckduckgo_results("nothing here", 5)
        assert results == []

    def test_passes_max_results_through(self):
        fake = MagicMock()
        fake.text.return_value = []
        with patch.dict("sys.modules", {"ddgs": _ddg_module(fake)}):
            _duckduckgo_results("query", 3)
        fake.text.assert_called_once_with("query", max_results=3)


class TestInterleaveDedup:
    def test_alternates_and_caps_at_limit(self):
        a = [{"title": "a1", "url": "u1", "description": ""}, {"title": "a2", "url": "u2", "description": ""}]
        b = [{"title": "b1", "url": "u3", "description": ""}, {"title": "b2", "url": "u4", "description": ""}]
        out = _interleave_dedup(a, b, 3)
        assert [r["title"] for r in out] == ["a1", "b1", "a2"]

    def test_drops_duplicate_urls_across_providers(self):
        a = [{"title": "a1", "url": "same-url", "description": ""}]
        b = [{"title": "b1", "url": "same-url", "description": ""}, {"title": "b2", "url": "other", "description": ""}]
        out = _interleave_dedup(a, b, 5)
        urls = [r["url"] for r in out]
        assert urls.count("same-url") == 1
        assert "other" in urls

    def test_handles_empty_second_list(self):
        a = [{"title": "a1", "url": "u1", "description": ""}]
        out = _interleave_dedup(a, [], 5)
        assert out == a

    def test_handles_both_empty(self):
        assert _interleave_dedup([], [], 5) == []


class TestWebSearchSelection:
    """Verifies the merge-when-both-configured / fallback behavior, design doc §48."""

    def test_ddg_only_when_tavily_not_configured(self):
        with (
            patch("fde_agent.agent.tools.search.settings") as mock_settings,
            patch(
                "fde_agent.agent.tools.search._duckduckgo_results",
                return_value=[{"title": "DDG Result", "url": "u1", "description": "x"}],
            ),
            patch("fde_agent.agent.tools.search._tavily_results") as mock_tavily,
        ):
            mock_settings.tavily_api_key = ""
            result = web_search.func("query")
        assert "DDG Result" in result
        mock_tavily.assert_not_called()

    def test_merges_ddg_and_tavily_when_both_configured(self):
        with (
            patch("fde_agent.agent.tools.search.settings") as mock_settings,
            patch(
                "fde_agent.agent.tools.search._duckduckgo_results",
                return_value=[{"title": "DDG Result", "url": "u1", "description": "x"}],
            ),
            patch(
                "fde_agent.agent.tools.search._tavily_results",
                return_value=[{"title": "Tavily Result", "url": "u2", "description": "y"}],
            ),
        ):
            mock_settings.tavily_api_key = "fake-tavily-key"
            result = web_search.func("query")
        assert "DDG Result" in result
        assert "Tavily Result" in result

    def test_tavily_used_when_ddg_fails(self):
        with (
            patch("fde_agent.agent.tools.search.settings") as mock_settings,
            patch(
                "fde_agent.agent.tools.search._duckduckgo_results", side_effect=Exception("boom")
            ),
            patch(
                "fde_agent.agent.tools.search._tavily_results",
                return_value=[{"title": "Tavily Result", "url": "u2", "description": "y"}],
            ),
        ):
            mock_settings.tavily_api_key = "fake-tavily-key"
            result = web_search.func("query")
        assert "Tavily Result" in result

    def test_falls_through_to_mock_when_everything_fails(self):
        with (
            patch("fde_agent.agent.tools.search.settings") as mock_settings,
            patch(
                "fde_agent.agent.tools.search._duckduckgo_results", side_effect=Exception("boom")
            ),
        ):
            mock_settings.tavily_api_key = ""
            result = web_search.func("query")
        assert "Mock search result" in result

    def test_no_results_found_when_both_configured_but_empty(self):
        with (
            patch("fde_agent.agent.tools.search.settings") as mock_settings,
            patch("fde_agent.agent.tools.search._duckduckgo_results", return_value=[]),
            patch("fde_agent.agent.tools.search._tavily_results", return_value=[]),
        ):
            mock_settings.tavily_api_key = "fake-tavily-key"
            result = web_search.func("query")
        assert result == "No results found."

    def test_mock_message_mentions_tavily_key(self):
        msg = _mock_search("q")
        assert "TAVILY_API_KEY" in msg
