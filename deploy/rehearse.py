"""Take a sanitized Compose backup. Optionally rehearse recovery on disposable isolated volumes."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import secrets
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def docker(*args: str, data: bytes = b"") -> bytes:
    return subprocess.check_output(["docker", *args], input=data, cwd=ROOT)


def instance(project: str, *args: str, data: bytes = b"") -> bytes:
    return docker("compose", "-p", project, "-f", "compose.yaml", *args, data=data)


def running() -> tuple[str, list[str]]:
    images: dict[str, str] = {}
    revisions = set()
    for service in ("web", "api", "worker", "answers", "db"):
        ids = instance("repomind", "ps", "-q", service).decode().split()
        if not ids:
            raise SystemExit(f"Start {service} before backing up.")
        for cid in ids:
            image = docker("inspect", "-f", "{{.Image}}", cid).decode().strip()
            role = service if service in ("web", "db") else "app"
            if images.setdefault(role, image) != image:
                raise SystemExit("Finish the rollout before backing up.")
            if role != "db":
                revision = (
                    docker(
                        "image",
                        "inspect",
                        "-f",
                        '{{index .Config.Labels "org.opencontainers.image.revision"}}',
                        image,
                    )
                    .decode()
                    .strip()
                )
                revisions.add(revision)
    if len(revisions) != 1 or not re.fullmatch("[a-f0-9]{40}", next(iter(revisions))):
        raise SystemExit("Build both images from one clean commit using python deploy/start.py.")
    return revisions.pop(), [f"{name}={image}" for name, image in sorted(images.items())]


def snapshot(folder: Path) -> tuple[bytes, str]:
    revision, images = running()
    options = ["--revision", revision]
    for item in images:
        options.extend(["--image", item])
    body = instance(
        "repomind", "exec", "-T", "worker", "python", "-m", "repomind.recovery", "backup", *options
    )
    if json.loads(body)["revision"] != revision:
        raise SystemExit("Unexpected backup revision")
    digest = hashlib.sha256(body).hexdigest()
    folder.mkdir(parents=True, mode=0o700)
    (folder / "release.json").write_bytes(body)
    (folder / "SHA256SUMS").write_text(f"{digest}  release.json\n", encoding="ascii")
    sys.stdout.write(f"Backup saved to {folder} ({digest})\n")
    return body, digest


def drill(body: bytes, digest: str, folder: Path) -> None:
    name = "repomind-drill-" + secrets.token_hex(8)
    if (
        instance(name, "ps", "--all", "--quiet").strip()
        or docker(
            "volume", "ls", "--filter", f"label=com.docker.compose.project={name}", "-q"
        ).strip()
    ):
        raise SystemExit("Drill namespace already exists")
    start = time.monotonic()
    try:
        instance(name, "up", "--no-build", "--wait", "--wait-timeout", "120", "db")
        instance(name, "run", "--no-deps", "--rm", "-T", "migrate")
        response = instance(
            name,
            "run",
            "--no-deps",
            "--rm",
            "-T",
            "worker",
            "python",
            "-m",
            "repomind.recovery",
            "restore",
            "--sha256",
            digest,
            data=body,
        )
        result = json.loads(response)
        result["elapsed_with_boot_seconds"] = round(time.monotonic() - start, 3)
        result["all_six_ready"] = result["snapshots"] == 6 and all(
            item["status"] == "ready" for item in json.loads(body)["examples"]
        )
        result["within_objectives"] = (
            result["age_within_24h"] and result["elapsed_with_boot_seconds"] <= 14400
        )
        output = json.dumps(result, indent=2, ensure_ascii=False) + "\n"
        (folder / "rehearsal.json").write_text(output, encoding="utf-8")
        sys.stdout.write(output)
        if not result["all_six_ready"] or not result["within_objectives"]:
            raise SystemExit("Drill did not meet the release criteria")
    finally:
        # Only the fresh random drill project owns these resources. Never touch the live volumes.
        instance(name, "down", "--volumes", "--timeout", "15")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--drill",
        action="store_true",
        help="Rehydrate the examples via GitHub in a disposable database",
    )
    parser.add_argument("--directory", type=Path, default=ROOT / ".data" / "backups")
    args = parser.parse_args()
    folder = args.directory / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    try:
        body, digest = snapshot(folder)
        if args.drill:
            drill(body, digest, folder)
    except subprocess.CalledProcessError as exc:
        raise SystemExit(exc.returncode) from None


if __name__ == "__main__":
    main()
