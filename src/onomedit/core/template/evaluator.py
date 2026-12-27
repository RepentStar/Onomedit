"""Static compiler and single-pass evaluator for template batches."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .context import BatchContext, ProjectContext
from .functions import (
    FunctionError,
    RandomSource,
    SystemRandomSource,
    bind_arguments,
    check_length,
    convert_text,
    validate_arguments,
)
from .parser import (
    CallNode,
    Expression,
    Literal,
    TemplateLine,
    ValueNode,
    VariableNode,
    parse_line,
)
from .types import TemplateError, ValueType

VARIABLE_TYPES = {
    "value": ValueType.STRING,
    "stem": ValueType.STRING,
    "name": ValueType.STRING,
    "ext": ValueType.STRING,
    "path": ValueType.STRING,
    "parent": ValueType.STRING,
    "mtime": ValueType.DATETIME,
    "ctime": ValueType.DATETIME,
    "size": ValueType.INTEGER,
    "index": ValueType.INTEGER,
    "count": ValueType.INTEGER,
    "now": ValueType.DATETIME,
}
FUNCTIONS = {
    "seq",
    "date",
    "lower",
    "upper",
    "capitalize",
    "title",
    "trim",
    "replace",
    "pad",
    "fullwidth",
    "halfwidth",
    "urldecode",
    "random_digits",
    "uuid",
    "clipboard",
}
MAX_OUTPUT_LENGTH = 65536
UNKNOWN = object()


@dataclass(frozen=True)
class CompiledBatch:
    lines: tuple[TemplateLine, ...]
    context: BatchContext

    def evaluate(self, random_source: RandomSource | None = None) -> list[str]:
        rng = random_source or SystemRandomSource()
        counters: dict[str, tuple[int, int, int, int]] = {}
        result: list[str] = []
        for row_idx, (line, project) in enumerate(
            zip(self.lines, self.context.projects), start=1
        ):
            row_cache: dict[str, Any] = {}
            output: list[str] = []
            for part in line.parts:
                if isinstance(part, Literal):
                    output.append(part.text)
                else:
                    try:
                        value_type, value = _evaluate(
                            part,
                            self.context,
                            project,
                            rng,
                            counters,
                            row_cache,
                            row_idx,
                        )
                    except (FunctionError, ValueError) as exc:
                        _raise_at(exc, row_idx, part.span.start, part.span.end)
                    if (
                        value_type == ValueType.DATETIME
                        or value_type == ValueType.BOOLEAN
                    ):
                        _raise_at(
                            TemplateError(
                                f"cannot output {value_type.value}",
                                row=row_idx,
                                column_start=part.span.start + 1,
                                column_end=part.span.end,
                            ),
                            row_idx,
                            part.span.start,
                            part.span.end,
                        )
                    output.append(str(value))
                if sum(map(len, output)) > MAX_OUTPUT_LENGTH:
                    raise TemplateError(
                        "expanded line is too long",
                        row=row_idx,
                        column_start=1,
                        column_end=max(1, sum(map(len, output))),
                    )
            expanded = "".join(output)
            if not expanded:
                raise TemplateError(
                    "expanded result cannot be empty",
                    row=row_idx,
                    column_start=1,
                    column_end=max(len(line.parts), 1),
                )
            result.append(expanded)
        return result


def compile_batch(
    lines: list[str] | tuple[str, ...], context: BatchContext
) -> CompiledBatch:
    if len(lines) != len(context.projects):
        raise ValueError("one template line is required for each project")
    parsed = tuple(parse_line(line, row) for row, line in enumerate(lines, start=1))
    for row, line in enumerate(parsed, start=1):
        for part in line.parts:
            if not isinstance(part, Literal):
                kind = _check_expression(part, row)
                if kind in {ValueType.BOOLEAN, ValueType.DATETIME}:
                    _error(f"cannot output {kind.value}", part, row)
                try:
                    _known_value(part, context, context.projects[row - 1], row)
                except FunctionError as exc:
                    _error(str(exc), part, row)
    # Sequence setting consistency is static across the complete batch.
    settings: dict[str, tuple[int, int, int]] = {}
    for row, line in enumerate(parsed, start=1):
        for part in line.parts:
            if not isinstance(part, Literal):
                _check_sequence_settings(
                    part, settings, row, context, context.projects[row - 1]
                )
    return CompiledBatch(parsed, context)


def _check_expression(node: Expression, row: int) -> ValueType:
    if isinstance(node, ValueNode):
        value = node.value
        return (
            ValueType.BOOLEAN
            if isinstance(value, bool)
            else ValueType.INTEGER
            if isinstance(value, int)
            else ValueType.STRING
        )
    if isinstance(node, VariableNode):
        if node.name not in VARIABLE_TYPES:
            _error("unknown variable " + node.name, node, row)
        return VARIABLE_TYPES[node.name]
    if node.name not in FUNCTIONS:
        _error("unknown function " + node.name, node, row)
    types = [_check_expression(arg, row) for arg in node.positional]
    named_types = {name: _check_expression(arg, row) for name, arg in node.named}
    positional_count = len(types)
    signatures = {
        "seq": (
            4,
            {
                "name": ValueType.STRING,
                "start": ValueType.INTEGER,
                "width": ValueType.INTEGER,
                "step": ValueType.INTEGER,
            },
            ValueType.STRING,
        ),
        "date": (
            2,
            {"value": ValueType.DATETIME, "format": ValueType.STRING},
            ValueType.STRING,
        ),
        "lower": (1, {"value": ValueType.STRING}, ValueType.STRING),
        "upper": (1, {"value": ValueType.STRING}, ValueType.STRING),
        "capitalize": (1, {"value": ValueType.STRING}, ValueType.STRING),
        "title": (1, {"value": ValueType.STRING}, ValueType.STRING),
        "trim": (1, {"value": ValueType.STRING}, ValueType.STRING),
        "fullwidth": (1, {"value": ValueType.STRING}, ValueType.STRING),
        "halfwidth": (1, {"value": ValueType.STRING}, ValueType.STRING),
        "urldecode": (1, {"value": ValueType.STRING}, ValueType.STRING),
        "replace": (
            4,
            {
                "value": ValueType.STRING,
                "find": ValueType.STRING,
                "replacement": ValueType.STRING,
                "ignore_case": ValueType.BOOLEAN,
            },
            ValueType.STRING,
        ),
        "pad": (
            4,
            {
                "value": (ValueType.STRING, ValueType.INTEGER),
                "width": ValueType.INTEGER,
                "fill": ValueType.STRING,
                "align": ValueType.STRING,
            },
            ValueType.STRING,
        ),
        "random_digits": (1, {"length": ValueType.INTEGER}, ValueType.STRING),
        "uuid": (0, {}, ValueType.STRING),
        "clipboard": (0, {}, ValueType.STRING),
    }
    count, signature, result_type = signatures[node.name]
    if positional_count > count:
        _error(f"too many positional arguments for {node.name}()", node, row)
    position_names = list(signature)[:count]
    for index, value_type in enumerate(types):
        expected = signature[position_names[index]]
        if not _matches(value_type, expected):
            _error(
                f"{node.name}() argument {position_names[index]} expects {_type_name(expected)}",
                node,
                row,
            )
    for name, value_type in named_types.items():
        if name not in signature:
            _error(f"unknown named argument {name!r} for {node.name}()", node, row)
        if not _matches(value_type, signature[name]):
            _error(
                f"{node.name}() argument {name} expects {_type_name(signature[name])}",
                node,
                row,
            )
    used = set(position_names[:positional_count])
    if used.intersection(named_types):
        _error("argument supplied both positionally and by name", node, row)
    required = {
        "date": 2,
        "lower": 1,
        "upper": 1,
        "capitalize": 1,
        "title": 1,
        "trim": 1,
        "fullwidth": 1,
        "halfwidth": 1,
        "urldecode": 1,
        "replace": 3,
        "pad": 2,
    }
    supplied = used | set(named_types)
    if len(supplied) < required.get(node.name, 0):
        _error(f"missing argument for {node.name}()", node, row)
    return result_type


def _matches(actual, expected):
    return actual in expected if isinstance(expected, tuple) else actual == expected


def _type_name(value):
    return "/".join(t.value for t in value) if isinstance(value, tuple) else value.value


def _check_sequence_settings(
    node: Expression,
    settings: dict,
    row: int,
    context: BatchContext,
    project: ProjectContext,
) -> None:
    if isinstance(node, CallNode):
        if node.name == "seq":
            values = _known_arguments(node, context, project, row)
            if all(
                values[key] is not UNKNOWN for key in ("name", "start", "width", "step")
            ):
                config = (values["start"], values["width"], values["step"])
                name = values["name"]
                if name in settings and settings[name] != config:
                    _error(
                        f"sequence {name!r} settings must remain consistent", node, row
                    )
                settings[name] = config
        for arg in node.positional:
            _check_sequence_settings(arg, settings, row, context, project)
        for _, arg in node.named:
            _check_sequence_settings(arg, settings, row, context, project)


def _known_value(
    node: Expression, context: BatchContext, project: ProjectContext, row: int
):
    if isinstance(node, ValueNode):
        return node.value
    if isinstance(node, VariableNode):
        return context.now if node.name == "now" else getattr(project, node.name)
    values = [_known_value(arg, context, project, row) for arg in node.positional]
    named_values = {
        key: _known_value(arg, context, project, row) for key, arg in node.named
    }
    bound = bind_arguments(node.name, values, named_values)
    validate_arguments(
        node.name, {key: value for key, value in bound.items() if value is not UNKNOWN}
    )
    if (
        node.name in {"seq", "random_digits", "uuid"}
        or any(value is UNKNOWN for value in values)
        or any(value is UNKNOWN for value in named_values.values())
    ):
        return UNKNOWN
    args = [_wrapped(_known_expression(value)) for value in values]
    named = {
        key: _wrapped(_known_expression(value)) for key, value in named_values.items()
    }
    result_type, result = convert_text(
        node.name, args, named, SystemRandomSource(), context, project, {}
    )
    if result_type != ValueType.STRING:
        return UNKNOWN
    return result


def _known_expression(value):
    kind = (
        ValueType.BOOLEAN
        if isinstance(value, bool)
        else ValueType.INTEGER
        if isinstance(value, int)
        else ValueType.DATETIME
        if isinstance(value, datetime)
        else ValueType.STRING
    )
    return kind, value


def _known_arguments(
    node: CallNode, context: BatchContext, project: ProjectContext, row: int
):
    positional = [_known_value(arg, context, project, row) for arg in node.positional]
    named = {key: _known_value(arg, context, project, row) for key, arg in node.named}
    return {
        "name": "default",
        "start": 1,
        "width": 0,
        "step": 1,
        **bind_arguments(node.name, positional, named),
    }


def _evaluate(
    node: Expression,
    context: BatchContext,
    project: ProjectContext,
    rng: RandomSource,
    counters: dict,
    row_cache: dict,
    row: int,
):
    if isinstance(node, ValueNode):
        value = node.value
        kind = (
            ValueType.BOOLEAN
            if isinstance(value, bool)
            else ValueType.INTEGER
            if isinstance(value, int)
            else ValueType.STRING
        )
        return kind, value
    if isinstance(node, VariableNode):
        value = context.now if node.name == "now" else getattr(project, node.name)
        return VARIABLE_TYPES[node.name], value
    args = [
        _wrapped(_evaluate(arg, context, project, rng, counters, row_cache, row))
        for arg in node.positional
    ]
    named = {
        key: _wrapped(_evaluate(arg, context, project, rng, counters, row_cache, row))
        for key, arg in node.named
    }
    named = bind_arguments(node.name, args, named)
    validate_arguments(node.name, {key: value["value"] for key, value in named.items()})
    if node.name == "seq":
        name = named.get("name", {"type": ValueType.STRING, "value": "default"})[
            "value"
        ]
        settings = tuple(
            named.get(k, {"type": ValueType.INTEGER, "value": d})["value"]
            for k, d in (("start", 1), ("width", 0), ("step", 1))
        )
        cache_key = "__seq_value__" + name
        if cache_key in row_cache:
            if row_cache.get("__seq_config__" + name) != settings:
                raise FunctionError(
                    f"sequence {name!r} settings must remain consistent"
                )
            return ValueType.STRING, row_cache[cache_key]
        prior = counters.get(name)
        if prior is not None and prior[1:3] != settings[1:]:
            raise FunctionError(f"sequence {name!r} settings must remain consistent")
        if prior is not None and prior[3] != settings[0]:
            raise FunctionError(f"sequence {name!r} start must remain consistent")
        current, width, step = (
            (settings[0], settings[1], settings[2]) if prior is None else prior[:3]
        )
        check_length(max(len(str(current)), width))
        value = str(current).zfill(width) if width else str(current)
        counters[name] = (current + step, width, step, settings[0])
        row_cache[cache_key] = value
        row_cache["__seq_config__" + name] = settings
        return ValueType.STRING, value
    return convert_text(node.name, args, named, rng, context, project, row_cache)


def _wrapped(value):
    kind, raw = value
    return {"type": kind, "value": raw}


def _error(message, node, row):
    raise TemplateError(
        message, row=row, column_start=node.span.start + 1, column_end=node.span.end
    )


def _raise_at(exc, row, start, end):
    raise TemplateError(
        str(exc), row=row, column_start=start + 1, column_end=max(start + 1, end)
    ) from exc
