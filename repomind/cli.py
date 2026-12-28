"""Administrative commands. Run on the operator host, never through guest HTTP routes."""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any

from sqlalchemy import select

from repomind.billing import settle
from repomind.config import EXAMPLES, Settings
from repomind.errors import Problem, integrity_error, not_found
from repomind.ingest.content import archive_entries
from repomind.ingest.github import GitHub, Project, Revision
from repomind.ingest.service import prepare
from repomind.maintenance import cleanup, withdraw
from repomind.search.encoders import make_encoder
from repomind.store.blobs import storage
from repomind.store.db import Database
from repomind.store.index import PUBLISHED
from repomind.store.schema import Repository, Reservation, Snapshot

log = logging.getLogger("repomind.cli")


def seed_examples(
    db: Database,
    *,
    base: bool,
    only: str | None = None,
    archives: Path | None = None,
    include: set[tuple[int, str]] | None = None,
) -> None:
    settings = db.settings
    store = storage(settings)
    encoder = make_encoder(settings)
    if archives and settings.public:
        raise ValueError("Public mode requires a fresh upstream visibility check and download")
    for item in EXAMPLES:
        if only and item.name.lower() != only.lower():
            continue
        editions = [(item.tag, item.sha)]
        if base:
            editions.append((item.base_tag, item.base_sha))
        for tag, sha in editions:
            if include is not None and (item.github_id, sha) not in include:
                continue
            log.info("Preparing %s %s (%s)", item.repo, tag, sha)
            github = GitHub(settings)
            if archives:
                rev = Revision(Project(item.github_id, item.repo, ""), sha)

                def acquire(rev: Revision, scope: str):
                    assert archives
                    raw = (archives / (rev.sha + ".tar.gz")).read_bytes()
                    return archive_entries(raw, rev.sha, settings.limits), True
            else:
                rev = github.resolve("https://github.com/" + item.repo, sha)
                if rev.project.id != item.github_id or rev.sha != sha:
                    raise integrity_error()
                acquire = github.acquire

            def progress(stage: str, values: dict[str, Any]) -> None:
                if values.get("complete"):
                    log.info("  %s %s", stage, json.dumps(values, sort_keys=True))

            result = prepare(db, store, rev, tag, acquire, encoder=encoder, progress=progress)
            log.info(
                "  %s %s files=%s",
                result.status,
                result.id,
                result.manifest["coverage"]["admitted"],
            )


def pin(db: Database, snapshot_id: str, enabled: bool) -> None:
    with db.transaction(write=True) as session:
        snapshot = session.get(Snapshot, snapshot_id, with_for_update=True)
        if not snapshot or snapshot.status not in PUBLISHED:
            raise not_found()
        snapshot.pinned = enabled


def main() -> None:
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    log.setLevel(logging.INFO)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("migrate", help="Apply schema migrations")
    bootstrap = commands.add_parser("seed", help="Prepare approved public examples")
    bootstrap.add_argument(
        "--with-base", action="store_true", help="Include the previous tags for comparisons"
    )
    bootstrap.add_argument("--only", choices=[e.name.lower() for e in EXAMPLES])
    bootstrap.add_argument(
        "--archives",
        type=Path,
        help="Local development only. Directory of trusted <sha>.tar.gz files",
    )
    commands.add_parser("cleanup", help="Run one retention and orphan cleanup pass")
    commands.add_parser("list", help="Show snapshots and their pinning status")
    commands.add_parser("reservations", help="List outstanding holds for invoice reconciliation")
    for command in ("pin", "unpin", "withdraw"):
        commands.add_parser(command).add_argument("snapshot_id")
    reconcile = commands.add_parser(
        "settle", help="Reconcile a provider reservation after checking the invoice"
    )
    reconcile.add_argument("reservation_id")
    reconcile.add_argument("microdollars", type=int)
    args = parser.parse_args()
    settings = Settings()
    db = Database(settings)
    try:
        if args.action == "migrate":
            db.migrate()
        elif args.action == "seed":
            db.migrate()
            seed_examples(db, base=args.with_base, only=args.only, archives=args.archives)
        elif args.action == "cleanup":
            log.info("%s", cleanup(db, storage(settings)))
        elif args.action == "list":
            with db.transaction() as session:
                for snap, repo in session.execute(
                    select(Snapshot, Repository).join(Repository).order_by(Snapshot.created_at)
                ):
                    log.info(
                        "%s %s %s %s %s %s",
                        snap.id,
                        repo.name,
                        snap.sha,
                        snap.scope or "/",
                        snap.status,
                        "pinned" if snap.pinned else "",
                    )
        elif args.action in {"pin", "unpin"}:
            pin(db, args.snapshot_id, args.action == "pin")
        elif args.action == "withdraw":
            with db.transaction(write=True) as session:
                withdraw(session, args.snapshot_id)
        elif args.action == "reservations":
            with db.transaction() as session:
                for hold in session.scalars(
                    select(Reservation)
                    .where(Reservation.status != "settled")
                    .order_by(Reservation.created_at)
                ):
                    log.info(
                        "%s %s %s %d",
                        hold.id,
                        hold.status,
                        hold.created_at.isoformat(),
                        hold.amount,
                    )
        elif args.action == "settle":
            settle(db, args.reservation_id, args.microdollars)
    except Problem as exc:
        parser.exit(1, f"{exc.code} {exc.message}\n")
    finally:
        db.close()


if __name__ == "__main__":
    main()
