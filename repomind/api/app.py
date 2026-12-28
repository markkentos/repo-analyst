"""ASGI application factory. Migrations are performed separately before starting processes."""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import PlainTextResponse
from sqlalchemy import select
from starlette.exceptions import HTTPException

from repomind.api import checks, contracts, dialogs, events, operations, snapshots
from repomind.api.security import PREFIX, Boundary, http_error, invalid_request, problem_response
from repomind.config import Settings
from repomind.errors import Problem, not_found
from repomind.ops import metrics, report
from repomind.runtime import Runtime
from repomind.store.db import Database
from repomind.store.schema import Snapshot
from repomind.telemetry import configure


def create_app(runtime: Runtime | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        rt = runtime or Runtime(Database(Settings()))
        if runtime is None:
            configure(rt.settings, "api")
        app.state.runtime = rt
        try:
            yield
        finally:
            if runtime is None:
                rt.db.close()

    errors: dict[int | str, dict[str, Any]] = {
        code: {"model": contracts.ErrorEnvelope, "description": description}
        for code, description in {
            400: "Invalid JSON or unexpected body",
            401: "Guest session expired or missing",
            403: "Origin, CSRF or profile authorization failed",
            404: "Missing or inaccessible resource",
            409: "State or idempotency conflict",
            413: "Request exceeds 64 KiB",
            415: "Use application/json",
            422: "Invalid field",
            429: "Quota or request rate exceeded",
            503: "Temporarily unavailable",
        }.items()
    }
    app = FastAPI(
        title="RepoMind",
        version="1.0.0",
        lifespan=lifespan,
        description="Read-only analysis of a public source revision. Initialize a guest cookie at GET /api/v1/session. Mutations require the configured Origin and X-CSRF-Token from the session response. New operations require an Idempotency-Key.",
        docs_url=None,
        redoc_url=None,
        openapi_url="/openapi.json",
        redirect_slashes=False,
        responses=errors,
    )
    app.add_middleware(Boundary)
    app.exception_handler(Problem)(problem_response)
    app.exception_handler(RequestValidationError)(invalid_request)
    app.exception_handler(HTTPException)(http_error)

    @app.get("/healthz", include_in_schema=False)
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    def ready() -> dict[str, str]:
        with app.state.runtime.db.transaction() as session:
            session.execute(select(Snapshot.id).limit(1))
        return {"status": "ready"}

    @app.get("/metrics", include_in_schema=False)
    def monitoring(request: Request) -> PlainTextResponse:
        rt: Runtime = app.state.runtime
        token = rt.settings.metrics_token
        value = request.headers.get("authorization", "")
        if not (
            token
            and value.isascii()
            and secrets.compare_digest(value, "Bearer " + token.get_secret_value())
        ):
            raise not_found()
        return PlainTextResponse(metrics(report(rt.db)), media_type="text/plain; version=0.0.4")

    for module in (operations, snapshots, dialogs, events, checks):
        app.include_router(module.router, prefix=PREFIX)
    return app
