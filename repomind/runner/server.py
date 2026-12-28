"""Dedicated runner process. Exposes only an immutable profile/revision pair over TLS."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import secrets
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import StreamingResponse

from repomind.runner.docker import DockerExecutor, Interrupted
from repomind.runner.profiles import Data, canonical, profiles

log = logging.getLogger(__name__)


class Operation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    profile_id: str = Field(pattern=r"^[a-z0-9-]{1,48}$")
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    seconds: float = Field(gt=0, le=60)


def service(approved: Path, token: str, engine: DockerExecutor) -> FastAPI:
    if len(token) < 32 or not token.isascii():
        raise ValueError("Missing or short runner token")
    catalog = profiles(approved)
    if not catalog:
        raise ValueError("No approved profiles")
    for profile in catalog.values():
        engine.verify(profile)
    mutex = threading.Lock()

    def authorize(authorization: Annotated[str | None, Header()] = None) -> None:
        if (
            not authorization
            or not authorization.isascii()
            or not secrets.compare_digest("Bearer " + token, authorization)
        ):
            raise HTTPException(403, "Forbidden")

    app = FastAPI(
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        dependencies=[Depends(authorize)],
        redirect_slashes=False,
    )

    @app.get("/v1/ready")
    def ready() -> Data:
        if engine.blocked:
            raise HTTPException(503, "Blocked")
        return {"revisions": {k: p.revision for k, p in catalog.items()}}

    @app.post("/v1/execute")
    async def execute(body: Operation) -> StreamingResponse:
        selected = catalog.get(body.profile_id)
        if not selected or selected.revision != body.revision:
            raise HTTPException(403, "Forbidden")
        if not mutex.acquire(blocking=False):
            raise HTTPException(503, "Busy")
        cancelled = threading.Event()

        def run() -> Data:
            try:
                return engine.execute(selected, cancelled, body.seconds)
            except Interrupted as signal:
                return {"status": signal.status}
            except Exception as exc:
                log.error("executor.failed", extra={"exception_type": type(exc).__name__})
                return {"status": "infra_error"}
            finally:
                mutex.release()

        result = asyncio.get_running_loop().run_in_executor(None, run)

        async def watch() -> AsyncIterator[bytes]:
            try:
                while not result.done():
                    yield b'{"active":true}\n'
                    await asyncio.wait([result], timeout=0.25)
                yield canonical({"revision": selected.revision, **result.result()}) + b"\n"
            finally:
                cancelled.set()

        return StreamingResponse(
            watch(),
            media_type="application/x-ndjson",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--approved", type=Path, default=Path("profiles/approved.json"))
    parser.add_argument("--seccomp", type=Path, default=Path("profiles/seccomp.json"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8843)
    parser.add_argument("--cert", required=True)
    parser.add_argument("--key", required=True)
    args = parser.parse_args()
    app = service(
        args.approved, os.environ.pop("REPOMIND_EXECUTOR_TOKEN", ""), DockerExecutor(args.seccomp)
    )
    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        ssl_keyfile=args.key,
        ssl_certfile=args.cert,
        proxy_headers=False,
        access_log=False,
        limit_concurrency=8,
        timeout_keep_alive=5,
    )


if __name__ == "__main__":
    main()
