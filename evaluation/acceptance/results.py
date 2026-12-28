"""Read local test reports. Publish only test identifiers, timings and outcomes."""

from __future__ import annotations

import ast
import hashlib
import json
import re
import subprocess
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from evaluation.acceptance.catalog import CASES, OUTCOMES

DATA_FILES = ("browser.json", "backend.xml", "runner.json")
WIDTHS = ("desktop", "narrow")
Data = dict[str, Any]


def read(path: Path) -> Data:
    data = json.loads(path.read_text("utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected an object in {path.name}")
    return data


def fingerprints(folder: Path) -> dict[str, str]:
    return {name: hashlib.sha256((folder / name).read_bytes()).hexdigest() for name in DATA_FILES}


def revision() -> str:
    if subprocess.check_output(["git", "status", "--porcelain"]).strip():
        raise ValueError("Acceptance tests require a clean checkout")
    return subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()


@cache
def source(rev: str, path: str) -> str:
    if not re.fullmatch(r"[a-f0-9]{40}", rev) or not re.fullmatch(
        r"tests/test_\w+\.py|web/tests/guest\.spec\.ts|repomind/runner/acceptance\.py", path
    ):
        raise ValueError("Invalid source reference")
    return subprocess.check_output(["git", "show", f"{rev}:{path}"]).decode("utf-8-sig")


@cache
def functions(rev: str, path: str) -> dict[str, int]:
    return {
        fn.name: fn.lineno
        for fn in ast.parse(source(rev, path)).body
        if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef)
    }


@dataclass(frozen=True)
class Result:
    group: str
    variant: str
    passed: bool
    elapsed_ms: int

    def summary(self) -> Data:
        return {"variant": self.variant, "passed": self.passed, "ms": self.elapsed_ms}


def backend(path: Path) -> list[Result]:
    root = ElementTree.parse(path)
    items = list(root.iter("testcase"))
    if len(items) != sum(int(s.attrib["tests"]) for s in root.iter("testsuite")):
        raise ValueError("Truncated JUnit report")
    rows = []
    for case in items:
        attrs = case.attrib
        module = attrs["classname"].removeprefix("tests.test_")
        method, _, suffix = attrs["name"].removeprefix("test_").partition("[")
        # Never publish an arbitrary pytest parameter, which could contain source or secrets.
        variant = suffix.rstrip("]")
        if variant not in ("sqlite", "postgres", ""):
            variant = "param"
        rows.append(
            Result(
                module + "." + method,
                variant or "python",
                all(case.find(k) is None for k in ("skipped", "failure", "error")),
                round(float(attrs["time"]) * 1000),
            )
        )
    return rows


def browser(report: Data, script: str) -> list[Result]:
    if report["errors"]:
        raise ValueError("Playwright reported global errors")
    rows = []
    for suite in report["suites"]:
        if suite["file"] != "guest.spec.ts" or suite.get("suites"):
            raise ValueError("Unexpected browser test file or nesting")
        for spec in suite["specs"]:
            title = spec["title"]
            line = int(spec["line"])
            if line < 1 or not script.splitlines()[line - 1].startswith(f'test("{title}",'):
                raise ValueError("Browser report does not match the recorded revision")
            for test in spec["tests"]:
                results = test["results"]
                passed = (
                    spec["ok"]
                    and test["expectedStatus"] == "passed"
                    and test["status"] == "expected"
                    and len(results) == 1
                    and results[0]["status"] == "passed"
                    and results[0]["retry"] == 0
                    and not results[0]["errors"]
                )
                rows.append(
                    Result(title, test["projectName"], passed, sum(r["duration"] for r in results))
                )
    if len(rows) != sum(report["stats"][k] for k in ("expected", "skipped", "flaky", "unexpected")):
        raise ValueError("Incomplete Playwright report")
    return rows


def runner(report: Data) -> list[Result]:
    rows = []
    for case in report["cases"]:
        name = case["case"]
        if name not in OUTCOMES:
            raise ValueError("Unexpected runner test")
        passed = case["cleanup_verified"] is True and case["status"] == name
        if name in {"passed", "failed", "no_tests"}:
            passed &= case.get("isolation") == "verified"
        if name == "passed":
            passed &= (
                case.get("profile") == "flask-dispatch"
                and case.get("passed") == case.get("executed") == case.get("collected") == 4
                and case.get("failed") == case.get("skipped") == 0
            )
        if name == "failed":
            passed &= case.get("failed", 0) > 0
        if name == "no_tests":
            passed &= case.get("collected") == case.get("executed") == 0
        rows.append(Result(name, "docker", passed, case["elapsed_ms"]))
    return rows


def satisfied(rows: list[Result], expected: tuple[str, ...]) -> bool:
    return (
        len({r.group for r in rows}) == 1
        and Counter(r.variant for r in rows) == Counter(expected)
        and all(r.passed for r in rows)
    )


def evidence(key: str, groups: dict[str, list[Result]], rev: str) -> Data:
    expected: tuple[str, ...]
    kind, probe = key.split(":", 1)
    if kind == "web":
        path = "web/tests/guest.spec.ts"
        rows = [r for r in groups[kind] if r.group.startswith(probe)]
        expected = WIDTHS
        matches = [
            i
            for i, line in enumerate(source(rev, path).splitlines(), 1)
            if line.startswith(f'test("{probe}')
        ]
        if len(matches) != 1:
            raise ValueError(f"Missing or ambiguous title prefix for {key}")
        line_number = matches[0]
    elif kind == "docker":
        path = "repomind/runner/acceptance.py"
        rows = [r for r in groups[kind] if r.group == probe]
        expected = ("docker",)
        line_number = functions(rev, path)["main"]
    else:
        module, fn = probe.split(".")
        path = f"tests/test_{module}.py"
        rows = [r for r in groups["python"] if r.group == probe]
        expected = ("sqlite", "postgres") if kind == "db" else ("python",)
        line_number = functions(rev, path)["test_" + fn]
    return {
        "path": path,
        "line": line_number,
        "required": list(expected),
        "observations": [r.summary() for r in rows],
        "passed": satisfied(rows, expected),
    }


def collect(folder: Path) -> Data:
    begin = read(folder / "environment.json")
    end = read(folder / "completed.json")
    rev = begin["revision"]
    if rev != end["revision"] or fingerprints(folder) != end["files"]:
        raise ValueError("The revision or the raw reports have changed")
    started, finished = (datetime.fromisoformat(t) for t in (begin["started"], end["finished"]))
    engine = read(folder / "runner.json")
    ui = read(folder / "browser.json")
    stamps = [
        s.attrib["timestamp"] for s in ElementTree.parse(folder / "backend.xml").iter("testsuite")
    ]
    stamps.extend((ui["stats"]["startTime"], engine["started_at"], engine["ended_at"]))
    if not all(started <= datetime.fromisoformat(t) <= finished for t in stamps):
        raise ValueError("A report is outside the recorded interval")
    groups = {
        "python": backend(folder / "backend.xml"),
        "web": browser(ui, source(rev, "web/tests/guest.spec.ts")),
        "docker": runner(engine),
    }
    counts = {
        name: {"passed": sum(r.passed for r in rows), "total": len(rows)}
        for name, rows in groups.items()
    }
    probes = {
        key: evidence(key, groups, rev)
        for key in sorted({p for case in CASES.values() for p in case.probes})
    }
    cases = {code: all(probes[k]["passed"] for k in case.probes) for code, case in CASES.items()}
    return {
        "environment": {
            k: begin[k] for k in ("revision", "started", "hardware", "platform", "python")
        },
        "finished": end["finished"],
        "sha256": end["files"],
        "counts": counts,
        "cases": cases,
        "probes": probes,
        "passed": all(cases.values()) and all(c["passed"] == c["total"] for c in counts.values()),
    }
