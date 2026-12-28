"""Disposable DBs and an ordinary local Uvicorn/worker pair for load tests."""

from __future__ import annotations

import os
import socket
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal
from uuid import uuid4

import uvicorn
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from repomind.api.app import create_app
from repomind.config import Settings
from repomind.runtime import Runtime
from repomind.store.db import Database
from repomind.worker import Worker


@contextmanager
def _url(root: Path, postgres: bool) -> Iterator[str]:
    if not postgres:
        yield f"sqlite:///{(root / 'cold.sqlite').as_posix()}"
        return
    address = make_url(os.environ["REPOMIND_TEST_DATABASE"])
    if (
        address.drivername != "postgresql+psycopg"
        or not (address.database or "").endswith("_test")
        or address.host not in ("127.0.0.1", "localhost", "::1")
        or address.query
    ):
        raise ValueError("A local PostgreSQL test DB without URL parameters is required")
    engine = create_engine(address, hide_parameters=True)
    name = "load_" + uuid4().hex
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            conn.execute(text(f'CREATE SCHEMA "{name}"'))
        try:
            yield address.update_query_dict(
                {"options": f"-csearch_path={name},public"}
            ).render_as_string(hide_password=False)
        finally:
            # Drop only the unpredictable schema allocated by this invocation.
            with engine.begin() as conn:
                conn.execute(text(f'DROP SCHEMA "{name}" CASCADE'))
    finally:
        engine.dispose()


@contextmanager
def fresh(postgres: bool, encoder: Literal["features", "qwen"]) -> Iterator[Database]:
    with (
        tempfile.TemporaryDirectory(prefix="repomind-cold-") as work,
        _url(Path(work), postgres) as url,
    ):
        settings = Settings(
            _env_file=None,
            data_dir=Path(work),
            database_url=url,
            public=False,
            github_token=None,
            object_bucket=None,
            generator="disabled",
            runner_url=None,
            encoder=encoder,
            origin="http://localhost:5182",
            otlp_endpoint=None,
        )
        db = Database(settings)
        try:
            db.migrate()
            if postgres:
                with db.transaction() as s:
                    current = s.scalar(text("select current_schema()"))
                    if current is None or not str(current).startswith("load_"):
                        raise ValueError("Unexpected schema")
            yield db
        finally:
            db.close()


@contextmanager
def serve(
    runtime: Runtime, kinds: tuple[str, ...] = ("import", "build"), *, workers: int = 1
) -> Iterator[str]:
    if not 1 <= workers <= 16:
        raise ValueError("Invalid worker count")
    worker = Worker(runtime, kinds)
    config = uvicorn.Config(
        create_app(runtime),
        host="127.0.0.1",
        port=0,
        access_log=False,
        log_level="error",
        log_config=None,
        ws="none",
    )
    server = uvicorn.Server(config)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        api = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        jobs = threading.Thread(
            target=worker.serve, kwargs={"clean": False, "concurrency": workers}, daemon=True
        )
        api.start()
        jobs.start()
        try:
            end = time.monotonic() + 15
            while not server.started:
                if not api.is_alive() or time.monotonic() >= end:
                    raise RuntimeError("Test ASGI server unavailable")
                time.sleep(0.01)
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            worker.stop.set()
            api.join(10)
            jobs.join(runtime.settings.limits.import_seconds + 5)
            if jobs.is_alive() or api.is_alive():
                raise RuntimeError("Server did not shut down")
