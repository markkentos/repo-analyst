"""Inside the one-shot test image only. No user arguments or plugin discovery."""

from __future__ import annotations

import contextlib
import errno
import io
import json
import os
import resource
import signal
import socket
import sys
import time
from pathlib import Path


def isolation() -> None:
    proc = Path("/proc/self/status").read_text()
    state = dict(line.split(":", 1) for line in proc.splitlines() if ":" in line)
    cap = int(state["CapEff"].strip(), 16)
    if (
        os.getuid() != 65534
        or os.getgid() != 65534
        or cap
        or int(state["NoNewPrivs"]) != 1
        or int(state["Seccomp"]) != 2
    ):
        raise RuntimeError("privilege policy")
    group = Path("/sys/fs/cgroup")
    for knob, value in {
        "cpu.max": "100000 100000",
        "pids.max": "64",
        "memory.max": "1073741824",
        "memory.swap.max": "0",
    }.items():
        if (group / knob).read_text().strip() != value:
            raise RuntimeError("resource policy")
    mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    tmp = next(line for line in mounts if line.split()[4] == "/tmp")
    if (
        not set(tmp.split()[5].split(",")) >= {"nodev", "noexec", "nosuid", "rw"}
        or " - tmpfs " not in tmp
    ):
        raise RuntimeError("scratch policy")
    disk = os.statvfs("/tmp")
    if (
        disk.f_frsize * disk.f_blocks > 256 * 1024 * 1024
        or not os.statvfs("/profile").f_flag & os.ST_RDONLY
    ):
        raise RuntimeError("storage policy")
    if Path("/var/run/docker.sock").exists() or Path("/run/containerd/containerd.sock").exists():
        raise RuntimeError("control socket")
    if {
        line.split(":")[0].strip() for line in Path("/proc/net/dev").read_text().splitlines()[2:]
    } != {"lo"}:
        raise RuntimeError("network policy")
    try:
        with socket.socket():
            raise RuntimeError("socket policy")
    except OSError as exc:
        if exc.errno != errno.EPERM:
            raise


class Checks:
    def __init__(self) -> None:
        self.collected: list[str] = []
        self.status: dict[str, str] = {}
        self.timing: dict[str, int] = {}

    def pytest_collection_finish(self, session):
        self.collected = [test.nodeid for test in session.items]

    def pytest_runtest_logreport(self, report):
        key = report.nodeid
        self.timing[key] = self.timing.get(key, 0) + round(report.duration * 1000)
        if report.failed:
            self.status[key] = "failed" if report.when == "call" else "error"
        elif report.skipped:
            self.status.setdefault(key, "skipped")
        elif report.when == "call":
            self.status.setdefault(key, "passed")

    def rows(self):
        return [
            {"name": name, "status": outcome, "duration_ms": self.timing[name]}
            for name, outcome in self.status.items()
        ]


def execute():
    started = time.monotonic()
    isolation()
    settings = json.loads(Path("/profile/input.json").read_text())
    if sys.version.split()[0] != settings["python"]:
        raise RuntimeError("interpreter policy")
    os.environ.clear()
    os.environ.update(settings["environment"])
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CPU, (54, 55))
    resource.setrlimit(resource.RLIMIT_FSIZE, (16 * 1024 * 1024,) * 2)
    # A second wall clock fence if the worker vanishes while the test is active.
    signal.setitimer(signal.ITIMER_REAL, 56)
    sys.path[0:0] = ["/profile/project/src", "/profile/lib"]
    import pytest

    checks = Checks()
    # Do not forward captured streams, exception messages or paths from pytest to the operator.
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        code = pytest.main(
            [
                "-p",
                "no:cacheprovider",
                "-p",
                "no:logging",
                "--disable-warnings",
                "-q",
                "--rootdir=/profile/project",
                "--capture=sys",
                "--tb=no",
                "--color=no",
                *settings["tests"],
            ],
            plugins=[checks],
        )
    return {
        "schema": settings["report"],
        "exit_code": int(code),
        "collected": checks.collected,
        "checks": checks.rows(),
        "duration_ms": round((time.monotonic() - started) * 1000),
        "isolation": "verified",
    }


if __name__ == "__main__":
    try:
        result = execute()
    except Exception as exc:
        result = {"error": type(exc).__name__}
        if isinstance(exc, RuntimeError) and str(exc).endswith("policy"):
            result["check"] = str(exc)
    sys.stdout.write(json.dumps(result, separators=(",", ":")) + "\n")
