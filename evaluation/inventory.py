"""Verify every expected range against the complete index and the content-addressed file."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from sqlalchemy import func, select

from evaluation.cards import ROOT, Card, load_cards
from repomind.config import Settings
from repomind.errors import Problem
from repomind.runner.profiles import canonical, checksum
from repomind.search.corpus import Corpus, Data
from repomind.store.blobs import storage
from repomind.store.db import Database
from repomind.store.schema import Embedding, Repository, Snapshot


class Bank:
    def __init__(self, db: Database):
        if db.settings.public:
            raise ValueError("Use a separate offline evaluation database")
        self.db = db
        self.store = storage(db.settings)
        self.items: dict[tuple[str, str], Corpus] = {}

    def open(self, repo: str, sha: str) -> Corpus:
        if cached := self.items.get((repo, sha)):
            return cached
        with self.db.transaction() as session:
            pair = session.execute(
                select(Snapshot, Repository)
                .join(Repository)
                .where(
                    Repository.accessible.is_(True),
                    Repository.name == repo,
                    Snapshot.index_version == self.db.settings.index_version,
                    Snapshot.scope == "",
                    Snapshot.sha == sha,
                    Snapshot.status.in_(("ready", "partial")),
                    Snapshot.pinned.is_(True),
                )
            ).one_or_none()
            if pair is None:
                raise ValueError(f"{repo} {sha} is missing, unpinned or incompatible")
            snap, repo_row = pair
            n = session.scalar(
                select(func.count()).select_from(Embedding).where(Embedding.snapshot_id == snap.id)
            )
        material = Corpus(self.db, self.store, snap, repo_row)
        if (
            len(material.files) != snap.manifest["coverage"]["admitted"]
            or len(material.fragments) != snap.manifest["chunks"]
            or n != len(material.fragments)
            or "vector" not in snap.manifest["channels"]
        ):
            raise ValueError(f"{repo} {sha} is incomplete")
        self.items[(repo, sha)] = material
        return material

    def check(self, cards: list[Card]) -> None:
        for card in cards:
            self.open(card.repo, card.sha)
            if card.base_sha:
                self.open(card.repo, card.base_sha)
            for loc in [*card.ranges(), *card.distractors]:
                source = self.open(card.repo, loc.sha or card.sha)
                try:
                    for start in range(loc.start, loc.end + 1, 120):
                        source.read(loc.path, start, min(loc.end, start + 119))
                except Problem as exc:
                    raise ValueError(
                        f"Unusable reference {card.id} / {loc.path}:{loc.start}-{loc.end}"
                    ) from exc
                if loc.path.endswith(".py") and source.file(loc.path).status != "parsed":
                    raise ValueError(f"Text-only reference in {card.id} / {loc.path}")
            if card.target:
                source = self.open(card.repo, card.sha)
                hits = [
                    n
                    for n in source.nodes.values()
                    if n.qualname == card.target or card.target.endswith("." + n.qualname)
                ]
                if not any(
                    n.path == r.path and n.start_line <= r.start <= n.end_line
                    for n in hits
                    for r in card.ranges()
                ):
                    raise ValueError(f"Definition mismatch in {card.id}: {card.target}")

    def manifest(self, cards: list[Card]) -> Data:
        result: list[Data] = []
        for (repo, sha), c in sorted(self.items.items()):
            manifest = c.snapshot.manifest
            files = []
            for path, file in sorted(c.files.items()):
                self.store.get(file.digest)
                files.append([path, file.line_count, file.digest, file.status])
            result.append(
                {
                    "repo": repo,
                    "url": "https://github.com/" + repo,
                    "github_id": c.repo.external_id,
                    "sha": sha,
                    "tag": c.snapshot.tag,
                    "side": "target"
                    if any(q.sha == sha and q.repo == repo for q in cards)
                    else "base",
                    "status": c.snapshot.status,
                    "files": files,
                    "manifest_sha256": checksum(canonical(files)),
                    **{
                        k: manifest[k]
                        for k in (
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
        return {
            "selected": "2026-12-28",
            "policy": "repomind/ingest/content.py",
            "scope": "",
            "file_fields": ["path", "lines", "sha256", "status"],
            "fingerprint": self.db.settings.index_version,
            "index": self.db.settings.versions,
            "tasks": len(cards),
            "facts": sum(len(c.facts) for c in cards),
            "dataset_sha256": checksum(canonical([c.model_dump(mode="json") for c in cards])),
            "snapshots": result,
        }


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cards", type=Path, default=ROOT / "tuning.json")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    db = Database(Settings())
    try:
        cards = load_cards(args.cards)
        bank = Bank(db)
        bank.check(cards)
        manifest = bank.manifest(cards)
        write_json(args.out, manifest)
        sys.stdout.write(
            f"{len(cards)} tasks, {manifest['facts']} facts, {len(bank.items)} revisions validated.\n"
        )
    finally:
        db.close()


if __name__ == "__main__":
    main()
