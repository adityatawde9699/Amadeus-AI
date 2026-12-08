"""Search hits must carry real, citable URLs (ddgs backends vary)."""

from __future__ import annotations

import sys
import types
from typing import Any

import pytest

from src.infra.search.search_router import SearchRouter, _clean_href


@pytest.mark.parametrize(
    ("href", "expected"),
    [
        ("https://arxiv.org/abs/2405.07437", "https://arxiv.org/abs/2405.07437"),
        ("//example.org/page", "https://example.org/page"),
        (
            "//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.org%2Fa%3Fb%3D1&rut=x",
            "https://example.org/a?b=1",
        ),
        ("/go/v1/AcOZOssPgusoaxhk", ""),
        ("https://go/v1/AdRuAq", ""),
        ("javascript:alert(1)", ""),
        ("", ""),
    ],
)
def test_clean_href(href: str, expected: str) -> None:
    assert _clean_href(href) == expected


async def test_search_drops_uncitable_hits(monkeypatch: pytest.MonkeyPatch) -> None:
    hits = [
        {"title": "Redirect", "body": "opaque", "href": "/go/v1/token"},
        {"title": "Real", "body": "good page", "href": "https://example.org/real"},
    ]

    class FakeDDGS:
        def __enter__(self) -> FakeDDGS:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

        def text(self, *_: Any, **__: Any) -> list[dict[str, str]]:
            return hits

    monkeypatch.setitem(sys.modules, "ddgs", types.SimpleNamespace(DDGS=FakeDDGS))
    router = SearchRouter.__new__(SearchRouter)
    text = await router._ddg_search("q")
    assert "/go/v1" not in text
    assert "1. **Real**" in text and "Source: https://example.org/real" in text
    structured = await router._ddg_results("q", 5)
    assert [r["url"] for r in structured] == ["https://example.org/real"]
