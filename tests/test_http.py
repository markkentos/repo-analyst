from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest

from repomind.access import COOKIE, deny_repository, digest, guest, revoke
from repomind.api.security import PREFIX as ROOT
from repomind.ingest.service import resolve_import
from repomind.jobs import Task, claim
from repomind.store.schema import Guest, Repository, now
from tests.http import F

SESSION = ROOT + "/session"
RUNS = ROOT + "/runs"
IMPORTS = ROOT + "/imports"
JOBS = ROOT + "/jobs"
HISTORY = ROOT + "/conversations"


def key(value="key1"):
    return {"Idempotency-Key": value}


def test_session_and_body_boundary(site, db):
    with site.client(False) as client:
        assert client.get(site.url).status_code == 401
        result = client.get(SESSION)
        cookie = result.headers["set-cookie"]
        assert all(
            attr in cookie
            for attr in ("Secure", "HttpOnly", "SameSite=lax", "Max-Age=86400", "Path=/api/v1")
        )
        assert "no-store" in result.headers["cache-control"]
        assert result.json()["quotas"]["imports"]["remaining"] == 3
        assert result.json()["limits"]["tools"] == 8
        token = client.cookies[COOKIE]
        with db.transaction() as session:
            assert not session.get(Guest, token) and session.get(Guest, digest(token))
        assert client.delete(SESSION).status_code == 403
        client.headers.update({"X-CSRF-Token": result.json()["csrf_token"]})
        assert client.delete(SESSION, headers={"Origin": "http://bad.example"}).status_code == 403
        assert client.get(SESSION, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
        assert client.post(IMPORTS, json={"url": "invalid"}).status_code == 422
        headers = {**key(), "content-type": "application/json"}
        for body in [b"bad", b"\xff", b'{"url":"a","url":"b"}', b'{"url":NaN}']:
            bad = client.post(IMPORTS, content=body, headers=headers)
            assert bad.status_code == 400 and bad.json()["error"]["code"] == "INVALID_JSON"
            assert bad.headers["X-Request-ID"] == bad.json()["error"]["request_id"]
        assert client.post(IMPORTS, content=b"1" * 65537, headers=headers).status_code == 413
        assert client.post(IMPORTS, content=b"{}", headers=key()).status_code == 415
        assert (
            client.post(IMPORTS, json={"url": "a", "role": "operator"}, headers=key()).status_code
            == 422
        )
        assert (
            client.post(
                RUNS, json={"snapshot_id": site.snap, "question": "a\0b"}, headers=key()
            ).status_code
            == 422
        )
        assert (
            client.post(
                RUNS, json={"snapshot_id": site.snap, "question": "   "}, headers=key()
            ).status_code
            == 422
        )
        assert (
            client.post(
                RUNS, json={"snapshot_id": site.snap, "question": "я" * 4001}, headers=key()
            ).status_code
            == 422
        )
        assert client.delete(SESSION).status_code == 202
        assert client.get(ROOT + "/examples").status_code == 401
        response = client.get(site.url, headers={"Cookie": COOKIE + "=" + token})
        assert response.status_code == 401


def test_examples_overview_search_and_source(site):
    with site.client() as client:
        items = client.get(ROOT + "/examples").json()["items"]
        assert (
            len(items) == 1
            and items[0]["snapshot_id"] == site.snap
            and items[0]["base_snapshot_id"] == site.base.id
        )
        snap = client.get(site.url).json()
        assert snap["status"] == "ready" and snap["coverage"]["admitted"] == 6
        assert "parser" in snap["versions"] and snap["sha"] == F.sha
        assert site.source.lookups == 1
        view = client.get(site.url + "/overview")
        assert view.status_code == 200, view.text
        assert view.json()["route"] and view.json()["modules"] and view.json()["graph"]["edges"]
        response = client.get(site.url + "/search", params={"q": "total"})
        assert response.status_code == 200, response.text
        hit = response.json()["items"][0]
        assert "total" in hit["preview"]
        assert client.get(site.url + "/search").status_code == 422
        sym = client.get(site.url + "/symbols?q=total").json()["items"][0]
        assert sym["label"] == "demo.cart.total"
        graph = client.get(
            site.url + "/graph", params={"node_id": sym["id"], "types": "calls", "depth": 2}
        )
        assert graph.status_code == 200, graph.text
        assert len(graph.json()["nodes"]) >= 3
        assert client.get(site.url + "/related-tests", params={"node_id": sym["id"]}).json()[
            "items"
        ]
        data = client.get(
            site.url + "/source", params={"path": sym["path"], "start_line": 4, "end_line": 6}
        ).json()
        assert (
            data["url"].endswith("#L4-L6")
            and data["text"].startswith("def total")
            and "\r" not in data["text"]
        )
        assert (
            client.get(
                site.url + "/source", params={"path": sym["path"], "start_line": 2, "end_line": 8}
            ).status_code
            == 422
        )
        data = client.get(
            site.url + "/source",
            params={"path": "docs/note + copy.md", "start_line": 3, "end_line": 3},
        ).json()
        assert "note%20%2B%20copy.md" in data["url"]
        assert client.get(site.url + "/files?limit=101").status_code == 422
        assert client.get(site.url + "/files?prefix=../").status_code == 422
        assert client.get(site.url + "/graph?node_id=missing").status_code == 404
        assert client.get(site.url + "/graph?node_id=missing&direction=up").status_code == 422
        history = client.get(site.url + "/history", params={"path": sym["path"]}).json()
        assert history["next_cursor"] and history["depth"] == 20
        last = client.get(
            site.url + "/history", params={"path": sym["path"], "cursor": history["next_cursor"]}
        ).json()
        assert not last["next_cursor"] and len(last["items"]) == 3 and last["depth"] == 23


def test_scoped_pagination_and_revoked_cache(site, db):
    with site.client() as first, site.client() as second:
        files = site.url + "/files"
        args = {"prefix": "src/", "limit": 2}
        page = first.get(files, params=args).json()
        assert len(page["items"]) == 2 and page["next_cursor"]
        args["cursor"] = page["next_cursor"]
        assert first.get(files, params=args).json()["next_cursor"] is None
        assert second.get(files, params=args).status_code == 422
        assert first.get(files, params={**args, "prefix": "tests/"}).status_code == 422
        assert first.get(files, params={**args, "cursor": "x" * 32}).status_code == 422
        assert site.snap in site.runtime.cache.cache
        with db.transaction(write=True) as session:
            session.get(Repository, site.target.repo_id).checked_at = now() - timedelta(minutes=16)
        site.source.offline = True
        blocked = first.get(files)
        assert blocked.status_code == 503 and blocked.headers["retry-after"] == "17"
        assert site.snap not in site.runtime.cache.cache
        site.source.offline = False
        site.source.visible = False
        assert first.get(files).status_code == 404
        assert second.get(site.url).status_code == 404
        assert second.get(ROOT + "/examples").json()["items"] == []


@pytest.mark.parametrize("event,status", [("revoke", 401), ("withdraw", 404), ("stale", 503)])
def test_slow_read_is_checked_again_before_headers(site, db, monkeypatch, event, status):
    with site.client() as client:
        owner = digest(client.cookies[COOKIE])

        def delayed(*_):
            with db.transaction(write=True) as session:
                if event == "revoke":
                    revoke(session, guest(session, owner, lock=True))
                elif event == "withdraw":
                    deny_repository(session, site.target.repo_id)
                else:
                    repo = session.get(Repository, site.target.repo_id)
                    repo.checked_at = now() - timedelta(minutes=16)
            return [{"sha": F.sha, "date": "2025-02-02T18:09:10Z", "message": "no longer visible"}]

        monkeypatch.setattr(site.source, "history", delayed)
        response = client.get(site.url + "/history", params={"path": "src/demo/cart.py"})
        assert response.status_code == status and "error" in response.json()
        assert "no longer visible" not in response.text and F.sha not in response.text


def test_internal_import_progress_is_not_an_input_field(site, db):
    with site.client() as client:
        body = {"url": "https://github.com/sample/notes", "ref": "main", "scope": "src"}
        init = client.post(IMPORTS, json=body, headers=key()).json()
        job_url = JOBS + "/" + init["job_id"]
        task = Task(db, claim(db, ("import",)))
        task.reserve_github_read()
        assert client.get(job_url).json()["requested"] == body
        resolve_import(task, site.source)
        assert site.worker.step()
        finished = client.get(job_url)
        assert finished.status_code == 200 and finished.json()["status"] == "succeeded"
        assert finished.json()["requested"] == body
        assert client.get(JOBS).json()["items"][0]["requested"] == body
        url = ROOT + "/snapshots/" + finished.json()["snapshot_id"]
        assert client.get(url).json()["stages"]["resolve"]["requests"] == 1
        invalid = client.post(IMPORTS, json={**body, "github_requests": 1}, headers=key("reject"))
        assert invalid.status_code == 422


def test_duplicate_import_and_recovery_with_new_key(site):
    with site.client() as client, site.client() as outsider:
        for body in (
            {"url": "http://127.0.0.1/"},
            {"url": "https://github.com/x/y", "scope": "../src"},
        ):
            result = client.post(IMPORTS, json=body, headers=key())
            assert result.status_code == 422
        body = {"url": "https://github.com/sample/notes"}
        assert client.get(SESSION).json()["quotas"]["imports"]["used"] == 0
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(
                pool.map(lambda _: client.post(IMPORTS, json=body, headers=key()), range(2))
            )
        assert [r.status_code for r in responses] == [202, 202]
        assert responses[0].json() == responses[1].json()
        assert (
            client.post(IMPORTS, json={"url": body["url"] + ".git"}, headers=key()).json()
            == responses[0].json()
        )
        assert client.post(IMPORTS, json={**body, "ref": "v2"}, headers=key()).status_code == 409
        assert client.post(IMPORTS, json=body, headers=key("busy")).status_code == 409
        url = JOBS + "/" + responses[0].json()["job_id"]
        assert outsider.get(url).status_code == 404
        assert site.worker.step() and site.worker.step()
        job = client.get(url).json()
        assert job["status"] == "succeeded" and job["result_id"] == job["snapshot_id"]
        snap = ROOT + "/snapshots/" + job["snapshot_id"]
        details = client.get(snap).json()
        assert details["imported"]
        assert 0 < details["access_ttl_seconds"] <= 900
        assert outsider.get(snap).status_code == 404
        assert client.get(SESSION).json()["quotas"]["imports"]["used"] == 1
        assert client.post(url + "/cancel").status_code == 409
        assert client.delete(snap).status_code == 202
        assert client.get(snap).status_code == 404
        body["ref"] = "missing"
        bad = client.post(IMPORTS, json=body, headers=key("bad")).json()
        assert site.worker.step()
        error = client.get(JOBS + "/" + bad["job_id"]).json()["error"]
        assert error["code"] == "REF_NOT_FOUND" and error["stage"] == "resolve"
        assert client.post(IMPORTS, json=body, headers=key("bad")).json() == bad
        again = client.post(IMPORTS, json=body, headers=key("retry"))
        assert again.status_code == 202 and again.json() != bad
        assert client.post(JOBS + "/" + again.json()["job_id"] + "/cancel").status_code == 202
        denied = client.post(IMPORTS, json=body, headers=key("denied"))
        assert denied.status_code == 429 and int(denied.headers["retry-after"]) > 0
