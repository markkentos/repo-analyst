from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from repomind.analysis.parser import Parsed
from repomind.config import Limits
from repomind.ingest.content import Document


def isolated_parse(doc: Document, limits: Limits) -> Parsed | str:
    """Parse only the supplied bytes with a fresh interpreter, no site or project imports."""
    payload = json.dumps(
        {"path": doc.path, "text": doc.text, "line_count": doc.line_count}
    ).encode()
    try:
        process = subprocess.run(
            [
                sys.executable,
                "-I",
                "-S",
                str(Path(__file__).with_name("parser.py").resolve()),
                str(limits.parser_memory_mb),
            ],
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=limits.parser_seconds,
            env={key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR") if key in os.environ},
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "PARSE_LIMIT"
    if process.returncode or process.stdout in (b"limit", b""):
        return "PARSE_LIMIT"
    if process.stdout == b"syntax":
        return "PARSE_ERROR"
    return Parsed.load(json.loads(process.stdout))
