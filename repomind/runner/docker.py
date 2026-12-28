"""Run only on the dedicated executor host. No API or queue configuration is read."""

from __future__ import annotations

import json
import logging
import secrets
import subprocess
import threading
import time
from contextlib import suppress
from pathlib import Path

from repomind.runner.profiles import Data, Profile, canonical, checksum
from repomind.runner.reports import Output

log = logging.getLogger(__name__)


class IsolationError(Exception):
    pass


class Interrupted(Exception):
    def __init__(self, status: str):
        self.status = status
        super().__init__(status)


def _docker(*args: str, timeout: float = 5) -> bytes:
    try:
        proc = subprocess.run(
            ["docker", *args],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            check=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise IsolationError("Docker unavailable") from exc
    if proc.stderr.strip():
        raise IsolationError("Docker reported a warning")
    return proc.stdout


class DockerExecutor:
    def __init__(self, seccomp: Path):
        self.seccomp = seccomp.resolve(strict=True)
        self.blocked = False

    def verify(self, profile: Profile) -> None:
        if (
            self.blocked
            or checksum(canonical(json.loads(self.seccomp.read_text("utf-8")))) != profile.seccomp
        ):
            raise IsolationError("Check syscall profile or cleanup state")
        info = _docker(
            "info",
            "--format",
            "{{.OSType}} {{.Architecture}} {{.CgroupVersion}} {{.MemoryLimit}} {{.SwapLimit}} {{.CPUCfsQuota}} {{.PidsLimit}} {{json .SecurityOptions}}",
        ).decode()
        if not info.startswith("linux x86_64 2 true true true true ") or "name=seccomp" not in info:
            raise IsolationError("Required cgroup or syscall controls unavailable")
        image = json.loads(_docker("image", "inspect", profile.image))[0]
        config = image["Config"]
        if (
            image["Id"] != profile.image
            or config.get("Volumes")
            or config.get("User") != "65534:65534"
            or config.get("WorkingDir") != "/profile/project"
            or config.get("Entrypoint") != ["/usr/local/bin/python", "-IB", "/profile/driver.py"]
            or config.get("Cmd")
            or config.get("Healthcheck")
        ):
            raise IsolationError("Unexpected image configuration")

    def options(self, name: str, profile: Profile) -> list[str]:
        return [
            "create",
            "--rm",
            "--pull=never",
            "--name",
            name,
            "--hostname=checks",
            "--label=repomind.component=disposable-checks",
            "--network=none",
            "--read-only",
            "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=256m,mode=1777",
            "--cpus=1",
            "--memory=1g",
            "--memory-swap=1g",
            "--pids-limit=64",
            "--ipc=none",
            "--cgroupns=private",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges=true",
            "--security-opt=seccomp=" + str(self.seccomp),
            "--user=65534:65534",
            "--log-driver=none",
            "--ulimit=nofile=256:256",
            "--ulimit=core=0:0",
            "--stop-timeout=1",
            profile.image,
        ]

    @staticmethod
    def _confirm(name: str, profile: Profile) -> None:
        item = json.loads(_docker("container", "inspect", name))[0]
        config = item["HostConfig"]
        expected = {
            "NetworkMode": "none",
            "NanoCpus": 10**9,
            "PidsLimit": 64,
            "ReadonlyRootfs": True,
            "Memory": 2**30,
            "MemorySwap": 2**30,
            "IpcMode": "none",
            "CgroupnsMode": "private",
            "AutoRemove": True,
            "Privileged": False,
        }
        options = config.get("SecurityOpt") or []
        if (
            any(config.get(k) != v for k, v in expected.items())
            or item["Image"] != profile.image
            or config.get("Binds")
            or item.get("Mounts")
            or config.get("Devices")
            or config.get("CapAdd")
            or "ALL" not in config.get("CapDrop", [])
            or config["LogConfig"]["Type"] != "none"
            or set(config.get("Tmpfs", {})) != {"/tmp"}
            or not any(value.startswith("seccomp=") for value in options)
            or not any(value.startswith("no-new-privileges") for value in options)
        ):
            raise IsolationError("Container policy mismatch")

    def _destroy(self, name: str) -> None:
        def present() -> bool:
            return bool(
                _docker(
                    "container", "ls", "--all", "--quiet", "--filter", "name=^/" + name + "$"
                ).strip()
            )

        try:
            if present():
                # Automatic removal can win this race.
                with suppress(IsolationError):
                    _docker("container", "rm", "--force", name)
            if present():
                raise IsolationError("Container still present")
        except IsolationError:
            self.blocked = True
            raise

    def execute(self, profile: Profile, stop: threading.Event, seconds: float = 60) -> Data:
        deadline = time.monotonic() + min(seconds, profile.limits.wall_seconds)

        def check() -> None:
            if stop.is_set():
                raise Interrupted("cancelled")
            if time.monotonic() >= deadline:
                raise Interrupted("timed_out")

        check()
        self.verify(profile)
        check()
        name = "repomind-check-" + secrets.token_hex(14)
        try:
            _docker(*self.options(name, profile))
            self._confirm(name, profile)
            check()
            data = self._start(name, check, deadline)
            check()
            if "error" in data:
                raise IsolationError("Preflight failed: " + str(data.get("check", "driver"))[:40])
            raw = Output.model_validate(data)
            return {"output": raw.model_dump(by_alias=True)}
        finally:
            self._destroy(name)

    @staticmethod
    def _start(name, check, deadline) -> Data:
        with subprocess.Popen(
            ["docker", "container", "start", "--attach", name],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        ) as proc:
            captured = bytearray()
            overflow = threading.Event()

            def reader() -> None:
                if not proc.stdout:
                    return
                while part := proc.stdout.read(4096):
                    if len(captured) + len(part) > 128 * 1024:
                        overflow.set()
                        return
                    captured.extend(part)

            stream = threading.Thread(target=reader, daemon=True)
            stream.start()
            try:
                while proc.poll() is None:
                    check()
                    if overflow.is_set():
                        raise IsolationError("Output limit")
                    time.sleep(max(0, min(0.1, deadline - time.monotonic())))
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=2)
                stream.join(timeout=2)
            if proc.returncode in (137, 142, 152):
                raise Interrupted("timed_out" if proc.returncode in (142, 152) else "infra_error")
            if stream.is_alive() or overflow.is_set() or proc.returncode != 0:
                raise IsolationError("The test process failed")
            row = json.loads(captured)
            if not isinstance(row, dict):
                raise IsolationError("Invalid report")
            return row
