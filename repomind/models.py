"""Operator-only download of immutable, checksum-verified model data."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import secrets
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

MODELS: dict[str, Any] = json.loads(Path(__file__).with_name("models.json").read_text("utf-8"))


def verified(path: Path, checksum: str) -> bool:
    if not path.is_file():
        return False
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == checksum


class ModelRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        url = urlsplit(newurl)
        host = url.hostname or ""
        if url.scheme != "https" or not (
            host == "huggingface.co" or host.endswith((".huggingface.co", ".hf.co"))
        ):
            raise ValueError("Unexpected model download host")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(name: str, root: Path) -> None:
    model = MODELS[name]
    opener = urllib.request.build_opener(ModelRedirect())
    for item, digest in model["files"].items():
        target = root / name / Path(item).name
        if verified(target, digest):
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        url = f"https://huggingface.co/{model['repo']}/resolve/{model['revision']}/{item}"
        logging.info("Downloading %s from %s", item, model["repo"])
        partial = target.with_suffix("." + secrets.token_hex(8) + ".part")
        try:
            with opener.open(url, timeout=90) as response, partial.open("xb") as stream:
                while data := response.read(1024 * 1024):
                    if stream.tell() + len(data) > 3_000_000_000:
                        raise ValueError("Incorrect file size")
                    stream.write(data)
            if not verified(partial, digest):
                raise ValueError("Incorrect checksum")
            partial.replace(target)
        finally:
            partial.unlink(missing_ok=True)
        logging.info("Verified %s", target)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("models", nargs="+", choices=list(MODELS))
    parser.add_argument("--root", type=Path, default=Path(".models"))
    args = parser.parse_args()
    for name in args.models:
        fetch(name, args.root)
