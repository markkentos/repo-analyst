"""Operator-only Docker acceptance checks. Synthetic profiles are never registered with the API."""

from __future__ import annotations

import argparse
import json
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

from repomind.runner.docker import DockerExecutor, Interrupted, IsolationError
from repomind.runner.prepare import ROOT, build
from repomind.runner.profiles import Data, Profile, Recipe, canonical, checksum, profiles
from repomind.runner.reports import Output, summarize


def fixture(case: str, cache: Path) -> Profile:
    material = {
        "failed": {"tests/test_probe.py": b"def test_result():\n    assert 1 == 2\n"},
        "no_tests": {
            "tests/test_probe.py": b"def test_result():\n    pass\n",
            "tests/conftest.py": b"def pytest_collection_modifyitems(items):\n    items.clear()\n",
        },
        "wait": {"tests/test_probe.py": b"import time\ndef test_result():\n    time.sleep(70)\n"},
    }[case]
    fixture_hash = checksum(canonical({path: checksum(data) for path, data in material.items()}))
    settings = json.loads((ROOT / "recipe.json").read_text("utf-8"))
    settings.update(
        profile_id="fixture-" + case.replace("_", "-"),
        repo="synthetic/probe",
        github_id=1,
        name="Synthetic probe",
        purpose=case,
        sha=fixture_hash[:40],
        source_digest=fixture_hash,
        tests=["tests/test_probe.py::test_result"],
    )
    return build(Recipe.model_validate(settings), material, cache)


def measure(engine: DockerExecutor, profile: Profile, expected: str) -> Data:
    stop = threading.Event()
    started = time.monotonic()
    timer = threading.Timer(4, stop.set)
    if expected == "cancelled":
        timer.start()
    info: Data = {}
    try:
        try:
            result = engine.execute(profile, stop, 6 if expected == "timed_out" else 60)
            output = Output.model_validate(result["output"])
            info = summarize(profile, output)
            info.pop("log")
            info["isolation"] = output.isolation
        except Interrupted as signal:
            info["status"] = signal.status
        except IsolationError:
            info["status"] = "infra_error"
    finally:
        timer.cancel()
    if info["status"] != expected or engine.blocked:
        raise RuntimeError(f"Case {expected} failed or container removal could not be verified")
    return {
        "case": expected,
        "profile": profile.profile_id,
        "image": profile.image,
        "elapsed_ms": round((time.monotonic() - started) * 1000),
        "cleanup_verified": not engine.blocked,
        **info,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path(".work/runner-acceptance.json"))
    parser.add_argument("--cache", type=Path, default=Path(".work/profile-wheels"))
    args = parser.parse_args()
    clock = datetime.now(UTC)
    engine = DockerExecutor(ROOT / "seccomp.json")
    flask = profiles(ROOT / "approved.json")["flask-dispatch"]
    rows = [measure(engine, flask, "passed")]
    for case in ("failed", "no_tests"):
        rows.append(measure(engine, fixture(case, args.cache), case))
    slow = fixture("wait", args.cache)
    for case in ("timed_out", "cancelled"):
        rows.append(measure(engine, slow, case))
    # A mismatch in operator policy must be refused before container creation.
    altered = flask.model_copy(update={"seccomp": "0" * 64})
    rows.append(measure(engine, altered, "infra_error"))
    report = {
        "started_at": clock.isoformat(),
        "ended_at": datetime.now(UTC).isoformat(),
        "flask_revision": flask.revision,
        "cases": rows,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
