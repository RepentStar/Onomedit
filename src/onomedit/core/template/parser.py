"""Parser for literals and the deliberately small template expression grammar."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from .lexer import SourceSpan
from .types import TemplateError

MAX_EXPRESSION_LENGTH = 4096
MAX_NESTING_DEPTH = 16


@dataclass(frozen=True)
class Literal:
    text: str


@dataclass(frozen=True)
class ValueNode:
    value: Any
    span: SourceSpan


@dataclass(frozen=True)
class VariableNode:
    name: str
    span: SourceSpan


@dataclass(frozen=True)
class CallNode:
    name: str
    positional: tuple[ValueNode | VariableNode | CallNode, ...]
    named: tuple[tuple[str, ValueNode | VariableNode | CallNode], ...]
    span: SourceSpan


Expression = ValueNode | VariableNode | CallNode


@dataclass(frozen=True)
class TemplateLine:
    parts: tuple[Literal | Expression, ...]


class _Parser:
    def __init__(self, text: str, row: int, base: int, end: int) -> None:
        self.text = text
        self.row = row
        self.base = base
        self.end = end
        self.pos = 0

    def error(self, message: str, position: int | None = None, end: int | None = None):
        p = self.pos if position is None else position
        raise TemplateError(
            message,
            row=self.row,
            column_start=self.base + p + 1,
            column_end=self.base + (end if end is not None else p + 1),
        )

    def skip(self) -> None:
        while self.pos < self.end and self.text[self.pos].isspace():
            self.pos += 1

    def identifier(self) -> tuple[str, int, int]:
        self.skip()
        start = self.pos
        if start >= self.end or not (
            self.text[start].isascii()
            and (self.text[start].isalpha() or self.text[start] == "_")
        ):
            self.error("expected identifier")
        self.pos += 1
        while (
            self.pos < self.end
            and self.text[self.pos].isascii()
            and (self.text[self.pos].isalnum() or self.text[self.pos] == "_")
        ):
            self.pos += 1
        return self.text[start : self.pos], start, self.pos

    def value(self, depth: int = 0) -> Expression:
        self.skip()
        if depth > MAX_NESTING_DEPTH:
            self.error("maximum expression nesting depth exceeded")
        start = self.pos
        if self.pos >= self.end:
            self.error("expected value")
        ch = self.text[self.pos]
        if ch == '"':
            self.pos += 1
            out: list[str] = []
            while self.pos < self.end:
                ch = self.text[self.pos]
                self.pos += 1
                if ch == '"':
                    return ValueNode("".join(out), SourceSpan(start, self.pos))
                if ch == "\\":
                    if self.pos >= self.end:
                        self.error("unterminated string", start, self.pos)
                    escaped = self.text[self.pos]
                    self.pos += 1
                    values = {"\\": "\\", '"': '"', "n": "\n", "t": "\t"}
                    if escaped not in values:
                        self.error(f"unknown string escape \\{escaped}")
                    out.append(values[escaped])
                else:
                    out.append(ch)
            self.error("unterminated string", start, self.pos)
        if ch == "-" or ch.isdigit():
            if ch == "-":
                self.pos += 1
                if self.pos >= self.end or not self.text[self.pos].isdigit():
                    self.error("expected integer")
            while self.pos < self.end and self.text[self.pos].isdigit():
                self.pos += 1
            return ValueNode(
                int(self.text[start : self.pos]), SourceSpan(start, self.pos)
            )
        name, name_start, name_end = self.identifier()
        self.skip()
        if self.pos < self.end and self.text[self.pos] == "(":
            self.pos += 1
            positional: list[Expression] = []
            named: list[tuple[str, Expression]] = []
            named_started = False
            self.skip()
            if self.pos < self.end and self.text[self.pos] != ")":
                while True:
                    checkpoint = self.pos
                    try:
                        arg_name, _, _ = self.identifier()
                        self.skip()
                        is_named = self.pos < self.end and self.text[self.pos] == "="
                    except TemplateError:
                        self.pos = checkpoint
                        is_named = False
                    if is_named:
                        named_started = True
                        self.pos += 1
                        arg = self.value(depth + 1)
                        if any(existing == arg_name for existing, _ in named):
                            self.error(f"duplicate named argument {arg_name!r}")
                        named.append((arg_name, arg))
                    else:
                        if named_started:
                            self.error(
                                "positional arguments must precede named arguments"
                            )
                        self.pos = checkpoint
                        positional.append(self.value(depth + 1))
                    self.skip()
                    if self.pos >= self.end or self.text[self.pos] != ",":
                        break
                    self.pos += 1
                    self.skip()
            self.skip()
            if self.pos >= self.end or self.text[self.pos] != ")":
                self.error("unterminated function call", start, self.pos)
            self.pos += 1
            return CallNode(
                name, tuple(positional), tuple(named), SourceSpan(start, self.pos)
            )
        if name == "true":
            return ValueNode(True, SourceSpan(start, name_end))
        if name == "false":
            return ValueNode(False, SourceSpan(start, name_end))
        return VariableNode(name, SourceSpan(name_start, name_end))


def parse_line(line: str, row: int) -> TemplateLine:
    parts: list[Literal | Expression] = []
    literal: list[str] = []
    i = 0
    while i < len(line):
        if line.startswith("$$", i):
            literal.append("$")
            i += 2
            continue
        if line.startswith("${", i):
            if literal:
                parts.append(Literal("".join(literal)))
                literal.clear()
            close = _find_expression_end(line, i + 2, row, i)
            if close - i - 2 > MAX_EXPRESSION_LENGTH:
                raise TemplateError(
                    "expression is too long",
                    row=row,
                    column_start=i + 1,
                    column_end=close + 1,
                )
            parser = _Parser(line, row, 0, close)
            parser.pos = i + 2
            expression = parser.value()
            parser.skip()
            if parser.pos != close:
                parser.error("unexpected text in expression", parser.pos, close)
            expression = replace(expression, span=SourceSpan(i, close + 1))
            parts.append(expression)
            i = close + 1
            continue
        literal.append(line[i])
        i += 1
    if literal:
        parts.append(Literal("".join(literal)))
    return TemplateLine(tuple(parts))


def _find_expression_end(line: str, start: int, row: int, expression_start: int) -> int:
    depth = 0
    quoted = False
    escaped = False
    for i in range(start, len(line)):
        ch = line[i]
        if quoted:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                quoted = False
            continue
        if ch == '"':
            quoted = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            if depth == 0:
                raise TemplateError(
                    "unexpected closing parenthesis",
                    row=row,
                    column_start=i + 1,
                    column_end=i + 1,
                )
            depth -= 1
        elif ch == "}" and depth == 0:
            return i
    raise TemplateError(
        "unterminated expression",
        row=row,
        column_start=expression_start + 1,
        column_end=len(line) + 1,
    )
