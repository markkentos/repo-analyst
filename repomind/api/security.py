"""HTTP-only security boundary. Do not copy payloads, query strings or cookies to logs."""

from __future__ import annotations

import json
import logging
import re
import secrets
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Annotated, Any, NoReturn

from fastapi import Depends, Header, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.security import APIKeyCookie
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from repomind.access import COOKIE, PUBLIC_TTL, csrf, digest, guest, rate_limit, visibility_error
from repomind.errors import Problem, expired, not_found
from repomind.runtime import Runtime
from repomind.search.corpus import Corpus
from repomind.search.retrieval import Retriever
from repomind.store.index import PUBLISHED
from repomind.store.schema import (
    Access,
    Conversation,
    Job,
    Observation,
    Repository,
    Snapshot,
    now,
    uid,
)
from repomind.telemetry import Sample, clean, observe

log = logging.getLogger(__name__)
MAX_REQUEST = 65536
PREFIX = "/api/v1"
COOKIE_AUTH = APIKeyCookie(name=COOKIE, auto_error=False)
UNSAFE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff]")


def clear_cookie(response: Response) -> None:
    response.delete_cookie(COOKIE, path=PREFIX, secure=True, httponly=True, samesite="lax")


def problem_response(request: Request, problem: Problem) -> JSONResponse:
    request.state.problem_code = problem.code
    response = JSONResponse(
        {"error": problem.public(request.state.request_id)}, status_code=problem.status
    )
    if problem.retry_after is not None:
        response.headers["Retry-After"] = str(problem.retry_after)
    if problem.code == "SESSION_EXPIRED":
        clear_cookie(response)
    return response


async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
    error = exc.errors()[0]
    if error["type"] == "json_invalid":
        return problem_response(request, bad_json())
    path = error.get("loc") or []
    field = ".".join(str(value)[:100] for value in path[1:] if isinstance(value, (int, str)))
    if not field or UNSAFE.search(field):
        field = "body"
    details = {
        "question": "Введите вопрос длиной от 1 до 4 000 символов.",
        "comment": "Длина комментария не должна превышать 1 000 символов.",
        "limit": "Размер страницы должен быть от 1 до 100.",
        "direction": "Допустимые направления — in, out и both.",
        "Idempotency-Key": "Передайте Idempotency-Key.",
        "q": "Введите текст для поиска.",
    }
    message = details.get(field, "Проверьте значение и формат поля.")
    return problem_response(request, Problem("INVALID_FIELD", message, field=field))


async def http_error(request: Request, exc: HTTPException) -> JSONResponse:
    if exc.status_code == 404:
        return problem_response(request, not_found())
    return problem_response(
        request, Problem("HTTP_ERROR", "Запрос не поддерживается.", exc.status_code)
    )


def bad_json() -> Problem:
    return Problem("INVALID_JSON", "Передайте корректный JSON в кодировке UTF-8.", 400)


def _dup_safe(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError
    return data


def _invalid_constant(_: str) -> NoReturn:
    raise ValueError


def _safe(value: Any, depth: int = 0) -> bool:
    if depth > 16:
        return False
    if isinstance(value, dict):
        return all(_safe(k, depth + 1) and _safe(v, depth + 1) for k, v in value.items())
    if isinstance(value, list):
        return all(_safe(i, depth + 1) for i in value)
    if isinstance(value, str):
        return not UNSAFE.search(value)
    return True


def _consume(request: Request) -> None:
    rt: Runtime = request.app.state.runtime
    peer = request.client.host if request.client else "unknown"
    with rt.db.transaction(write=True) as session:
        rate_limit(session, rt.settings, peer)


async def _inspect(req: Request, receive: Receive) -> Receive:
    if len(req.scope["query_string"]) > 32768 or len(req.scope.get("raw_path", b"")) > 8192:
        raise Problem("REQUEST_TOO_LARGE", "Слишком длинный адрес запроса.", 413)
    pairs = req.query_params.multi_items()
    if UNSAFE.search(req.url.path) or any(UNSAFE.search(k + v) for k, v in pairs):
        raise Problem("INVALID_FIELD", "В запросе есть недопустимые символы.")
    rt: Runtime = req.app.state.runtime
    headers = Headers(scope=req.scope)
    if len(headers.getlist("origin")) > 1:
        raise Problem("INVALID_ORIGIN", "Недопустимый источник запроса.", 403)
    origin = headers.get("origin")
    if (origin and origin != rt.settings.origin) or headers.get("sec-fetch-site") == "cross-site":
        raise Problem("INVALID_ORIGIN", "Недопустимый источник запроса.", 403)
    if req.method not in {"GET", "HEAD"} and origin != rt.settings.origin:
        raise Problem("INVALID_ORIGIN", "Укажите исходный адрес приложения в Origin.", 403)
    await run_in_threadpool(_consume, req)
    size = headers.get("content-length")
    if size and (
        not size.isascii() or not size.isdigit() or len(size) > 9 or int(size) > MAX_REQUEST
    ):
        raise Problem("REQUEST_TOO_LARGE", "Размер запроса ограничен 64 КиБ.", 413)
    if req.method in {"GET", "HEAD"}:
        if headers.get("transfer-encoding") or (size and int(size)):
            raise Problem("UNEXPECTED_BODY", "Этот запрос не принимает тело.", 400)
        return receive
    data = bytearray()
    while True:
        msg = await receive()
        if msg["type"] == "http.disconnect":
            raise Problem("DISCONNECTED", "Соединение прервано.", 400)
        data.extend(msg.get("body", b""))
        if len(data) > MAX_REQUEST:
            raise Problem("REQUEST_TOO_LARGE", "Размер запроса ограничен 64 КиБ.", 413)
        if not msg.get("more_body"):
            break
    if data:
        if headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            raise Problem("INVALID_CONTENT_TYPE", "Используйте application/json.", 415)
        try:
            raw = json.loads(
                data.decode("utf-8"), object_pairs_hook=_dup_safe, parse_constant=_invalid_constant
            )
        except (ValueError, RecursionError):
            raise bad_json() from None
        if not _safe(raw):
            raise Problem("INVALID_FIELD", "Проверьте вложенность JSON и символы в тексте.")
        if (req.method == "DELETE" or req.url.path.endswith("/cancel")) and raw != {}:
            raise Problem("UNEXPECTED_BODY", "Запрос не принимает параметры.")
    sent = False

    async def replay() -> Message:
        nonlocal sent
        if sent:
            return await receive()
        sent = True
        return {"type": "http.request", "body": bytes(data), "more_body": False}

    return replay


def _record(runtime: Runtime, sample: Sample) -> None:
    try:
        with runtime.db.transaction(write=True) as session:
            session.add(
                Observation(
                    operation="http",
                    stage=sample.stage,
                    result=sample.code or sample.result,
                    duration_ms=sample.duration_ms,
                    counters=clean(sample.counts),
                )
            )
    except Exception as exc:
        log.warning("telemetry.unavailable", extra={"exception_type": type(exc).__name__})


class Boundary:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        req = Request(scope)
        req.state.request_id = uid()
        with observe("http", "request", request_id=req.state.request_id) as record:

            async def monitor(message: Message) -> None:
                if message["type"] == "http.response.start":
                    status = message["status"]
                    record.counts["http_status"] = status
                    if status >= 400:
                        record.result = "error" if status >= 500 else "rejected"
                        record.code = getattr(req.state, "problem_code", str(status))
                    record.counts["technical"] = int(
                        status >= 500 or record.code == "INDEX_INTEGRITY_ERROR"
                    )
                await send(message)

            try:
                await self._process(req, scope, receive, monitor)
            finally:
                record.stage = getattr(scope.get("route"), "name", "unmatched")
        # Count completed synchronous work, plus errors before any job could be enqueued.
        # Polling, event streams and admissions must not inflate the success denominator.
        if scope["path"].startswith(PREFIX) and (
            record.counts.get("technical")
            or (
                record.result == "ok"
                and record.stage
                in {
                    "source",
                    "search",
                    "graph",
                    "related",
                    "history",
                    "project_overview",
                    "symbols",
                    "files",
                    "export_run",
                    "changes",
                }
            )
        ):
            await run_in_threadpool(_record, req.app.state.runtime, record)

    async def _process(self, req: Request, scope: Scope, receive: Receive, send: Send) -> None:
        started = False

        async def safe_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = MutableHeaders(scope=message)
                headers["X-Request-ID"] = req.state.request_id
                headers["X-Content-Type-Options"] = "nosniff"
                headers["Cache-Control"] = "no-store"
                headers["Referrer-Policy"] = "no-referrer"
                headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'"
            await send(message)

        try:
            if scope["path"].startswith(PREFIX):
                receive = await _inspect(req, receive)
            await self.app(scope, receive, safe_send)
            return
        except Problem as exc:
            problem = exc
        except Exception as exc:
            # Raw validation exceptions can contain the failed response and full sources.
            log.error(
                "http.unexpected",
                extra={"request_id": req.state.request_id, "exception_type": type(exc).__name__},
            )
            problem = Problem(
                "SERVICE_UNAVAILABLE",
                "Сервис временно недоступен. Повторите попытку.",
                503,
                retry_after=5,
            )
        if not started:
            await problem_response(req, problem)(scope, receive, safe_send)


@dataclass(frozen=True)
class Context:
    runtime: Runtime
    owner: str
    request_id: str
    grants: set[str] = field(default_factory=set, compare=False)
    jobs: set[str] = field(default_factory=set, compare=False)
    conversations: set[str] = field(default_factory=set, compare=False)

    @property
    def db(self):
        return self.runtime.db

    def authorize(self, snapshot_id: str) -> tuple[Snapshot, Repository]:
        pair = self.runtime.authorize(self.owner, snapshot_id)
        self.grants.add(snapshot_id)
        return pair

    def corpus(self, snapshot_id: str) -> Corpus:
        return self.runtime.cache.load(*self.authorize(snapshot_id))

    def search(self, snapshot_id: str) -> Retriever:
        return Retriever(self.corpus(snapshot_id), self.runtime.encoder, self.runtime.reranker)

    def recheck(self) -> None:
        """Check again after slow I/O, before the first response byte. No remote calls."""
        with self.db.transaction() as session:
            guest(session, self.owner)
            if self.grants:
                grants = dict(
                    session.execute(
                        select(Snapshot.id, Repository.checked_at)
                        .join(Repository, Repository.id == Snapshot.repo_id)
                        .join(Access, Access.snapshot_id == Snapshot.id)
                        .where(
                            Access.session_id == self.owner,
                            Snapshot.id.in_(self.grants),
                            Snapshot.status.in_(PUBLISHED),
                            Repository.accessible.is_(True),
                        )
                    )
                    .tuples()
                    .all()
                )
                if grants.keys() != self.grants:
                    raise not_found()
                if any(stamp <= now() - PUBLIC_TTL for stamp in grants.values()):
                    raise visibility_error()
            for table, keys in ((Job, self.jobs), (Conversation, self.conversations)):
                if keys:
                    visible = session.scalars(
                        select(table.id).where(table.id.in_(keys), table.session_id == self.owner)
                    )
                    if set(visible) != keys:
                        raise not_found()


def authenticate(request: Request, token: Annotated[str | None, Depends(COOKIE_AUTH)]) -> Context:
    if not token or not token.isascii() or len(token) > 100:
        raise expired()
    rt: Runtime = request.app.state.runtime
    owner = digest(token)
    with rt.db.transaction() as session:
        guest(session, owner)
    return Context(rt, owner, request.state.request_id)


def protect(
    request: Request,
    ctx: Annotated[Context, Depends(authenticate)],
    origin: Annotated[str | None, Header()] = None,
    x_csrf_token: Annotated[str | None, Header()] = None,
) -> Context:
    token = request.cookies[COOKIE]
    if (
        origin != ctx.runtime.settings.origin
        or not x_csrf_token
        or not x_csrf_token.isascii()
        or not secrets.compare_digest(x_csrf_token, csrf(token))
    ):
        raise Problem("CSRF_FAILED", "Обновите страницу для подтверждения запроса.", 403)
    return ctx


def guarded_read(ctx: Annotated[Context, Depends(authenticate)]) -> Iterator[Context]:
    yield ctx
    ctx.recheck()


Reader = Annotated[Context, Depends(guarded_read, scope="function")]
Writer = Annotated[Context, Depends(protect)]
IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)]
