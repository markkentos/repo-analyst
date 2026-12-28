"""Five closed-loop guests, alternating simple and multi-step questions on Flask."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from contextlib import AsyncExitStack
from dataclasses import dataclass

import httpx

from evaluation.load.client import Fault, decode, operation, session, timed
from evaluation.load.metrics import Data, Journal
from repomind.config import EXAMPLES

FLASK = next(e for e in EXAMPLES if e.name == "Flask")
LANES = 5
GROUPS = ("read", "search", "direct", "complex")
DIRECT = (
    "Где определён Flask.dispatch_request и что он возвращает?",
    "Which exception does Flask.raise_routing_exception raise outside debug mode?",
    "Где функция jsonify получает провайдера JSON?",
    "How does Flask.create_url_adapter bind a URL map for a request?",
    "В какой метод передаёт управление Flask.__call__?",
)
COMPLEX = (
    ("trace", "Как запрос проходит от WSGI-входа до обработчика маршрута? Укажи ранний выход."),
    (
        "impact",
        "Which direct callers, imports and tests could a new required parameter of stream_with_context affect?",
    ),
    (
        "plan",
        "Предложи план добавления флага для подавления повторных сообщений в flash. Что нужно проверить?",
    ),
    (
        "compare",
        "Compare stream_with_context in the two versions. Which contexts are pushed and when?",
    ),
)


class Pace:
    """Budget worst-case HTTP exchanges before timing, without changing guest quotas."""

    def __init__(self) -> None:
        self.window: deque[float] = deque()
        self.lock = asyncio.Lock()

    async def hold(self, exchanges: int) -> None:
        async with self.lock:
            while True:
                now = time.monotonic()
                while self.window and self.window[0] <= now - 61:
                    self.window.popleft()
                if len(self.window) + exchanges <= 195:
                    self.window.extend([now] * exchanges)
                    return
                await asyncio.sleep(max(0.001, 61 - (now - self.window[0])))


@dataclass
class Guest:
    client: httpx.AsyncClient
    target: str
    base: str
    quota: int
    metadata: Data


async def open_guest(
    stack: AsyncExitStack, url: str, origin: str, generator: str, pace: Pace
) -> Guest:
    # Session, examples, two access checks and the corresponding sign-out.
    await pace.hold(5)
    client, info = await stack.enter_async_context(session(url, origin, generator))
    items = decode(await client.get("examples"))["items"]
    ex = next((p for p in items if p["repo"] == FLASK.repo and p["sha"] == FLASK.sha), None)
    if not ex or not ex["base_snapshot_id"]:
        raise ValueError("Both approved versions of Flask must be prepared")
    target, base = ex["snapshot_id"], ex["base_snapshot_id"]
    for key, sha in ((target, FLASK.sha), (base, FLASK.base_sha)):
        detail = decode(await client.get(f"snapshots/{key}"))
        if (
            detail["sha"] != sha
            or detail["index_version"] != ex["index_version"]
            or detail["scope"]
        ):
            raise ValueError("Unexpected SHA, scope or index version")
    quota = int(info["quotas"]["runs"]["remaining"])
    if quota < 1:
        raise ValueError("No available guest quota")
    return Guest(
        client,
        target,
        base,
        quota,
        {
            "capabilities": info["capabilities"],
            "index_version": ex["index_version"],
            "limits": info["limits"],
            "versions": detail["versions"],
            "sha": FLASK.sha,
            "base": FLASK.base_sha,
        },
    )


async def lookup(guest: Guest, kind: str, index: int, row: Data) -> None:
    path = f"snapshots/{guest.target}/"
    if kind == "read":
        # Five fully populated, different 120-line windows on the same target SHA.
        start = 600 + (index % 5) * 120
        params: Data = {"path": "src/flask/app.py", "start_line": start, "end_line": start + 119}
        row["start_line"] = start
        result = decode(await guest.client.get(path + "source", params=params))
        if (
            result["sha"] != FLASK.sha
            or result["snapshot_id"] != guest.target
            or any(result[key] != value for key, value in params.items())
            or not result["text"]
        ):
            raise Fault("INCORRECT_SOURCE")
    else:
        row["question"] = index % len(DIRECT)
        result = decode(
            await guest.client.get(path + "search", params={"q": DIRECT[row["question"]]})
        )
        row.update(
            matches=len(result["items"]),
            channels=result["channels"],
            warnings=len(result["warnings"]),
        )


async def step(guest: Guest, kind: str, index: int, lane: int, generation: int, pace: Pace) -> Data:
    row: Data = {"lane": lane, "guest": generation, "kind": kind, "index": index}
    if kind in {"read", "search"}:
        await pace.hold(1)
        async with timed(row):
            await lookup(guest, kind, index, row)
        return row
    if kind == "direct":
        number = index % len(DIRECT)
        mode, question = "ask", DIRECT[number]
    else:
        number = index % len(COMPLEX)
        mode, question = COMPLEX[number]
    row.update(question=number, requested_mode=mode)
    body = {"snapshot_id": guest.target, "mode": mode, "question": question}
    if mode == "compare":
        body["base_snapshot_id"] = guest.base
    await pace.hold(3)
    async with timed(row) as start:
        await operation(guest.client, row, body, start)
    return row


async def run(
    folder: Journal, url: str, origin: str, generator: str, count: int, metadata: Data
) -> None:
    pace = Pace()
    barrier = asyncio.Barrier(LANES)
    per_lane = count // LANES

    async def lane(number: int) -> None:
        async with AsyncExitStack() as stack:
            guest = await open_guest(stack, url, origin, generator, pace)
            if guest.metadata != metadata:
                raise ValueError("The deployment changed between checks")
            # Open the actual code and prime both the corpus cache and search encoder.
            await pace.hold(2)
            for kind in GROUPS[:2]:
                await lookup(guest, kind, number, {})
            for kind in GROUPS[:2]:
                await barrier.wait()
                for j in range(per_lane):
                    folder.save(await step(guest, kind, j * LANES + number, number, 1, pace))
            await barrier.wait()
            generation = 1
            for j in range(per_lane):
                for kind in ("direct", "complex") if number % 2 == 0 else ("complex", "direct"):
                    if guest.quota == 0:
                        await stack.aclose()
                        generation += 1
                        guest = await open_guest(stack, url, origin, generator, pace)
                        if guest.metadata != metadata:
                            raise ValueError("Index or settings changed during the run")
                    folder.save(
                        await step(guest, kind, j * LANES + number, number, generation, pace)
                    )
                    guest.quota -= 1

    async with asyncio.TaskGroup() as group:
        for i in range(LANES):
            group.create_task(lane(i))
