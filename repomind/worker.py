"""Database queue consumer. Run one or more dedicated processes alongside the API."""

from __future__ import annotations

import argparse
import logging
import signal
import threading
from collections.abc import Callable
from typing import Final

from repomind.config import Settings
from repomind.errors import Problem, timed_out
from repomind.ingest.service import build_import, resolve_import
from repomind.jobs import Lease, LostLease, Task, claim
from repomind.maintenance import cleanup
from repomind.runner.client import execute_test
from repomind.runs import execute_run
from repomind.runtime import Runtime
from repomind.store.db import Database
from repomind.telemetry import configure, observe

KINDS: Final = ("run", "import", "build", "test")
log = logging.getLogger("repomind.worker")


class Worker:
    def __init__(
        self,
        runtime: Runtime,
        kinds: tuple[str, ...] = KINDS,
        *,
        tests: Callable[[Task, Runtime], None] = execute_test,
    ):
        self.runtime = runtime
        self.kinds = kinds
        self.tests = tests
        self.stop = threading.Event()

    def process(self, lease: Lease) -> None:
        task = Task(self.runtime.db, lease)
        metadata = {
            "request_id": lease.request_id,
            "operation": lease.kind,
            "attempt": lease.generation,
        }
        try:
            with (
                observe(
                    "worker", lease.kind, request_id=lease.request_id, parent=lease.traceparent
                ) as sample,
                task.heartbeat(),
            ):
                sample.counts["attempt"] = lease.generation
                task.check()
                if lease.kind == "import":
                    resolve_import(task, self.runtime.github_for(task))
                elif lease.kind == "build":
                    build_import(
                        task,
                        self.runtime.github_for(task),
                        self.runtime.store,
                        self.runtime.encoder,
                    )
                elif lease.kind == "run":
                    execute_run(task, self.runtime)
                elif lease.kind == "test":
                    self.tests(task, self.runtime)
                else:
                    raise Problem(
                        "PROFILE_NOT_ALLOWED", "Нет разрешённого профиля для этого снимка.", 403
                    )
        except LostLease:
            log.info("worker.ownership_lost", extra=metadata)
        except Problem as error:
            if task.remaining() <= 0 and error.code != "TIMEOUT":
                error = timed_out()
            task.fail(error)
            log.warning("worker.failed", extra={**metadata, "code": error.code})
        except Exception as error:
            # Messages and tracebacks can include source, connector addresses or bound parameters.
            log.error(
                "worker.unexpected", extra={**metadata, "exception_type": type(error).__name__}
            )
            task.fail(Problem("PROCESSING_ERROR", "Операция прервана. Повторите попытку.", 503))
        else:
            log.info("worker.processed", extra=metadata)

    def step(self) -> bool:
        job = claim(self.runtime.db, self.kinds)
        if not job:
            return False
        self.process(job)
        return True

    def _clean(self) -> None:
        while not self.stop.is_set():
            try:
                totals = cleanup(self.runtime.db, self.runtime.store)
                if totals["snapshots"]:
                    self.runtime.cache.evict()
                log.info("cleanup.completed", extra=totals)
            except Exception as exc:
                log.error("cleanup.failed", extra={"exception_type": type(exc).__name__})
            self.stop.wait(600)

    def _consume(self) -> None:
        while not self.stop.is_set():
            try:
                if not self.step():
                    self.stop.wait(self.runtime.settings.poll_seconds)
            except Exception as exc:
                log.error("queue.unavailable", extra={"exception_type": type(exc).__name__})
                self.stop.wait(2)

    def serve(self, *, clean: bool = True, concurrency: int = 1) -> None:
        """One process, one resident encoder, one independent lease per consumer."""
        if not 1 <= concurrency <= 16:
            raise ValueError("Worker concurrency must be between 1 and 16")
        consumers: list[threading.Thread] = []
        cleaner = threading.Thread(target=self._clean, name="retention", daemon=True)
        if clean:
            cleaner.start()
        try:
            for index in range(1, concurrency):
                thread = threading.Thread(target=self._consume, name=f"queue-{index}")
                thread.start()
                consumers.append(thread)
            self._consume()
        finally:
            self.stop.set()
            for consumer in consumers:
                consumer.join()
            if clean:
                cleaner.join(timeout=10)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kinds", nargs="+", choices=KINDS, default=KINDS)
    parser.add_argument(
        "--concurrency",
        type=int,
        default=1,
        choices=range(1, 17),
        help="Number of independent consumers sharing this process",
    )
    parser.add_argument(
        "--no-cleanup", action="store_true", help="Use when another worker owns cleanup."
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    db = Database(Settings())
    configure(db.settings, "worker")
    try:
        worker = Worker(Runtime(db), tuple(args.kinds))
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: worker.stop.set())
        worker.serve(clean=not args.no_cleanup, concurrency=args.concurrency)
    finally:
        db.close()


if __name__ == "__main__":
    main()
