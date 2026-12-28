from __future__ import annotations

import re
from html import unescape

import pytest

from evaluation.demo import FLASK, _digest, _python, capture, render
from tests.examples import ARCHIVES


def test_source_formatting_is_passive_and_preserves_every_character():
    line = """   if value: return '<img src=x>'   # </code><script>alert("run")</script>"""
    result = _python(line)
    assert "<img" not in result and "<script" not in result
    assert unescape(re.sub(r"</?span[^>]*>", "", result)) == line


@pytest.mark.examples
def test_offline_demo_has_real_citations_no_session_ids_and_a_pinned_license():
    if not (ARCHIVES / f"{FLASK.sha}.tar.gz").exists():
        pytest.skip("Optional pinned Flask archive is not present")
    data = capture(ARCHIVES)
    page = render(data)
    assert "Copyright 2010 Pallets" in page and "BSD-3-Clause" in page
    assert data.snapshot.snapshot_id not in page
    assert all(row.id not in page for row in data.primary.evidence)
    assert "csrf_token" not in page and "cookie" not in page.lower()
    assert data.next_answer.status == "insufficient_evidence"
    assert "HTTP-метод" in page and "OPTIONS" in page
    assert len(data.excerpts) >= 6 and "L913-920" in data.excerpts
    for key, row in data.excerpts.items():
        assert f'href="#{key}"' in page and page.count(f'id="{key}"') == 1
        assert FLASK.sha in row.url and row.url in page
    assert 'data-start="916" data-end="917"' in page
    for tag in ("script", "style"):
        (text,) = re.findall(f"<{tag}>(.*?)</{tag}>", page, flags=re.DOTALL)
        assert _digest(text) in page
    data.primary.evidence[0].sha = FLASK.base_sha
    with pytest.raises(ValueError, match="Unexpected source"):
        render(data)
