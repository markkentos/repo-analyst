"""Only operator-controlled configuration belongs here."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Literal, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from repomind.models import MODELS

MIB = 1024 * 1024
GITHUB_API_VERSION = "2026-03-10"
PARSER_VERSION = f"cpython-{sys.version_info.major}.{sys.version_info.minor}/4"
LINKER_VERSION = "scopes-3"
CHUNKER_VERSION = "blocks-1"
FILTER_VERSION = "public-text-1"
PREPROCESS_VERSION = "identifiers-1"
PROMPT_VERSION = "evidence-6"
TOOL_VERSION = "readonly-5"
QWEN_REVISION = MODELS["encoder"]["revision"]
EMBED_DIM = 1024


class Limits(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    archive_bytes: int = 50 * MIB
    expanded_bytes: int = 200 * MIB
    archive_entries: int = 20_000
    max_files: int = 3_000
    file_bytes: int = 512 * 1024
    corpus_tokens: int = 1_000_000
    github_requests: int = 100
    imports: int = 3
    runs: int = 20
    tests: int = 3
    tools: int = 8
    generations: int = 5
    input_tokens: int = 32_000
    output_tokens: int = 4_000
    source_tokens: int = 10_000
    history_tokens: int = 1_500
    import_seconds: int = 600
    run_seconds: int = 60
    test_seconds: int = 60
    parser_seconds: int = 8
    parser_memory_mb: int = 384
    graph_nodes: int = 25
    graph_edges: int = 40
    requests_per_minute: int = 240
    service_per_minute: int = 2_400

    @model_validator(mode="after")
    def positive(self) -> Self:
        if any(value <= 0 for value in self.model_dump().values()):
            raise ValueError("Limits must be positive")
        return self


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="REPOMIND_",
        env_file=".env",
        env_nested_delimiter="__",
        extra="ignore",
        hide_input_in_errors=True,
        allow_inf_nan=False,
        env_ignore_empty=True,
    )

    public: bool = False
    origin: str = "http://localhost:5173"
    database_url: str = Field(default="sqlite:///.data/repomind.sqlite", repr=False)
    data_dir: Path = Path(".data")
    object_bucket: str | None = None
    github_token: SecretStr | None = None
    limits: Limits = Field(default_factory=Limits)
    index_revision: str = "1"
    encoder: Literal["features", "qwen"] = "features"
    encoder_dir: Path = Path(".models/encoder")
    encoder_revision: str = QWEN_REVISION
    reranker_dir: Path | None = None
    generator: Literal["extractive", "local", "remote", "disabled"] = "extractive"
    model_name: str = ""
    model_seed: int | None = Field(default=None, ge=0, lt=2**31)
    model_url: str = "http://127.0.0.1:8081/v1"
    model_key: SecretStr | None = None
    # Operator quotes in USD per million tokens. Accumulated costs use integer microdollars.
    input_price: float = Field(0, ge=0)
    cached_price: float = Field(0, ge=0)
    output_price: float = Field(0, ge=0)
    price_date: str | None = None
    daily_budget: float = Field(0, ge=0)
    session_budget: float = Field(0, ge=0)
    run_budget: float = Field(0, ge=0)
    runner_url: str | None = None
    runner_ca: Path | None = None
    runner_token: SecretStr | None = None
    profiles_path: Path = Path("profiles/approved.json")
    metrics_token: SecretStr | None = None
    otlp_endpoint: str | None = None
    rrf_k: int = Field(60, ge=1)
    lease_seconds: int = Field(60, ge=3)
    heartbeat_seconds: float = Field(15, gt=0)
    poll_seconds: float = Field(0.35, ge=0.01)

    @model_validator(mode="after")
    def validate_deployment(self) -> Self:
        origin = urlsplit(self.origin)
        if (
            origin.scheme not in ("http", "https")
            or not origin.hostname
            or origin.username is not None
            or origin.path
            or origin.query
            or origin.fragment
        ):
            raise ValueError("Set the exact browser origin without a trailing slash")
        if self.public and (origin.scheme != "https" or self.generator == "extractive"):
            raise ValueError("Public mode requires HTTPS and a real or disabled generator")
        if self.public and not self.database_url.startswith("postgresql+psycopg://"):
            raise ValueError("Public mode requires PostgreSQL")
        if self.generator in {"local", "remote"}:
            endpoint = urlsplit(self.model_url)
            if (
                not self.model_name
                or not endpoint.hostname
                or endpoint.scheme not in {"http", "https"}
                or endpoint.username is not None
                or endpoint.query
                or endpoint.fragment
            ):
                raise ValueError("Invalid generator identity or URL")
            if self.generator == "remote" and endpoint.scheme != "https":
                raise ValueError("External models require HTTPS")
            if self.generator == "local" and endpoint.hostname not in {
                "localhost",
                "127.0.0.1",
                "::1",
                "model",
            }:
                raise ValueError(
                    "Local generator must run on loopback or the private model service"
                )
        if self.runner_url:
            target = urlsplit(self.runner_url)
            if (
                not self.runner_token
                or not target.hostname
                or target.scheme != "https"
                or target.username is not None
                or target.query
                or target.fragment
                or len(self.runner_token.get_secret_value()) < 32
            ):
                raise ValueError(
                    "A runner requires HTTPS and a dedicated token of at least 32 characters"
                )
        if self.otlp_endpoint:
            collector = urlsplit(self.otlp_endpoint)
            if (
                not collector.hostname
                or collector.username is not None
                or collector.fragment
                or collector.query
                or (
                    collector.scheme != "https"
                    and not (
                        collector.scheme == "http"
                        and collector.hostname in {"127.0.0.1", "::1", "localhost", "collector"}
                    )
                )
            ):
                raise ValueError("Use HTTPS or a private collector for telemetry")
        if self.metrics_token and (
            len(self.metrics_token.get_secret_value()) < 32
            or not self.metrics_token.get_secret_value().isascii()
        ):
            raise ValueError("Use a dedicated monitoring token of at least 32 ASCII characters")
        if self.heartbeat_seconds >= self.lease_seconds:
            raise ValueError("The heartbeat must renew the lease before it expires")
        return self

    @property
    def versions(self) -> dict[str, str]:
        return {
            "parser": PARSER_VERSION,
            "linker": LINKER_VERSION,
            "chunker": CHUNKER_VERSION,
            "encoder": "features-1"
            if self.encoder == "features"
            else f"qwen3-0.6b/{self.encoder_revision}",
            "preprocess": PREPROCESS_VERSION,
            "filter": FILTER_VERSION,
            "revision": self.index_revision,
        }

    @property
    def index_version(self) -> str:
        data = json.dumps(self.versions, sort_keys=True).encode()
        return hashlib.sha256(data).hexdigest()[:20]


class Example(BaseModel):
    model_config = ConfigDict(frozen=True)
    name: str
    repo: str
    github_id: int
    tag: str
    sha: str
    base_tag: str
    base_sha: str
    license: str
    license_path: str
    question: str


EXAMPLES = tuple(
    Example.model_validate(item)
    for item in json.loads(Path(__file__).with_name("examples.json").read_text("utf-8"))
)
