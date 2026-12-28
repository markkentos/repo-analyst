"""Export a public subset, with no identity, feedback, prompts, raw logs or endpoint URLs."""

from __future__ import annotations

import html
import re
from typing import Any

from repomind.ingest.content import redact
from repomind.ingest.paths import source_url
from repomind.search.corpus import Data
from repomind.store.schema import Repository, Snapshot

_UNSAFE_LINK = re.compile(
    r"(?i)\b(?:[a-z][a-z0-9+.-]*://|www\.)[^\s]+|\b(?:localhost|127\.0\.0\.1)(?::[0-9]+)?\S*"
)
_MD = re.compile(r"([\\\x60*_[\]()#>!|~])")


def _sanitize(value: Any) -> Any:
    if isinstance(value, str):
        return _UNSAFE_LINK.sub("[…]", redact(value))
    if isinstance(value, list):
        return [_sanitize(item) for item in value]
    if isinstance(value, dict):
        return {
            key: _sanitize(val)
            for key, val in value.items()
            if key not in {"snapshot_id", "test_run_id", "run_id", "url", "log"}
        }
    return value


def document(info: Data, snap: Snapshot, repo: Repository, base: Snapshot | None) -> Data:
    answer = info["answer"]
    result: Data = {
        "format": "repomind.v1",
        "repo": repo.name,
        "sha": snap.sha,
        "scope": snap.scope,
        "mode": info["effective_mode"],
        "question": _sanitize(info["question"]),
        "status": answer["status"],
        "generation": answer["generation"],
        "claims": _sanitize(answer["claims"]),
        "evidence": [],
        "limitations": _sanitize(answer["limitations"]),
        "follow_up": _sanitize(answer["follow_up"]),
    }
    if base:
        result.update(base_sha=base.sha, base_scope=base.scope)
    for ev in answer["evidence"]:
        version = base if ev["side"] == "base" else snap
        if not version or version.id != ev["snapshot_id"]:
            raise ValueError("Invalid snapshot reference")
        result["evidence"].append(
            {
                "id": ev["id"],
                "side": ev["side"],
                "sha": version.sha,
                "path": ev["path"],
                "start_line": ev["start_line"],
                "end_line": ev["end_line"],
                "url": source_url(
                    repo.name, version.sha, ev["path"], ev["start_line"], ev["end_line"]
                ),
            }
        )
    for name in ("graph", "comparison", "impact", "goal", "test_report"):
        if answer.get(name):
            result[name] = _sanitize(answer[name])
    return result


def _safe(text: str) -> str:
    return _MD.sub(r"\\\1", html.escape(" ".join(text.splitlines()), quote=False))


def markdown(data: Data) -> str:
    ru = bool(re.search("[а-яё]", data["question"], re.I))

    def say(a: str, b: str) -> str:
        return a if ru else b

    lines = [
        f"# {_safe(data['repo'])} · {data['mode']}",
        "",
        _safe(data["question"]),
        "",
        f"**{say('Версия', 'Version')}** {data['sha']} · {_safe(data['scope'] or '/')}",
    ]
    if data.get("base_sha"):
        lines.extend(["", f"{data['base_sha']} → {data['sha']}"])
    lines.extend(["", f"{say('Статус', 'Status')} · {data['status']} · {data['generation']}", ""])
    claims = data["claims"]
    sources = {item["id"]: item for item in data["evidence"]}
    groups = None
    for claim in claims:
        if claim.get("group") and groups != claim["group"]:
            groups = claim["group"]
            lines.extend(["## " + _safe(groups), ""])
        links = []
        for key in claim["evidence_ids"]:
            ev = sources[key]
            side = f"{ev['side']} · " if "base_sha" in data else ""
            label = f"{side}{ev['path']} · L{ev['start_line']}–L{ev['end_line']}"
            links.append(f"[{_safe(label)}]({ev['url']})")
        kind = (
            {"fact": "Факт", "inference": "Вывод", "proposal": "Предложение"}[claim["kind"]]
            if ru
            else claim["kind"].capitalize()
        )
        lines.extend([f"**{kind}.** {_safe(claim['text'])} " + " · ".join(links), ""])
    if limits := data["limitations"]:
        lines.extend(["## " + say("Ограничения", "Limitations"), ""])
        lines.extend("- " + _safe(value) for value in limits)
    if question := data.get("follow_up"):
        lines.extend(["", _safe(question)])
    return "\n".join(lines).strip() + "\n"
