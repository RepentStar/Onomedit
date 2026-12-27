import io

import pytest

from onomedit import cli
from onomedit.core import config as config_mod
from onomedit.core.pipeline import PipelineError, RenamePipeline
from onomedit.core.rules import Rule


class Terminal(io.StringIO):
    def isatty(self):
        return True


@pytest.fixture
def template_cli(tmp_path, isolated_config, monkeypatch):
    source = tmp_path / "photo.jpg"
    source.write_text("content")
    cfg = config_mod.default_config()
    cfg.editor = "fake"
    cfg.expand_subdirs = False
    cfg.temp_dir = str(tmp_path)
    config_mod.save_config(cfg)

    def edit(command, path, signature, **kwargs):
        path.write_text('${"goal"}\n', encoding="utf-8")

    monkeypatch.setattr("onomedit.core.editor.launch_and_wait", edit)
    return source


@pytest.mark.parametrize("response", ["y\n", "YES\n", " yes \n"])
def test_cli_confirms_only_explicit_yes_and_prints_plan_before_execution(
    template_cli, monkeypatch, capsys, response
):
    source = template_cli
    monkeypatch.setattr(cli.sys, "stdin", Terminal(response))
    assert cli.main(["rename", str(source)]) == 0
    output = capsys.readouterr().out
    assert '${"goal"}' in output
    assert str(source.with_name("goal.jpg")) in output
    assert "[y/N]" in output
    assert not source.exists()


@pytest.mark.parametrize("response", ["\n", "", "n\n", "true\n"])
def test_cli_cancel_or_eof_never_executes(template_cli, monkeypatch, response):
    monkeypatch.setattr(cli.sys, "stdin", Terminal(response))
    assert cli.main(["rename", str(template_cli)]) == 0
    assert template_cli.exists()
    assert not template_cli.with_name("goal.jpg").exists()


def test_cli_dry_run_shows_template_and_final_target_without_prompt(
    template_cli, monkeypatch, capsys
):
    monkeypatch.setattr(cli.sys, "stdin", Terminal("yes\n"))
    assert cli.main(["rename", str(template_cli), "--dry-run"]) == 0
    output = capsys.readouterr().out
    assert '${"goal"}' in output
    assert str(template_cli.with_name("goal.jpg")) in output
    assert "[y/N]" not in output
    assert template_cli.exists()


def test_pipe_paths_cannot_confirm_template_execution(
    template_cli, monkeypatch, capsys
):
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(str(template_cli) + "\nyes\n"))
    assert cli.main(["rename"]) == 1
    assert template_cli.exists()
    assert "--dry-run" in capsys.readouterr().err


def test_noninteractive_no_editor_template_rejected_but_dry_run_allowed(
    template_cli, monkeypatch, capsys
):
    cfg = config_mod.load_config()
    cfg.auto_rules = [
        Rule(scope="stem", kind="replace", find="photo", replace='${"goal"}')
    ]
    config_mod.save_config(cfg)
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO("yes\n"))
    assert cli.main(["rename", str(template_cli), "--no-editor"]) == 1
    assert template_cli.exists()
    assert "--dry-run" in capsys.readouterr().err
    assert cli.main(["rename", str(template_cli), "--no-editor", "--dry-run"]) == 0
    assert template_cli.exists()


def test_pipeline_run_requires_confirmation_capability(template_cli):
    cfg = config_mod.load_config()
    with pytest.raises(PipelineError, match="confirmation"):
        RenamePipeline(cfg).run_editor_mode([str(template_cli)])
    assert template_cli.exists()


def test_cli_preview_includes_requested_and_frozen_suffix(
    template_cli, monkeypatch, capsys
):
    template_cli.with_name("goal.jpg").write_text("occupied")
    monkeypatch.setattr(cli.sys, "stdin", Terminal("\n"))
    assert cli.main(["rename", str(template_cli)]) == 0
    output = capsys.readouterr().out
    assert str(template_cli.with_name("goal.jpg")) in output
    assert str(template_cli.with_name("goal (1).jpg")) in output
    assert "conflict-resolved" in output


def test_cli_noninteractive_pipe_succeeds_with_literal_template_when_apply_rules_false(
    tmp_path, isolated_config, monkeypatch, capsys
):
    source = tmp_path / "photo.jpg"
    source.write_text("content", encoding="utf-8")
    cfg = config_mod.default_config()
    cfg.editor = "fake"
    cfg.expand_subdirs = False
    cfg.apply_rules = False
    cfg.temp_dir = str(tmp_path)
    config_mod.save_config(cfg)

    def edit(command, path, signature, **kwargs):
        path.write_text("${seq()}-$$100\n", encoding="utf-8")

    monkeypatch.setattr("onomedit.core.editor.launch_and_wait", edit)
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(str(source) + "\n"))

    assert cli.main(["rename"]) == 0
    captured = capsys.readouterr()
    assert "[y/N]" not in captured.out
    assert "--dry-run" not in captured.err
    assert not source.exists()
    assert source.with_name("${seq()}-$$100.jpg").exists()
