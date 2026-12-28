from __future__ import annotations

import json
import logging
from datetime import timedelta

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import SecretStr, ValidationError

from repomind import telemetry
from repomind.config import Settings
from repomind.ops import dashboard, metrics, report
from repomind.store.schema import Job, Observation, Spend, now
from tests.test_http import RUNS, key


def test_alert_boundaries_and_distributions(db):
    db.settings.daily_budget = 1
    end = now()
    with db.transaction(write=True) as session:
        session.add(Spend(key="day/" + end.date().isoformat(), charged=700_000, reserved=100_000))
        session.add(
            Job(
                kind="build",
                request_id="private",
                deadline=end,
                created_at=end - timedelta(seconds=600),
            )
        )
        session.add(
            Observation(
                operation="run",
                stage="generate",
                result="TIMEOUT",
                duration_ms=1000,
                counters={"technical": 1},
                created_at=end - timedelta(minutes=15),
            )
        )
        for n in range(1, 21):
            session.add(
                Observation(
                    operation="run",
                    stage="generate",
                    result="TIMEOUT" if n == 1 else "succeeded",
                    duration_ms=n,
                    counters={"technical": int(n == 1)},
                    created_at=end - timedelta(seconds=2),
                )
            )
    snap = report(db, at=end)
    assert snap["latency_ms"]["run"] == {"n": 20, "p50": 10, "p95": 19, "p99": 20}
    assert snap["alerts"] == ["daily_budget", "stalled"]
    assert snap["ratios"]["technical"] == 0.05
    assert snap["queue"]["oldest_seconds"] == 600
    with db.transaction(write=True) as session:
        session.add(
            Observation(
                operation="import",
                stage="resolve",
                result="TIMEOUT",
                duration_ms=80,
                counters={"technical": 1},
                created_at=end,
            )
        )
        session.add(
            Observation(
                operation="analysis",
                stage="ask",
                result="insufficient_evidence",
                duration_ms=3,
                counters={"generations": 3, "corrections": 1, "searches": 2, "empty": 1},
                created_at=end,
            )
        )
    snap = report(db, at=end)
    assert "technical_errors" in snap["alerts"]
    assert snap["counts"]["operations"] == 21
    assert snap["counts"]["additional_calls"] == 2
    assert snap["ratios"]["corrections"] == snap["ratios"]["refusals"] == 1
    assert snap["ratios"]["empty"] == 0.5
    assert 'repomind_alert{name="technical_errors"} 1' in metrics(snap)
    assert "run.generate.TIMEOUT" in dashboard(snap)
    assert "private" not in dashboard(snap)
    assert "technical_errors" not in report(db, at=end + timedelta(minutes=16))["alerts"]


def test_private_metrics_and_search_counts(site, db):
    token = "a" * 36
    with site.client() as client:
        assert client.get("/metrics").status_code == 404
        db.settings.metrics_token = SecretStr(token)
        assert client.get("/metrics", headers={"authorization": "Bearer wrong"}).status_code == 404
        response = client.get(site.url + "/search", params={"q": "unseenstuff7523"})
        assert response.status_code == 200 and not response.json()["items"]
        output = client.get("/metrics", headers={"authorization": "Bearer " + token})
        assert output.status_code == 200 and "repomind_counts_empty 1" in output.text
        assert all(word not in output.text for word in (token, "unseenstuff", site.snap))
        assert "/metrics" not in client.get("/openapi.json").json()["paths"]
        assert client.get(site.url + "/search", params={"q": " "}).status_code == 422
        assert report(db)["counts"]["operations"] == 1


def test_queue_span_chain_never_contains_payload(site, monkeypatch, caplog):
    provider = TracerProvider()
    recorder = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(recorder))
    monkeypatch.setattr(telemetry, "_provider", provider)
    caplog.set_level(logging.INFO, logger="repomind")
    forbidden = "comment-42-maintainer"
    with site.client() as client:
        response = client.post(
            RUNS,
            json={"snapshot_id": site.snap, "question": f"Where is total? {forbidden}"},
            headers={**key(), "traceparent": "00-" + "4" * 32 + "-" + "7" * 16 + "-01"},
        )
        assert response.status_code == 202
        assert site.worker.step()
        assert client.get(RUNS + "/" + response.json()["run_id"]).json()["status"] == "completed"
    provider.shutdown()
    values = [
        span
        for span in recorder.get_finished_spans()
        if span.attributes["request_id"] == response.headers["X-Request-ID"]
    ]
    stages = {span.name: span for span in values}
    assert {"http.create_run", "worker.run", "agent.verify", "retrieval.search"} <= stages.keys()
    assert any(k.startswith("tool.") for k in stages)
    assert stages["worker.run"].parent.span_id == stages["http.create_run"].context.span_id
    assert len({span.context.trace_id for span in values}) == 1
    assert stages["http.create_run"].context.trace_id != int("4" * 32, 16)
    serialized = "".join(span.to_json() for span in values)
    serialized += "".join(telemetry.SafeFormatter().format(record) for record in caplog.records)
    assert all(
        value not in serialized
        for value in (site.snap, forbidden, "src/demo/cart.py", "return order")
    )


def test_redaction_including_invalid_config():
    record = logging.LogRecord("api", logging.ERROR, "x", 3, "Value is %s", ("supersecret",), None)
    record.args = ("supersecret",)
    record.counts = {"source": "unsafe", "claims": 2, "key\n": 3}
    record.code = "SOME_ERROR"
    record.details = "malicious"
    row = json.loads(telemetry.SafeFormatter().format(record))
    assert row == {
        "time": round(record.created, 3),
        "level": "ERROR",
        "event": "internal",
        "code": "SOME_ERROR",
        "claims": 2,
    }
    record.msg = "github.read"
    record.sha = "not-a-commit"
    record.api_version = "untrusted"
    scrubbed = json.loads(telemetry.SafeFormatter().format(record))
    assert "sha" not in scrubbed and "api_version" not in scrubbed
    for overrides in [
        {"metrics_token": "short"},
        {"daily_budget": float("inf")},
        {"generator": "local", "model_name": "demo", "model_url": "file://localhost/model"},
        {"otlp_endpoint": "http://cloud.invalid"},
        {"otlp_endpoint": "https://user:pass@collector/"},
    ]:
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **overrides)
