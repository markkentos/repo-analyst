"""Copy only release state. Recreate approved snapshots through the normal importer."""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime
from typing import Any

from sqlalchemy import select, text

from repomind import __version__, billing
from repomind.cli import seed_examples
from repomind.config import EXAMPLES, PROMPT_VERSION, TOOL_VERSION, Settings
from repomind.errors import Problem
from repomind.models import MODELS
from repomind.ops import report
from repomind.runner.profiles import canonical, checksum, profiles
from repomind.store.blobs import storage
from repomind.store.db import ROOT, Database
from repomind.store.index import PUBLISHED
from repomind.store.schema import Guest, Job, Repository, Snapshot, SourceFile, now

type Data = dict[str, Any]
FORMAT = "repomind-release/1"
MAX_BYTES = 16 * 1024 * 1024
PINS = {(item.github_id, sha): item for item in EXAMPLES for sha in (item.sha, item.base_sha)}
IMAGE = re.compile(r"(app|web|db|model)=sha256:[a-f0-9]{64}")


def release(db: Database) -> Data:
    cfg = db.settings
    with db.transaction() as session:
        schema = session.scalar(text("SELECT version_num FROM alembic_version"))
    # Include the source of the instructions as part of the compatibility fingerprint.
    paths = (
        "agent/provider.py",
        "agent/workflow.py",
        "agent/evidence.py",
        "agent/tools.py",
        "examples.json",
    )
    return {
        "version": __version__,
        "schema": schema,
        "prompt": PROMPT_VERSION,
        "tools": TOOL_VERSION,
        "index": cfg.index_version,
        "components": cfg.versions,
        "locked_models": MODELS,
        "dependencies": checksum((ROOT / "uv.lock").read_bytes()),
        "checksums": {name: checksum((ROOT / "repomind" / name).read_bytes()) for name in paths},
        "profiles": [
            item.model_dump(mode="json", exclude={"environment"})
            for item in profiles(cfg.profiles_path).values()
        ],
    }


def inventory(db: Database, *, verify_files: bool = False) -> list[Data]:
    store = storage(db.settings)
    result: list[Data] = []
    with db.transaction() as session:
        query = (
            select(Snapshot, Repository.external_id)
            .join(Repository)
            .where(
                Snapshot.status.in_(PUBLISHED),
                Snapshot.index_version == db.settings.index_version,
                Repository.accessible.is_(True),
                Snapshot.pinned.is_(True),
                Snapshot.scope == "",
            )
            .order_by(Repository.external_id, Snapshot.sha)
        )
        for snap, github_id in session.execute(query):
            item = PINS.get((github_id, snap.sha))
            if not item:
                continue
            files = []
            for path, digest, lines, state in session.execute(
                select(SourceFile.path, SourceFile.digest, SourceFile.line_count, SourceFile.status)
                .where(SourceFile.snapshot_id == snap.id)
                .order_by(SourceFile.path)
            ):
                if verify_files:
                    store.get(digest)
                files.append([path, digest, lines, state])
            manifest = snap.manifest
            if len(files) != manifest["coverage"]["admitted"]:
                raise ValueError("File manifest is incomplete")
            result.append(
                {
                    "name": item.name,
                    "repo": item.repo,
                    "github_id": github_id,
                    "sha": snap.sha,
                    "tag": item.tag if item.sha == snap.sha else item.base_tag,
                    "status": snap.status,
                    # The target database may use a different locale for path ordering.
                    "files": sorted(files, key=lambda row: str(row[0])),
                    "index": {
                        key: manifest[key]
                        for key in (
                            "channels",
                            "warnings",
                            "coverage",
                            "tokens",
                            "chunks",
                            "nodes",
                            "edges",
                            "unresolved",
                        )
                    },
                }
            )
    return result


def backup(db: Database, revision: str, images: list[str]) -> bytes:
    if not re.fullmatch("[a-f0-9]{40}", revision) or any(
        not IMAGE.fullmatch(value) for value in images
    ):
        raise ValueError("Invalid source revision or image reference")
    cfg = db.settings
    settings = cfg.model_dump(
        mode="json",
        include={
            "public",
            "limits",
            "generator",
            "model_name",
            "encoder",
            "encoder_revision",
            "index_revision",
            "rrf_k",
            "poll_seconds",
            "heartbeat_seconds",
            "lease_seconds",
            "input_price",
            "cached_price",
            "output_price",
            "price_date",
            "daily_budget",
            "session_budget",
            "run_budget",
        },
    )
    settings["storage"] = "s3" if cfg.object_bucket else "local"
    settings["runner_configured"] = bool(cfg.runner_url)
    settings["reranking"] = bool(cfg.reranker_dir)
    document = {
        "format": FORMAT,
        "created_at": now().isoformat(),
        "revision": revision,
        "images": sorted(images),
        "release": release(db),
        "settings": settings,
        "examples": inventory(db, verify_files=True),
        "aggregates": report(db),
    }
    body = canonical(document)
    if len(body) > MAX_BYTES:
        raise ValueError("Backup is too large")
    return body


def restore(db: Database, body: bytes, digest: str) -> Data:
    start = time.monotonic()
    if len(body) > MAX_BYTES or checksum(body) != digest:
        raise ValueError("Invalid backup length or checksum")
    doc = json.loads(body)
    if doc["format"] != FORMAT or doc["release"] != release(db):
        raise ValueError("Use the original release, migrations, profiles and index version")
    created = datetime.fromisoformat(doc["created_at"])
    age = (now() - created).total_seconds()
    if age < -60:
        raise ValueError("Invalid backup creation time")
    if db.settings.generator == "remote" and billing.enabled(db.settings):
        raise ValueError("Disable paid generation until reservations are reconciled")
    allowed = {(ex["github_id"], ex["sha"]) for ex in doc["examples"]}
    if not allowed <= PINS.keys() or len(allowed) != len(doc["examples"]):
        raise ValueError("Unknown or duplicate example")
    with db.transaction() as session:
        if any(session.scalar(select(model.id).limit(1)) for model in (Guest, Repository, Job)):
            raise ValueError("Restore requires a new migrated database with no guest activity")
    # Never execute data from the backup, accept credentials or use URLs from it.
    # This fetches the exact commit from a known public upstream and checks the GitHub id.
    seed_examples(db, base=True, include=allowed)
    current = inventory(db, verify_files=True)
    if current != doc["examples"]:
        raise ValueError("Rebuilt snapshots differ. Keep the replacement offline")
    duration = time.monotonic() - start
    return {
        "revision": doc["revision"],
        "backup_sha256": digest,
        "snapshots": len(current),
        "files": sum(len(ex["files"]) for ex in current),
        "snapshot_digests": [
            {"sha": ex["sha"], "manifest": checksum(canonical(ex))} for ex in current
        ],
        "age_at_start_seconds": round(age, 3),
        "rebuild_seconds": round(duration, 3),
        "age_within_24h": age <= 86400,
        "rebuild_within_4h": duration <= 14400,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="action", required=True)
    make = modes.add_parser("backup", help="Write a UTF-8 manifest to stdout")
    make.add_argument("--revision", required=True)
    make.add_argument("--image", action="append", default=[])
    replay = modes.add_parser("restore", help="Verify stdin and rebuild in a new database")
    replay.add_argument("--sha256", required=True, help="Digest from the trusted backup inventory")
    args = parser.parse_args()
    db = Database(Settings())
    try:
        if args.action == "backup":
            sys.stdout.buffer.write(backup(db, args.revision, args.image))
        else:
            body = sys.stdin.buffer.read(MAX_BYTES + 1)
            sys.stdout.buffer.write(canonical(restore(db, body, args.sha256)) + b"\n")
    except Problem as exc:
        parser.exit(1, f"{exc.code}\n")
    except (ValueError, TypeError, KeyError, OSError) as exc:
        parser.exit(
            1,
            f"Recovery failed ({type(exc).__name__}). Check checksum, versions, access and empty target.\n",
        )
    finally:
        db.close()


if __name__ == "__main__":
    main()
