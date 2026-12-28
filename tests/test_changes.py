from __future__ import annotations

import pytest

from repomind.errors import Problem
from repomind.ingest.github import Project
from repomind.search.changes import compare
from repomind.search.corpus import Corpus
from repomind.store.blobs import storage
from repomind.store.schema import Repository
from tests.conftest import seed


def load(db, files, rev="a", **options):
    snap = seed(db, files, sha=rev * 40, **options)
    with db.transaction() as session:
        repo = session.get(Repository, snap.repo_id)
    return Corpus(db, storage(db.settings), snap, repo)


def test_changes_are_directional_with_old_source(db):
    a = load(
        db,
        {
            "x.py": "class A:\n    def old(self): pass\ndef foo(arg=1):\n    return arg",
            "a.txt": "abc",
            "t.md": "gone",
        },
    )
    b = load(
        db,
        {
            "x.py": "class A: pass\ndef foo(arg):\n    raise ValueError(arg)",
            "lib/b.txt": "abc",
            "docs.txt": "new",
        },
        "b",
    )
    diff = compare(a, b)
    by_name = {item["path"]: item for item in diff.changes}
    assert diff.summary["counts"] == {"modified": 1, "moved": 1, "added": 1, "deleted": 1}
    assert by_name["lib/b.txt"]["hypothesis"]
    assert by_name["docs.txt"]["base"] is None
    assert by_name["t.md"]["target"] is None
    assert by_name["x.py"]["category"] == "compatibility"
    syms = {x["name"]: x for x in by_name["x.py"]["symbols"]}
    assert syms["A.old"]["target"] is None
    assert syms["A.old"]["base"]["start_line"] == 2
    assert "a" * 40 in syms["A.old"]["base"]["url"]
    assert "b" * 40 in syms["foo"]["target"]["url"]
    assert set(syms["foo"]["changed_fields"]) == {"signature", "parameters", "raises"}
    assert syms["foo"]["target"]["parameters"][0]["required"]
    assert not syms["foo"]["base"]["parameters"][0]["required"]
    old = next(r for r in by_name["x.py"]["lines"] if r["base_line"] == 2)
    assert old["type"] == "delete" and old["target_line"] is None


def test_identical_disjoint_and_unverified(db):
    files = {"lib/a.md": "v1", "other/b.txt": "one"}
    full = load(db, files)
    subset = load(db, files, scope="lib")
    assert compare(full, full).summary["identical"]
    narrow = compare(full, subset)
    assert not narrow.changes and narrow.summary["common_scope"] == "lib"
    other = load(db, files, scope="other")
    assert "NO_COMMON_SCOPE" in compare(subset, other).summary["limitations"]
    mixed = load(db, {"lib/a.md": "v2", "other/b.txt": "\x00"}, "c")
    diff = compare(full, mixed)
    assert diff.summary["counts"] == {"modified": 1, "unverified": 1}
    removed = load(db, {"other/b.txt": "ok"}, "d")
    assert compare(subset, removed).summary["scope_absence_verified"]
    unrelated = load(db, {"abc.md": "xyz"}, project=Project(22, "x/y", "main"))
    with pytest.raises(Problem, match="INCOMPATIBLE_REPOSITORIES"):
        compare(full, unrelated)


def test_over_three_hundred_files(db):
    a = load(db, {"start.md": "before"})
    b = load(db, {f"file-{i}.txt": f"after {i}" for i in range(305)}, "b")
    result = compare(a, b)
    assert result.summary["total"] == 306
    assert result.summary["counts"] == {"added": 305, "deleted": 1}
