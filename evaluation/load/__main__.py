"""Run with python -m evaluation.load ready|cold|report. No paid providers."""

from __future__ import annotations

import argparse
import asyncio
import platform
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from pathlib import Path

from evaluation.load import cold, ready
from evaluation.load.archive import Archive
from evaluation.load.metrics import Data, Journal, report, write
from evaluation.run import revision
from repomind.config import EXAMPLES, PROMPT_VERSION, TOOL_VERSION


def arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="action", required=True)
    view = modes.add_parser("report")
    view.add_argument("folder", type=Path)
    hot = modes.add_parser("ready")
    build = modes.add_parser("cold")
    for mode in (hot, build):
        mode.add_argument("--out", type=Path, required=True)
        mode.add_argument("--hardware", required=True)
    hot.add_argument("--url", required=True, help="Local test server, no trailing slash")
    hot.add_argument("--origin", help="Server's configured browser origin, if different")
    hot.add_argument("--generator", choices=["extractive", "local"], required=True)
    hot.add_argument(
        "--count", type=int, default=100, help="Operations per group, multiple of five"
    )
    hot.add_argument("--visibility", choices=["live", "replayed"], required=True)
    build.add_argument("--count", type=int, default=20)
    build.add_argument("--example", choices=["Requests", "Flask"], default="Requests")
    build.add_argument(
        "--postgres", action="store_true", help="Local REPOMIND_TEST_DATABASE ending in _test"
    )
    build.add_argument("--encoder", choices=["qwen", "features"], default="qwen")
    build.add_argument(
        "--archive-dir", type=Path, help="Local control with a pinned archive, without GitHub"
    )
    build.add_argument(
        "--interval", type=int, default=210, help="Minimum seconds between live GitHub imports"
    )
    config = parser.parse_args()
    if config.action == "ready" and (config.count % ready.LANES or not 0 < config.count <= 100):
        parser.error("--count must be a positive multiple of five, at most 100")
    if config.action == "cold" and (not 0 < config.count <= 20 or config.interval < 0):
        parser.error("Use --count 1..20 and a nonnegative interval")
    return config


async def run(args: argparse.Namespace) -> None:
    if args.action == "report":
        write(args.folder / "report.json", report(args.folder))
        return
    head, dirty = revision()
    config: Data = {
        "commit": head,
        "dirty": dirty,
        "started": datetime.now(UTC).isoformat(),
        "hardware": args.hardware,
        "platform": platform.platform(),
        "python": platform.python_version(),
        "prompt_version": PROMPT_VERSION,
        "tool_version": TOOL_VERSION,
    }
    if args.action == "ready":
        origin = args.origin or args.url
        async with AsyncExitStack() as stack:
            preflight = await ready.open_guest(
                stack, args.url, origin, args.generator, ready.Pace()
            )
            metadata = preflight.metadata
        config.update(
            **metadata,
            groups=ready.GROUPS,
            planned=args.count * len(ready.GROUPS),
            path=args.generator,
            visibility=args.visibility,
            concurrency=ready.LANES,
            direct=ready.DIRECT,
            complex=ready.COMPLEX,
        )
    else:
        example = next(p for p in EXAMPLES if p.name == args.example)
        archive = Archive.load(args.archive_dir, example) if args.archive_dir else None
        if archive:
            config["archive"] = archive.metadata
        config.update(
            groups=["cold"],
            planned=args.count,
            path="archive" if archive else "cold",
            visibility="replayed" if archive else "live",
            repo=example.repo,
            sha=example.sha,
            scope="src",
            interval=args.interval,
            database="postgres" if args.postgres else "sqlite",
            isolation="spawn",
            encoder=args.encoder,
            concurrency=1,
        )
    journal = Journal(args.out, config)
    try:
        if args.action == "ready":
            await ready.run(journal, args.url, origin, args.generator, args.count, metadata)
        else:
            await cold.run(
                journal, example, args.count, args.postgres, args.encoder, args.interval, archive
            )
    finally:
        journal.finish()


if __name__ == "__main__":
    asyncio.run(run(arguments()))
