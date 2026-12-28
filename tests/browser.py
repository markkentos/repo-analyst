"""Disposable browser-test API. No synthetic data or test controls in the shipping app."""

from __future__ import annotations

import os
import tempfile
import threading
import time
from pathlib import Path

import uvicorn

from repomind.api.app import create_app
from repomind.cli import seed_examples
from repomind.config import EXAMPLES, Limits, Settings
from repomind.ingest.content import Entry
from repomind.ingest.github import Project, Revision, missing_ref, unavailable
from repomind.runtime import Runtime
from repomind.store.db import Database
from repomind.worker import Worker
from tests.examples import ARCHIVES, fetch

EXAMPLE_FIXTURE = {
    "src/cart/one.py": "def duplicate():\r\n    return 'первая'\r\n",
    "src/cart/two.py": (
        "def wrap(fn): return fn\r\n\r\n@wrap\r\ndef duplicate():\r\n    return 'вторая'\r\n"
    ),
    "src/cart/discount.py": (
        "def discount(amount):\n    return amount * 0.05\n\n"
        "def price(amount):\n    return amount - discount(amount)\n"
    ),
    "src/cart/broken.py": "class Broken(:",
    "src/cart/.env": "SAMPLE=value",
    "src/cart/README.md": (
        "A demo with two duplicate names and prices.\n"
        '<img src="https://invalid.example/img" onerror="alert(1)">\n'
    ),
    "other/hidden.py": "print('not imported')",
    "README.md": "Shared catalog.\n",
}
CART = Project(8904, "sample/cart", "main")


class BrowserOrigin:
    """Replay visibility checks on six real upstream revisions and serve one small import."""

    requests = 0

    def project(self, name):
        for example in EXAMPLES:
            if example.repo.casefold() == name.casefold():
                return Project(example.github_id, example.repo, "main")
        if name.casefold() == CART.name:
            return CART
        raise unavailable()

    def resolve(self, url, ref):
        if ref == "missing":
            raise missing_ref()
        if ref == "slow":
            time.sleep(2)
        return Revision(self.project(url.split(".com/")[1]), "f" * 40)

    def acquire(self, rev, scope):
        if rev.project.id != CART.id:
            raise unavailable()
        return (
            Entry(p, "file", len(t.encode()), t.encode) for p, t in EXAMPLE_FIXTURE.items()
        ), True

    def history(self, revision, path, page, since):
        if page > 1:
            return []
        return [{"sha": revision.sha, "message": "Update example", "date": "2025-11-09T12:05:00Z"}]


class InteractiveWorker(Worker):
    def process(self, lease):
        # Make room for a deterministic disconnect and replay on fast CI machines.
        if lease.kind == "run":
            time.sleep(1.6)
        super().process(lease)


def serve(root: Path, archives: Path | None) -> None:
    for key in list(os.environ):
        if key.startswith("REPOMIND_"):
            del os.environ[key]
    db = Database(
        Settings(
            _env_file=None,
            database_url=f"sqlite:///{(root / 'browser.sqlite').as_posix()}",
            data_dir=root,
            origin="http://localhost:5181",
            poll_seconds=0.1,
            limits=Limits(requests_per_minute=2400),
        )
    )
    db.migrate()
    try:
        seed_examples(db, base=True, archives=archives)
        runtime = Runtime(db, github=BrowserOrigin)
        worker = InteractiveWorker(runtime)
        thread = threading.Thread(target=worker.serve, kwargs={"clean": False}, daemon=True)
        thread.start()
        try:
            uvicorn.run(create_app(runtime), host="127.0.0.1", port=18087, access_log=False)
        finally:
            worker.stop.set()
            thread.join(timeout=10)
    finally:
        db.close()


if __name__ == "__main__":
    source = os.environ.get("REPOMIND_E2E_ARCHIVES")
    if not source:
        fetch()
    root = Path(".data/browser")
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="repomind-", dir=root.resolve()) as directory:
        serve(Path(directory), Path(source) if source else ARCHIVES)
