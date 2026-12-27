"""Pure built-in template functions and their signatures."""

from __future__ import annotations

import random
import re
import uuid as uuid_module
from datetime import datetime
from typing import Protocol

from onomedit.utils.transforms import to_fullwidth, to_halfwidth

from .types import ValueType

_HEX_DIGITS = frozenset(b"0123456789abcdefABCDEF")

MAX_OUTPUT_LENGTH = 65536
PARAMETERS = {
    "seq": ("name", "start", "width", "step"),
    "replace": ("value", "find", "replacement", "ignore_case"),
    "pad": ("value", "width", "fill", "align"),
    "date": ("value", "format"),
    "random_digits": ("length",),
    **{
        name: ("value",)
        for name in (
            "lower",
            "upper",
            "capitalize",
            "title",
            "trim",
            "fullwidth",
            "halfwidth",
            "urldecode",
        )
    },
    "uuid": (),
    "clipboard": (),
}


def bind_arguments(name: str, positional, named) -> dict:
    """Bind already signature-checked arguments identically in both phases."""
    return {**dict(zip(PARAMETERS[name], positional)), **dict(named)}


def check_length(length: int) -> None:
    if length > MAX_OUTPUT_LENGTH:
        raise FunctionError("expanded result exceeds output length limit")


def validate_arguments(name: str, known: dict) -> None:
    """Check each available argument, including partially known calls."""
    if name in {"pad", "seq"} and "width" in known:
        if not 0 <= known["width"] <= MAX_OUTPUT_LENGTH:
            raise FunctionError("width must be between 0 and the output length limit")
    if name == "seq" and known.get("step", 1) == 0:
        raise FunctionError("seq step cannot be zero")
    if name == "pad":
        if "fill" in known and len(known["fill"]) != 1:
            raise FunctionError("pad fill must be one character")
        if "align" in known and known["align"] not in {"left", "right", "center"}:
            raise FunctionError("invalid pad alignment")
    if name == "random_digits" and "length" in known and not 1 <= known["length"] <= 64:
        raise FunctionError("random_digits length must be between 1 and 64")
    if name == "date" and "format" in known:
        date_format(datetime(2000, 1, 1), known["format"])


class RandomSource(Protocol):
    def random_digits(self, length: int) -> str: ...

    def uuid(self) -> str: ...


class SystemRandomSource:
    def random_digits(self, length: int) -> str:
        return "".join(
            random.SystemRandom().choice("0123456789") for _ in range(length)
        )

    def uuid(self) -> str:
        return str(uuid_module.uuid4())


class FunctionError(ValueError):
    pass


def date_format(value: datetime, format_string: str) -> str:
    check_length(len(format_string))
    tokens = (
        "yyyy",
        "fff",
        "yyyy",
        "yy",
        "MM",
        "M",
        "dd",
        "d",
        "HH",
        "H",
        "hh",
        "h",
        "mm",
        "m",
        "ss",
        "s",
    )
    values = {
        "yyyy": f"{value.year:04d}",
        "yy": f"{value.year % 100:02d}",
        "MM": f"{value.month:02d}",
        "M": str(value.month),
        "dd": f"{value.day:02d}",
        "d": str(value.day),
        "HH": f"{value.hour:02d}",
        "H": str(value.hour),
        "hh": f"{((value.hour - 1) % 12) + 1:02d}",
        "h": str(((value.hour - 1) % 12) + 1),
        "mm": f"{value.minute:02d}",
        "m": str(value.minute),
        "ss": f"{value.second:02d}",
        "s": str(value.second),
        "fff": f"{value.microsecond // 1000:03d}",
    }
    out: list[str] = []
    length = 0
    i = 0
    while i < len(format_string):
        if format_string[i].isalpha():
            matched = next(
                (token for token in tokens if format_string.startswith(token, i)), None
            )
            if matched is None:
                raise FunctionError(
                    f"unknown date format marker near {format_string[i:]!r}"
                )
            length += len(values[matched])
            check_length(length)
            out.append(values[matched])
            i += len(matched)
        else:
            length += 1
            check_length(length)
            out.append(format_string[i])
            i += 1
    return "".join(out)


def convert_text(
    name: str,
    args: list[object],
    named: dict[str, object],
    random_source: RandomSource,
    context,
    project,
    row_cache: dict[str, str],
) -> tuple[ValueType, object]:
    named = bind_arguments(name, args, named)
    validate_arguments(name, {key: item["value"] for key, item in named.items()})
    for item in named.values():
        if isinstance(item["value"], str):
            check_length(len(item["value"]))

    def required(index: int, key: str | None = None):
        if key is not None and key in named:
            return named[key]
        if index < len(args):
            return args[index]
        raise FunctionError(f"missing argument {key or index}")

    def ensure(value, kind: ValueType, name: str):
        if not isinstance(value, dict) or value["type"] != kind:
            raise FunctionError(f"{name} expects {kind.value}")
        return value["value"]

    if name in {
        "lower",
        "upper",
        "capitalize",
        "title",
        "trim",
        "fullwidth",
        "halfwidth",
        "urldecode",
    }:
        value = ensure(required(0, "value"), ValueType.STRING, name)
        if name == "lower":
            value = _bounded_case(value, str.lower)
        elif name == "upper":
            value = _bounded_case(value, str.upper)
        elif name == "capitalize":
            first = value[:1].upper()
            check_length(len(first) + max(0, len(value) - 1))
            value = first + value[1:]
        elif name == "title":
            value = _bounded_title(value)
        elif name == "trim":
            value = value.strip()
        elif name == "fullwidth":
            value = to_fullwidth(value)
        elif name == "halfwidth":
            value = to_halfwidth(value)
        elif name == "urldecode":
            value = _strict_urldecode(value)
        check_length(len(value))
        return ValueType.STRING, value
    if name == "replace":
        value = ensure(required(0, "value"), ValueType.STRING, name)
        find = ensure(required(1, "find"), ValueType.STRING, name)
        replacement = ensure(required(2, "replacement"), ValueType.STRING, name)
        ignore_case = ensure(
            named.get("ignore_case", {"type": ValueType.BOOLEAN, "value": False}),
            ValueType.BOOLEAN,
            name,
        )
        if ignore_case:
            pattern = re.compile(re.escape(find), flags=re.IGNORECASE)
            length = len(value)
            for match in pattern.finditer(value):
                length += len(replacement) - (match.end() - match.start())
                check_length(length)
            value = re.sub(
                re.escape(find), lambda _: replacement, value, flags=re.IGNORECASE
            )
        else:
            check_length(
                len(value) + value.count(find) * (len(replacement) - len(find))
            )
            value = value.replace(find, replacement)
        return ValueType.STRING, value
    if name == "pad":
        raw = required(0, "value")
        if raw["type"] not in (ValueType.STRING, ValueType.INTEGER):
            raise FunctionError("pad expects string or integer value")
        value = str(raw["value"])
        width = ensure(required(1, "width"), ValueType.INTEGER, name)
        fill = ensure(
            named.get("fill", {"type": ValueType.STRING, "value": "0"}),
            ValueType.STRING,
            name,
        )
        align = ensure(
            named.get("align", {"type": ValueType.STRING, "value": "left"}),
            ValueType.STRING,
            name,
        )
        if len(fill) != 1 or align not in {"left", "right", "center"} or width < 0:
            raise FunctionError("invalid pad fill, align, or width")
        missing = max(0, width - len(value))
        if align == "left":
            value = fill * missing + value
        elif align == "right":
            value = value + fill * missing
        else:
            left = missing // 2
            value = fill * left + value + fill * (missing - left)
        return ValueType.STRING, value
    if name == "date":
        value = required(0, "value")
        dt = ensure(value, ValueType.DATETIME, name)
        fmt = ensure(required(1, "format"), ValueType.STRING, name)
        return ValueType.STRING, date_format(dt, fmt)
    if name == "random_digits":
        length = ensure(
            named.get("length", {"type": ValueType.INTEGER, "value": 8}),
            ValueType.INTEGER,
            name,
        )
        if length <= 0 or length > 64:
            raise FunctionError("random_digits length must be between 1 and 64")
        value = random_source.random_digits(length)
        return ValueType.STRING, value
    if name == "uuid":
        value = random_source.uuid()
        check_length(len(value))
        return ValueType.STRING, value
    if name == "clipboard":
        value = context.clipboard
        if not value or any(
            ch in value for ch in "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
        ):
            raise FunctionError("clipboard must contain exactly one non-empty line")
        check_length(len(value))
        return ValueType.STRING, value
    if name == "seq":
        name_value = ensure(
            named.get("name", {"type": ValueType.STRING, "value": "default"}),
            ValueType.STRING,
            name,
        )
        start = ensure(
            named.get("start", {"type": ValueType.INTEGER, "value": 1}),
            ValueType.INTEGER,
            name,
        )
        width = ensure(
            named.get("width", {"type": ValueType.INTEGER, "value": 0}),
            ValueType.INTEGER,
            name,
        )
        step = ensure(
            named.get("step", {"type": ValueType.INTEGER, "value": 1}),
            ValueType.INTEGER,
            name,
        )
        if step == 0 or width < 0:
            raise FunctionError("seq step cannot be zero and width cannot be negative")
        settings = (start, width, step)
        existing = row_cache.get("__seq_settings__" + name_value)
        if existing is not None and existing != settings:
            raise FunctionError(
                f"sequence {name_value!r} settings must remain consistent"
            )
        row_cache["__seq_settings__" + name_value] = settings
        return ValueType.STRING, (str(start).zfill(width) if width else str(start))
    raise FunctionError(f"unknown function {name}")


def _strict_urldecode(value: str) -> str:
    raw = value.encode("utf-8")
    out = bytearray()
    i = 0
    length = len(raw)
    while i < length:
        byte = raw[i]
        if byte == 0x25:  # '%'
            if (
                i + 2 >= length
                or raw[i + 1] not in _HEX_DIGITS
                or raw[i + 2] not in _HEX_DIGITS
            ):
                raise FunctionError("invalid URL escape")
            out.append(int(raw[i + 1 : i + 3], 16))
            i += 3
        else:
            out.append(byte)
            i += 1
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FunctionError("URL escape is not UTF-8") from exc


def _bounded_case(value: str, operation) -> str:
    length = 0
    for character in value:
        length += len(operation(character))
        check_length(length)
    # Preserve context-sensitive mappings (for example Greek final sigma).
    return operation(value)


def _bounded_title(value: str) -> str:
    length = 0
    previous_cased = False
    for character in value:
        length += len(character.lower() if previous_cased else character.title())
        check_length(length)
        previous_cased = character.lower() != character.upper()
    return value.title()
