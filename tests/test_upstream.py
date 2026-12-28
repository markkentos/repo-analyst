from __future__ import annotations

import base64
import json

import httpx
import pytest

from repomind.access import AccessGate, issue
from repomind.config import Limits, Settings
from repomind.errors import Problem
from repomind.ingest.content import filter_entries
from repomind.ingest.github import GitHub, Project, Revision
from repomind.store.schema import Snapshot
from tests.conftest import seed
from tests.fakes import SHA

META = {"id": 123, "full_name": "acme/demo", "private": False, "default_branch": "main"}
PROJECT = Project(123, "acme/demo", "main")
REV = Revision(PROJECT, SHA)


def mock(handler, **limits):
    return GitHub(Settings(limits=Limits(**limits)), transport=httpx.MockTransport(handler))


def test_unconfirmed_visibility_cannot_revoke_a_good_snapshot(db):
    snap = seed(db, {"ok.md": "ready"})
    with db.transaction(write=True) as s:
        guest, _ = issue(s)
    responses = iter([None, {}, {"private": False}, {**META, "id": True}, META])
    reader = mock(lambda req: httpx.Response(200, content=json.dumps(next(responses)).encode()))
    gate = AccessGate(db, lambda: reader)
    for _ in range(4):
        with pytest.raises(Problem, match="GITHUB_UNAVAILABLE") as refused:
            gate.open(guest.id, snap.id)
        assert refused.value.details == {"access": "unverified"}
        with db.transaction() as s:
            current = s.get(Snapshot, snap.id)
            assert current.pinned and current.status == "ready"
    assert gate.open(guest.id, snap.id)[0].id == snap.id
    assert reader.requests == 5


@pytest.mark.parametrize(
    "item", [{}, [], {"private": 0}, {**META, "id": "123"}, {**META, "full_name": "/bad"}]
)
def test_bad_publicity_response_is_not_a_confirmed_removal(item):
    reader = mock(lambda _: httpx.Response(200, json=item))
    with pytest.raises(Problem, match="GITHUB_UNAVAILABLE"):
        reader.project(PROJECT.name)
    assert reader.requests == 1


@pytest.mark.parametrize(
    ("payload", "problem"),
    [
        ({"ref": "refs/heads/main"}, "GITHUB_UNAVAILABLE"),
        ({"ref": "refs/heads/main", "object": {"sha": SHA}}, "GITHUB_UNAVAILABLE"),
        (
            {"ref": "refs/heads/different", "object": {"type": "commit", "sha": SHA}},
            "INDEX_INTEGRITY_ERROR",
        ),
        (
            {"ref": "refs/heads/main", "object": {"type": "commit", "sha": 123}},
            "GITHUB_UNAVAILABLE",
        ),
        (
            {"ref": "refs/heads/main", "object": {"type": "tag", "sha": "d" * 40}},
            "INDEX_INTEGRITY_ERROR",
        ),
    ],
)
def test_malformed_refs_are_never_resolved(payload, problem):
    def handle(req):
        if req.url.path.endswith("/acme/demo"):
            return httpx.Response(200, json=META)
        if "/git/tags/" in req.url.path:
            return httpx.Response(
                200, json={"sha": "e" * 40, "object": {"type": "commit", "sha": SHA}}
            )
        return httpx.Response(200, json=payload)

    with pytest.raises(Problem, match=problem):
        mock(handle).resolve("https://github.com/" + PROJECT.name)


def tree_reader(edit=None, **limits):
    root, lib, src, code, ignored = (c * 40 for c in "12345")
    source = b"def work(): pass\n"

    def member(name, sha):
        return {"mode": "100644", "type": "blob", "path": name, "sha": sha, "size": len(source)}

    def tree(sha, entries):
        return {"sha": sha, "truncated": False, "tree": entries}

    replies = {
        f"commits/{SHA}": {"sha": SHA, "tree": {"sha": root}},
        f"trees/{root}": tree(
            root,
            [
                {"mode": "040000", "type": "tree", "path": "lib", "sha": lib},
                member("outside.py", ignored),
            ],
        ),
        f"trees/{lib}": tree(lib, [{"mode": "040000", "type": "tree", "path": "src", "sha": src}]),
        f"trees/{src}": tree(
            src,
            [
                member("work.py", code),
                member(".env", ignored),
                {"mode": "120000", "type": "blob", "path": "link.py", "sha": ignored, "size": 1},
                {"mode": "160000", "type": "commit", "path": "module", "sha": ignored},
            ],
        ),
        f"blobs/{code}": {
            "sha": code,
            "content": base64.encodebytes(source).decode(),
            "encoding": "base64",
        },
    }

    def handle(req):
        if req.url.host == "codeload.github.com":
            return httpx.Response(200, content=b"x" * 33)
        if "/tarball/" in req.url.path:
            return httpx.Response(
                302, headers={"Location": f"https://codeload.github.com/acme/demo/tar.gz/{SHA}"}
            )
        route = req.url.path.split("/git/")[1]
        data = replies[route]
        if edit is not None:
            edit(data, route)
        return httpx.Response(200, json=data)

    return mock(handle, archive_bytes=32, **limits)


def subtree(reader, scope="lib/src"):
    entries, complete = reader.acquire(REV, scope)
    return filter_entries(entries, scope, reader.config.limits, tree_complete=complete)


def test_scoped_fallback_only_reads_eligible_objects():
    reader = tree_reader()
    docs, coverage = subtree(reader)
    assert not coverage.tree_complete and coverage.outside == 0
    assert [doc.path for doc in docs] == ["lib/src/work.py"]
    assert coverage.report()["counts"] == {"SENSITIVE_PATH": 1, "NON_REGULAR": 2}
    assert reader.requests == 7
    with pytest.raises(Problem, match="SCOPE_NOT_FOUND"):
        subtree(tree_reader(), "lib/other")
    with pytest.raises(Problem, match="IMPORT_LIMIT_EXCEEDED") as budget:
        subtree(tree_reader(github_requests=6))
    assert budget.value.details == {"limit": "github_requests"}
    with pytest.raises(Problem, match="IMPORT_LIMIT_EXCEEDED") as root:
        subtree(tree_reader(), "")
    assert root.value.details == {"limit": "archive_bytes"}


@pytest.mark.parametrize(
    "mode", ["truncated", "duplicate", "other_oid", "encoding", "bytes", "size", "path"]
)
def test_scoped_fallback_never_publishes_invalid_objects(mode):
    def edit(data, route):
        if route.startswith("trees/1"):
            if mode == "truncated":
                data["truncated"] = True
            if mode == "duplicate":
                data["tree"].append(data["tree"][0])
            if mode == "other_oid":
                data["sha"] = SHA
            if mode == "path":
                data["tree"][1]["path"] = "../outside.py"
        if route.startswith("blobs/"):
            if mode == "encoding":
                data["encoding"] = "other"
            if mode == "bytes":
                data["content"] = "???"
            if mode == "size":
                data["content"] = "YQ=="

    code = "IMPORT_LIMIT_EXCEEDED" if mode == "truncated" else "INDEX_INTEGRITY_ERROR"
    with pytest.raises(Problem, match=code):
        subtree(tree_reader(edit))


def test_commit_history_rejects_malformed_pages_and_redacts_messages():
    row = {
        "sha": SHA,
        "commit": {
            "message": "fix password='1234567890123456'",
            "committer": {"date": "2021-02-01T00:00:00Z"},
        },
    }
    cycle = iter([{}, [row] * 21, [None], [{"sha": SHA, "commit": {}}], [row]])

    def handle(req):
        assert req.url.params["sha"] == SHA and req.url.params["path"] == "a/b.py"
        return httpx.Response(200, json=next(cycle))

    reader = mock(handle)
    for _ in range(4):
        with pytest.raises(Problem, match="GITHUB_UNAVAILABLE"):
            reader.history(REV, "a/b.py")
    assert reader.history(REV, "a/b.py") == [
        {"sha": SHA, "message": "fix [redacted]", "date": "2021-02-01T00:00:00Z"}
    ]
