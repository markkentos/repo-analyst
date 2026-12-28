import json
from copy import deepcopy

import pytest

from evaluation.inventory import write_json
from evaluation.report import GATES, acceptance, bootstrap, distribution, summary, weighted
from evaluation.review import Judgement, apply_ratings, blind, grade, load_run
from evaluation.run import SEED
from repomind.agent.provider import default_usage
from repomind.runner.profiles import canonical, checksum
from tests.test_evaluation import demo


def attempt():
    q = demo()

    def link(key, path, start, end):
        return {
            "id": key,
            "side": "target",
            "sha": q.sha,
            "path": path,
            "start_line": start,
            "end_line": end,
        }

    return {
        "sequence": 1,
        "id": q.id,
        "repo": q.repo,
        "sha": q.sha,
        "base_sha": None,
        "repeat": 1,
        "variant": "B4",
        "status": "success",
        "broken": [],
        "error": None,
        "context": [],
        "coverage": 0.0,
        "first": [],
        "recall_at_5": 0.0,
        "tools": [],
        "duration_ms": 1000,
        "usage": default_usage(),
        "answer": {
            "status": "answered",
            "generation": "model",
            "claims": [
                {"kind": "fact", "text": "First", "evidence_ids": ["a", "a", "b"]},
                {"kind": "fact", "text": "Second", "evidence_ids": ["c", "b"]},
            ],
            "evidence": [
                link("a", "one.py", 1, 1),
                link("b", "one.py", 18, 22),
                link("c", "check.py", 7, 8),
            ],
        },
    }


def review(**changes):
    return Judgement.model_validate(
        {
            "label": "0" * 16,
            "facts": [[0], [1]],
            "supported": [[0, "a"], [0, "b"], [1, "c"]],
            "scenario_ok": True,
            "hallucination": False,
            "refusal_ok": None,
            "reasons": [],
            "note": "ok",
            **changes,
        }
    )


def test_supported_coordinates_belong_to_the_matching_claim():
    row = attempt()
    verified = grade(demo(), row, review())
    assert verified["pairs"] == 4 and verified["semantic_pairs"] == 3
    assert verified["success"] == 1 and verified["citation_coverage"] == 1
    # The required second range for the first fact was cited in a different claim.
    incomplete = grade(
        demo(), row, review(supported=[[0, "a"], [1, "b"], [1, "c"]], reasons=["citation"])
    )
    assert incomplete["citation_coverage"] == 0.5 and incomplete["solved"] == 0
    with pytest.raises(ValueError):
        grade(demo(), row, review(supported=[[0, "x"]]))
    with pytest.raises(ValueError):
        grade(demo(), row, review(facts=[[0], [2]]))
    with pytest.raises(ValueError):
        grade(demo(), row, review(hallucination=True))


def test_infrastructure_errors_are_not_refusals_or_free_successes():
    row = attempt()
    row["answer"] = {"status": "insufficient_evidence"}
    row["status"] = "failed"
    row["usage"]["generations"] = 1
    row["usage"]["microdollars"] = 1200
    bad = grade(demo(), row, review(facts=[[], []], supported=[], reasons=["technical"]))
    assert bad["extra_refusal"] == 0 and bad["citation_coverage"] == 0 and bad["success"] == 0
    unknown = demo().model_copy(
        update={"scenario": "insufficient", "answerable": False, "facts": []}
    )
    refusal = review(facts=[], supported=[], refusal_ok=True, reasons=["technical"])
    assert grade(unknown, row, refusal)["correct_refusal"] == 0
    assert grade(unknown, {**row, "status": "success"}, refusal)["correct_refusal"] == 1
    counts = summary([{**row, **bad}])
    assert counts["api_usd_per_success"] is None and counts["citation_precision"] is None
    good = attempt()
    counts = summary([{**row, **bad}, {**good, **grade(demo(), good, review())}])
    assert counts["api_usd_per_success"] == 0.0012 and counts["seconds_per_success"] == 2
    assert counts["missing_token_reports"] == 1 and counts["citation_precision"] == 0.75


def test_project_balanced_metrics_and_resampling():
    records = [
        {"repo": "p", "id": "p1", "solved": 1},
        {"repo": "p", "id": "p1", "solved": 0},
        {"repo": "p", "id": "p2", "solved": 1},
        {"repo": "z", "id": "z1", "solved": 0},
        {"repo": "z", "id": "z2", "solved": None},
    ]
    assert weighted(records, "solved") == 0.375
    assert weighted(records, "missing") is None
    rows = [{**r, "variant": "B4"} for r in records] + [
        {**r, "variant": "B3", "solved": 0} for r in records
    ]
    result = bootstrap(rows, "B4", "B3")
    assert result == bootstrap(rows, "B4", "B3")
    assert result["delta"] == 0.375 and result["low"] == 0 and result["high"] == 0.75
    assert result["projects"] == {"p": 0.75, "z": 0}
    assert distribution(list(range(1, 21))) == {"n": 20, "median": 10.5, "p95": 19, "total": 210}


def test_gates_use_full_precision_and_require_all_questions():
    values = {k: v for k, (_, v) in GATES.items()}
    values.update(projects=6, questions=60, attempts=60, answerable_attempts=48)
    run = {"held_out": True, "phase": "model", "dirty": False}
    assert acceptance(values, run)["thresholds_met"]
    for change in (
        {"broken": 1},
        {"citation_precision": None},
        {"solved": 0.6999999},
        {"questions": 59},
    ):
        assert not acceptance({**values, **change}, run)["thresholds_met"]
    assert not acceptance(values, {**run, "held_out": False})["thresholds_met"]


def test_unblinding_requires_exact_attempts_and_complete_grades(tmp_path):
    cards = [demo()]
    rows = [attempt()]
    path = tmp_path / "review"
    blind(rows, cards, path)
    packet = json.loads((path / "questions.json").read_bytes())[0]
    assert not {"variant", "sequence", "usage", "tools", "generation"} & packet.keys()
    write_json(path / "ratings.json", [review(label=packet["label"]).model_dump(mode="json")])
    result = apply_ratings(rows, cards, path)
    assert result[0]["success"] == 1
    altered = deepcopy(rows)
    altered[0]["answer"]["claims"][0]["text"] = "Replacement"
    with pytest.raises(ValueError):
        apply_ratings(altered, cards, path)
    write_json(path / "ratings.json", [])
    with pytest.raises(ValueError):
        apply_ratings(rows, cards, path)


def test_partial_or_inconsistent_journal_cannot_be_scored(tmp_path):
    card = demo()
    run = {
        "plan": "minimal",
        "seed": SEED,
        "attempts": 1,
        "order": [[card.id, "B4", 1]],
        "phase": "model",
        "data": checksum(canonical([card.model_dump(mode="json")])),
    }
    write_json(tmp_path / "run.json", run)
    file = tmp_path / "attempts.jsonl"
    row = attempt()
    file.write_bytes(canonical(row))
    assert load_run(tmp_path, [card]) == (run, [row])
    for content in (b"", canonical({**row, "coverage": 1.0}), canonical({**row, "variant": "B3"})):
        file.write_bytes(content)
        with pytest.raises(ValueError):
            load_run(tmp_path, [card])
