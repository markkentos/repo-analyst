"""Operator-approved, content-bound profiles shared by the API and the executor."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from repomind.errors import Problem

type Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
type TestName = Annotated[
    str, Field(pattern=r"^tests/(?:[A-Za-z0-9_]+/)*test_[A-Za-z0-9_]+\.py::test_[A-Za-z0-9_]+$")
]
type Data = dict[str, Any]


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def checksum(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def profile_file(path: str) -> bool:
    return (path.startswith("src/flask/") and path.endswith(".py")) or path in {
        "tests/test_basic.py",
        "tests/conftest.py",
    }


class ResourceLimits(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    cpu: Literal[1]
    memory_mib: Literal[1024]
    pids: Literal[64]
    tmp_mib: Literal[256]
    wall_seconds: Literal[60]
    log_bytes: Literal[65536]


class Recipe(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    profile_id: str = Field(pattern=r"^[a-z0-9-]{1,48}$")
    name: str
    purpose: str
    repo: str = Field(pattern=r"^[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+$")
    github_id: int = Field(gt=0)
    sha: str = Field(pattern=r"^[a-f0-9]{40}$")
    scope: Literal[""]
    source_digest: Hash
    python: str = Field(pattern=r"^3\.12\.[0-9]+$")
    base_image: str = Field(pattern=r"^python@sha256:[a-f0-9]{64}$")
    tests: tuple[TestName, ...] = Field(min_length=1, max_length=32)
    environment: dict[str, str]
    limits: ResourceLimits
    report: Literal["pytest-summary-v1"]


class Profile(Recipe):
    indexed_digest: Hash
    image: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    dependencies: Hash
    seccomp: Hash
    driver: Hash
    revision: Hash

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.revision != checksum(canonical(self.model_dump(exclude={"revision"}))):
            raise ValueError("Profile revision mismatch")
        if len(set(self.tests)) != len(self.tests):
            raise ValueError("Duplicate checks")
        return self

    def summary(self) -> Data:
        return self.model_dump(
            mode="json", include={"profile_id", "name", "purpose", "revision", "tests", "limits"}
        )


def profiles(path: Path) -> dict[str, Profile]:
    if not path.is_file():
        return {}
    values = [Profile.model_validate(row) for row in json.loads(path.read_text(encoding="utf-8"))]
    result = {value.profile_id: value for value in values}
    if len(result) != len(values):
        raise ValueError("Profile IDs must be unique")
    return result


def forbidden() -> Problem:
    return Problem("PROFILE_NOT_ALLOWED", "Для этой версии нет такого утверждённого профиля.", 403)
