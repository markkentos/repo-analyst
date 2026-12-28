from __future__ import annotations

import json
from datetime import timedelta

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from pydantic import SecretStr
from sqlalchemy import inspect, select, text

from repomind import recovery
from repomind.access import issue
from repomind.ingest.github import Project
from repomind.maintenance import cleanup, withdraw
from repomind.runner.profiles import canonical, checksum
from repomind.store.db import ROOT
from repomind.store.schema import Conversation, Job, Snapshot, now
from tests.conftest import seed
from tests.test_http import RUNS
from tests.test_http_runs import start


def test_withdraw_cancels_active_comparisons_and_closes_cached_sources(site, db):
    with site.client() as client:
        info = start(
            client, site, "Compare revisions", mode="compare", base_snapshot_id=site.base.id
        )
        url = RUNS + "/" + info["run_id"]
        base = site.url.replace(site.snap, site.base.id)
        assert client.get(base + "/overview").status_code == 200
        assert client.get(url).json()["status"] == "queued"
        with db.transaction(write=True) as session:
            withdraw(session, site.base.id)
            withdraw(session, site.base.id)
        with db.transaction() as session:
            assert session.get(Job, info["run_id"]).status == "cancelled"
        assert not site.worker.step()
        for endpoint in (base + "/overview", url, url + "/events", url + "/export"):
            assert client.get(endpoint).status_code == 404
        assert cleanup(db, site.runtime.store)["snapshots"] == 1
        assert client.get(site.url + "/overview").status_code == 200
        assert cleanup(db, site.runtime.store)["snapshots"] == 0


def test_withdraw_also_stops_followups_that_use_comparison_context(site, db):
    with site.client() as client:
        info = start(
            client, site, "Compare revisions", mode="compare", base_snapshot_id=site.base.id
        )
        assert site.worker.step()
        follow = start(client, site, n=2, conversation_id=info["conversation_id"])
        with db.transaction(write=True) as session:
            withdraw(session, site.base.id)
        assert not site.worker.step()
        with db.transaction() as session:
            assert session.get(Job, follow["run_id"]).status == "cancelled"
        assert client.get(site.url + "/overview").status_code == 200


def test_rebuild_contract_and_no_guest_data(site, db, monkeypatch):
    cfg = db.settings
    cfg.github_token = SecretStr("key-not-for-backup")
    cfg.model_key = SecretStr("remote-provider-secret")
    cfg.metrics_token = SecretStr("private-metrics-secret")
    cfg.model_url = "http://localhost:9000/private-host"
    other = seed(
        db,
        {"sub/data.py": "top_secret = 78\n"},
        project=Project(22, "member/unlisted", "main"),
        pinned=True,
    )
    with db.transaction(write=True) as session:
        guest, token = issue(session)
        session.add(
            Conversation(
                session_id=guest.id, snapshot_id=site.snap, title="guest-message-do-not-export"
            )
        )
    value = recovery.backup(db, "1" * 40, ["web=sha256:" + "e" * 64])
    data = json.loads(value)
    assert len(data["examples"]) == 2 and data["release"]["profiles"]
    assert {row["sha"] for row in data["examples"]} == {site.target.sha, site.base.sha}
    forbidden = (
        guest.id,
        token,
        other.id,
        other.sha,
        "unlisted",
        "top_secret",
        "guest-message",
        "key-not-for-backup",
        "remote-provider-secret",
        "private-metrics-secret",
        "private-host",
        "return order.tax",
        site.snap,
    )
    assert all(phrase.encode() not in value for phrase in forbidden)
    with pytest.raises(ValueError, match="checksum"):
        recovery.restore(db, value + b" ", checksum(value))
    with pytest.raises(ValueError, match="new migrated"):
        recovery.restore(db, value, checksum(value))
    data["release"]["schema"] = "0000"
    incompatible = canonical(data)
    with pytest.raises(ValueError, match="original release"):
        recovery.restore(db, incompatible, checksum(incompatible))


def test_restore_exact_manifest_and_reject_unknown_pin(db, monkeypatch):
    from tests.http import FILES, F

    project = Project(F.github_id, F.repo, "main")
    empty = recovery.backup(db, "a" * 40, [])
    bad = json.loads(empty)
    bad["examples"].append({"github_id": project.id, "sha": "0" * 40})
    body = canonical(bad)
    with pytest.raises(ValueError, match="Unknown"):
        recovery.restore(db, body, checksum(body))
    assert recovery.restore(db, empty, checksum(empty))["snapshots"] == 0

    # Simulate fresh public reads on both sides of the comparison.
    def prepare(instance, *, base, include):
        assert base and include == {(F.github_id, F.sha)}
        seed(instance, FILES, project=project, sha=F.sha, tag=F.tag)

    monkeypatch.setattr(recovery, "seed_examples", prepare)
    from repomind.config import Settings
    from repomind.store.db import Database

    directory = db.settings.data_dir / "origin"
    source = Database(
        Settings(_env_file=None, data_dir=directory, database_url="sqlite:///:memory:")
    )
    try:
        source.migrate()
        prepare(source, base=True, include={(F.github_id, F.sha)})
        manifest = recovery.backup(source, "a" * 40, [])
    finally:
        source.close()
    result = recovery.restore(db, manifest, checksum(manifest))
    assert result["snapshots"] == 1 and result["files"] == len(FILES)
    assert result["age_within_24h"] and result["rebuild_within_4h"]
    with db.transaction() as session:
        assert session.scalar(select(Snapshot.sha)) == F.sha


def test_empty_and_previous_release_migrations_preserve_job(db):
    cfg = Config(str(ROOT / "alembic.ini"))
    head = ScriptDirectory.from_config(cfg).get_current_head()

    def downgrade(version):
        with db.engine.begin() as conn:
            cfg.attributes["connection"] = conn
            command.downgrade(cfg, version)

    downgrade("base")
    schema = db.engine.dialect.default_schema_name
    assert not inspect(db.engine).has_table("sessions", schema=schema)
    db.migrate("0002")
    assert "traceparent" not in {
        x["name"] for x in inspect(db.engine).get_columns("jobs", schema=schema)
    }
    with db.transaction(write=True) as session:
        session.execute(
            text(
                "INSERT INTO jobs(id, request_id, kind, payload, status, stage, counters, event_seq, generation, "
                "created_at, deadline) VALUES ('old', 'legacy', 'build', '{}', 'queued', 'queued', '{}', 0, 0, :start, :end)"
            ),
            {"start": now().isoformat(), "end": (now() + timedelta(seconds=30)).isoformat()},
        )
    db.migrate()
    db.migrate()
    with db.transaction() as session:
        retained = session.get(Job, "old")
        assert retained.request_id == "legacy" and retained.traceparent is None
        assert session.scalar(text("SELECT version_num FROM alembic_version")) == head
