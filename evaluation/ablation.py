"""Tuning only. Compare encoders, term expansion and reranking without generating answers."""

from __future__ import annotations

import argparse
import gzip
import json
import platform
import random
import sys
import time
from pathlib import Path

from evaluation.cards import Card, load_cards
from evaluation.code_encoder import CodeEncoder
from evaluation.coverage import coverage
from evaluation.inventory import Bank, write_json
from evaluation.report import distribution, groups, weighted
from evaluation.run import SEED, revision
from repomind.analysis.chunks import Fragment
from repomind.config import Settings
from repomind.models import MODELS
from repomind.runner.profiles import canonical, checksum
from repomind.search.corpus import Data
from repomind.search.encoders import TASK, QwenEncoder, QwenReranker
from repomind.search.retrieval import RANKING_VERSION, Retriever
from repomind.store.db import Database
from repomind.store.schema import now

EXPERIMENTS = {
    "encoders": ("qwen", "code"),
    "expansion": ("text", "text_glossary", "hybrid", "hybrid_glossary"),
    "rerank": ("hybrid_glossary", "reranked"),
}


def metrics(rows: list[Data]) -> Data:
    return {
        "attempts": len(rows),
        "eligible": sum(r["recall_at_5"] is not None for r in rows),
        "recall_at_5": weighted(rows, "recall_at_5"),
        "duration_ms": distribution([r["duration_ms"] for r in rows]),
        "rerank_ms": distribution(
            [r["audit"]["rerank_ms"] for r in rows if "rerank_ms" in r["audit"]]
        ),
    }


def scores(rows: list[Data]) -> Data:
    return {
        variant: {
            "overall": metrics(batch),
            "language": {
                lang: metrics(by_lang) for lang, by_lang in groups(batch, "language").items()
            },
            "project": {name: metrics(part) for name, part in groups(batch, "repo").items()},
        }
        for variant, batch in groups(rows, "variant").items()
    }


def order(experiment: str, cards: list[Card]) -> list[tuple[Card, str]]:
    result = [(card, variant) for card in cards for variant in EXPERIMENTS[experiment]]
    random.Random(SEED).shuffle(result)
    return result


def summarize(root: Path) -> Data:
    cards = load_cards()
    run = json.loads((root / "run.json").read_bytes())
    if checksum(canonical([card.model_dump(mode="json") for card in cards])) != run["data"]:
        raise ValueError("Changed tuning cards")
    with gzip.open(root / "measurements.jsonl.gz", "rb") as stream:
        rows = [json.loads(line) for line in stream]
    for i, ((card, variant), row) in enumerate(
        zip(order(run["experiment"], cards), rows, strict=True), 1
    ):
        if (
            (row["sequence"], row["id"], row["repo"], row["language"], row["variant"])
            != (i, card.id, card.repo, card.language, variant)
            or row["recall_at_5"] != coverage(card, row["first"], top=5)
            or any(x["repo"] != card.repo or x["sha"] != card.sha for x in row["first"])
        ):
            raise ValueError("Journal mismatch")
    return scores(rows)


def positions(card: Card, fragments: list[Fragment]) -> list[Data]:
    return [
        {
            "id": f.id,
            "path": f.path,
            "repo": card.repo,
            "sha": card.sha,
            "start": f.start_line,
            "end": f.end_line,
            "clipped": f.clipped,
        }
        for f in fragments
    ]


def measure(
    bank: Bank,
    card: Card,
    variant: str,
    encoder: QwenEncoder,
    alternate: CodeEncoder | None,
    reranker: QwenReranker | None,
) -> Data:
    c = bank.open(card.repo, card.sha)
    start = time.monotonic()
    if variant == "code":
        assert alternate is not None
        docs = alternate.run(c, card.question)
        audit: Data = {"variant": "B1", "channels": {"vector": [f.id for f in docs]}}
    else:
        stage = "B1" if variant == "qwen" else "B0" if variant.startswith("text") else "B4"
        expand = variant.endswith("glossary") or variant == "reranked"
        engine = Retriever(c, encoder, reranker if variant == "reranked" else None)
        search = engine.run(card.question, card.mode, variant=stage, expand=expand)
        if search.warnings or (variant == "reranked" and "rerank" not in search.audit):
            raise ValueError(f"Unusable variant {variant} for {card.id}: {search.warnings}")
        docs, audit = search.fragments, search.audit
    duration = round((time.monotonic() - start) * 1000, 3)
    first = positions(card, docs)
    return {
        "variant": variant,
        "duration_ms": duration,
        "repo": card.repo,
        "id": card.id,
        "language": card.language,
        "first": first,
        "recall_at_5": coverage(card, first, top=5),
        "audit": audit,
    }


def run(db: Database, dest: Path, experiment: str, hardware: str, models: Path) -> None:
    config = db.settings
    if config.public or config.generator == "remote" or config.encoder != "qwen":
        raise ValueError("A local Qwen tuning index is required")
    head, dirty = revision()
    if dirty:
        raise ValueError("Commit the experiment code before measuring")
    cards = load_cards()
    bank = Bank(db)
    bank.check(cards)
    inventory = bank.manifest(cards)
    plan = order(experiment, cards)
    manifest = {
        "time": now().isoformat(),
        "experiment": experiment,
        "hardware": hardware,
        "platform": platform.platform(),
        "python": platform.python_version(),
        "product": head,
        "seed": SEED,
        "order": [[x.id, v] for x, v in plan],
        "inventory": checksum(canonical(inventory)),
        "data": inventory["dataset_sha256"],
        "index": config.versions,
        "rrf_k": config.rrf_k,
        "ranking": RANKING_VERSION,
        "models": {
            k: MODELS[k]
            for k in ["encoder"]
            + {"encoders": ["code"], "rerank": ["reranker"], "expansion": []}[experiment]
        },
        "query_instruction": TASK,
        "qwen": {"dimension": 1024, "pooling": "last token", "runtime": "pgvector, exact cosine"},
        "code": {
            "dimension": CodeEncoder.dimension,
            "pooling": "mean of non-padding tokens",
            "runtime": "NumPy, exact cosine",
            "query_instruction": None,
            "batch": CodeEncoder.batch_size,
        }
        if experiment == "encoders"
        else None,
        "rerank_depth": 20 if experiment == "rerank" else None,
        "offline": True,
    }
    dest.mkdir(parents=True, exist_ok=False)
    write_json(dest / "run.json", manifest)
    write_json(dest / "snapshots.json", inventory)
    encoder = QwenEncoder(config.encoder_dir)
    alternate = CodeEncoder(models / "code") if experiment == "encoders" else None
    if alternate:
        costs = []
        for repo, sha in sorted({(x.repo, x.sha) for x in cards}):
            costs.append(alternate.index(bank.open(repo, sha)))
            write_json(dest / "code-index.json", costs)
            sys.stdout.write(f"Encoded {repo}, {costs[-1]['documents']} documents\n")
            sys.stdout.flush()
    reranker = QwenReranker(models / "reranker") if experiment == "rerank" else None
    with (
        (dest / "measurements.jsonl.gz").open("xb") as file,
        gzip.GzipFile(filename="", mode="wb", fileobj=file, mtime=0) as stream,
    ):
        for i, (q, variant) in enumerate(plan, 1):
            row = measure(bank, q, variant, encoder, alternate, reranker)
            stream.write(canonical({"sequence": i, **row}) + b"\n")
            stream.flush()
            sys.stdout.write(f"{i}/{len(plan)} {variant} {q.id} {row['duration_ms']}ms\n")
            sys.stdout.flush()
    write_json(dest / "summary.json", summarize(dest))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--experiment", choices=tuple(EXPERIMENTS))
    parser.add_argument("--models", type=Path, default=Path(".models"))
    parser.add_argument("--hardware")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if args.check:
        if summarize(args.out) != json.loads((args.out / "summary.json").read_bytes()):
            raise ValueError("Different summary")
        sys.stdout.write("Verified\n")
        return
    if not args.experiment or not args.hardware:
        parser.error("Provide --experiment and --hardware to start a new measurement")
    db = Database(Settings())
    try:
        run(db, args.out, args.experiment, args.hardware, args.models)
    finally:
        db.close()


if __name__ == "__main__":
    main()
