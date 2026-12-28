"""Read a manifest without ever materialising a repository path on the host."""

from __future__ import annotations

import codecs
import gzip
import hashlib
import io
import re
import tarfile
import tempfile
import tokenize
import zlib
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict, dataclass, field
from pathlib import PurePosixPath
from typing import Any

from repomind.config import Limits
from repomind.errors import Problem, import_limit, integrity_error, missing_scope
from repomind.ingest.paths import in_scope, relative_path

_IGNORE = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "env",
    ".tox",
    ".nox",
    "site-packages",
    "__pycache__",
    "node_modules",
    ".eggs",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    "dist",
    "build",
    "_build",
    "target",
    "vendor",
    "vendored",
    "_vendor",
    "third_party",
    "third-party",
    "__pypackages__",
    ".cache",
    ".next",
    ".idea",
    ".vscode",
    "coverage",
}
_PRIVATE_NAMES = re.compile(
    r"(?i)(?:^|/)(?:\.env(?:\..*)?|\.netrc|\.pypirc|\.npmrc|\.aws|\.ssh|\.docker|"
    r"id_(?:dsa|rsa|ecdsa|ed25519)(?:\.pub)?|(?:credentials?|secrets?|local_settings|"
    r"service[-_]account)(?:[._-].*)?|.*\.(?:pem|p12|pfx|key|keystore|kdbx|jks|crt))"
    r"(?:/|$)"
)
_SECRET = re.compile(
    r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----|"
    r"\b(?:gh[pousr]_[A-Za-z0-9_]{30,}|github_pat_[A-Za-z0-9_]{40,}|"
    r"sk-(?:proj-)?[a-zA-Z0-9_-]{20,}|AKIA[A-Z0-9]{16}|xox[baprs]-[A-Za-z0-9-]{15,})|"
    r"(?i:\b(?:api[_-]?key|access[_-]?token|client[_-]?secret|auth[_-]?token|password|"
    r"""secret[_-]?key)\b['"]?\s*[:=]\s*(?:['"][^'"\r\n]{12,}['"]|"""
    r"[a-zA-Z0-9+/_=-]{16,}(?=\s|[,;#}]|$)))|"
    r"(?i:\b(?:postgresql|mysql|redis|https?)://[^/\s:]+:[^/\s@]{6,}@)"
)
_TEXT = {
    ".py": "python",
    ".pyi": "python",
    ".md": "markdown",
    ".rst": "rst",
    ".txt": "text",
    ".ts": "typescript",
    ".js": "javascript",
    ".go": "go",
    ".json": "json",
    ".yml": "yaml",
    ".yaml": "yaml",
}
_BAD_DATA = {"TOO_LARGE", "DECODE_FAILED", "READ_FAILED", "PARSE_ERROR", "PARSE_LIMIT"}


def redact(text: str) -> str:
    return _SECRET.sub("[redacted]", text)


def lines(text: str) -> list[str]:
    """Only CR, LF and CRLF are newlines. splitlines() also breaks on form feed."""
    if not text:
        return []
    parts = text.split("\n")
    return parts[:-1] if text.endswith("\n") else parts


def decode(raw: bytes, language: str) -> tuple[str, str]:
    encoding = "utf-8-sig" if raw.startswith(b"\xef\xbb\xbf") else "utf-8"
    if language == "python":
        encoding, _ = tokenize.detect_encoding(io.BytesIO(raw).readline)
        name = codecs.lookup(encoding).name
        if not re.fullmatch(
            r"utf-8(?:-sig)?|ascii|iso8859-\d+|cp\d+|koi8-[ru]|shift_jis|euc_jp|gb[0-9k]+|big5",
            name,
        ):
            raise ValueError("Unsupported source encoding")
    text = raw.decode(encoding, errors="strict")
    if "\x00" in text:
        raise ValueError("Null byte")
    return text.replace("\r\n", "\n").replace("\r", "\n"), encoding


@dataclass(slots=True)
class Entry:
    path: str
    kind: str
    size: int
    # Called only by the consumer before the iterator advances.
    read: Callable[[], bytes] | None = None


@dataclass(slots=True)
class Document:
    path: str
    raw: bytes = field(repr=False)
    text: str = field(repr=False)
    language: str
    encoding: str
    role: str
    digest: str
    line_count: int

    @property
    def stub(self) -> bool:
        return self.path.endswith(".pyi")


@dataclass(slots=True)
class Skip:
    path: str
    code: str
    stage: str = "filter"


@dataclass(slots=True)
class Coverage:
    entries: int = 0
    outside: int = 0
    admitted: int = 0
    parsed: int = 0
    text_only: int = 0
    tree_complete: bool = True
    skips: list[Skip] = field(default_factory=list)

    def report(self) -> dict[str, Any]:
        counts = Counter(skip.code for skip in self.skips)
        errors = sum(counts[code] for code in _BAD_DATA)
        return {
            **asdict(self),
            "excluded": len(self.skips) - self.outside - errors,
            "errors": errors,
            "counts": dict(counts),
        }


def classify(path: str) -> tuple[str, str] | str:
    """Return language and role, or a stable exclusion code."""
    lower = path.lower()
    parts = PurePosixPath(lower)
    if _PRIVATE_NAMES.search(lower):
        return "SENSITIVE_PATH"
    if _IGNORE.intersection(parts.parts[:-1]) or any(
        part.endswith(".egg-info") for part in parts.parts
    ):
        return "IGNORED_DIRECTORY"
    if parts.name.endswith((".min.js", ".min.ts", "-lock.json", ".generated.ts")):
        return "GENERATED"
    language = {
        "pyproject.toml": "toml",
        "setup.cfg": "ini",
        "license": "text",
        "notice": "text",
    }.get(parts.name, _TEXT.get(parts.suffix))
    if not language:
        return "UNSUPPORTED_TYPE"
    if (
        {"test", "tests", "testing"}.intersection(parts.parts[:-1])
        or parts.name.startswith("test_")
        or parts.name.endswith("_test.py")
        or parts.name in {"tests.py", "conftest.py"}
    ):
        role = "test"
    elif {"examples", "example", "samples", "demo"}.intersection(parts.parts[:-1]):
        role = "example"
    elif language in {"json", "yaml", "toml", "ini"} or parts.name.startswith("requirements"):
        role = "configuration"
    elif language in {"markdown", "rst", "text"}:
        role = "documentation"
    elif parts.suffix == ".pyi":
        role = "stub"
    else:
        role = "implementation"
    return language, role


def _document(entry: Entry, limits: Limits) -> Document | str:
    if entry.kind != "file" or entry.read is None:
        return "NON_REGULAR"
    classification = classify(entry.path)
    if isinstance(classification, str):
        return classification
    language, role = classification
    if entry.size > limits.file_bytes:
        return "TOO_LARGE"
    raw = entry.read()
    if len(raw) != entry.size:
        raise integrity_error()
    if raw.startswith(b"version https://git-lfs.github.com/spec/v1"):
        return "LFS_POINTER"
    if b"\x00" in raw:
        return "BINARY"
    try:
        text, encoding = decode(raw, language)
    except (UnicodeError, SyntaxError, LookupError, ValueError):
        return "DECODE_FAILED"
    if not text.strip():
        return "EMPTY"
    if _SECRET.search(text):
        return "POSSIBLE_SECRET"
    return Document(
        entry.path,
        raw,
        text,
        language,
        encoding,
        role,
        hashlib.sha256(raw).hexdigest(),
        len(lines(text)),
    )


def filter_entries(
    entries: Iterable[Entry],
    scope: str,
    limits: Limits,
    *,
    tree_complete: bool = True,
    progress: Callable[[Coverage], None] | None = None,
) -> tuple[list[Document], Coverage]:
    coverage = Coverage(tree_complete=tree_complete)
    docs: list[Document] = []
    known: dict[str, str] = {}
    ancestors: set[str] = set()
    seen_scope = not scope
    size = 0
    for entry in entries:
        coverage.entries += 1
        if coverage.entries > limits.archive_entries:
            raise import_limit("archive_entries")
        try:
            path = relative_path(entry.path)
        except Problem:
            raise unsafe_archive() from None
        if entry.size < 0 or path in known or (entry.kind != "directory" and path in ancestors):
            raise unsafe_archive()
        parts = path.split("/")
        for i in range(1, len(parts)):
            parent = "/".join(parts[:i])
            if known.get(parent, "directory") != "directory":
                raise unsafe_archive()
            ancestors.add(parent)
        known[path] = entry.kind
        size += entry.size
        if size > limits.expanded_bytes:
            raise import_limit("expanded_bytes")
        if entry.kind == "directory":
            if path == scope:
                seen_scope = True
            continue
        if not in_scope(path, scope):
            coverage.outside += 1
            coverage.skips.append(Skip(path, "OUTSIDE_SCOPE"))
            continue
        seen_scope = True
        item = _document(entry, limits)
        if isinstance(item, str):
            coverage.skips.append(Skip(path, item))
        else:
            coverage.admitted += 1
            if coverage.admitted > limits.max_files:
                raise import_limit("max_files")
            docs.append(item)
        if progress and coverage.entries % 100 == 0:
            progress(coverage)
    if not seen_scope:
        raise missing_scope()
    if not docs:
        raise Problem(
            "NO_INDEXABLE_FILES",
            "Нет доступных файлов Python, документации, конфигурации или поддерживаемых текстов.",
            details={"counts": coverage.report()["counts"]},
        )
    return sorted(docs, key=lambda doc: doc.path), coverage


def unsafe_archive() -> Problem:
    return Problem("UNSAFE_ARCHIVE", "Неверная структура архива. Публикация остановлена.")


def archive_entries(raw: bytes, sha: str, limits: Limits) -> Iterator[Entry]:
    """Bound *actual* decompression including metadata, padding and trailing streams."""
    if len(raw) > limits.archive_bytes:
        raise import_limit("archive_bytes")
    try:
        with tempfile.TemporaryFile() as staging:
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as archive:
                while data := archive.read(64 * 1024):
                    if staging.tell() + len(data) > limits.expanded_bytes:
                        raise import_limit("expanded_bytes")
                    staging.write(data)
            length = staging.tell()
            if length < 1024 or length % 512 != 0:
                raise unsafe_archive()
            staging.seek(0)
            with tarfile.open(fileobj=staging, mode="r:", errorlevel=2) as tar:
                if tar.pax_headers.get("comment") != sha:
                    raise integrity_error()
                root: str | None = None
                for index, info in enumerate(tar, 1):
                    if index > limits.archive_entries:
                        raise import_limit("archive_entries")
                    if (
                        info.size < 0
                        or info.sparse is not None
                        or info.offset_data + info.size > length
                    ):
                        raise unsafe_archive()
                    if tar.pax_headers.get("comment") != sha:
                        raise integrity_error()
                    first, _, path = info.name.partition("/")
                    if root is None:
                        if not first or first in {".", ".."} or "\\" in first:
                            raise unsafe_archive()
                        root = first
                        if not path and info.isdir():
                            continue
                    if first != root or not path:
                        raise unsafe_archive()
                    if info.isdir():
                        yield Entry(path, "directory", 0)
                    elif info.type in (tarfile.REGTYPE, tarfile.AREGTYPE):

                        def read(member: tarfile.TarInfo = info) -> bytes:
                            stream = tar.extractfile(member)
                            if stream is None:
                                raise unsafe_archive()
                            with stream:
                                return stream.read(limits.file_bytes + 1)

                        yield Entry(path, "file", info.size, read)
                    else:
                        yield Entry(path, "other", info.size)
                # tarfile treats some corrupt headers as EOF. Only zero padding is valid here.
                if tar.offset + 1024 > length:
                    raise unsafe_archive()
                staging.seek(tar.offset)
                while tail := staging.read(64 * 1024):
                    if tail.strip(b"\0"):
                        raise unsafe_archive()
    except (
        tarfile.TarError,
        EOFError,
        gzip.BadGzipFile,
        zlib.error,
        ValueError,
        OverflowError,
        RecursionError,
    ):
        raise unsafe_archive() from None
