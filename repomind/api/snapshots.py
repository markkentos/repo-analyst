"""Direct read-only features work independently of answer generation."""

from __future__ import annotations

from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Query
from pydantic import AwareDatetime
from sqlalchemy import select

from repomind.access import PUBLIC_TTL
from repomind.agent.intent import MODES
from repomind.api import contracts as api
from repomind.api.pagination import Pages
from repomind.api.security import Reader, Writer
from repomind.config import EXAMPLES
from repomind.errors import Problem
from repomind.ingest.github import Project, Revision
from repomind.ingest.paths import relative_path
from repomind.maintenance import detach
from repomind.search.corpus import Data
from repomind.search.graph import RELATIONS, local_graph, related_tests
from repomind.search.overview import overview
from repomind.store.schema import Access, Repository, Snapshot, now
from repomind.telemetry import count

router = APIRouter(tags=["Snapshots"])


def _imported(ctx: Reader) -> set[str]:
    with ctx.db.transaction() as session:
        return set(
            session.scalars(
                select(Access.snapshot_id).where(
                    Access.session_id == ctx.owner, Access.imported.is_(True)
                )
            )
        )


def _info(snap: Snapshot, repo: Repository, imported: set[str]) -> Data:
    return {
        "snapshot_id": snap.id,
        "repo": repo.name,
        "sha": snap.sha,
        "scope": snap.scope,
        "tag": snap.tag,
        "pinned": snap.pinned,
        "imported": snap.id in imported,
        "index_version": snap.index_version,
        "created_at": snap.created_at,
        "status": snap.status,
        "admitted": snap.manifest["coverage"]["admitted"],
        "warnings": snap.manifest["warnings"],
    }


@router.get("/examples", response_model=api.Page[api.ExampleInfo])
def examples(ctx: Reader, paging: Pages) -> Data:
    available = ctx.runtime.gate.available(ctx.owner, pinned_only=True)
    ready = {
        (r.external_id, s.sha): (s, r)
        for s, r in available
        if s.index_version == ctx.runtime.settings.index_version and not s.scope
    }
    results = []
    imported = _imported(ctx)
    for ex in EXAMPLES:
        if pair := ready.get((ex.github_id, ex.sha)):
            snap, repo = pair
            base = ready.get((ex.github_id, ex.base_sha))
            results.append(
                {
                    **_info(snap, repo, imported),
                    "name": ex.name,
                    "question": ex.question,
                    "license": ex.license,
                    "license_url": f"https://github.com/{repo.name}/blob/{ex.sha}/{quote(ex.license_path)}",
                    "modes": list(MODES),
                    "base_snapshot_id": base[0].id if base else None,
                }
            )
    return paging.page(results, "examples", ctx.runtime.settings.index_version)


@router.get("/snapshots", response_model=api.Page[api.SnapshotInfo])
def snapshots(ctx: Reader, paging: Pages) -> Data:
    imported = _imported(ctx)
    records = [_info(s, r, imported) for s, r in ctx.runtime.gate.available(ctx.owner)]
    return paging.page(records, "snapshots", "newest")


@router.get("/snapshots/{snapshot_id}", response_model=api.SnapshotDetail)
def snapshot(snapshot_id: str, ctx: Reader) -> Data:
    snap, repo = ctx.runtime.authorize(ctx.owner, snapshot_id)
    info = {**_info(snap, repo, _imported(ctx)), **snap.manifest}
    ttl = (repo.checked_at + PUBLIC_TTL - now()).total_seconds()
    return {**info, "access_ttl_seconds": max(0, int(ttl))}


@router.delete("/snapshots/{snapshot_id}", response_model=api.Acknowledged, status_code=202)
def remove_snapshot(snapshot_id: str, ctx: Writer) -> Data:
    with ctx.db.transaction(write=True) as session:
        detach(session, ctx.owner, snapshot_id)
    ctx.runtime.cache.evict(snapshot_id)
    return {"status": "detached"}


@router.get(
    "/snapshots/{snapshot_id}/overview",
    response_model=api.Overview,
    response_model_exclude_unset=True,
)
def project_overview(snapshot_id: str, ctx: Reader) -> Data:
    return overview(ctx.runtime.corpus(ctx.owner, snapshot_id))


def _prefix(prefix: str) -> str:
    if prefix:
        relative_path(prefix.removesuffix("/"))
    return prefix


@router.get("/snapshots/{snapshot_id}/files", response_model=api.Page[api.FileInfo])
def files(snapshot_id: str, ctx: Reader, paging: Pages, prefix: str = "") -> Data:
    c = ctx.runtime.corpus(ctx.owner, snapshot_id)
    _prefix(prefix)
    matches = [p for p in sorted(c.files) if p.startswith(prefix)]
    page = paging.page(matches, "files", snapshot_id, prefix)
    page["items"] = [
        {
            "id": f.id,
            "path": f.path,
            "language": f.language,
            "line_count": f.line_count,
            "role": f.role,
            "status": f.status,
            "reason": f.reason,
        }
        for f in (c.file(path) for path in page["items"])
    ]
    return page


@router.get("/snapshots/{snapshot_id}/source", response_model=api.Source)
def source(snapshot_id: str, ctx: Reader, path: str, start_line: int, end_line: int) -> Data:
    """Read an inclusive, one-based range of at most 120 lines."""
    c = ctx.runtime.corpus(ctx.owner, snapshot_id)
    return c.read(relative_path(path), start_line, end_line)


@router.get("/snapshots/{snapshot_id}/symbols", response_model=api.Page[api.Definition])
def symbols(
    snapshot_id: str,
    ctx: Reader,
    paging: Pages,
    q: Annotated[str, Query(max_length=1024)] = "",
    kind: str | None = None,
    path: str | None = None,
) -> Data:
    c = ctx.runtime.corpus(ctx.owner, snapshot_id)
    if path:
        c.file(relative_path(path))
    term = q.strip().casefold()
    rows = sorted(
        (
            n
            for n in (c.by_path.get(path, []) if path else c.nodes.values())
            if (kind == n.kind if kind else n.kind != "file") and term in n.qualname.casefold()
        ),
        key=lambda n: (
            n.name != q,
            n.name.casefold() != term,
            c.file(n.path).role != "implementation",
            n.path,
            n.start_line,
            n.id,
        ),
    )
    page = paging.page(rows, "symbols", snapshot_id, q, kind, path)
    page["items"] = [c.definition(n) for n in page["items"]]
    return page


@router.get(
    "/snapshots/{snapshot_id}/graph", response_model=api.Graph, response_model_exclude_unset=True
)
def graph(
    snapshot_id: str,
    ctx: Reader,
    node_id: api.ID,
    direction: Literal["in", "out", "both"] = "both",
    depth: Annotated[int, Query(ge=1, le=3)] = 1,
    types: Annotated[str | None, Query(max_length=250)] = None,
) -> Data:
    """Optional types is a comma-separated list of relation kinds."""
    c = ctx.runtime.corpus(ctx.owner, snapshot_id)
    relations = tuple(dict.fromkeys(types.split(","))) if types else RELATIONS
    if set(relations) - set(RELATIONS):
        raise Problem("INVALID_RELATION", "Выберите доступный вид связи.", field="types")
    c.node(node_id)
    return local_graph(c, node_id, direction, depth, relations)


@router.get("/snapshots/{snapshot_id}/search", response_model=api.Matches)
def search(
    snapshot_id: str,
    ctx: Reader,
    paging: Pages,
    q: Annotated[str, Query(min_length=1, max_length=4000)],
    kind: str | None = None,
    prefix: str = "",
) -> Data:
    query = q.strip()
    if not query:
        raise Problem("INVALID_FIELD", "Введите текст для поиска.", field="q")
    engine = ctx.runtime.search(ctx.owner, snapshot_id)
    result = engine.run(query, kind=kind, prefix=_prefix(prefix))
    count(searches=1, empty=int(not result.audit["ranked"]))
    return {
        **paging.page(result.rows(engine.corpus), "search", snapshot_id, query, kind, prefix),
        "warnings": result.warnings,
        "channels": list(result.audit["channels"]),
    }


@router.get("/snapshots/{snapshot_id}/related-tests", response_model=api.Page[api.RelatedTest])
def related(snapshot_id: str, ctx: Reader, paging: Pages, node_id: api.ID) -> Data:
    c = ctx.runtime.corpus(ctx.owner, snapshot_id)
    return paging.page(related_tests(c, c.node(node_id)), "related", snapshot_id, node_id)


@router.get("/snapshots/{snapshot_id}/history", response_model=api.Commits)
def history(
    snapshot_id: str, ctx: Reader, paging: Pages, path: str, since: AwareDatetime | None = None
) -> Data:
    """List commits touching this indexed path, bounded by the snapshot SHA and optional start time."""
    c = ctx.runtime.corpus(ctx.owner, snapshot_id)
    c.file(relative_path(path))
    keys = ("history", snapshot_id, path, since)
    start = paging.start(*keys)
    rev = Revision(Project(c.repo.external_id, c.repo.name, ""), c.snapshot.sha)
    gh = ctx.runtime.gate.github()
    rows: list[dict[str, str]] = []
    page = start // 20 + 1
    skip = start % 20
    # A GitHub page has 20 entries. One more entry distinguishes the last page.
    while len(rows) <= min(paging.limit, 20) and page <= 20:
        items = gh.history(rev, path, page, since)
        rows.extend(items[skip:])
        if len(items) < 20:
            break
        skip = 0
        page += 1
    limit = min(paging.limit, 20)
    end = start + min(len(rows), limit)
    return {
        "path": path,
        "sha": c.snapshot.sha,
        "items": rows[:limit],
        "depth": end,
        "next_cursor": paging._encode(end, keys) if len(rows) > limit else None,
        "truncated": end >= 400 or len(rows) > limit,
    }
