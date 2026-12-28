"""A small allowlisted, read-only client. User input never becomes a request URL."""

from __future__ import annotations

import base64
import ipaddress
import json
import logging
import random
import re
import socket
import time
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from pydantic import ValidationError

from repomind.config import GITHUB_API_VERSION, MIB, Settings
from repomind.errors import Problem, import_limit, integrity_error, missing_scope, timed_out
from repomind.ingest import upstream
from repomind.ingest.content import Entry, archive_entries, redact
from repomind.ingest.paths import full_sha, normalize_ref, relative_path, repository_name
from repomind.telemetry import measured

log = logging.getLogger(__name__)
_API = "https://api.github.com"
_DELIVERY = "https://codeload.github.com"


@dataclass(frozen=True, slots=True)
class Project:
    id: int
    name: str
    default_branch: str


@dataclass(frozen=True, slots=True)
class Revision:
    project: Project
    sha: str


def unavailable() -> Problem:
    return Problem(
        "REPOSITORY_UNAVAILABLE", "Проверьте адрес и публичность репозитория.", 404, field="url"
    )


def github_error(delay: int | None = None) -> Problem:
    return Problem(
        "GITHUB_UNAVAILABLE",
        "GitHub временно недоступен. Повторите попытку позже.",
        503,
        retry_after=delay,
    )


def parse[T: upstream.Payload](schema: type[T], value: Any) -> T:
    try:
        return schema.model_validate(value)
    except ValidationError:
        raise github_error() from None


def missing_ref() -> Problem:
    return Problem("REF_NOT_FOUND", "Ветка, тег или коммит не найдены.", field="ref")


def _retry_delay(headers: httpx.Headers) -> int | None:
    value = headers.get("Retry-After")
    try:
        if value is not None:
            if value.isdigit():
                return max(1, int(value))
            return max(
                1, int((parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()) + 1
            )
        if headers.get("X-RateLimit-Remaining") == "0":
            return max(1, int(headers["X-RateLimit-Reset"]) - int(time.time()) + 1)
    except (ValueError, KeyError, TypeError, OverflowError):
        return 60
    return None


def public_address(host: str) -> str:
    """Pass the checked address to the socket, keeping the hostname for TLS."""
    addresses = [
        ipaddress.ip_address(record[4][0])
        for record in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    ]
    if not addresses or any(
        not addr.is_global or addr.is_multicast or addr.is_reserved or addr.is_unspecified
        for addr in addresses
    ):
        raise github_error()
    return str(min(addresses, key=lambda addr: addr.version))


def transport_code(exc: Exception) -> str:
    if isinstance(exc, socket.gaierror):
        return "DNS_FAILURE"
    if isinstance(exc, httpx.ConnectTimeout):
        return "CONNECT_TIMEOUT"
    if isinstance(exc, httpx.ReadTimeout):
        return "READ_TIMEOUT"
    if isinstance(exc, httpx.TimeoutException | TimeoutError):
        return "NETWORK_TIMEOUT"
    if isinstance(exc, httpx.ConnectError):
        return "CONNECT_FAILURE"
    return "NETWORK_FAILURE"


class GitHub:
    def __init__(
        self,
        config: Settings,
        *,
        transport: httpx.BaseTransport | None = None,
        pause: Callable[[float], None] = time.sleep,
        check: Callable[[], None] | None = None,
        deadline: float | None = None,
    ):
        self.config = config
        self.transport = transport
        self.pause = pause
        self.check = check
        self.deadline = deadline or (time.monotonic() + config.limits.import_seconds)
        self.requests = 0
        self.transfer_ms = 0.0

    @measured("github", "read")
    def _read(
        self,
        url: str,
        *,
        max_bytes: int = 8 * MIB,
        sha: str | None = None,
    ) -> tuple[int, bytes, httpx.Headers]:
        host = urlsplit(url).netloc
        if host not in ("api.github.com", "codeload.github.com") or not url.startswith("https://"):
            raise github_error()
        headers = {
            "Host": host,
            "Accept-Encoding": "identity",
            "User-Agent": "RepoMind/1.0",
        }
        if host == "api.github.com":
            headers.update(
                {
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": GITHUB_API_VERSION,
                }
            )
            if token := self.config.github_token:
                headers["Authorization"] = "Bearer " + token.get_secret_value()
        for attempt in range(1, 4):
            if self.requests >= self.config.limits.github_requests:
                raise import_limit("github_requests")
            if self.check:
                self.check()
            left = self.deadline - time.monotonic()
            if left <= 0:
                raise timed_out()
            self.requests += 1
            started = time.monotonic()
            status = None
            retry_after = None
            code = ""
            try:
                # The production transport cannot follow redirects or honour environment proxies.
                target = httpx.URL(url)
                if self.transport is None:
                    target = target.copy_with(host=public_address(host))
                with (
                    httpx.Client(
                        transport=self.transport,
                        trust_env=False,
                        follow_redirects=False,
                        timeout=httpx.Timeout(min(left, 25), connect=min(left, 8)),
                    ) as client,
                    client.stream(
                        "GET", target, headers=headers, extensions={"sni_hostname": host}
                    ) as response,
                ):
                    status = response.status_code
                    if status not in {408, 429, 500, 502, 503, 504} and status != 403:
                        data = bytearray()
                        if status == 200:
                            if response.headers.get("content-encoding", "identity") != "identity":
                                raise github_error()
                            for block in response.iter_bytes(64 * 1024):
                                if time.monotonic() >= self.deadline:
                                    raise timed_out()
                                if len(data) + len(block) > max_bytes:
                                    raise import_limit(
                                        "archive_bytes"
                                        if host == "codeload.github.com"
                                        else "api_bytes"
                                    )
                                data.extend(block)
                        return status, bytes(data), response.headers
                    retry_after = _retry_delay(response.headers)
                    if status in {403, 429} and retry_after is None:
                        retry_after = 60
            except (httpx.TransportError, OSError) as exc:
                code = transport_code(exc)
            except Problem as exc:
                code = exc.code
                raise
            finally:
                # Record the whole transfer, including DNS and a failed body read after headers.
                elapsed = (time.monotonic() - started) * 1000
                self.transfer_ms += elapsed
                log.info(
                    "github.read",
                    extra={
                        "attempt": attempt,
                        "stage": "api" if host == "api.github.com" else "archive",
                        "sha": sha,
                        "api_version": GITHUB_API_VERSION,
                        "http_status": status,
                        "code": code,
                        "retry_after": retry_after,
                        "duration_ms": round(elapsed, 3),
                    },
                )
            delay = retry_after or (0.25 * 2 ** (attempt - 1) + random.uniform(0, 0.15))
            if attempt == 3 or time.monotonic() + delay >= self.deadline or delay > 15:
                raise github_error(retry_after)
            self.pause(delay)
        raise github_error()

    def _json(self, route: str, *, missing: bool = False, repo: bool = False) -> Any:
        status, body, headers = self._read(_API + route)
        if repo and status == 301:
            location = headers.get("location", "")
            if not re.fullmatch(r"https://api\.github\.com/repositories/[0-9]+", location):
                raise github_error()
            status, body, _ = self._read(location)
        if status == 409:
            raise Problem("EMPTY_REPOSITORY", "В репозитории нет коммитов.", field="url")
        if status in {404, 410, 422, 451}:
            if missing:
                return None
            if repo:
                if status == 422:
                    raise github_error()
                raise unavailable()
            raise missing_ref()
        if status != 200:
            raise github_error()
        try:
            data = json.loads(body)
            if data is None:
                raise github_error()
            return data
        except (ValueError, RecursionError):
            raise github_error() from None

    def project(self, name: str) -> Project:
        clean = repository_name("https://github.com/" + name)
        # A malformed success response is not evidence that a repository became private.
        metadata = parse(upstream.Repository, self._json(f"/repos/{clean}", repo=True))
        if metadata.private or metadata.disabled or metadata.visibility != "public":
            raise unavailable()
        try:
            canonical = repository_name("https://github.com/" + metadata.full_name)
            normalize_ref("refs/heads/" + metadata.default_branch)
        except Problem:
            raise github_error() from None
        return Project(metadata.id, canonical, metadata.default_branch)

    def resolve(self, url: str, ref: str | None = None) -> Revision:
        project = self.project(repository_name(url))
        ref = normalize_ref(ref if ref is not None else "refs/heads/" + project.default_branch)
        assert ref is not None
        root = f"/repos/{project.name}"
        if full_sha(ref):
            commit = parse(upstream.Object, self._json(f"{root}/git/commits/{ref}"))
            if commit.sha != ref:
                raise integrity_error()
            return Revision(project, ref)

        refs = [ref[5:]] if ref.startswith("refs/") else ["heads/" + ref, "tags/" + ref]
        matches = []
        for candidate in refs:
            match = self._json(f"{root}/git/ref/{quote(candidate, safe='/')}", missing=True)
            if match is not None:
                target = parse(upstream.Ref, match)
                if target.ref != "refs/" + candidate:
                    raise integrity_error()
                matches.append(target.object)
        if not matches:
            raise missing_ref()
        if len(matches) > 1:
            raise Problem(
                "AMBIGUOUS_REF",
                "Ветка и тег имеют одно имя. Укажите refs/heads/… или refs/tags/…",
                field="ref",
                details={"refs": ["refs/" + item for item in refs]},
            )
        obj = matches[0]
        for _ in range(8):
            if obj.type == "commit":
                return Revision(project, obj.sha)
            if obj.type != "tag":
                raise missing_ref()
            tag = parse(upstream.Tag, self._json(f"{root}/git/tags/{obj.sha}"))
            if tag.sha is not None and tag.sha != obj.sha:
                raise integrity_error()
            obj = tag.object
        raise missing_ref()

    def acquire(self, rev: Revision, scope: str) -> tuple[Iterator[Entry], bool]:
        if not full_sha(rev.sha):
            raise integrity_error()
        root = f"/repos/{rev.project.name}"
        url = _API + f"{root}/tarball/{rev.sha}"
        status, _, headers = self._read(url, sha=rev.sha)
        if status in {404, 410, 451}:
            raise unavailable()
        if status not in {301, 302, 307, 308}:
            raise github_error()
        location = headers.get("location", "")
        allowed = {
            f"{_DELIVERY}/{rev.project.name}/{kind}/{rev.sha}".lower()
            for kind in ("legacy.tar.gz", "tar.gz")
        }
        if location.lower() not in allowed:
            raise Problem("UNSAFE_REDIRECT", "GitHub вернул неподдерживаемый адрес архива.", 503)
        try:
            status, raw, _ = self._read(
                location, max_bytes=self.config.limits.archive_bytes, sha=rev.sha
            )
        except Problem as exc:
            if (
                scope
                and exc.code == "IMPORT_LIMIT_EXCEEDED"
                and exc.details == {"limit": "archive_bytes"}
            ):
                return self._subtree(rev, scope), False
            raise
        if status != 200:
            raise github_error()
        return archive_entries(raw, rev.sha, self.config.limits), True

    def _subtree(self, rev: Revision, scope: str) -> Iterator[Entry]:
        """Fallback for a small directory in a repository with an oversized archive."""
        root = f"/repos/{rev.project.name}/git"

        def tree(oid: str) -> dict[str, upstream.Member]:
            data = self._json(f"{root}/trees/{oid}")
            if isinstance(data, dict) and data.get("truncated") is True:
                raise import_limit("tree_truncated")
            result = parse(upstream.Tree, data)
            if result.sha != oid:
                raise integrity_error()
            children: dict[str, upstream.Member] = {}
            for entry in result.tree:
                try:
                    name = relative_path(entry.path)
                except Problem:
                    raise integrity_error() from None
                if "/" in name or name in children:
                    raise integrity_error()
                children[name] = entry
            return children

        commit = parse(upstream.Commit, self._json(f"{root}/commits/{rev.sha}"))
        if commit.sha != rev.sha:
            raise integrity_error()
        oid = commit.tree.sha
        for part in relative_path(scope).split("/"):
            nxt = tree(oid).get(part)
            if not nxt or nxt.type != "tree":
                raise missing_scope()
            oid = nxt.sha
        pending = deque([(scope, oid)])
        while pending:
            prefix, oid = pending.popleft()
            yield Entry(prefix, "directory", 0)
            for name, record in tree(oid).items():
                path = f"{prefix}/{name}"
                if record.type == "tree":
                    pending.append((path, record.sha))
                elif record.type == "blob" and record.mode in ("100644", "100755"):
                    if record.size is None:
                        raise integrity_error()

                    def read(blob_id: str = record.sha) -> bytes:
                        blob = parse(upstream.Blob, self._json(f"{root}/blobs/{blob_id}"))
                        if blob.sha != blob_id or blob.encoding != "base64":
                            raise integrity_error()
                        try:
                            return base64.b64decode(blob.content.replace("\n", ""), validate=True)
                        except ValueError:
                            raise integrity_error() from None

                    # Only allowlisted files need a network request.
                    yield Entry(path, "file", record.size, read)
                else:
                    yield Entry(path, "other", 0)

    def history(
        self, rev: Revision, path: str, page: int = 1, since: datetime | None = None
    ) -> list[dict[str, str]]:
        query: dict[str, str | int] = {
            "sha": rev.sha,
            "path": relative_path(path),
            "per_page": 20,
            "page": max(page, 1),
        }
        if since:
            query["since"] = since.astimezone(UTC).isoformat()
        result = self._json(f"/repos/{rev.project.name}/commits?{httpx.QueryParams(query)}")
        if not isinstance(result, list) or len(result) > 20:
            raise github_error()
        history = []
        for item in result:
            row = parse(upstream.HistoryItem, item)
            date = row.commit.committer.date
            try:
                if datetime.fromisoformat(date).tzinfo is None:
                    raise ValueError
            except ValueError:
                raise github_error() from None
            history.append(
                {"sha": row.sha, "message": redact(row.commit.message)[:1000], "date": date}
            )
        return history
