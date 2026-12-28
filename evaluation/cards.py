"""Reference cards are evaluator inputs. Only the question, selected mode and revisions enter a run."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from repomind.ingest.paths import relative_path
from repomind.search.graph import RELATIONS

ROOT = Path(__file__).parent / "data"
type SHA = Annotated[str, Field(pattern=r"^[a-f0-9]{40}$")]
type Name = Annotated[str, Field(min_length=1, max_length=512)]
type Scenario = Literal[
    "implementation", "call_path", "architecture", "impact", "plan", "compare", "insufficient"
]
DISTRIBUTION = Counter(
    implementation=2, call_path=2, architecture=1, impact=1, plan=1, compare=1, insufficient=2
)
MODES = {"call_path": "trace", "impact": "impact", "plan": "plan", "compare": "compare"}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Location(Strict):
    path: Name
    start: int = Field(ge=1)
    end: int = Field(ge=1)
    sha: SHA | None = None

    @model_validator(mode="after")
    def valid(self) -> Self:
        if self.end < self.start or relative_path(self.path) != self.path:
            raise ValueError("Invalid source coordinate")
        return self


class Distractor(Location):
    reason: Name


class Fact(Strict):
    claim: Name
    any_of: list[Annotated[list[Location], Field(min_length=1)]] = Field(min_length=1)


class Card(Strict):
    id: str = Field(pattern=r"^[a-z0-9_-]{1,60}$")
    repo: str = Field(pattern=r"^[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+$")
    sha: SHA
    base_sha: SHA | None = None
    language: Literal["ru", "en"]
    scenario: Scenario
    question: str = Field(min_length=3, max_length=4000)
    answerable: bool
    facts: list[Fact]
    target: Name | None = None
    behavior_only: bool = False
    distractors: list[Distractor] = Field(default_factory=list)
    edges: list[tuple[str, str, str]] = Field(default_factory=list)
    alternatives: list[Name] = Field(default_factory=list)
    unknown: Name | None = None
    missing: Name | None = None
    request: Name | None = None

    @property
    def mode(self) -> str:
        # Fixed scenario selection, equivalent to choosing a mode in the UI.
        return MODES.get(self.scenario, "ask")

    def ranges(self) -> list[Location]:
        return [r for f in self.facts for group in f.any_of for r in group]

    @model_validator(mode="after")
    def validate_card(self) -> Self:
        if self.answerable != bool(self.facts) or self.answerable == (
            self.scenario == "insufficient"
        ):
            raise ValueError("Each answerable task needs evidence")
        if not self.answerable and not (self.request and self.missing):
            raise ValueError("Describe missing context and how to obtain it")
        if self.scenario == "implementation" and not (self.target and self.distractors):
            raise ValueError("Supply the definition and at least one hard negative")
        if any(not a or not b or kind not in RELATIONS for a, kind, b in self.edges):
            raise ValueError("Invalid edge")
        if self.scenario == "architecture" and len(self.edges) < 2:
            raise ValueError("Architecture needs two grounded relationships")
        if self.scenario == "call_path" and not (self.edges and self.unknown and self.alternatives):
            raise ValueError("Trace needs a path, alternatives and a runtime boundary")
        if self.scenario == "compare":
            if (
                not self.base_sha
                or self.base_sha == self.sha
                or {r.sha for r in self.ranges()} != {self.sha, self.base_sha}
            ):
                raise ValueError("Every comparison range needs an explicit base or target SHA")
        elif self.base_sha or any(
            r.sha and r.sha != self.sha for r in [*self.ranges(), *self.distractors]
        ):
            raise ValueError("Wrong revision for this scenario")
        if self.language == "ru" and not re.search("[А-Яа-яЁё]", self.question):
            raise ValueError("Russian question is missing")
        return self


def load_cards(path: Path = ROOT / "tuning.json", *, projects: int | None = None) -> list[Card]:
    cards = TypeAdapter(list[Card]).validate_json(path.read_bytes())
    grouped: dict[str, list[Card]] = defaultdict(list)
    for card in cards:
        grouped[card.repo.casefold()].append(card)
    if (
        not cards
        or len({c.id for c in cards}) != len(cards)
        or len({c.question.casefold() for c in cards}) != len(cards)
    ):
        raise ValueError("Missing or repeated question or ID")
    if projects is not None and len(grouped) != projects:
        raise ValueError("Wrong number of projects")
    for name, part in grouped.items():
        if (
            Counter(c.scenario for c in part) != DISTRIBUTION
            or sum(c.language == "ru" for c in part) != 5
            or sum(c.behavior_only and c.answerable for c in part) < 2
            or len({c.sha for c in part}) != 1
        ):
            raise ValueError(f"{name}: unbalanced scenarios, languages, or revisions")
    return cards
