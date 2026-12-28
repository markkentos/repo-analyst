from __future__ import annotations

import gzip
import json
import socket
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from evaluation.load.cold import attempts
from repomind.config import EXAMPLES, GITHUB_API_VERSION, Limits, Settings
from repomind.errors import Problem
from repomind.ingest.content import archive_entries, filter_entries, lines
from repomind.ingest.github import GitHub, Project, Revision, public_address
from repomind.ingest.paths import normalize_ref, normalize_scope, repository_name, source_url
from repomind.telemetry import SafeFormatter
from tests.fakes import SHA, archive


@pytest.mark.parametrize("suffix", ["", "/", ".git", ".git/"])
def test_name(suffix: str):
    assert repository_name(f"https://github.com/Test-Org/pkg.v2{suffix}") == "Test-Org/pkg.v2"


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/test/a",
        "https://gitlab.com/o/r",
        "https://github.com/owner/repo/tree/master",
        "https://u@github.com/o/r",
        "https://github.com:443/o/r",
        "https://github.com/o/r?",
        "https://github.com/o/r#",
        "https://github.com/o/r%2Fx",
        "https://github.com/o/..",
        "https://github.com/a/.git/",
        "https://github.com/o/r\n",
        "https://github.com.evil.example/o/r",
    ],
)
def test_url_rejected(url: str):
    with pytest.raises(Problem, match="INVALID_REPOSITORY_URL"):
        repository_name(url)


@pytest.mark.parametrize(
    "path",
    ["", " ", "C:/file", "/root", "dir/", "./ab", "a//b", "../", "a/..", "x\\y", "x\ny", "a\0b"],
)
def test_scope_rejected(path: str):
    with pytest.raises(Problem, match="INVALID_SCOPE"):
        normalize_scope(path)


def test_ref_and_url():
    assert normalize_ref("refs/tags/release/1") == "refs/tags/release/1"
    assert normalize_scope(None) == ""
    assert normalize_scope("src/папка") == "src/папка"
    for ref in ["refs/pull/42", "..", "a@{10}", "a.lock", "x#", ".hidden", "a?b"]:
        if ref == "x#":
            assert normalize_ref(ref) == ref
        else:
            with pytest.raises(Problem):
                normalize_ref(ref)
    assert source_url("owner/repo", SHA, "lib/я #1.py", 2, 4) == (
        f"https://github.com/owner/repo/blob/{SHA}/lib/%D1%8F%20%231.py#L2-L4"
    )


def unpack(raw, scope="", limits=Limits()):
    return filter_entries(archive_entries(raw, SHA, limits), scope, limits)


def test_permitted_text_encoding_and_scope():
    source = "# coding: cp1251\r\nимя = 1\r\n\fpass\n".encode("cp1251")
    raw = archive(
        [
            ("r/src/a.py", source),
            ("r/src/b.pyi", b"\xef\xbb\xbfclass A: ..."),
            ("r/src/test_x.py", b"pass"),
            ("r/src/example.go", b"func(){}"),
            ("r/src/x.py", b"\xff"),
            ("r/src/lib.py", b"\x00"),
            ("r/src/.env", b"bad"),
            ("r/src/key.txt", b"API_KEY='0123456789abcdef01234567'"),
            ("r/src/vendor/main.py", b"pass"),
            ("r/src/link.py", "/tmp"),
            ("r/src/large.py", b"version https://git-lfs.github.com/spec/v1\noid sha256:000"),
            ("r/src/net.py", b"username, password = get_auth_from_url(proxy)"),
            ("r/src2/b.py", b"pass"),
        ]
    )
    docs, cov = unpack(raw, "src")
    assert [doc.path for doc in docs] == [
        "src/a.py",
        "src/b.pyi",
        "src/example.go",
        "src/net.py",
        "src/test_x.py",
    ]
    assert docs[0].raw == source
    assert lines(docs[0].text) == ["# coding: cp1251", "имя = 1", "\fpass"]
    assert docs[1].stub and docs[1].text == "class A: ..."
    assert docs[4].role == "test"
    assert cov.report()["counts"] == dict.fromkeys(
        [
            "OUTSIDE_SCOPE",
            "BINARY",
            "DECODE_FAILED",
            "IGNORED_DIRECTORY",
            "NON_REGULAR",
            "SENSITIVE_PATH",
            "POSSIBLE_SECRET",
            "LFS_POINTER",
        ],
        1,
    )
    assert cov.report()["errors"] == 1
    assert "0123456789abcdef" not in repr(cov.report())
    with pytest.raises(Problem, match="SCOPE_NOT_FOUND"):
        unpack(raw, "absent")
    with pytest.raises(Problem, match="NO_INDEXABLE_FILES"):
        unpack(archive([("r/img.png", b"data")]))


@pytest.mark.parametrize(
    "path",
    ["r/foo.py", "r/../bad.py", "r/a\\b", "s/file.py", "/root", "r/foo.py/file.py", "r/d/./a.py"],
)
def test_unsafe_archive_aborts_whole_import(path):
    with pytest.raises(Problem, match="UNSAFE_ARCHIVE"):
        unpack(archive([("r/foo.py", b"pass"), (path, b"pass")]))


def test_actual_sizes_not_only_declared():
    data = archive([("r/foo.py", b"pass"), ("r/b.py", b"pass")])
    for limits in [
        Limits(archive_bytes=32),
        Limits(expanded_bytes=4096),
        Limits(archive_entries=1),
        Limits(max_files=1),
    ]:
        with pytest.raises(Problem, match="IMPORT_LIMIT_EXCEEDED"):
            unpack(data, limits=limits)
    with pytest.raises(Problem, match="IMPORT_LIMIT_EXCEEDED"):
        unpack(data + gzip.compress(bytes(100_000)), limits=Limits(expanded_bytes=50_000))
    with pytest.raises(Problem, match="UNSAFE_ARCHIVE"):
        unpack(data[:-6])
    with pytest.raises(Problem, match="INDEX_INTEGRITY_ERROR"):
        unpack(archive([("r/a.py", b"x")], "b" * 40))


META = {"id": 13, "full_name": "a/b", "private": False, "default_branch": "main"}
TAG = "c" * 40


def client(handler, **kwargs):
    return GitHub(
        Settings(github_token=SecretStr("fake")), transport=httpx.MockTransport(handler), **kwargs
    )


def test_tag_peeling_pinned_download_and_auth_boundaries(caplog):
    def handle(req):
        path = req.url.path
        if req.url.host == "codeload.github.com":
            assert "authorization" not in req.headers
            assert path == f"/a/b/legacy.tar.gz/{SHA}"
            return httpx.Response(200, content=archive([("a-b/src/main.py", b"pass")]))
        assert req.headers["authorization"] == "Bearer fake"
        if path == "/repos/a/b":
            return httpx.Response(200, json=META)
        if path == "/repos/a/b/git/ref/heads/v1":
            return httpx.Response(404)
        if path == "/repos/a/b/git/ref/tags/v1":
            return httpx.Response(
                200, json={"ref": "refs/tags/v1", "object": {"sha": TAG, "type": "tag"}}
            )
        if path.endswith("/git/tags/" + TAG):
            return httpx.Response(200, json={"object": {"sha": SHA, "type": "commit"}})
        assert path == f"/repos/a/b/tarball/{SHA}"
        return httpx.Response(
            302, headers={"location": f"https://codeload.github.com/a/b/legacy.tar.gz/{SHA}"}
        )

    gh = client(handle)
    rev = gh.resolve("https://github.com/a/b", "v1")
    with attempts() as transfers:
        entries, complete = gh.acquire(rev, "src")
    assert complete and [entry.path for entry in entries] == ["src/main.py"]
    assert [r["stage"] for r in transfers] == ["api", "archive"]
    assert [r["http_status"] for r in transfers] == [302, 200]
    audit = [
        json.loads(SafeFormatter().format(record))
        for record in caplog.records
        if record.msg == "github.read"
    ]
    assert audit[-1]["sha"] == SHA and audit[-1]["api_version"] == GITHUB_API_VERSION
    assert "fake" not in str(audit) and SHA not in str(transfers)


def test_diagnostics_distinguish_dns_connection_and_incomplete_body(caplog):
    class Incomplete(httpx.SyncByteStream):
        def __iter__(self):
            yield b"private text"
            raise httpx.ReadTimeout("private text")

    responses = iter((socket.gaierror("private text"), httpx.ConnectTimeout("private text"), None))

    def handle(req):
        if exc := next(responses):
            raise exc
        return httpx.Response(200, stream=Incomplete())

    gh = client(handle, pause=lambda seconds: None)
    with attempts() as transfers, pytest.raises(Problem, match="GITHUB_UNAVAILABLE"):
        gh.project("owner/hidden")
    assert [r["attempt"] for r in transfers] == [1, 2, 3]
    assert [r["code"] for r in transfers] == ["DNS_FAILURE", "CONNECT_TIMEOUT", "READ_TIMEOUT"]
    assert "http_status" not in transfers[0] and transfers[-1]["http_status"] == 200
    assert all(r["duration_ms"] >= 0 for r in transfers)
    assert all(word not in str(transfers) + caplog.text for word in ("private", "owner", "hidden"))


def test_resolution_errors_and_ambiguity():
    def both(request):
        if request.url.path.endswith("/a/b"):
            return httpx.Response(200, json=META)
        return httpx.Response(
            200,
            json={
                "ref": "refs/" + request.url.path.split("/git/ref/")[1],
                "object": {"type": "commit", "sha": SHA},
            },
        )

    with pytest.raises(Problem, match="AMBIGUOUS_REF"):
        client(both).resolve("https://github.com/a/b", "main")
    assert client(both).resolve("https://github.com/a/b").sha == SHA
    for status, error in [
        (404, "REPOSITORY_UNAVAILABLE"),
        (409, "EMPTY_REPOSITORY"),
        (200, "REPOSITORY_UNAVAILABLE"),
    ]:
        with pytest.raises(Problem, match=error):
            client(lambda req, s=status: httpx.Response(s, json={**META, "private": True})).resolve(
                "https://github.com/a/b"
            )


def test_no_arbitrary_redirect_or_private_address(monkeypatch):
    gh = client(lambda req: httpx.Response(302, headers={"location": "https://127.0.0.1/"}))
    with pytest.raises(Problem, match="UNSAFE_REDIRECT"):
        gh.acquire(Revision(Project(13, "a/b", "main"), SHA), "")
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda *args, **kwargs: [(0, 0, 0, "", ("169.254.169.254", 443))]
    )
    with pytest.raises(Problem, match="GITHUB_UNAVAILABLE"):
        public_address("api.github.com")


def test_retry_limit_and_rate_reset():
    delays = []

    def disconnected(request):
        assert request.extensions["timeout"]["connect"] == 8
        assert request.extensions["timeout"]["read"] == 25
        raise httpx.ReadTimeout("fake")

    gh = client(disconnected, pause=delays.append)
    with pytest.raises(Problem, match="GITHUB_UNAVAILABLE"):
        gh.project("a/b")
    assert len(delays) == 2 and gh.requests == 3 and delays[0] < delays[1]
    limited = client(lambda req: httpx.Response(429, headers={"Retry-After": "120"}))
    with pytest.raises(Problem) as exc:
        limited.project("a/b")
    assert exc.value.retry_after == 120 and limited.requests == 1


@pytest.mark.examples
@pytest.mark.parametrize("example", EXAMPLES, ids=lambda ex: ex.name)
@pytest.mark.parametrize("side", ["sha", "base_sha"])
def test_real_archive(example, side):
    sha = getattr(example, side)
    file = Path(".work/archives") / f"{sha}.tar.gz"
    if not file.exists():
        pytest.skip("Optional pinned archive is not present")
    limits = Limits()
    docs, cov = filter_entries(archive_entries(file.read_bytes(), sha, limits), "", limits)
    assert cov.tree_complete and not cov.report()["errors"]
    paths = {doc.path for doc in docs}
    assert example.license_path in paths
    if example.name == "Requests":
        assert {"src/requests/adapters.py", "src/requests/sessions.py"} <= paths
