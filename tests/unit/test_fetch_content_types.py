"""fetch_webpage_content reads public data APIs (JSON, Atom/XML) as text."""

from __future__ import annotations

from src.infra.tools.web_research_tools import _body_to_text


ATOM = """<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><id>http://arxiv.org/abs/2405.07437v2</id><title>Evaluation of RAG</title>
<summary>We survey RAG evaluation.</summary></entry></feed>"""


def test_atom_keeps_ids_titles_and_abstracts() -> None:
    text = _body_to_text(ATOM, "application/atom+xml; charset=utf-8")
    assert text is not None
    for part in ("http://arxiv.org/abs/2405.07437v2", "Evaluation of RAG", "We survey RAG"):
        assert part in text


def test_json_is_compacted() -> None:
    text = _body_to_text(
        '{\n  "data": [ {"title": "A", "url": "https://x.org/p"} ]\n}', "application/json"
    )
    assert text == '{"data":[{"title":"A","url":"https://x.org/p"}]}'


def test_entities_are_not_expanded() -> None:
    bomb = '<!DOCTYPE x [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;">]><x>&b;</x>'
    text = _body_to_text(bomb, "application/xml") or ""
    assert "aaaaaaaaaa" * 4 not in text


def test_binary_types_still_refused() -> None:
    assert _body_to_text("%PDF-1.7", "application/pdf") is None
    assert _body_to_text("x", "image/png") is None
