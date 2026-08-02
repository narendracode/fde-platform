"""Unit tests for the enrichment agent's tools (design doc §49/§50).

Covers _extract_page_text (pure HTML->text) and propguru_fetch_page_content's
domain-block + fetch-failure behavior. No network calls — httpx is mocked.
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from fde_agent.agent.tools.propguru.enrichment import (
    _extract_page_text,
    propguru_fetch_page_content,
)


class TestExtractPageText:
    def test_strips_script_and_style(self):
        html = "<html><body><script>evil()</script><style>.x{}</style><p>Hello world</p></body></html>"
        text = _extract_page_text(html)
        assert "evil" not in text
        assert "Hello world" in text

    def test_strips_nav_and_footer(self):
        html = "<html><body><nav>Home | About</nav><p>Real content</p><footer>Copyright 2026</footer></body></html>"
        text = _extract_page_text(html)
        assert "Home" not in text
        assert "Copyright" not in text
        assert "Real content" in text

    def test_collapses_excess_whitespace(self):
        html = "<html><body><p>Line one</p>\n\n\n\n<p>Line two</p></body></html>"
        text = _extract_page_text(html)
        assert "\n\n\n" not in text

    def test_real_faq_shaped_content_preserved(self):
        html = (
            "<html><body>"
            "<h2>FAQs</h2>"
            "<p>What are the total no. of floors?</p>"
            "<p>Each plot consists of Basement + Stilt + 4 Floors + Terrace</p>"
            "</body></html>"
        )
        text = _extract_page_text(html)
        assert "Basement + Stilt + 4 Floors + Terrace" in text


class _FakeResponse:
    def __init__(self, status_code: int, text: str):
        self.status_code = status_code
        self.text = text

    def raise_for_status(self):
        if self.status_code != 200:
            raise Exception(f"HTTP {self.status_code}")


def _fake_client(get_return=None, get_side_effect=None):
    """A MagicMock standing in for `httpx.Client(...)` used as a context
    manager — propguru_fetch_page_content does `with httpx.Client(...) as
    client: resp = client.get(url)` (design doc §50, switched from the
    module-level httpx.get to a Client so http2=True + a full header set
    could be passed)."""
    client_instance = MagicMock()
    if get_side_effect is not None:
        client_instance.get.side_effect = get_side_effect
    else:
        client_instance.get.return_value = get_return
    cm = MagicMock()
    cm.__enter__.return_value = client_instance
    cm.__exit__.return_value = False
    return cm


class TestPropguruFetchPageContent:
    def test_refuses_99acres_url(self):
        result = json.loads(
            propguru_fetch_page_content.func("https://www.99acres.com/some-listing-npxid")
        )
        assert "error" in result
        assert "99acres.com" in result["error"]

    def test_refuses_housing_com_url(self):
        result = json.loads(
            propguru_fetch_page_content.func("https://housing.com/in/buy/some-listing")
        )
        assert "error" in result
        assert "housing.com" in result["error"]

    def test_is_case_insensitive_for_blocked_domains(self):
        result = json.loads(
            propguru_fetch_page_content.func("https://WWW.99ACRES.COM/some-listing")
        )
        assert "error" in result

    def test_fetches_and_extracts_allowed_domain(self):
        html = "<html><body><p>Basement + Stilt + 4 Floors + Terrace</p></body></html>"
        with patch(
            "fde_agent.agent.tools.propguru.enrichment.httpx.Client",
            return_value=_fake_client(get_return=_FakeResponse(200, html)),
        ):
            result = propguru_fetch_page_content.func("https://example.com/some-page")
        assert "Basement + Stilt + 4 Floors + Terrace" in result

    def test_returns_error_json_on_fetch_failure(self):
        with patch(
            "fde_agent.agent.tools.propguru.enrichment.httpx.Client",
            return_value=_fake_client(get_side_effect=Exception("connection refused")),
        ):
            result = json.loads(propguru_fetch_page_content.func("https://example.com/blocked"))
        assert "error" in result

    def test_returns_error_json_on_non_200(self):
        with patch(
            "fde_agent.agent.tools.propguru.enrichment.httpx.Client",
            return_value=_fake_client(get_return=_FakeResponse(403, "")),
        ):
            result = json.loads(propguru_fetch_page_content.func("https://example.com/forbidden"))
        assert "error" in result

    def test_uses_http2_and_full_browser_headers(self):
        html = "<html><body><p>content</p></body></html>"
        with patch(
            "fde_agent.agent.tools.propguru.enrichment.httpx.Client",
            return_value=_fake_client(get_return=_FakeResponse(200, html)),
        ) as mock_client_cls:
            propguru_fetch_page_content.func("https://example.com/some-page")
        _, kwargs = mock_client_cls.call_args
        assert kwargs.get("http2") is True
        assert "Accept-Language" in kwargs.get("headers", {})
        assert "Accept-Encoding" in kwargs.get("headers", {})

    def test_truncates_to_8000_chars(self):
        html = "<html><body><p>" + ("x" * 20000) + "</p></body></html>"
        with patch(
            "fde_agent.agent.tools.propguru.enrichment.httpx.Client",
            return_value=_fake_client(get_return=_FakeResponse(200, html)),
        ):
            result = propguru_fetch_page_content.func("https://example.com/long-page")
        assert len(result) == 8000
