"""Immutable snapshots supplied by the caller."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class ProjectContext:
    value: str
    stem: str
    name: str
    ext: str
    path: str
    parent: str
    mtime: datetime
    ctime: datetime
    size: int
    index: int
    count: int


@dataclass(frozen=True)
class BatchContext:
    now: datetime
    clipboard: str | None
    projects: tuple[ProjectContext, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.projects, tuple):
            object.__setattr__(self, "projects", tuple(self.projects))
