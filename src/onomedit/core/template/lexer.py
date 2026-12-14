"""Small lexer helpers shared by the template parser."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SourceSpan:
    start: int  # zero-based offset
    end: int  # exclusive
