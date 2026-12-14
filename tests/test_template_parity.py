import json
from datetime import datetime
from pathlib import Path

import pytest

from onomedit.core.template.context import BatchContext, ProjectContext
from onomedit.core.template.evaluator import compile_batch
from onomedit.core.template.types import TemplateError


FIXTURE_PATH = Path(__file__).parent / "fixtures" / "template_language.json"
FIXTURE = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


def fixture_context():
    context_data = FIXTURE["context"]
    now = datetime(*context_data["now"][:6], microsecond=context_data["now"][6] * 1000)
    projects = tuple(
        ProjectContext(**project, mtime=now, ctime=now)
        for project in context_data["projects"]
    )
    return BatchContext(
        now=now,
        clipboard=context_data["clipboard"],
        projects=projects,
    )


@pytest.mark.parametrize("case", FIXTURE["cases"], ids=lambda case: case["id"])
def test_template_language_fixture_cases(case):
    batch = compile_batch(case["lines"], fixture_context())

    assert batch.evaluate() == case["expected"]


@pytest.mark.parametrize(
    "case", FIXTURE["compile_errors"], ids=lambda case: case["id"]
)
def test_template_language_fixture_compile_errors(case):
    with pytest.raises(TemplateError) as caught:
        compile_batch(case["lines"], fixture_context())

    assert caught.value.row == case["row"]
    assert caught.value.column_start == case["column_start"]
    assert caught.value.column_end == case["column_end"]
