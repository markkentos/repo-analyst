"""Build the single reviewed Flask test image offline after verifying its inputs."""

from __future__ import annotations

import argparse
import io
import json
import logging
import re
import subprocess
import tarfile
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from repomind.config import Limits, Settings
from repomind.ingest.content import Entry, archive_entries, filter_entries
from repomind.ingest.github import GitHub, Project, Revision
from repomind.ingest.paths import relative_path
from repomind.runner.profiles import Profile, Recipe, canonical, checksum, profile_file, profiles

ROOT = Path(__file__).resolve().parents[2] / "profiles"
EPOCH = 1767225600
log = logging.getLogger(__name__)


def project(recipe: Recipe, archive: Path | None) -> dict[str, bytes]:
    config = Settings(_env_file=None)
    if archive:
        entries = archive_entries(archive.read_bytes(), recipe.sha, config.limits)
    else:
        rev = Revision(Project(recipe.github_id, recipe.repo, ""), recipe.sha)
        entries, _ = GitHub(config).acquire(rev, "")
    material = {
        relative_path(row.path): row.read()
        for row in entries
        if row.read and row.kind == "file" and profile_file(row.path)
    }
    digest = checksum(canonical({path: checksum(data) for path, data in material.items()}))
    if digest != recipe.source_digest:
        raise ValueError("Pinned project checksums do not match")
    return material


def dependencies(cache: Path) -> tuple[dict[str, bytes], str]:
    lock = json.loads((ROOT / "wheels.json").read_text("utf-8"))
    material: dict[str, bytes] = {}
    cache.mkdir(parents=True, exist_ok=True)
    for wheel in lock:
        parsed = urlsplit(wheel["url"])
        if (
            parsed.scheme != "https"
            or parsed.netloc != "files.pythonhosted.org"
            or not re.fullmatch(r"[a-zA-Z0-9_+.-]+\.whl", wheel["file"])
        ):
            raise ValueError("Unexpected wheel source")
        target = cache / wheel["file"]
        if not target.is_file():
            log.info("Fetching %s", target.name)
            response = httpx.get(wheel["url"], timeout=45, follow_redirects=False, trust_env=False)
            response.raise_for_status()
            if checksum(response.content) != wheel["sha256"]:
                raise ValueError("Wheel content mismatch")
            target.write_bytes(response.content)
        raw = target.read_bytes()
        if checksum(raw) != wheel["sha256"]:
            raise ValueError("Cached wheel content mismatch")
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            for info in z.infolist():
                if info.is_dir():
                    continue
                path = relative_path(info.filename)
                if path in material or ".data/" in path or info.file_size > 16 * 1024 * 1024:
                    raise ValueError("Unsupported wheel layout")
                material[path] = z.read(info)
    return material, checksum(canonical(lock))


def context(files: dict[str, bytes]) -> bytes:
    """Transmit only verified file bytes. Never send the repository workspace to Docker."""
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for path, body in sorted(files.items()):
            header = tarfile.TarInfo(relative_path(path))
            header.size = len(body)
            header.mtime = EPOCH
            header.mode = 0o444
            tar.addfile(header, io.BytesIO(body))
    return data.getvalue()


def build(recipe: Recipe, source: dict[str, bytes], cache: Path) -> Profile:
    drivers = (ROOT / "driver.py").read_text("utf-8").encode()
    libraries, lock = dependencies(cache)
    if (
        checksum(canonical({p: checksum(body) for p, body in source.items()}))
        != recipe.source_digest
    ):
        raise ValueError("Source mismatch")
    # The approved image and the searchable, secret-filtered subset are separate artifacts.
    # Require exact hashes for both. Excluded files never enter the index to enable a profile.
    indexed, _ = filter_entries(
        (
            Entry(path, "file", len(data), io.BytesIO(data).getvalue)
            for path, data in source.items()
        ),
        "",
        Limits(),
    )
    index_hashes = {doc.path: doc.digest for doc in indexed}
    if any(name.split("::")[0] not in index_hashes for name in recipe.tests):
        raise ValueError("The selected tests must be available as source evidence")
    dockerfile = f"""FROM {recipe.base_image}
COPY payload/ /profile/
WORKDIR /profile/project
USER 65534:65534
ENTRYPOINT ["/usr/local/bin/python","-IB","/profile/driver.py"]
"""
    files = {
        "Dockerfile": dockerfile.encode(),
        "payload/driver.py": drivers,
        "payload/input.json": canonical(recipe.model_dump()),
        **{"payload/project/" + path: body for path, body in source.items()},
        **{"payload/lib/" + path: body for path, body in libraries.items()},
    }
    body = context(files)
    tag = f"repomind-checks:{checksum(body)[:20]}"
    subprocess.run(
        [
            "docker",
            "buildx",
            "build",
            "--platform=linux/amd64",
            "--network=none",
            "--provenance=false",
            "--sbom=false",
            "--build-arg",
            f"SOURCE_DATE_EPOCH={EPOCH}",
            "--output=type=docker,rewrite-timestamp=true",
            "--tag",
            tag,
            "-",
        ],
        input=body,
        timeout=240,
        check=True,
    )
    image = subprocess.check_output(
        ["docker", "image", "inspect", "--format", "{{.Id}}", tag], timeout=15, text=True
    ).strip()
    values = {
        **recipe.model_dump(),
        "indexed_digest": checksum(canonical(index_hashes)),
        "image": image,
        "driver": checksum(drivers),
        "dependencies": lock,
        "seccomp": checksum(canonical(json.loads((ROOT / "seccomp.json").read_text("utf-8")))),
    }
    return Profile(**values, revision=checksum(canonical(values)))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--cache", type=Path, default=Path(".work/profile-wheels"))
    parser.add_argument(
        "--candidate",
        type=Path,
        help="Write a candidate for operator review without modifying the approved list.",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    recipe = Recipe.model_validate_json((ROOT / "recipe.json").read_bytes())
    profile = build(recipe, project(recipe, args.archive), args.cache)
    if args.candidate:
        args.candidate.parent.mkdir(parents=True, exist_ok=True)
        args.candidate.write_text(
            json.dumps([profile.model_dump()], ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
    elif profiles(ROOT / "approved.json").get(profile.profile_id) != profile:
        raise SystemExit(
            "Built image or input differs from the approved revision. Review a new candidate before enabling tests."
        )
    log.info("Image %s, revision %s", profile.image, profile.revision)


if __name__ == "__main__":
    main()
