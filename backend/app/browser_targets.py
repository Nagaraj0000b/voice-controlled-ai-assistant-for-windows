"""Strict discriminated-union schemas for managed browser, native UIA, and bounded batch actions (Phase 5)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator

ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
MAX_FILL_LENGTH = 2000


class ClickFocusSelectAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["click", "focus", "select"]
    target_id: str = Field(pattern=ID_PATTERN)


class FillAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["fill"]
    target_id: str = Field(pattern=ID_PATTERN)
    value: str = Field(min_length=1, max_length=MAX_FILL_LENGTH)

    @field_validator("value")
    @classmethod
    def _reject_nul_bytes(cls, v: str) -> str:
        if "\x00" in v:
            raise ValueError("Fill value must not contain NUL bytes.")
        return v


class WaitForAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["wait_for"]
    target_id: str = Field(pattern=ID_PATTERN)
    state: Literal["visible", "hidden", "selected"]


StructuredAction = Annotated[
    Union[ClickFocusSelectAction, FillAction, WaitForAction],
    Field(discriminator="op"),
]


class WebActArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    frame_id: str = Field(pattern=ID_PATTERN)
    page_id: str = Field(pattern=ID_PATTERN)
    action: StructuredAction


class UiActArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    frame_id: str = Field(pattern=ID_PATTERN)
    window_id: str = Field(pattern=ID_PATTERN)
    action: StructuredAction


class ActBatchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    frame_id: str = Field(pattern=ID_PATTERN)
    actions: list[StructuredAction] = Field(min_length=1, max_length=4)
    stop_on_change: Literal[True] = True


@dataclass(frozen=True)
class BoundDomNode:
    """Sanitized visible actionable browser node (<= 40 per frame)."""

    target_id: str
    role: str
    name: str
    enabled: bool
    selected: bool
    box_css: tuple[int, int, int, int]
    frame_name: str = "main"
