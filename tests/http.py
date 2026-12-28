"""A real ASGI client backed by a disposable index and a deterministic public origin."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import pytest
from fastapi.testclient import TestClient

from repomind.api.app import create_app
from repomind.api.security import PREFIX
from repomind.config import EXAMPLES
from repomind.ingest.content import Entry
from repomind.ingest.github import Project, Revision, github_error, missing_ref, unavailable
from repomind.runtime import Runtime
from repomind.store.schema import Snapshot
from repomind.worker import Worker
from tests.conftest import seed

F = EXAMPLES[0]
FILES = {
    "src/demo/__init__.py": "from .cart import total\n",
    "src/demo/cart.py": "def tax(order):\r\n    return order.tax\r\n\r\ndef total(order):\r\n    if order:\r\n        return order.price + tax(order)\r\n    raise ValueError()\r\n",
    "src/demo/a.py": "from .cart import total\ndef checkout(order): return total(order)\n",
    "docs/note + copy.md": "# Testing\n\nProject usage notes for the shopping cart.\n",
    "tests/test_total.py": "from demo.cart import total\ndef test_total(): assert total(1) == 1",
    "README.md": "# Example\n\nA public example used for API contract tests.\n",
}


class Origin:
    requests = 0
    lookups = 0
    visible = True
    offline = False

    def project(self, name):
        self.lookups += 1
        if self.offline:
            raise github_error(17)
        if not self.visible:
            raise unavailable()
        return (
            Project(F.github_id, F.repo, "main")
            if name.lower() == F.repo.lower()
            else Project(724, "sample/notes", "main")
        )

    def resolve(self, url, ref):
        if ref == "missing":
            raise missing_ref()
        return Revision(self.project(url.split(".com/")[1]), "c" * 40)

    def acquire(self, rev, scope):
        return iter(Entry(p, "file", len(t.encode()), t.encode) for p, t in FILES.items()), True

    def history(self, revision, path, page, since):
        return [
            {"sha": f"{n:040x}", "date": "2025-02-02T18:09:10Z", "message": f"change {n}"}
            for n in range(20 * (page - 1), min(20 * page, 23))
        ]


@dataclass
class Site:
    runtime: Runtime
    source: Origin
    target: Snapshot
    base: Snapshot
    worker: Worker

    @property
    def snap(self):
        return self.target.id

    @property
    def url(self):
        return PREFIX + "/snapshots/" + self.snap

    @contextmanager
    def client(self, init: bool = True) -> Iterator[TestClient]:
        with TestClient(create_app(self.runtime), base_url="https://testserver") as client:
            client.headers["origin"] = self.runtime.settings.origin
            if init:
                response = client.get(PREFIX + "/session")
                assert response.status_code == 200, response.text
                client.headers["X-CSRF-Token"] = response.json()["csrf_token"]
            yield client


@pytest.fixture
def site(db):
    origin = Origin()
    runtime = Runtime(db, github=lambda: origin)
    project = Project(F.github_id, F.repo, "main")
    target = seed(db, FILES, sha=F.sha, tag=F.tag, project=project)
    base = seed(
        db,
        {**FILES, "src/demo/cart.py": "def total(): return 42\n"},
        sha=F.base_sha,
        tag=F.base_tag,
        project=project,
    )
    return Site(runtime, origin, target, base, Worker(runtime))
