"""Record the public Flask walk-through in a standalone, offline HTML file."""

from __future__ import annotations

import argparse
import base64
import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from html import escape
from pathlib import Path
from string import Template
from typing import Any
from uuid import uuid4

from fastapi.testclient import TestClient

from evaluation.load.archive import Archive, ArchiveRuntime
from evaluation.load.ready import FLASK
from evaluation.load.stand import fresh
from evaluation.run import revision
from repomind.api.app import create_app
from repomind.api.contracts import (
    Answer,
    CitedEdge,
    Evidence,
    PendingTarget,
    SnapshotDetail,
    Source,
)
from repomind.api.security import PREFIX
from repomind.cli import seed_examples
from repomind.ingest.paths import source_url
from repomind.worker import Worker

QUESTION = (
    "Как входящий HTTP-запрос доходит до обработчика маршрута во Flask? "
    "Всегда ли будет вызвана функция приложения?"
)
FOLLOW_UP = "А какой обработчик запустится на /orders в моём приложении?"
APP = "src/flask/app.py"
ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Recording:
    commit: str
    time: str
    snapshot: SnapshotDetail
    primary: Answer
    next_answer: Answer
    excerpts: dict[str, Source]
    notice: str


def _ask(client: TestClient, worker: Worker, **fields: str) -> dict[str, Any]:
    created = (
        client.post(
            PREFIX + "/runs",
            json={"mode": "auto", **fields},
            headers={"Idempotency-Key": uuid4().hex},
        )
        .raise_for_status()
        .json()
    )
    if not worker.step():
        raise ValueError("Missing answer job")
    result: dict[str, Any] = (
        client.get(PREFIX + "/runs/" + created["run_id"]).raise_for_status().json()
    )
    if result["status"] != "completed" or result["question"] != fields["question"]:
        raise ValueError("Unexpected job result")
    return result


def _key(row: Evidence | Source) -> str:
    if (
        row.path != APP
        or row.sha != FLASK.sha
        or row.start_line < 1
        or row.end_line < row.start_line
        or row.end_line - row.start_line >= 120
        or row.url != source_url(FLASK.repo, FLASK.sha, APP, row.start_line, row.end_line)
    ):
        raise ValueError("Unexpected source")
    return f"L{row.start_line}-{row.end_line}"


def capture(archives: Path) -> Recording:
    head, dirty = revision()
    archive = Archive.load(archives, FLASK)
    with fresh(False, "features") as db:
        db.settings.generator = "extractive"
        seed_examples(db, base=False, archives=archives, only=FLASK.name)
        runtime = ArchiveRuntime(db, archive)
        worker = Worker(runtime, ("run",))
        with TestClient(create_app(runtime), base_url="https://testserver") as client:
            info = client.get(PREFIX + "/session").raise_for_status().json()
            client.headers.update(
                {"Origin": db.settings.origin, "X-CSRF-Token": info["csrf_token"]}
            )
            (example,) = client.get(PREFIX + "/examples").raise_for_status().json()["items"]
            sid = example["snapshot_id"]
            url = f"{PREFIX}/snapshots/{sid}"
            snapshot = SnapshotDetail.model_validate(client.get(url).raise_for_status().json())
            if snapshot.repo != FLASK.repo or snapshot.sha != FLASK.sha or snapshot.scope:
                raise ValueError("Unexpected example")
            main = _ask(client, worker, snapshot_id=sid, question=QUESTION)
            more = _ask(
                client,
                worker,
                snapshot_id=sid,
                question=FOLLOW_UP,
                conversation_id=main["conversation_id"],
            )
            primary, follow = (
                Answer.model_validate(main["answer"]),
                Answer.model_validate(more["answer"]),
            )
            if (
                main["effective_mode"] != "trace"
                or primary.generation != "extractive"
                or primary.status != "answered"
                or not primary.graph
                or follow.status not in {"insufficient_evidence", "needs_clarification"}
                or more["conversation_id"] != main["conversation_id"]
            ):
                raise ValueError("Walk-through no longer matches the recorded scenario")

            def read(path: str, start: int, end: int) -> Source:
                params: dict[str, str | int] = {"path": path, "start_line": start, "end_line": end}
                res = client.get(url + "/source", params=params).raise_for_status()
                return Source.model_validate(res.json())

            excerpts: dict[str, Source] = {}
            rows = {r.id: r for r in primary.evidence}
            for claim in primary.claims:
                for eid in claim.evidence_ids:
                    ref = rows[eid]
                    key = _key(ref)
                    if key not in excerpts:
                        src = read(APP, ref.start_line, ref.end_line)
                        if (
                            _key(src) != key
                            or len(src.text.split("\n")) != src.end_line - src.start_line + 1
                        ):
                            raise ValueError("Evidence does not match the source")
                        excerpts[key] = src
            # Read the complete license without guessing its length.
            count = read(FLASK.license_path, 1, 1).line_count
            notice = read(FLASK.license_path, 1, count)
            if notice.sha != FLASK.sha or "Copyright" not in notice.text:
                raise ValueError("Missing license")
            client.delete(PREFIX + "/session").raise_for_status()
    return Recording(
        head + ("-dirty" if dirty else ""),
        datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
        snapshot,
        primary,
        follow,
        excerpts,
        notice.text,
    )


_TOKEN = re.compile(
    r"""(?P<comment>\#.*)|(?P<string>"[^"]*"|'[^']*')|"""
    r"(?P<keyword>\b(?:if|for|in|try|except|raise|return|is|not|None|def|and|or|True|False|as)\b)|"
    r"(?P<method>\b[a-zA-Z_]\w*(?=\())"
)


def _python(line: str) -> str:
    parts = []
    start = 0
    for token in _TOKEN.finditer(line):
        parts.append(escape(line[start : token.start()]))
        parts.append(f'<span class="{token.lastgroup}">{escape(token[0])}</span>')
        start = token.end()
    return "".join(parts) + escape(line[start:])


def _panel(source: Source, number: int) -> str:
    key = _key(source)
    lines = "\n".join(
        f'<div data-line="{n}"><code>{_python(text)}</code></div>'
        for n, text in enumerate(source.text.split("\n"), source.start_line)
    )
    return (
        f'<section class="clip" id="{key}" aria-label="Строки {source.start_line}–{source.end_line}">'
        f'<div class="file"><b>{APP}</b> <span>#{number:02d}</span></div>'
        f'<div class="code" tabindex="0">{lines}</div>'
        f'<div class="source"><span>Строки {source.start_line}–{source.end_line}</span>'
        f'<a href="{escape(source.url)}" rel="noopener noreferrer" target="_blank">На GitHub ↗</a>'
        "</div></section>"
    )


def _answer(data: Recording, refs: dict[str, Evidence]) -> str:
    entries = []
    for i, claim in enumerate(data.primary.claims, 1):
        links = []
        for eid in claim.evidence_ids:
            row = refs[eid]
            key = _key(row)
            if key not in data.excerpts:
                raise ValueError("Missing cited lines")
            links.append(
                f'<a class="lines" href="#{key}">app.py {row.start_line}–{row.end_line}</a>'
            )
        entries.append(
            f"<li><h2><span>{i:02d}</span>{escape(claim.group or 'Вывод')}</h2>"
            f'<p>{escape(claim.text)}</p><div class="links">{"".join(links)}</div></li>'
        )
    return "".join(entries)


def _calls(data: Recording, refs: dict[str, Evidence]) -> str:
    graph = data.primary.graph
    if not graph or graph.sha != FLASK.sha:
        raise ValueError("A matching call diagram is required")
    nodes = {n.id: n.label.rsplit(".", 1)[-1] for n in graph.nodes}
    calls = []
    steps: list[CitedEdge | PendingTarget] = [*graph.edges, *graph.unresolved]
    for edge in steps:
        if edge.type != "calls":
            continue
        ref = refs[edge.evidence_ids[0]]
        _key(ref)
        key = next(
            key
            for key, excerpt in data.excerpts.items()
            if excerpt.start_line <= ref.start_line and excerpt.end_line >= ref.end_line
        )
        label = escape(nodes[edge.source])
        target = (
            escape(nodes[edge.target])
            if isinstance(edge, CitedEdge)
            else f"<em>{escape(edge.expression)}</em>"
        )
        link = (
            f'<a href="#{key}" data-start="{ref.start_line}" data-end="{ref.end_line}">'
            f"<span>{label} <i>→</i> {target}</span><small>{ref.start_line}</small></a>"
        )
        calls.append(link)
    return "".join(calls)


def _digest(text: str) -> str:
    return "sha256-" + base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()


def render(data: Recording) -> str:
    root = Path(__file__).with_name("walkthrough")
    template = Template((root / "page.html").read_text("utf-8"))
    styles = (root / "style.css").read_text("utf-8")
    script = (root / "reader.js").read_text("utf-8")
    coverage = data.snapshot.coverage
    refs = {r.id: r for r in data.primary.evidence}
    for key, row in data.excerpts.items():
        if key != _key(row):
            raise ValueError("Range mismatch")
    return template.substitute(
        logo=(ROOT / "web/public/mark.svg").read_text("utf-8"),
        styles=styles,
        script=script,
        style_hash=_digest(styles),
        script_hash=_digest(script),
        tag=escape(FLASK.tag),
        sha=FLASK.sha,
        recorded=escape(data.time),
        revision=escape(data.commit),
        index=escape(data.snapshot.index_version),
        admitted=coverage.admitted,
        parsed=coverage.parsed,
        skipped=coverage.excluded,
        question=escape(QUESTION),
        claims=_answer(data, refs),
        limit=escape(" ".join(data.primary.limitations)),
        next_question=escape(FOLLOW_UP),
        response=escape(
            " ".join([*data.next_answer.limitations, data.next_answer.follow_up or ""]).strip()
        ),
        panels="".join(_panel(src, i) for i, src in enumerate(data.excerpts.values(), 1)),
        calls=_calls(data, refs),
        notice=escape(data.notice),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archives", type=Path, default=Path(".work/archives"))
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.out.suffix.lower() != ".html":
        parser.error("Choose an HTML output file")
    page = render(capture(args.archives))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(page, "utf-8", newline="\n")


if __name__ == "__main__":
    main()
