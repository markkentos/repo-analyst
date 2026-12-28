"""Public schemas. Internal model, payment and worker records do not cross this boundary."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from repomind.agent.evidence import Claim, Status
from repomind.config import Limits

type Data = dict[str, Any]
type Mode = Literal["auto", "ask", "trace", "impact", "compare", "plan"]
type JobStatus = Literal["queued", "running", "succeeded", "failed", "cancelled"]
type RunStatus = Literal["queued", "running", "completed", "failed", "cancelled"]
type ID = Annotated[str, StringConstraints(min_length=1, max_length=128)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class ImportBody(Input):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {"url": "https://github.com/pallets/flask", "ref": "3.1.2", "scope": "src/flask"}
            ]
        }
    )
    url: str = Field(max_length=280)
    ref: str | None = None
    scope: str | None = None


class RunBody(Input):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "snapshot_id": "snap_target",
                    "mode": "ask",
                    "question": "Где определён dispatch_request?",
                }
            ]
        }
    )
    snapshot_id: ID
    question: str = Field(min_length=1, max_length=4000)
    mode: Mode = "auto"
    conversation_id: ID | None = None
    base_snapshot_id: ID | None = None
    selected_node_id: ID | None = None


class FeedbackBody(Input):
    rating: Literal["up", "down"]
    comment: str | None = Field(None, max_length=1000)
    reason: Literal["wrong_source", "incorrect_claim", "incomplete", "other"] | None = None
    evidence_id: ID | None = None


class TestBody(Input):
    snapshot_id: ID
    profile_id: ID


class ProblemDetail(BaseModel):
    code: str
    message: str
    retryable: bool
    request_id: str
    field: str | None = None
    stage: str | None = None
    retry_after: int | None = None
    details: Data | None = None


class ErrorEnvelope(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "error": {
                        "code": "NOT_FOUND",
                        "message": "Объект не найден.",
                        "retryable": False,
                        "request_id": "req_example",
                    }
                }
            ]
        }
    )
    error: ProblemDetail


class Quota(BaseModel):
    limit: int
    used: int
    remaining: int


class Capabilities(BaseModel):
    generator: Literal["extractive", "local", "remote", "disabled"]
    encoder: Literal["features", "qwen"]
    external_generation: bool
    test_runner: bool
    history: bool
    modes: list[Mode]
    model: str | None


class SessionInfo(BaseModel):
    expires_at: datetime
    csrf_token: str
    quotas: dict[str, Quota]
    limits: Limits
    capabilities: Capabilities


class Acknowledged(BaseModel):
    status: Literal["revoked", "cancelled", "deleted", "detached"]


class Page[T](BaseModel):
    items: list[T]
    next_cursor: str | None


class JobCreated(BaseModel):
    job_id: str
    status: Literal["queued"]
    snapshot_id: None


class RunCreated(BaseModel):
    run_id: str
    conversation_id: str
    status: Literal["queued"]


class TestCreated(BaseModel):
    job_id: str
    test_run_id: str
    status: Literal["queued"]


class JobInfo(BaseModel):
    job_id: str
    kind: Literal["import", "test"]
    status: JobStatus
    stage: str
    counters: Data
    snapshot_id: str | None
    result_id: str | None
    created_at: datetime
    started_at: datetime | None
    ended_at: datetime | None
    error: ProblemDetail | None
    requested: ImportBody | None
    test_run_id: str | None


class SnapshotInfo(BaseModel):
    snapshot_id: str
    repo: str
    sha: str
    scope: str
    tag: str | None
    pinned: bool
    imported: bool
    index_version: str
    status: Literal["ready", "partial"]
    created_at: datetime
    admitted: int
    warnings: list[str]


class ExampleInfo(SnapshotInfo):
    name: str
    question: str
    modes: list[Mode]
    license: str
    license_url: str
    base_snapshot_id: str | None


class SkipReason(BaseModel):
    path: str
    code: str
    stage: str


class Coverage(BaseModel):
    entries: int
    outside: int
    admitted: int
    parsed: int
    text_only: int
    tree_complete: bool
    skips: list[SkipReason]
    excluded: int
    errors: int
    counts: dict[str, int]


class SnapshotDetail(SnapshotInfo):
    # Relative time avoids relying on the user's local clock for access renewal.
    access_ttl_seconds: int | None = Field(default=None, ge=0)
    versions: dict[str, str]
    coverage: Coverage
    stages: dict[str, Data]
    channels: list[str]
    tokens: int
    chunks: int
    nodes: int
    edges: int
    unresolved: int


class FileInfo(BaseModel):
    id: str
    path: str
    language: str
    line_count: int
    status: str
    role: str
    reason: str | None


class Location(BaseModel):
    snapshot_id: str
    sha: str
    path: str
    start_line: int
    end_line: int
    url: str


class Source(Location):
    text: str
    line_count: int
    language: str
    role: str


class Definition(Location):
    id: str
    label: str
    kind: str
    role: str
    signature: str
    symbol_end: int
    parent_id: str | None


class RelatedTest(Definition):
    via: str
    reason: str
    site: Location


class SearchHit(Location):
    id: str
    node_id: str | None
    position: int
    symbol: str
    kind: str
    role: str
    matches: dict[str, int]
    preview: str
    clipped: bool


class Matches(Page[SearchHit]):
    warnings: list[str]
    channels: list[str]


class Guard(BaseModel):
    model_config = ConfigDict(extra="allow")
    line: int
    text: str
    kind: str


class Reference(BaseModel):
    model_config = ConfigDict(extra="allow")
    source: str
    expression: str
    type: str
    reason: str
    site: Location
    guards: list[Guard]


class Relation(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str
    source: str
    target: str
    type: str
    resolution: Literal["resolved", "candidate"]
    method: str
    expression: str
    guards: list[Guard]
    site: Location
    count: int | None = None
    members: list[Location] | None = None


class Graph(BaseModel):
    snapshot_id: str
    sha: str
    center: str | None = None
    nodes: list[Definition]
    edges: list[Relation]
    unresolved: list[Reference]
    truncated: bool
    reason: str | None


class Module(Definition):
    doc: str
    connections: int


class Point(Location):
    model_config = ConfigDict(extra="allow")
    entry_kind: str
    label: str


class Purpose(Location):
    text: str


class Overview(BaseModel):
    purpose: Purpose | None
    packages: list[str]
    modules: list[Module]
    entry_points: list[Point]
    route: list[Relation]
    roles: dict[str, int]
    languages: dict[str, int]
    coverage: Coverage
    limits: list[str]
    graph: Graph
    test_files: int


class Evidence(Location):
    id: str
    side: Literal["base", "target"]


class CitedNode(BaseModel):
    id: str
    label: str
    kind: str
    role: str
    evidence_ids: list[str]


class CitedEdge(BaseModel):
    id: str
    source: str
    target: str
    type: str
    resolution: Literal["resolved", "candidate"]
    method: str
    expression: str
    evidence_ids: list[str]
    guards: list[Guard]


class PendingTarget(BaseModel):
    source: str
    expression: str
    type: str
    reason: str
    evidence_ids: list[str]


class Diagram(BaseModel):
    snapshot_id: str
    sha: str
    nodes: list[CitedNode]
    edges: list[CitedEdge]
    unresolved: list[PendingTarget]
    truncated: bool


class Version(BaseModel):
    snapshot_id: str
    sha: str
    scope: str | None


class Comparison(BaseModel):
    base: Version
    target: Version
    common_scope: str | None
    tree_complete: bool
    scope_absence_verified: bool | None = None
    identical: bool
    total: int
    incomplete: bool
    limitations: list[str]
    counts: dict[str, int]
    categories: dict[str, int] | None = None


class ImpactRoute(BaseModel):
    node: str
    route: str
    edges: list[str]


class Impact(BaseModel):
    groups: dict[str, list[ImpactRoute]]
    test_count: int
    unknown_count: int


class Commit(BaseModel):
    sha: str
    date: str
    message: str


class History(BaseModel):
    path: str
    items: list[Commit]
    page: int
    next_page: int | None


class CheckInfo(BaseModel):
    name: str
    status: Literal["passed", "failed", "skipped", "error"]
    duration_ms: int


class ReportReference(BaseModel):
    test_run_id: str
    profile_id: str
    revision: str
    status: str
    checks: list[CheckInfo] = Field(default_factory=list)
    passed: int = 0
    failed: int = 0
    skipped: int = 0
    duration_ms: int = 0


class Answer(BaseModel):
    status: Status
    claims: list[Claim]
    evidence: list[Evidence]
    limitations: list[str]
    follow_up: str | None
    generation: Literal["model", "limited", "extractive", "system"]
    graph: Diagram | None = None
    unresolved: list[PendingTarget] | None = None
    choices: list[Definition] | None = None
    comparison: Comparison | None = None
    goal: str | None = None
    impact: Impact | None = None
    history: History | None = None
    test_report: ReportReference | None = None


class Usage(BaseModel):
    model_config = ConfigDict(extra="allow")
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    tools: int
    generations: int
    microdollars: int
    currency: str
    duration_ms: int | None = None
    source_tokens: int | None = None
    calls: list[Data]


class RunInfo(BaseModel):
    run_id: str
    conversation_id: str
    snapshot_id: str
    base_snapshot_id: str | None
    selected_node_id: str | None
    question: str
    mode: Mode
    effective_mode: Mode
    status: RunStatus
    stage: str
    created_at: datetime
    started_at: datetime | None
    ended_at: datetime | None
    usage: Usage
    versions: Data
    answer: Answer | None
    error: ProblemDetail | None
    feedback: FeedbackBody | None


class ConversationInfo(BaseModel):
    conversation_id: str
    snapshot_id: str
    repo: str
    sha: str
    title: str
    created_at: datetime
    updated_at: datetime
    last_run_id: str | None
    status: RunStatus | None


class DiffLine(BaseModel):
    block: int
    type: Literal["context", "delete", "add"]
    base_line: int | None
    target_line: int | None
    text: str


class Parameter(BaseModel):
    name: str
    kind: str
    required: bool
    default: str
    type: str


class ChangedDefinition(Definition):
    parameters: list[Parameter]
    raises: list[Data]
    decorators: list[str]


class SymbolChange(BaseModel):
    name: str
    kind: str
    status: Literal["added", "deleted", "modified"]
    base: ChangedDefinition | None
    target: ChangedDefinition | None
    changed_fields: list[str]
    ambiguous: bool
    potentially_breaking: bool
    tests: list[RelatedTest]


class ChangeInfo(BaseModel):
    path: str
    old_path: str | None
    status: Literal["added", "deleted", "modified", "renamed", "moved", "unverified"]
    category: str
    base: Location | None
    target: Location | None
    hypothesis: bool
    similarity: float | None
    possible_targets: list[str]
    lines: list[DiffLine]
    symbols: list[SymbolChange]
    truncated: bool


class Changes(Page[ChangeInfo]):
    comparison: Comparison


class Commits(Page[Commit]):
    path: str
    sha: str
    depth: int
    truncated: bool


class ProfileInfo(BaseModel):
    profile_id: str
    name: str
    purpose: str
    revision: str
    tests: list[str]
    limits: dict[str, int]


class TestInfo(BaseModel):
    job_id: str
    test_run_id: str
    snapshot_id: str
    sha: str
    profile_id: str
    revision: str
    image: str
    started_at: datetime | None
    ended_at: datetime | None
    collected: int
    executed: int
    log_url: str
    status: Literal[
        "queued", "running", "passed", "failed", "no_tests", "infra_error", "timed_out", "cancelled"
    ]
    passed: int
    failed: int
    skipped: int
    duration_ms: int
    checks: list[CheckInfo]
    log: str
    truncated: bool
