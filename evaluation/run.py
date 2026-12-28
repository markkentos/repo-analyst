"""Run a deterministic, predeclared offline benchmark without exposing reference answers to the model."""

from __future__ import annotations

import argparse
import os
import platform
import random
import re
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from evaluation.cards import ROOT, Card, load_cards
from evaluation.coverage import coverage, inspect_answer, references
from evaluation.inventory import Bank, write_json
from repomind.agent.provider import INSTRUCTIONS, MODE_RULES, ChatGenerator, default_usage
from repomind.agent.workflow import analyze
from repomind.config import PROMPT_VERSION, TOOL_VERSION, Settings
from repomind.errors import Problem, timed_out
from repomind.models import MODELS
from repomind.runner.profiles import canonical, checksum
from repomind.search.corpus import Data
from repomind.search.encoders import Encoder, QwenReranker, Reranker, make_encoder
from repomind.search.retrieval import RANKING_VERSION, VARIANTS, Retriever
from repomind.store.db import Database
from repomind.store.schema import now

SEED = 1729
PLANS = {
    "full": (VARIANTS, 3),
    "paired": (("B3", "B4"), 1),
    "minimal": (("B4",), 1),
    "tuning": (VARIANTS, 1),
}


class Capture:
    """Retain coordinates of the actual generation inputs without copying source strings."""

    def __init__(self, client: ChatGenerator, repo: str):
        self.client = client
        self.repo = repo
        self.calls: list[Data] = []

    def generate(
        self, payload: Data, allowed: list[str], *, correction: list[str] | None = None
    ) -> Any:
        before = self.client.usage["generations"]
        try:
            return self.client.generate(payload, allowed, correction=correction)
        finally:
            if self.client.usage["generations"] > before:
                self.calls.append(
                    {
                        "shown": references(self.repo, payload["sources"]),
                        "tools": list(allowed),
                        "correction": correction,
                        "input_digest": checksum(canonical(payload)),
                    }
                )


def run_one(
    bank: Bank,
    card: Card,
    variant: str,
    encoder: Encoder,
    reranker: Reranker | None,
    *,
    phase: str,
    client_factory: Callable[[Data, Callable[[], float]], ChatGenerator] | None = None,
) -> Data:
    cfg = bank.db.settings
    c = bank.open(card.repo, card.sha)
    retriever = Retriever(c, encoder, reranker)
    base = bank.open(card.repo, card.base_sha) if card.base_sha else None
    usage = default_usage()
    audit: Data = {}
    events: list[Data] = []
    start = time.monotonic()

    def left() -> float:
        return cfg.limits.run_seconds - (time.monotonic() - start)

    def check() -> None:
        if left() <= 0:
            raise timed_out()

    def emit(kind: str, stage: str, data: Data) -> None:
        events.append(
            {"kind": kind, "stage": stage, "ms": round((time.monotonic() - start) * 1000), **data}
        )

    capture = (
        Capture(
            client_factory(usage, left)
            if client_factory
            else ChatGenerator(cfg, usage, remaining=left),
            card.repo,
        )
        if phase == "model"
        else None
    )
    answer: Data = {}
    status = "success"
    error = None
    try:
        if phase == "search":
            first = retriever.run(card.question, mode=card.mode, variant=variant)
            audit["first"] = [
                {
                    "id": f.id,
                    "path": f.path,
                    "sha": card.sha,
                    "start": f.start_line,
                    "end": f.end_line,
                    "clipped": f.clipped,
                }
                for f in first.fragments
            ]
            audit["retrieval"] = [first.audit]
            if first.warnings:
                raise Problem(first.warnings[0], "Incomplete search", 503)
        else:
            result = analyze(
                retriever,
                card.question,
                mode=card.mode,
                base=base,
                generator=capture,
                usage=usage,
                variant=variant,
                on_event=emit,
                check=check,
                diagnostics=audit,
            )
            audit = result.audit
            answer = result.answer
        check()
        if usage.get("stop"):
            status = "limited"
            error = usage["stop"]
    except Problem as exc:
        status = "failed"
        error = exc.code
    duration = round((time.monotonic() - start) * 1000, 3)
    first_rows = references(card.repo, audit.get("first", []))
    inputs = capture.calls if capture else []
    # Missing model context remains empty on model failures. A deterministic system
    # decision may have consulted sources even when no generation was necessary.
    if capture and capture.calls:
        context = capture.calls[-1]["shown"]
    elif not capture or answer.get("generation") == "system":
        context = references(card.repo, audit.get("context", []))
    else:
        context = []
    faults = inspect_answer(bank, card, answer)
    return {
        "id": card.id,
        "repo": card.repo,
        "sha": card.sha,
        "base_sha": card.base_sha,
        "variant": variant,
        "mode": card.mode,
        "language": card.language,
        "scenario": card.scenario,
        "status": status,
        "error": error,
        "answer": answer,
        "broken": faults,
        "duration_ms": duration,
        "usage": usage,
        "events": events,
        "first": first_rows,
        "context": context,
        "inputs": inputs,
        "tools": audit.get("tools", []),
        "retrieval": audit.get("retrieval", []),
        "recall_at_5": coverage(card, first_rows, top=5),
        "coverage": None if phase == "search" else coverage(card, context),
    }


def ordering(cards: list[Card], plan: str, seed: int) -> list[tuple[Card, str, int]]:
    variants, repeats = PLANS[plan]
    order = [(c, v, i + 1) for i in range(repeats) for c in cards for v in variants]
    random.Random(seed).shuffle(order)
    return order


def revision() -> tuple[str, bool]:
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    if not re.fullmatch("[a-f0-9]{40}", head):
        raise ValueError("Check out a pinned revision")
    changed = subprocess.check_output(
        [
            "git",
            "status",
            "--porcelain",
            "--",
            "repomind",
            "evaluation",
            "pyproject.toml",
            "uv.lock",
        ]
    )
    return head, bool(changed)


def session(
    db: Database,
    *,
    cards: list[Card],
    plan: str,
    phase: str,
    root: Path,
    held_out: bool,
    hardware: str,
) -> None:
    config = db.settings
    if config.generator == "remote" or config.public:
        raise ValueError(
            "The offline benchmark cannot contact a paid provider or a public database"
        )
    if phase == "model" and config.generator != "local":
        raise ValueError("Model runs require an explicitly configured local model")
    head, dirty = revision()
    if held_out and (dirty or plan != "paired" or phase != "model"):
        raise ValueError("Held-out release evaluation requires the frozen paired local-model plan")
    bank = Bank(db)
    bank.check(cards)
    inventory = bank.manifest(cards)
    encoder = make_encoder(config)
    reranker = QwenReranker(config.reranker_dir) if config.reranker_dir else None
    order = ordering(cards, plan, SEED)
    manifest = {
        "time": now().isoformat(),
        "plan": plan,
        "phase": phase,
        "held_out": held_out,
        "candidate": "B4",
        "seed": SEED,
        "product": head,
        "dirty": dirty,
        "tasks": len(cards),
        "attempts": len(order),
        "order": [[c.id, v, r] for c, v, r in order],
        "platform": platform.platform(),
        "python": platform.python_version(),
        "hardware": hardware,
        "database": db.engine.dialect.name,
        "index": config.versions,
        "rrf_k": config.rrf_k,
        "ranking": RANKING_VERSION,
        "encoder": config.encoder,
        "reranker": MODELS["reranker"] if reranker else None,
        "generator": config.model_name if phase == "model" else phase,
        "model_lock": MODELS["generator"]
        if phase == "model" and config.model_name == "repomind-local"
        else None,
        "limits": config.limits.model_dump(),
        "temperature": 0,
        "model_seed": config.model_seed,
        "prompt_version": PROMPT_VERSION,
        "tools": TOOL_VERSION,
        "system": INSTRUCTIONS,
        "instructions": MODE_RULES,
        "fixed_mode": True,
        "history": "Empty for every attempt. Only the immutable repository index is reused.",
        "cost": {
            "currency": "USD",
            "local_api_fee": 0,
            "hardware": "separate",
            "date": now().date().isoformat(),
        },
        "data": inventory["dataset_sha256"],
        "code": checksum(canonical([head, config.index_version, PROMPT_VERSION])),
    }
    # New directories only. Record an interrupted attempt before the potentially long call.
    root.mkdir(exist_ok=False, parents=True)
    write_json(root / "run.json", manifest)
    write_json(root / "snapshots.json", inventory)
    with (root / "attempts.jsonl").open("xb") as journal:
        for i, (card, variant, repeat) in enumerate(order, 1):
            ident = {"sequence": i, "id": card.id, "variant": variant, "repeat": repeat}
            write_json(root / "current.json", ident)
            row = run_one(bank, card, variant, encoder, reranker, phase=phase)
            journal.write(canonical({**ident, **row}) + b"\n")
            journal.flush()
            os.fsync(journal.fileno())
            sys.stdout.write(
                f"{i}/{len(order)} {variant} {card.id} {row['status']} {row['error'] or '-'} {row['duration_ms']}ms {len(row['broken'])} invalid\n"
            )
            sys.stdout.flush()
    (root / "current.json").unlink()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cards", type=Path, default=ROOT / "tuning.json")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--plan", choices=tuple(PLANS), default="tuning")
    parser.add_argument("--phase", choices=["search", "static", "model"], required=True)
    parser.add_argument("--held-out", action="store_true")
    parser.add_argument("--hardware", required=True)
    args = parser.parse_args()
    cards = load_cards(args.cards, projects=6 if args.held_out else 3)
    settings = Settings(model_seed=SEED)
    if args.phase != "model":
        settings.generator = "extractive"
    db = Database(settings)
    try:
        session(
            db,
            cards=cards,
            plan=args.plan,
            phase=args.phase,
            root=args.out,
            held_out=args.held_out,
            hardware=args.hardware,
        )
    finally:
        db.close()


if __name__ == "__main__":
    main()
