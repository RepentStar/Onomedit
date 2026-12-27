"""Types and diagnostics used by the template engine."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum


class ValueType(str, Enum):  # noqa: UP042 -- StrEnum would change str()/format output
    STRING = "string"
    INTEGER = "integer"
    BOOLEAN = "boolean"
    DATETIME = "datetime"


class TemplateError(ValueError):
    """A compile/evaluation error with a 1-based source location."""

    def __init__(
        self,
        message: str,
        *,
        row: int,
        column_start: int,
        column_end: int | None = None,
    ) -> None:
        self.row = row
        self.column_start = column_start
        self.column_end = column_start if column_end is None else column_end
        super().__init__(
            f"row {row}, columns {self.column_start}-{self.column_end}: {message}"
        )


@dataclass(frozen=True)
class TypedValue:
    type: ValueType
    value: str | int | bool | datetime
