"""Replay a pinned project only inside a disposable, loopback-only load stand."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from repomind.config import EXAMPLES, Example, Limits
from repomind.ingest.content import archive_entries, filter_entries
from repomind.ingest.github import GitHub
from repomind.ingest.service import github_for_task
from repomind.jobs import Task
from repomind.runtime import Runtime
from repomind.store.db import Database


@dataclass(frozen=True)
class Archive:
    pin: Example
    data: bytes = field(repr=False)

    @classmethod
    def load(cls, root: Path, pin: Example) -> Archive:
        if pin not in EXAMPLES:
            raise ValueError("Only pinned examples may be replayed")
        limits = Limits()
        with (root / f"{pin.sha}.tar.gz").open("rb") as file:
            data = file.read(limits.archive_bytes + 1)
        # Verify the pax comment, bounds, integrity and the project's license before timing.
        docs, coverage = filter_entries(archive_entries(data, pin.sha, limits), "", limits)
        if coverage.report()["errors"] or not any(doc.path == pin.license_path for doc in docs):
            raise ValueError("Incomplete pinned archive")
        return cls(pin, data)

    @property
    def metadata(self) -> dict[str, str | int]:
        return {"sha256": hashlib.sha256(self.data).hexdigest(), "bytes": len(self.data)}

    def replay(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        root = f"https://api.github.com/repos/{self.pin.repo}"
        download = f"https://codeload.github.com/{self.pin.repo}/tar.gz/{self.pin.sha}"
        if request.method != "GET" or "Authorization" in request.headers:
            raise ValueError("Unexpected upstream request")
        if url == root:
            return httpx.Response(
                200, json={"id": self.pin.github_id, "full_name": self.pin.repo, "private": False}
            )
        if url == f"{root}/git/commits/{self.pin.sha}":
            return httpx.Response(200, json={"sha": self.pin.sha})
        if url == f"{root}/tarball/{self.pin.sha}":
            return httpx.Response(302, headers={"location": download})
        if url == download:
            return httpx.Response(200, content=self.data)
        raise ValueError("Request outside the pinned replay")


class ArchiveRuntime(Runtime):
    def __init__(self, db: Database, archive: Archive) -> None:
        if db.settings.github_token or db.settings.public:
            raise ValueError("Replay is restricted to private test stands without credentials")
        self.transport = httpx.MockTransport(archive.replay)
        super().__init__(db, github=lambda: GitHub(db.settings, transport=self.transport))

    def github_for(self, task: Task) -> GitHub:
        # Keep the regular deadline, attempt counter, guest checks and cancellation path.
        client = github_for_task(self.settings, task)
        client.transport = self.transport
        return client
