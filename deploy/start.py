"""Start a local, loopback-only Compose instance. Only the standard library is needed."""

from __future__ import annotations

import argparse
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SECRET_DIR = ROOT / ".data" / "compose"
NEEDED = ("postgres_password", "app_password", "owner_password", "owner.env", "app.env")


def create_secrets(path: Path) -> None:
    if path.exists():
        if not path.is_dir() or path.is_symlink() or any(not (path / n).is_file() for n in NEEDED):
            raise SystemExit("Incomplete Compose credentials. Restore them before starting.")
        return
    path.mkdir(parents=True, mode=0o700)
    passwords = {key: secrets.token_hex(32) for key in NEEDED[:3]}
    files = {**passwords}
    for role in ("owner", "app"):
        password = passwords[role + "_password"]
        files[role + ".env"] = (
            f"REPOMIND_DATABASE_URL=postgresql+psycopg://repomind_{role}:{password}@db:5432/repomind\n"
        )
    files["app.env"] += (
        "REPOMIND_ORIGIN=http://localhost:8787\n"
        "REPOMIND_PUBLIC=false\n"
        "REPOMIND_GENERATOR=extractive\n"
        "REPOMIND_ENCODER=features\n"
        "REPOMIND_METRICS_TOKEN=" + secrets.token_urlsafe(36) + "\n"
    )
    for name in NEEDED:
        target = path / name
        with target.open("x", encoding="utf-8", newline="\n") as out:
            out.write(files[name])
        if os.name == "posix":
            # Parent is 0700. Compose bind-mounts individual files for other numeric UIDs.
            target.chmod(0o444 if not name.endswith(".env") else 0o644)


def compose(*args: str) -> None:
    subprocess.run(["docker", "compose", *args], cwd=ROOT, check=True)


def revision() -> str:
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, stderr=subprocess.DEVNULL, text=True
        ).strip()
        changes = subprocess.check_output(
            ["git", "status", "--porcelain", "--untracked-files=normal"], cwd=ROOT
        )
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    if not re.fullmatch("[a-f0-9]{40}", commit):
        return "unknown"
    return commit + ("-dirty" if changes else "")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--init-only", action="store_true", help="Only initialize local credentials"
    )
    parser.add_argument("--skip-build", action="store_true", help="Use existing local images")
    parser.add_argument("--skip-seed", action="store_true", help="Skip example preparation")
    args = parser.parse_args()
    create_secrets(SECRET_DIR)
    if args.init_only:
        return
    os.environ["REPOMIND_BUILD_SHA"] = revision()
    try:
        if not args.skip_build:
            compose("build", "migrate", "web")
        compose("up", "--detach", "--no-build", "--wait", "--wait-timeout", "180")
        if not args.skip_seed:
            compose("exec", "-T", "worker", "python", "-m", "repomind.cli", "seed", "--with-base")
    except subprocess.CalledProcessError as exc:
        raise SystemExit(exc.returncode) from None
    sys.stdout.write("RepoMind is ready at http://localhost:8787\n")


if __name__ == "__main__":
    main()
