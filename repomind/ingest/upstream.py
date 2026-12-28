"""Only the fields used from GitHub responses. Extra API fields are intentionally ignored."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

type ObjectId = Annotated[str, Field(pattern=r"^[a-f0-9]{40}$")]


class Payload(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)


class Repository(Payload):
    id: int = Field(gt=0, lt=2**63)
    full_name: str
    private: bool
    disabled: bool = False
    visibility: Literal["public", "private", "internal"] = "public"
    default_branch: str = "main"


class Object(Payload):
    sha: ObjectId


class Target(Object):
    type: str


class Ref(Payload):
    ref: str
    object: Target


class Tag(Payload):
    sha: ObjectId | None = None
    object: Target


class Commit(Object):
    tree: Object


class Member(Target):
    mode: str
    path: str
    size: int | None = Field(default=None, ge=0)


class Tree(Object):
    truncated: bool
    tree: list[Member]


class Blob(Object):
    encoding: str
    content: str


class Committer(Payload):
    date: str = Field(max_length=64)


class Description(Payload):
    message: str
    committer: Committer


class HistoryItem(Object):
    commit: Description
