from __future__ import annotations

import json
import threading
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError

from repomind.api.security import PREFIX
from repomind.runner.client import RunnerClient, execute_test
from repomind.runner.docker import DockerExecutor, IsolationError
from repomind.runner.prepare import ROOT
from repomind.runner.profiles import Profile, canonical, checksum, profiles
from repomind.runner.reports import Output, summarize
from repomind.runner.server import service
from repomind.store.schema import Snapshot
from repomind.worker import Worker
from tests.test_http import JOBS, SESSION, key

CHECKS = PREFIX + "/test-runs"
PROFILE = profiles(ROOT / "approved.json")["flask-dispatch"]


def output(profile=PROFILE, status="passed"):
    return {
        "schema": profile.report,
        "collected": list(profile.tests),
        "checks": [{"name": name, "status": status, "duration_ms": 1} for name in profile.tests],
        "duration_ms": 126,
        "exit_code": int(status in {"failed", "error"}),
        "isolation": "verified",
    }


def test_only_observed_and_complete_test_reports_are_considered_successful():
    good = output()
    assert summarize(PROFILE, Output.model_validate(good))["status"] == "passed"
    for status, expected in [
        ("failed", "failed"),
        ("error", "infra_error"),
        ("skipped", "no_tests"),
    ]:
        result = summarize(PROFILE, Output.model_validate(output(status=status)))
        assert result["status"] == expected
    for changed in [
        {"collected": []},
        {"checks": []},
        {"checks": good["checks"] * 2},
        {"exit_code": 1},
        {"collected": good["collected"][:-1]},
        {"exit_code": 5},
        {"checks": [*good["checks"][:-1], good["checks"][0]]},
    ]:
        assert (
            summarize(PROFILE, Output.model_validate({**good, **changed}))["status"]
            == "infra_error"
        )
    value = summarize(
        PROFILE, Output.model_validate({**good, "checks": [], "collected": [], "exit_code": 5})
    )
    assert value["status"] == "no_tests" and value["executed"] == 0
    with pytest.raises(ValidationError):
        Output.model_validate({**good, "log": "private output"})
    with pytest.raises(ValidationError):
        Profile.model_validate({**PROFILE.model_dump(), "sha": "e" * 40})
    assert PROFILE.driver == checksum((ROOT / "driver.py").read_text("utf-8").encode())
    assert PROFILE.dependencies == checksum(
        canonical(json.loads((ROOT / "wheels.json").read_text("utf-8")))
    )


def test_docker_policy_never_includes_host_mounts_or_user_input(tmp_path):
    system = DockerExecutor(ROOT / "seccomp.json")
    args = system.options("test", PROFILE)
    assert "--network=none" in args and "--read-only" in args and "--cap-drop=ALL" in args
    assert "--user=65534:65534" in args and "--memory=1g" in args and "--memory-swap=1g" in args
    assert all(
        not a.startswith(("--volume", "--mount", "--privileged", "--env", "-v")) for a in args
    )
    assert args[-1] == PROFILE.image and "--rm" in args
    assert any("noexec,nosuid,nodev,size=256m" in a for a in args)
    assert (
        "socket"
        not in json.loads((ROOT / "seccomp.json").read_text("utf-8"))["syscalls"][0]["names"]
    )
    with pytest.raises(IsolationError):
        system.execute(PROFILE.model_copy(update={"seccomp": "0" * 64}), threading.Event())


def test_executor_accepts_only_authorized_pairs():
    class Fake:
        blocked = False

        def __init__(self):
            self.calls = []

        def verify(self, selected):
            assert selected == PROFILE

        def execute(self, selected, stop, seconds):
            self.calls.append(selected)
            return {"output": output()}

    engine = Fake()
    token = "X" * 40
    with TestClient(service(ROOT / "approved.json", token, engine)) as c:
        data = {"profile_id": PROFILE.profile_id, "revision": PROFILE.revision, "seconds": 10}
        assert c.post("/v1/execute", json=data).status_code == 403
        c.headers.update({"Authorization": "Bearer " + token})
        assert c.post("/v1/execute", json={**data, "command": "bad"}).status_code == 422
        assert c.post("/v1/execute", json={**data, "revision": "a" * 64}).status_code == 403
        assert not engine.calls
        stream = c.post("/v1/execute", json=data)
        assert (
            stream.status_code == 200
            and json.loads(stream.text.strip().split("\n")[-1])["output"] == output()
        )
        assert len(engine.calls) == 1


def fake_approval(site, path: Path):
    db = site.runtime.db
    db.settings.runner_token = SecretStr("Z" * 40)
    db.settings.runner_url = "https://executor.test"
    db.settings.profiles_path = path / "profiles.json"
    values = PROFILE.model_dump(exclude={"revision"})
    values.update(
        indexed_digest=checksum(canonical({})),
        profile_id="synthetic",
        tests=["tests/test_total.py::test_total"],
    )
    fake = Profile(**values, revision=checksum(canonical(values)))
    db.settings.profiles_path.write_text(json.dumps([fake.model_dump()]), encoding="utf-8")
    return fake


def test_guest_cannot_select_an_unprepared_source(site, db, tmp_path):
    with site.client() as c:
        profile_url = site.url + "/test-profiles"
        body = {"snapshot_id": site.snap, "profile_id": "flask-dispatch"}
        assert c.get(profile_url).json()["items"] == []
        assert c.post(CHECKS, json=body, headers=key()).status_code == 403
        db.settings.runner_token = SecretStr("Z" * 40)
        db.settings.runner_url = "https://executor.test"
        # This fixture has the correct repo, SHA and tag but different indexed content.
        assert c.get(profile_url).json()["items"] == []
        fake = fake_approval(site, tmp_path)
        body["profile_id"] = fake.profile_id
        assert c.get(profile_url).json()["items"][0]["profile_id"] == fake.profile_id
        assert c.post(CHECKS, json={**body, "command": "whoami"}, headers=key()).status_code == 422
        assert (
            c.post(CHECKS, json={**body, "snapshot_id": site.base.id}, headers=key()).status_code
            == 403
        )
        assert (
            c.post(CHECKS, json={**body, "snapshot_id": "unknown"}, headers=key()).status_code
            == 404
        )
        assert c.get(SESSION).json()["quotas"]["tests"]["used"] == 0
        with db.transaction(write=True) as session:
            session.get(Snapshot, site.snap).pinned = False
        assert c.post(CHECKS, json=body, headers=key()).status_code == 403


def test_guest_report_is_separate_from_job_status(site, db, tmp_path):
    fake = fake_approval(site, tmp_path)
    sent = []

    def invoke(request):
        payload = json.loads(request.content)
        assert set(payload) == {"profile_id", "revision", "seconds"}
        assert payload["profile_id"] == fake.profile_id and payload["revision"] == fake.revision
        assert request.headers["authorization"].startswith("Bearer ")
        sent.append(payload)
        data = {"revision": fake.revision, "output": output(fake, status="failed")}
        return httpx.Response(200, content=canonical(data) + b"\n")

    connector = RunnerClient(db.settings, transport=httpx.MockTransport(invoke))
    worker = Worker(site.runtime, tests=lambda task, rt: execute_test(task, rt, connector))
    with site.client() as c, site.client() as other:
        body = {"snapshot_id": site.snap, "profile_id": fake.profile_id}
        request = c.post(CHECKS, json=body, headers=key())
        assert (
            request.status_code == 202
            and request.json() == c.post(CHECKS, json=body, headers=key()).json()
        )
        url = CHECKS + "/" + request.json()["test_run_id"]
        job = JOBS + "/" + request.json()["job_id"]
        assert other.get(url).status_code == other.get(url + "/log").status_code == 404
        assert c.get(url).json()["status"] == "queued" and not sent
        assert worker.step() and len(sent) == 1
        report = c.get(url).json()
        assert report["status"] == "failed" and report["executed"] == 1 and report["failed"] == 1
        assert c.get(job).json()["status"] == "succeeded"
        assert "FAILED" in c.get(report["log_url"]).json()["log"]
        assert c.get(SESSION).json()["quotas"]["tests"]["used"] == 1
        cancelled = c.post(CHECKS, json=body, headers=key("again")).json()
        assert c.post(JOBS + "/" + cancelled["job_id"] + "/cancel").status_code == 202
        assert c.get(CHECKS + "/" + cancelled["test_run_id"]).json()["status"] == "cancelled"
        assert not worker.step() and len(sent) == 1
        later = c.post(CHECKS, json=body, headers=key("later")).json()
        db.settings.profiles_path.write_text("[]", encoding="utf-8")
        assert worker.step() and len(sent) == 1
        assert c.get(CHECKS + "/" + later["test_run_id"]).json()["status"] == "infra_error"


def test_runner_rejects_malformed_or_wrong_revision(site, tmp_path):
    fake = fake_approval(site, tmp_path)
    for result in [
        b"no json\n",
        b"[]" * 70000,
        canonical({"revision": "bad", "output": output(fake)}) + b"\n",
        canonical({"revision": fake.revision, "output": {**output(fake), "raw": "access_token"}})
        + b"\n",
    ]:

        def mock(request, data=result):
            return httpx.Response(200, content=data)

        connector = RunnerClient(site.runtime.settings, transport=httpx.MockTransport(mock))
        report = connector.execute(fake, lambda: None, lambda: 10)
        assert report["status"] == "infra_error" and not report["log"]
