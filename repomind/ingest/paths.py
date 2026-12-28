from __future__ import annotations

import re
from urllib.parse import quote

from repomind.errors import Problem

_REPOSITORY = re.compile(
    r"(?i:https://github\.com/)([a-zA-Z0-9](?:[a-zA-Z0-9-]{0,37}[a-zA-Z0-9])?)/"
    r"([a-zA-Z0-9._-]{1,104})/?"
)
_UNSAFE = re.compile(r"[\x00-\x1f\x7f-\x9f\\\ud800-\udfff\u202a-\u202e\u2066-\u2069]")
_SHA = re.compile(r"[0-9a-f]{40}")


def repository_name(url: str) -> str:
    matched = _REPOSITORY.fullmatch(url)
    if matched:
        owner, repo = matched.groups()
        repo = repo.removesuffix(".git")
        if repo not in {"", ".", ".."} and len(repo) <= 100:
            return f"{owner}/{repo}"
    raise Problem(
        "INVALID_REPOSITORY_URL",
        "Укажите адрес вида https://github.com/owner/repo. Версия задаётся отдельно.",
        field="url",
    )


def relative_path(path: str) -> str:
    if (
        not path
        or len(path) > 1024
        or path.count("/") > 100
        or _UNSAFE.search(path)
        or re.match(r"^[A-Za-z]:", path)
        or any(part in {"", ".", ".."} for part in path.split("/"))
    ):
        raise Problem("INVALID_PATH", "Нужен относительный путь без переходов между каталогами.")
    return path


def normalize_scope(scope: str | None) -> str:
    if scope is None:
        return ""
    try:
        if not scope.strip():
            raise ValueError
        return relative_path(scope)
    except (ValueError, Problem):
        raise Problem(
            "INVALID_SCOPE",
            "Укажите один относительный каталог или уберите ограничение.",
            field="scope",
        ) from None


def normalize_ref(ref: str | None) -> str | None:
    if ref is None:
        return None
    if (
        len(ref) > 255
        or ref in {"", "@", ".", "refs/heads", "refs/tags"}
        or _UNSAFE.search(ref)
        or re.search(r"[ ~^:?*\[]|\.\.|@\{", ref)
        or ref.endswith(".")
        or any(
            not part or part.startswith(".") or part.endswith(".lock") for part in ref.split("/")
        )
        or (ref.startswith("refs/") and not ref.startswith(("refs/heads/", "refs/tags/")))
    ):
        raise Problem("INVALID_REF", "Укажите ветку, тег или полный SHA.", field="ref")
    return ref.lower() if _SHA.fullmatch(ref.lower()) else ref


def full_sha(value: str) -> bool:
    return _SHA.fullmatch(value) is not None


def in_scope(path: str, scope: str) -> bool:
    return not scope or path.startswith(scope + "/")


def source_url(repo: str, sha: str, path: str, start: int, end: int) -> str:
    if (
        not full_sha(sha)
        or start < 1
        or end < start
        or repository_name("https://github.com/" + repo) != repo
    ):
        raise ValueError("Invalid source coordinates")
    encoded = quote(relative_path(path), safe="/")
    return f"https://github.com/{repo}/blob/{sha}/{encoded}#L{start}-L{end}"
