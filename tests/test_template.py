from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime

import pytest

from onomedit.core.template.context import BatchContext, ProjectContext
from onomedit.core.template.evaluator import compile_batch
from onomedit.core.template.types import TemplateError

NOW = datetime(2026, 12, 14, 9, 5, 6, 123000, tzinfo=UTC)


def project(index=1, *, value="photo", stem="photo", name="photo.jpg", ext=".jpg"):
    return ProjectContext(
        value=value,
        stem=stem,
        name=name,
        ext=ext,
        path=f"/photos/{name}",
        parent="photos",
        mtime=NOW,
        ctime=NOW,
        size=42,
        index=index,
        count=2,
    )


def context(*projects):
    return BatchContext(now=NOW, clipboard="paste", projects=tuple(projects))


def test_interpolates_literals_variables_and_nested_calls():
    batch = compile_batch(
        ['IMG-${upper(replace(stem, "o", "0"))}-${pad(index, width=3)}'],
        context(project()),
    )

    assert batch.evaluate() == ["IMG-PH0T0-001"]


def test_escapes_dollar_and_does_not_recurse_expansion():
    ctx = BatchContext(now=NOW, clipboard="${uuid()}", projects=(project(),))
    batch = compile_batch(["cost $$5 $${uuid()} ${clipboard()}"], ctx)

    assert batch.evaluate() == ["cost $5 ${uuid()} ${uuid()}"]


def test_typed_values_and_datetime_formatting():
    batch = compile_batch(
        ['${size}-${date(mtime, "yyyy-MM-dd HH:mm:ss fff")}'], context(project())
    )

    assert batch.evaluate() == ["42-2026-12-14 09:05:06 123"]


@pytest.mark.parametrize(
    "line",
    ["${unknown}", "${unknown()}", '${pad(stem, width="2")}', "${upper(stem)"],
)
def test_compile_errors_are_typed_and_have_row_and_column_span(line):
    with pytest.raises(TemplateError) as caught:
        compile_batch(["literal", line], context(project(1), project(2)))

    error = caught.value
    assert error.row == 2
    assert error.column_start == 1
    assert error.column_end >= error.column_start


def test_rejects_excessive_expression_length_and_nesting():
    with pytest.raises(TemplateError):
        compile_batch(["${" + "a" * 5000 + "}"], context(project()))
    with pytest.raises(TemplateError):
        compile_batch(
            ["${" + "upper(" * 20 + '"x"' + ")" * 20 + "}"], context(project())
        )


def test_expression_length_limit_accepts_4096_and_rejects_4097_characters():
    accepted = '${"' + "a" * 4094 + '"}'
    rejected = '${"' + "a" * 4095 + '"}'

    assert len(accepted[2:-1]) == 4096
    assert compile_batch([accepted], context(project())).evaluate() == ["a" * 4094]
    with pytest.raises(TemplateError, match="long"):
        compile_batch([rejected], context(project()))


def test_sequences_reuse_value_within_row_and_keep_named_counters_independent():
    lines = [
        '${seq(name="a", width=2)}-${seq(name="a", width=2)}-${seq(name="b", start=10, step=5)}',
        '${seq(name="b", start=10, step=5)}',
    ]
    batch = compile_batch(lines, context(project(1), project(2)))

    assert batch.evaluate() == ["01-01-10", "15"]


def test_sparse_sequence_use_does_not_consume_missing_row():
    lines = ["${seq(width=2)}", "plain", "${seq(width=2)}"]
    ctx = context(project(1), project(2), project(3))

    assert compile_batch(lines, ctx).evaluate() == ["01", "plain", "02"]


def test_named_sequence_settings_must_be_consistent_across_batch():
    lines = ['${seq(name="x", start=1)}', '${seq(name="x", start=2)}']
    with pytest.raises(TemplateError, match="consistent|一致"):
        compile_batch(lines, context(project(1), project(2)))


class FixedRandom:
    def __init__(self):
        self.values = iter(("0042", "7"))

    def random_digits(self, length):
        return next(self.values).zfill(length)

    def uuid(self):
        return "00000000-0000-0000-0000-000000000001"


def test_injected_random_source_is_used_once_during_evaluation():
    batch = compile_batch(["${random_digits(length=4)}-${uuid()}"], context(project()))

    assert batch.evaluate(random_source=FixedRandom()) == [
        "0042-00000000-0000-0000-0000-000000000001"
    ]


def test_context_records_are_immutable():
    row = project()
    with pytest.raises(FrozenInstanceError):
        row.index = 5


@pytest.mark.parametrize("function", ["pad", "seq"])
def test_padding_rejects_huge_width_before_allocating(function):
    from onomedit.core.template.functions import FunctionError, convert_text
    from onomedit.core.template.types import ValueType

    named = {"width": {"type": ValueType.INTEGER, "value": 10**100}}
    if function == "pad":
        named["value"] = {"type": ValueType.STRING, "value": "x"}
    with pytest.raises(FunctionError, match="width|long|limit"):
        convert_text(
            function, [], named, FixedRandom(), context(project()), project(), {}
        )


@pytest.mark.parametrize("ignore_case", [False, True])
def test_replace_rejects_expansion_above_limit_inside_function(ignore_case):
    from onomedit.core.template.functions import FunctionError, convert_text
    from onomedit.core.template.types import ValueType

    named = {
        key: {"type": ValueType.STRING, "value": value}
        for key, value in {
            "value": "a" * 1000,
            "find": "a",
            "replacement": "b" * 1000,
        }.items()
    }
    named["ignore_case"] = {"type": ValueType.BOOLEAN, "value": ignore_case}
    with pytest.raises(FunctionError, match="long|limit"):
        convert_text(
            "replace", [], named, FixedRandom(), context(project()), project(), {}
        )


@pytest.mark.parametrize("format_expression", ['"YYYY-MM-dd"', 'upper("yyyy")', "stem"])
def test_bad_date_in_later_row_fails_compile_before_randomness(format_expression):
    lines = ["${uuid()}", "${date(now, " + format_expression + ")}"]
    with pytest.raises(TemplateError, match="date format") as caught:
        compile_batch(lines, context(project(1), project(2)))
    assert caught.value.row == 2


@pytest.mark.parametrize(
    "second",
    [
        '${seq("x", 2, 2, 1)}',
        '${seq(name="x", start=2, width=2)}',
    ],
)
def test_positional_sequence_settings_are_checked_during_compile(second):
    with pytest.raises(TemplateError, match="consistent"):
        compile_batch(['${seq("x", 1, 2, 1)}', second], context(project(1), project(2)))


def test_positional_sequence_names_remain_independent():
    batch = compile_batch(['${seq("a", 1)}-${seq("b", 10)}'], context(project()))
    assert batch.evaluate() == ["1-10"]


@pytest.mark.parametrize(
    "expression",
    [
        "seq(step=0)",
        "seq(width=-1)",
        "seq(width=100000000000000000000)",
        "random_digits(length=0)",
        "random_digits(65)",
        'pad(stem, 2, fill="xx")',
        'pad(stem, 2, align="invalid")',
        "pad(stem, -1)",
        "pad(stem, 100000000000000000000)",
        'pad(stem, 2, fill=upper("ab"))',
        'replace(stem, "a", "bb", ignore_case=true)',
    ],
)
def test_static_function_constraints_fail_before_evaluation(expression):
    # Frozen context is available to pure expressions during compilation.
    ctx = context(replace(project(), stem="a" * 65536))
    with pytest.raises(TemplateError):
        compile_batch(["${" + expression + "}"], ctx)


def test_context_dependent_width_is_checked_before_evaluation():
    ctx = context(replace(project(), size=10**100))
    with pytest.raises(TemplateError, match="width|limit|long"):
        compile_batch(["${uuid()}-${pad(stem, size)}"], ctx)


def test_context_dependent_sequence_settings_are_checked_across_rows():
    ctx = context(replace(project(1), size=1), replace(project(2), size=2))
    with pytest.raises(TemplateError, match="consistent"):
        compile_batch(["${seq(start=size)}", "${seq(start=size)}"], ctx)


@pytest.mark.parametrize("source", ["${é}", "${stemé}", '${upper(stem, é="x")}'])
def test_parser_rejects_unicode_identifiers(source):
    from onomedit.core.template.parser import parse_line

    with pytest.raises(TemplateError):
        parse_line(source, 1)


def test_valid_padding_and_replacement_at_output_boundary():
    batch = compile_batch(['${pad("x", 65536)}'], context(project()))
    assert batch.evaluate() == ["0" * 65535 + "x"]


@pytest.mark.parametrize("expression", ["true", "false", "now", "mtime", "ctime"])
def test_nontext_final_types_fail_compile_before_earlier_random_row(expression):
    with pytest.raises(TemplateError, match="cannot output") as caught:
        compile_batch(
            ["${uuid()}", "${" + expression + "}"], context(project(1), project(2))
        )
    assert caught.value.row == 2


@pytest.mark.parametrize(
    "boundary",
    [
        "\n",
        "\r",
        "\r\n",
        "\v",
        "\f",
        "\x1c",
        "\x1d",
        "\x1e",
        "\x85",
        "\u2028",
        "\u2029",
    ],
)
def test_clipboard_rejects_every_line_boundary(boundary):
    ctx = BatchContext(now=NOW, clipboard="a" + boundary + "b", projects=(project(),))
    with pytest.raises(TemplateError, match="clipboard"):
        compile_batch(["${clipboard()}"], ctx).evaluate()


@pytest.mark.parametrize(
    "function, value",
    [
        ("upper", "ß" * 40000),
        ("lower", "İ" * 40000),
        ("title", "ß " * 22000),
    ],
    ids=["upper", "lower", "title"],
)
def test_case_conversions_enforce_function_output_limit(function, value):
    from onomedit.core.template.functions import FunctionError, convert_text
    from onomedit.core.template.types import ValueType

    with pytest.raises(FunctionError, match="limit"):
        convert_text(
            function,
            [],
            {"value": {"type": ValueType.STRING, "value": value}},
            FixedRandom(),
            context(project()),
            project(),
            {},
        )


def test_unknown_random_argument_is_validated_at_runtime():
    # Numeric controls are literal/context values; this string argument is random.
    batch = compile_batch(['${pad("x", 4, fill=random_digits(4))}'], context(project()))
    with pytest.raises(TemplateError, match="fill"):
        batch.evaluate(FixedRandom())


def test_known_invalid_argument_is_checked_even_when_another_argument_is_random():
    with pytest.raises(TemplateError, match="alignment"):
        compile_batch(['${pad(uuid(), 4, align="invalid")}'], context(project()))


def test_date_format_expansion_checks_length_before_join():
    from onomedit.core.template.functions import FunctionError, date_format

    # One M expands to two digits for December, even when the format fits.
    with pytest.raises(FunctionError, match="limit"):
        date_format(NOW, "M-" * 30000)


def test_replace_with_empty_find_checks_expansion_size():
    from onomedit.core.template.functions import FunctionError, convert_text
    from onomedit.core.template.types import ValueType

    named = {
        key: {"type": ValueType.STRING, "value": value}
        for key, value in {
            "value": "a" * 1000,
            "find": "",
            "replacement": "b" * 1000,
        }.items()
    }
    with pytest.raises(FunctionError, match="limit"):
        convert_text(
            "replace", [], named, FixedRandom(), context(project()), project(), {}
        )


@pytest.mark.parametrize("bad", ["%", "abc%", "%2", "%ZZ", "%+1", "% 1", "%1g"])
def test_urldecode_rejects_invalid_percent_escapes(bad):
    with pytest.raises(TemplateError, match="invalid URL escape"):
        compile_batch([f'${{urldecode("{bad}")}}'], context(project())).evaluate()


@pytest.mark.parametrize("bad", ["%FF", "%C3%28", "%ED%A0%80"])
def test_urldecode_rejects_non_utf8_bytes(bad):
    with pytest.raises(TemplateError, match="URL escape is not UTF-8"):
        compile_batch([f'${{urldecode("{bad}")}}'], context(project())).evaluate()


def test_urldecode_decodes_valid_utf8_and_leaves_legacy_transform_permissive():
    from onomedit.utils.transforms import urldecode as legacy_urldecode

    batch = compile_batch(
        ['${urldecode("中文%20%E4%B8%AD%2f%2F")}'], context(project())
    )
    assert batch.evaluate() == ["中文 中//"]
    # Legacy auto-rule transform remains permissive.
    assert legacy_urldecode("%ZZ") == "%ZZ"
    assert legacy_urldecode("100%") == "100%"
