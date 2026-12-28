from dataclasses import replace
from pathlib import Path

import pytest

from evaluation.acceptance.__main__ import begin, seal
from evaluation.acceptance.catalog import CASES
from evaluation.acceptance.results import (
    DATA_FILES,
    WIDTHS,
    Result,
    backend,
    browser,
    collect,
    runner,
    satisfied,
)


def test_matrix_requires_all_configurations_and_no_skips(tmp_path):
    assert set(CASES) == {f"AC-{i:02}" for i in range(1, 31)}
    assert all(c.given and c.observed and c.expected and c.probes for c in CASES.values())
    file = tmp_path / "report.xml"
    file.write_text(
        """<testsuite tests="3">
<testcase classname="tests.test_jobs" name="test_publish[sqlite]" time="1.25" />
<testcase classname="tests.test_jobs" name="test_publish[postgres]" time="0"><skipped /></testcase>
<testcase classname="tests.test_jobs" name="test_other[private text]" time="0"><error /></testcase>
</testsuite>"""
    )
    a, b, c = backend(file)
    assert a.passed and a.elapsed_ms == 1250
    assert not c.passed and "private text" not in str(c)
    variants = ("sqlite", "postgres")
    assert not satisfied([a, b], variants)
    passed = replace(b, passed=True)
    assert satisfied([a, passed], variants)
    assert not satisfied([a], variants)
    assert not satisfied([a, a], variants)
    assert not satisfied([a, a, passed], variants)
    assert not satisfied([a, replace(passed, group="elsewhere")], variants)


def test_no_browser_credit_for_retry_or_wrong_title():
    result = {"status": "passed", "retry": 0, "errors": [], "duration": 12}
    attempt = {"expectedStatus": "passed", "status": "expected", "results": [result]}
    first = {**attempt, "projectName": "desktop"}
    second = {**attempt, "projectName": "narrow"}
    spec = {"title": "test action", "ok": True, "line": 1, "tests": [first, second]}
    data = {
        "errors": [],
        "suites": [{"file": "guest.spec.ts", "specs": [spec]}],
        "stats": {"expected": 2, "skipped": 0, "flaky": 0, "unexpected": 0},
    }
    script = 'test("test action", () => {})'
    assert satisfied(browser(data, script), WIDTHS)
    with pytest.raises(ValueError, match="revision"):
        browser(data, 'test("changed", () => {})')
    second["results"] = [{**result, "status": "failed"}, {**result, "retry": 1}]
    assert not satisfied(browser(data, script), WIDTHS)
    second["results"] = []
    assert not satisfied(browser(data, script), WIDTHS)
    spec["tests"] = [first]
    with pytest.raises(ValueError, match="Incomplete"):
        browser(data, script)


def test_expected_runner_outcome_requires_verified_teardown():
    record = {
        "case": "failed",
        "status": "failed",
        "failed": 1,
        "cleanup_verified": True,
        "isolation": "verified",
        "elapsed_ms": 1500,
    }
    assert runner({"cases": [record]})[0].passed
    for change in (
        {"cleanup_verified": False},
        {"status": "no_tests"},
        {"failed": 0},
        {"isolation": "unknown"},
    ):
        assert not runner({"cases": [{**record, **change}]})[0].passed


def test_reject_modified_checkout_or_replaced_journal(tmp_path: Path, monkeypatch):
    folder = tmp_path / "run"
    key = "evaluation.acceptance.__main__.revision"
    monkeypatch.setattr(key, lambda: "a" * 40)
    begin(folder, "local")
    with pytest.raises(FileExistsError):
        begin(folder, "local")
    for name in DATA_FILES:
        (folder / name).write_bytes(b"{}")
    monkeypatch.setattr(key, lambda: "b" * 40)
    with pytest.raises(ValueError, match="revision"):
        seal(folder)
    monkeypatch.setattr(key, lambda: "a" * 40)
    seal(folder)
    (folder / "backend.xml").write_bytes(b"another run")
    with pytest.raises(ValueError, match="changed"):
        collect(folder)
    with pytest.raises(ValueError, match="sealed"):
        seal(folder)


def test_requires_single_test_in_two_screens():
    ok = Result("guest", "desktop", True, 1)
    assert not satisfied([], WIDTHS)
    assert not satisfied([ok, replace(ok, variant="phone")], WIDTHS)
    assert satisfied([ok, replace(ok, variant="narrow")], WIDTHS)
