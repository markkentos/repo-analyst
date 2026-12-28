"""No free-form fixture output leaves the isolated executor."""

from __future__ import annotations

from collections import Counter
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from repomind.runner.profiles import Data, Profile, TestName

type Outcome = Literal["passed", "failed", "no_tests", "timed_out", "infra_error", "cancelled"]
type Milliseconds = Annotated[int, Field(ge=0, le=60000)]


class Check(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: TestName
    status: Literal["passed", "failed", "skipped", "error"]
    duration_ms: Milliseconds


class Output(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_name: Literal["pytest-summary-v1"] = Field(alias="schema")
    isolation: Literal["verified"]
    exit_code: int = Field(ge=0, le=6)
    collected: list[TestName] = Field(max_length=32)
    checks: list[Check] = Field(max_length=32)
    duration_ms: Milliseconds


def empty(status: Literal["timed_out", "cancelled", "infra_error"], duration: int = 0) -> Data:
    return {
        "status": status,
        "passed": 0,
        "failed": 0,
        "skipped": 0,
        "collected": 0,
        "executed": 0,
        "checks": [],
        "duration_ms": min(60000, max(0, duration)),
        "log": "",
        "truncated": False,
    }


def summarize(profile: Profile, output: Output) -> Data:
    requested = set(profile.tests)
    names = [row.name for row in output.checks]
    if output.exit_code == 5 and not output.collected and not names:
        return {**empty("infra_error", output.duration_ms), "status": "no_tests"}
    if (
        len(output.collected) != len(requested)
        or set(output.collected) != requested
        or len(names) != len(requested)
        or set(names) != requested
        or output.exit_code not in {0, 1}
    ):
        return empty("infra_error", output.duration_ms)
    counts = Counter(row.status for row in output.checks)
    passed, failed, skipped = counts["passed"], counts["failed"], counts["skipped"]
    status: Outcome = "infra_error"
    if counts["error"] == 0:
        if failed and output.exit_code == 1:
            status = "failed"
        elif not failed and output.exit_code == 0:
            status = "passed" if passed else "no_tests"
    log = "\n".join(
        f"{row.name}   {row.status.upper()}   {row.duration_ms} ms" for row in output.checks
    ).encode()
    return {
        "status": status,
        "passed": passed,
        "skipped": skipped,
        "failed": failed,
        "duration_ms": output.duration_ms,
        "collected": len(output.collected),
        "executed": passed + failed,
        "checks": [item.model_dump() for item in output.checks],
        "log": log[: profile.limits.log_bytes].decode("utf-8", "ignore"),
        "truncated": len(log) > profile.limits.log_bytes,
    }
