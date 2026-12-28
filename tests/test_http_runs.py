from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from sqlalchemy import delete, func, select

from repomind.access import COOKIE, digest
from repomind.maintenance import delete_conversation
from repomind.store.schema import Event, Feedback, Guest, Job, Repository, Run, now
from tests.http import F
from tests.test_http import HISTORY, RUNS, SESSION, key


def start(client, site, question="Где находится total?", n=1, **body):
    result = client.post(
        RUNS, json={"snapshot_id": site.snap, "question": question, **body}, headers=key(str(n))
    )
    assert result.status_code == 202, result.text
    return result.json()


def events(content):
    result = []
    for frame in content.strip().split("\n\n"):
        if not frame or frame.startswith(":"):
            continue
        event = dict(line.split(": ", 1) for line in frame.split("\n"))
        result.append((int(event["id"]), event["event"], json.loads(event["data"])))
    return result


def test_export_withdrawn_while_formatting_does_not_send_the_document(site, db, monkeypatch):
    with site.client() as client:
        info = start(client, site)
        assert site.worker.step()
        owner = digest(client.cookies[COOKIE])

        def delayed(_):
            with db.transaction(write=True) as session:
                delete_conversation(session, owner, info["conversation_id"])
            return "document deleted during formatting"

        monkeypatch.setattr("repomind.api.dialogs.markdown", delayed)
        answer = client.get(RUNS + "/" + info["run_id"] + "/export")
        assert answer.status_code == 404 and "document deleted" not in answer.text
        assert "Content-Disposition" not in answer.headers


def test_run_ownership_sse_history_feedback_deletion(site, db):
    with site.client() as client, site.client() as other:
        info = start(client, site)
        assert info == start(client, site, "  Где находится total?  ")
        run = RUNS + "/" + info["run_id"]
        conv = HISTORY + "/" + info["conversation_id"]
        assert client.get(run).json()["status"] == "queued"
        assert client.get(run + "/export").status_code == 409
        assert other.post(run + "/cancel").status_code == 404
        assert (
            client.post(
                RUNS, json={"snapshot_id": site.snap, "question": "x"}, headers=key("busy")
            ).status_code
            == 409
        )
        assert site.worker.step()
        for url in (run, run + "/events", run + "/changes", run + "/export", conv + "/runs"):
            denied = other.get(url)
            assert denied.status_code == 404 and denied.json()["error"]["code"] == "NOT_FOUND"
            assert "total" not in denied.text and info["run_id"] not in denied.text
        assert other.delete(conv).status_code == 404
        assert other.get(HISTORY).json()["items"] == []
        replay = client.get(run + "/events")
        assert replay.headers["content-type"].startswith("text/event-stream")
        rows = events(replay.text)
        assert [row[0] for row in rows] == list(range(1, len(rows) + 1))
        assert rows[-1][1] == "result" and rows[-1][2]["id"] == info["run_id"]
        assert any(row[1] == "tool_finished" for row in rows)
        assert "arguments" not in replay.text
        resume = client.get(run + "/events", headers={"Last-Event-ID": "3"})
        assert events(resume.text) == rows[3:]
        assert client.get(run + "/events", headers={"Last-Event-ID": str(len(rows))}).text == ""
        assert client.get(run + "/events", headers={"Last-Event-ID": "220"}).status_code == 410
        completed = client.get(run)
        assert completed.status_code == 200, completed.text
        data = completed.json()
        assert data["status"] == "completed" and data["effective_mode"] == "ask"
        assert data["usage"]["tools"] and "audit" not in data
        assert data["answer"]["status"] == "answered"
        proof = data["answer"]["evidence"][0]["id"]
        assert client.get(run + "/changes").status_code == 409
        fb = run + "/feedback"
        assert client.put(fb, json={"rating": "down", "evidence_id": "other"}).status_code == 422
        assert other.put(fb, json={"rating": "up"}).status_code == 404
        assert client.put(fb, json={"rating": "down", "comment": "x" * 1001}).status_code == 422
        assert (
            client.put(
                fb, json={"rating": "down", "reason": "wrong_source", "evidence_id": proof}
            ).status_code
            == 200
        )
        assert client.put(fb, json={"rating": "up"}).status_code == 200
        assert client.get(run).json()["feedback"] == {
            "rating": "up",
            "comment": None,
            "reason": None,
            "evidence_id": None,
        }
        with db.transaction() as session:
            assert session.scalar(select(func.count()).select_from(Feedback)) == 1
        future = start(client, site, "Who calls it?", 2, conversation_id=info["conversation_id"])
        assert site.worker.step()
        next_url = RUNS + "/" + future["run_id"]
        assert (
            client.put(
                next_url + "/feedback", json={"rating": "up", "evidence_id": proof}
            ).status_code
            == 422
        )
        timeline = client.get(conv + "/runs").json()
        assert [r["run_id"] for r in timeline["items"]] == [info["run_id"], future["run_id"]]
        assert timeline["items"][1]["effective_mode"] == "impact"
        assert client.get(HISTORY).json()["items"][0]["last_run_id"] == future["run_id"]
        with db.transaction(write=True) as session:
            session.execute(delete(Event).where(Event.job_id == info["run_id"], Event.seq == 3))
        expired = client.get(run + "/events", headers={"Last-Event-ID": "2"})
        assert (
            expired.status_code == 410 and expired.json()["error"]["code"] == "EVENT_CURSOR_EXPIRED"
        )
        assert client.get(run).status_code == 200
        assert client.delete(conv).status_code == 202
        assert client.get(run).status_code == client.get(next_url + "/events").status_code == 404
        assert client.get(HISTORY).json()["items"] == []
        assert client.get(site.url).status_code == 200
        # The operation id is stable even when its result was explicitly removed.
        assert start(client, site) == info
        assert not site.worker.step()
        assert client.get(SESSION).json()["quotas"]["runs"]["used"] == 2


def test_compare_and_export_with_both_sides(site, db):
    with site.client() as client:
        body = {"snapshot_id": site.snap, "question": "Сравни total", "mode": "compare"}
        assert client.post(RUNS, json=body, headers=key()).status_code == 422
        other = start(client, site, "Сравни total", base_snapshot_id=site.base.id, mode="compare")
        run = RUNS + "/" + other["run_id"]
        assert client.get(run + "/changes").status_code == 409
        assert site.worker.step()
        response = client.get(run + "/changes")
        assert response.status_code == 200, response.text
        diff = response.json()
        assert diff["comparison"]["total"] == 1
        assert diff["items"][0]["base"]["sha"] == F.base_sha
        assert diff["items"][0]["target"]["sha"] == F.sha
        exported = client.get(run + "/export?format=json")
        assert (
            exported.status_code == 200 and "attachment" in exported.headers["Content-Disposition"]
        )
        value = exported.json()
        assert value["base_sha"] == F.base_sha and value["sha"] == F.sha
        assert value["claims"] and not any(
            k in value for k in ("feedback", "versions", "conversation_id", "session_id", "run_id")
        )
        assert client.cookies[COOKIE] not in exported.text
        md = client.get(run + "/export?format=md")
        assert md.status_code == 200 and "text/markdown" in md.headers["content-type"]
        assert F.base_sha in md.text and F.sha in md.text and "github.com/" in md.text
        assert client.get(run + "/export?format=html").status_code == 422
        with db.transaction(write=True) as session:
            session.get(Repository, site.target.repo_id).checked_at = now() - timedelta(minutes=20)
        site.source.visible = False
        for path in ("/export", "/changes", "/events", ""):
            assert client.get(run + path).status_code == 404
        assert client.get(HISTORY).json()["items"] == []


def test_cancel_and_race(site, db):
    with site.client() as client:
        run = RUNS + "/" + start(client, site)["run_id"]
        assert client.post(run + "/cancel").status_code == 202
        assert client.post(run + "/cancel").status_code == 200
        assert client.get(run).json()["status"] == "cancelled"
        assert not site.worker.step()
        assert events(client.get(run + "/events").text)[-1][1] == "cancelled"
        request = start(client, site, "Where is checkout?", 2)
        url = RUNS + "/" + request["run_id"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            answer = pool.submit(site.worker.step)
            cancellation = pool.submit(client.post, url + "/cancel")
            answer.result()
            status = cancellation.result().status_code
        record = client.get(url).json()
        assert (status, record["status"]) in {(202, "cancelled"), (409, "completed")}
        stream = events(client.get(url + "/events").text)
        assert sum(row[1] in {"cancelled", "result", "failed"} for row in stream) == 1
        with db.transaction() as session:
            assert bool(session.get(Run, request["run_id"]).answer) == (status == 409)


def test_expiry_blocks_all_reads_and_replay(site, db):
    with site.client() as client:
        one = start(client, site)
        assert site.worker.step()
        token = client.cookies[COOKIE]
        with db.transaction(write=True) as session:
            session.get(Guest, digest(token)).expires_at = now() - timedelta(seconds=1)
        for endpoint in ("/events", "", "/export"):
            value = client.get(
                RUNS + "/" + one["run_id"] + endpoint, headers={"Cookie": COOKIE + "=" + token}
            )
            assert value.status_code == 401 and value.json()["error"]["code"] == "SESSION_EXPIRED"
        assert client.get(site.url, headers={"Cookie": COOKIE + "=" + token}).status_code == 401


def test_session_removal_cancels_pending(site, db):
    with site.client() as client:
        queued = start(client, site)
        assert client.delete(SESSION).status_code == 202
        assert not site.worker.step()
        with db.transaction() as session:
            assert session.get(Job, queued["run_id"]).status == "cancelled"


def test_disabled_generation_returns_search_materials_and_no_generated_answer(site, db):
    db.settings.generator = "disabled"
    with site.client() as client:
        info = start(client, site)
        assert site.worker.step()
        run = RUNS + "/" + info["run_id"]
        record = client.get(run).json()
        assert record["status"] == "failed" and record["answer"] is None
        assert record["error"]["code"] == "PROVIDER_UNAVAILABLE"
        materials = record["error"]["details"]["materials"]
        assert 1 <= len(materials) <= 5
        assert "total" in json.dumps(materials)
        assert events(client.get(run + "/events").text)[-1][1] == "failed"
        source = client.get(site.url + "/search", params={"q": "total"})
        assert source.status_code == 200 and source.json()["items"]


def test_two_concurrent_readers_cannot_mix_dialogs_or_evidence(site):
    with site.client() as first, site.client() as second, ThreadPoolExecutor(max_workers=2) as pool:
        questions = ("Где определяется tax?", "Where is checkout defined?")
        clients = (first, second)
        pending = [
            pool.submit(start, client, site, question)
            for client, question in zip(clients, questions, strict=True)
        ]
        info = [future.result() for future in pending]
        assert (
            info[0]["run_id"] != info[1]["run_id"]
            and info[0]["conversation_id"] != info[1]["conversation_id"]
        )
        jobs = [pool.submit(site.worker.step) for _ in range(2)]
        assert all(job.result() for job in jobs)
        evidence = []
        for i, client in enumerate(clients):
            run = RUNS + "/" + info[i]["run_id"]
            view = client.get(run).json()
            assert view["status"] == "completed" and view["question"] == questions[i]
            assert view["snapshot_id"] == site.snap
            assert clients[1 - i].get(run).status_code == 404
            history = client.get(HISTORY).json()["items"]
            assert len(history) == 1 and history[0]["last_run_id"] == info[i]["run_id"]
            evidence.append({e["id"] for e in view["answer"]["evidence"]})
        assert all(evidence) and evidence[0].isdisjoint(evidence[1])
