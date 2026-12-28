"""Download only the six integration-test archives. No guest or provider credentials."""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

from repomind.config import EXAMPLES, Settings
from repomind.ingest.content import archive_entries, filter_entries
from repomind.ingest.github import GitHub

ARCHIVES = Path(".work/archives")


def fetch(root: Path = ARCHIVES) -> None:
    config = Settings(_env_file=None, github_token=None)
    limits = config.limits
    root.mkdir(exist_ok=True, parents=True)
    for project in EXAMPLES:
        for sha in (project.sha, project.base_sha):
            file = root / f"{sha}.tar.gz"
            if file.is_file():
                data = file.read_bytes()
            else:
                status, data, _ = GitHub(config)._read(
                    f"https://codeload.github.com/{project.repo}/tar.gz/{sha}",
                    sha=sha,
                    max_bytes=limits.archive_bytes,
                )
                if status != 200:
                    raise RuntimeError(f"Could not retrieve {project.name} {sha}, HTTP {status}")
            docs, coverage = filter_entries(archive_entries(data, sha, limits), "", limits)
            if coverage.report()["errors"] or not any(
                doc.path == project.license_path for doc in docs
            ):
                raise ValueError(f"Incomplete example {project.name} {sha}")
            if not file.exists():
                file.write_bytes(data)
            sys.stdout.write(
                f"{project.name} {sha} {len(docs)} files archive={hashlib.sha256(data).hexdigest()}\n"
            )


if __name__ == "__main__":
    fetch()
