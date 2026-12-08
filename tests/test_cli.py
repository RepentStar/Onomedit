"""CLI：rename 参数解析与 restore 确认。"""

import argparse
import io
import json
from contextvars import copy_context
from pathlib import Path

import pytest

from onomedit.cli import build_parser
from onomedit.core import collection
from onomedit.core import config as config_mod
from onomedit.core.logger import RenameLogger


def test_rename_exclude_parses_multi_tags():
    args = build_parser().parse_args(
        ["rename", "a.txt", "--exclude", "f", "h", "--dry-run"]
    )
    assert args.exclude == [["f", "h"]]
    assert args.dry_run is True


def test_rename_exclude_repeated_group_accumulates():
    args = build_parser().parse_args(
        ["rename", "a.txt", "--exclude", "d", "--exclude", "readonly"]
    )
    assert args.exclude == [["d"], ["readonly"]]


def test_rename_exclude_invalid_tag_rejected():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["rename", "a.txt", "--exclude", "zzz"])


def test_parser_registration_preserves_subcommands_and_key_contracts():
    parser = build_parser()
    command_action = next(
        action
        for action in parser._actions
        if isinstance(action, argparse._SubParsersAction)
    )
    commands = command_action.choices
    assert set(commands) == {
        "help",
        "config",
        "rename",
        "restore",
        "history",
        "gui",
        "version",
        "completion",
    }

    config_parser = commands["config"]
    config_subparsers = next(
        action
        for action in config_parser._actions
        if isinstance(action, argparse._SubParsersAction)
    )
    config_commands = config_subparsers.choices
    config_set = config_commands["set"].parse_args(["editor_timeout", "30"])
    assert (config_set.key, config_set.value) == ("editor_timeout", "30")
    assert config_set.handler.__name__ == "_cmd_config_set"
    assert config_commands["set-editor"].parse_args(["code", "wait"]).command == [
        "code",
        "wait",
    ]

    rename = commands["rename"].parse_args([])
    assert rename.paths == []
    assert rename.dry_run is False
    assert rename.path_type is None
    assert rename.timeout is None
    assert rename.exclude is None
    rename_actions = {action.dest: action for action in commands["rename"]._actions}
    assert rename_actions["path_type"].choices == config_mod.PATH_TYPES
    assert rename_actions["sort_by"].choices == collection.SORT_BY_CHOICES
    assert rename_actions["exclude"].nargs == "+"
    assert isinstance(rename_actions["exclude"], argparse._AppendAction)

    restore = commands["restore"].parse_args([])
    assert (restore.all, restore.partial, restore.yes) == (False, False, False)
    assert restore.handler.__name__ == "_cmd_restore"

    completion = commands["completion"]
    shell_action = next(
        action for action in completion._actions if action.dest == "shell"
    )
    shells = shell_action.choices
    assert completion.parse_args([shells[0]]).shell == shells[0]
    assert completion.parse_args([shells[0]]).handler.__name__ == "_cmd_completion"


def test_rename_exclude_all_choices_are_valid():
    # 全部合法 tag 都能通过解析
    args = build_parser().parse_args(
        ["rename", "a.txt", "--exclude", *config_mod.EXCLUDE_TAGS]
    )
    assert [tag for group in args.exclude for tag in group] == list(
        config_mod.EXCLUDE_TAGS
    )


def test_rename_without_exclude_keeps_none():
    args = build_parser().parse_args(["rename", "a.txt"])
    assert args.exclude is None


def test_rename_sort_by_parses():
    args = build_parser().parse_args(["rename", "a.txt", "--sort-by", "mtime"])
    assert args.sort_by == "mtime"


def test_rename_sort_by_invalid_rejected():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["rename", "a.txt", "--sort-by", "zzz"])


def test_rename_sort_by_absent_none():
    args = build_parser().parse_args(["rename", "a.txt"])
    assert args.sort_by is None


def test_rename_sort_by_all_choices_are_valid():
    from onomedit.core.collection import SORT_BY_CHOICES

    args = build_parser().parse_args(
        ["rename", "a.txt", "--sort-by", SORT_BY_CHOICES[-1]]
    )
    assert args.sort_by == SORT_BY_CHOICES[-1]


def test_cmd_rename_sort_by_overrides_cfg(monkeypatch, isolated_config):
    """--sort-by 临时覆盖配置 sort_by（不改配置文件）。"""
    import onomedit.cli as cli_mod

    captured = {}

    class _Result:
        success = []
        failed = []
        skipped = []
        log_errors = []
        identity_warnings = []
        total = 0

    class FakeOutcome:
        dry_run = False
        result = _Result()
        pairs = []
        preview = None

    class FakePipeline:
        def __init__(self, cfg, **kw):
            captured["cfg"] = cfg

        def run_editor_mode(self, paths, dry_run=False):
            captured["paths"] = paths
            return FakeOutcome()

    monkeypatch.setattr(cli_mod, "RenamePipeline", FakePipeline)
    args = build_parser().parse_args(["rename", "a.txt", "--sort-by", "mtime"])
    cli_mod._cmd_rename(args)
    assert captured["cfg"].sort_by == "mtime"


def test_rename_depth_parses():
    args = build_parser().parse_args(["rename", "folder", "--depth", "3"])
    assert args.depth == 3


@pytest.mark.parametrize(
    "args, expected",
    [
        (["./*"], ["root.txt", "notes.md", "sub"]),
        (["./*.txt"], ["root.txt"]),
        (["./**/*.txt"], ["root.txt", "sub/one.txt", "sub/deep/two.txt"]),
        (["./**.txt"], ["root.txt"]),
        (["-r", "*.txt"], ["root.txt", "sub/one.txt", "sub/deep/two.txt"]),
        (["--recursive", "*.txt"], ["root.txt", "sub/one.txt", "sub/deep/two.txt"]),
        (["-r", "./sub/*.txt"], ["sub/one.txt", "sub/deep/two.txt"]),
        (["-r", "./**/sub/*.txt"], ["sub/one.txt"]),
        (
            ["./**/*.txt", "--depth", "0"],
            ["root.txt", "sub/one.txt", "sub/deep/two.txt"],
        ),
        (["-r", "./sub"], ["sub"]),
        (["./sub", "--depth", "1"], ["sub/one.txt", "sub/deep"]),
        (["./sub/**"], ["sub/one.txt", "sub/deep/two.txt"]),
        (["**"], ["root.txt", "notes.md", "sub/one.txt", "sub/deep/two.txt"]),
    ],
)
def test_rename_glob_and_depth(
    tmp_path, monkeypatch, isolated_config, capsys, args, expected
):
    from onomedit.cli import main

    root = tmp_path / "tree"
    (root / "sub" / "deep").mkdir(parents=True)
    for name in ("root.txt", "notes.md", "sub/one.txt", "sub/deep/two.txt"):
        (root / name).touch()
    monkeypatch.chdir(root)

    assert main(["rename", *args, "--no-editor", "--dry-run"]) == 0
    pairs = [
        line.split("  →  ", 1)
        for line in capsys.readouterr().out.splitlines()
        if "  →  " in line
    ]
    assert sorted(Path(old).as_posix() for old, _ in pairs) == sorted(expected)
    assert all(Path(old) == Path(new) for old, new in pairs)
    assert (root / "sub").is_dir()
    assert (root / "sub" / "deep").is_dir()


@pytest.mark.parametrize(
    "language, glob_help, depth_help",
    [
        ("zh-CN", "独立的 ** 匹配零层或任意多层目录", "内建默认值 0 保留目录本身"),
        (
            "en-US",
            "a standalone ** matches zero or more directory levels",
            "default of 0",
        ),
    ],
)
def test_rename_help_describes_glob_and_depth(
    isolated_config, capsys, language, glob_help, depth_help
):
    from onomedit.cli import main

    cfg = config_mod.default_config()
    cfg.language = language
    config_mod.save_config(cfg)

    with pytest.raises(SystemExit) as exc:
        copy_context().run(main, ["rename", "--help"])

    assert exc.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert glob_help in help_text
    assert depth_help in help_text


@pytest.mark.parametrize("flag", ["-r", "--recursive"])
def test_cmd_rename_recursive_matches_only_reports(
    tmp_path, isolated_config, capsys, flag
):
    import onomedit.cli as cli_mod

    root = tmp_path / "test_files"
    sub = root / "subdir" / "nested"
    sub.mkdir(parents=True)
    reports = [root / "report1.docx", sub / "report2.docx"]
    other = sub / "other.docx"
    for path in reports + [other]:
        path.write_text("original", encoding="utf-8")
    cfg = config_mod.default_config()
    cfg.editor = "nvim"
    cfg.temp_dir = str(tmp_path / "edit")
    (tmp_path / "edit").mkdir()
    config_mod.save_config(cfg)
    config_before = config_mod.config_path().read_bytes()

    # --depth 0 关闭目录展开，仍需递归匹配文件名模式。
    args = build_parser().parse_args(
        [
            "rename",
            str(root / "report*.docx"),
            flag,
            "--no-editor",
            "--dry-run",
            "--depth",
            "0",
        ]
    )
    assert cli_mod._cmd_rename(args) == 0
    output = capsys.readouterr().out
    for report in reports:
        assert str(report) in output
    assert str(other) not in output
    assert all(
        path.read_text(encoding="utf-8") == "original" for path in reports + [other]
    )
    assert config_mod.config_path().read_bytes() == config_before


def test_rename_recursive_absent_false():
    args = build_parser().parse_args(["rename", "*.docx"])
    assert args.recursive is False


def test_rename_depth_zero_allowed():
    """0 = 不展开（与配置 subdirs_depth 语义一致）。"""
    args = build_parser().parse_args(["rename", "folder", "--depth", "0"])
    assert args.depth == 0


def test_rename_depth_absent_none():
    args = build_parser().parse_args(["rename", "folder"])
    assert args.depth is None


def test_rename_depth_invalid_rejected():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["rename", "folder", "--depth", "abc"])


@pytest.mark.parametrize(
    ("option", "value", "field"),
    [
        ("--depth", "-1", "subdirs_depth"),
        ("--timeout", "0", "editor_timeout"),
        ("--timeout", "-0.5", "editor_timeout"),
        ("--timeout", "nan", "editor_timeout"),
        ("--timeout", "inf", "editor_timeout"),
        ("--timeout", "-inf", "editor_timeout"),
    ],
)
def test_rename_rejects_invalid_numeric_options(
    isolated_config, capsys, option, value, field
):
    from onomedit.cli import main

    target = isolated_config / "folder"
    target.mkdir()
    args = ["rename", str(target), f"{option}={value}", "--no-editor", "--dry-run"]
    assert main(args) == 2
    captured = capsys.readouterr()
    assert field in captured.err
    assert not captured.out


def test_cmd_rename_depth_overrides_cfg(monkeypatch, isolated_config):
    """--depth 临时覆盖 subdirs_depth 并临时开启子文件夹展开（不改配置文件）。"""
    import onomedit.cli as cli_mod

    cfg = config_mod.default_config()
    cfg.editor = "nvim"
    cfg.expand_subdirs = False
    cfg.subdirs_depth = 10
    config_mod.save_config(cfg)
    config_before = config_mod.config_path().read_bytes()
    captured = {}

    class _Result:
        success = []
        failed = []
        skipped = []
        log_errors = []
        identity_warnings = []
        total = 0

    class FakeOutcome:
        dry_run = False
        result = _Result()
        pairs = []
        preview = None

    class FakePipeline:
        def __init__(self, cfg, **kw):
            captured["cfg"] = cfg

        def run_editor_mode(self, paths, dry_run=False):
            captured["paths"] = paths
            return FakeOutcome()

    monkeypatch.setattr(cli_mod, "RenamePipeline", FakePipeline)
    args = build_parser().parse_args(["rename", "folder", "--depth", "2"])
    cli_mod._cmd_rename(args)
    assert captured["cfg"].subdirs_depth == 2
    assert captured["cfg"].expand_subdirs is True  # 指定深度隐含展开
    assert config_mod.config_path().read_bytes() == config_before


def test_rename_reverse_parses():
    args = build_parser().parse_args(["rename", "a.txt", "--reverse"])
    assert args.reverse is True


def test_rename_reverse_absent_false():
    args = build_parser().parse_args(["rename", "a.txt"])
    assert args.reverse is False


def test_rename_reverse_with_sort_by():
    args = build_parser().parse_args(
        ["rename", "a.txt", "--sort-by", "name", "--reverse"]
    )
    assert args.sort_by == "name"
    assert args.reverse is True


def test_cmd_rename_reverse_overrides_cfg(monkeypatch, isolated_config):
    """--reverse 临时开启顺序反转（不改配置文件）。"""
    import onomedit.cli as cli_mod

    captured = {}

    class _Result:
        success = []
        failed = []
        skipped = []
        log_errors = []
        identity_warnings = []
        total = 0

    class FakeOutcome:
        dry_run = False
        result = _Result()
        pairs = []
        preview = None

    class FakePipeline:
        def __init__(self, cfg, **kw):
            captured["cfg"] = cfg

        def run_editor_mode(self, paths, dry_run=False):
            captured["paths"] = paths
            return FakeOutcome()

    monkeypatch.setattr(cli_mod, "RenamePipeline", FakePipeline)
    args = build_parser().parse_args(["rename", "a.txt", "--reverse"])
    cli_mod._cmd_rename(args)
    assert captured["cfg"].sort_reverse is True


def test_cmd_rename_stdin_non_tty_reads_stream(monkeypatch, isolated_config):
    """未提供路径且 stdin 来自管道时，从 stdin 读取路径（优先于剪贴板）。"""
    import onomedit.cli as cli_mod
    from onomedit.core import collection

    captured = {}

    class _Result:
        success = []
        failed = []
        skipped = []
        log_errors = []
        identity_warnings = []
        total = 0

    class FakeOutcome:
        dry_run = False
        result = _Result()
        pairs = []
        preview = None

    class FakePipeline:
        def __init__(self, cfg, **kw):
            pass

        def run_editor_mode(self, paths, dry_run=False):
            captured["paths"] = paths
            return FakeOutcome()

    class FakeStdin:
        def isatty(self):
            return False  # 模拟管道重定向（非终端）

    monkeypatch.setattr(cli_mod, "RenamePipeline", FakePipeline)
    monkeypatch.setattr(cli_mod.sys, "stdin", FakeStdin())
    monkeypatch.setattr(
        collection, "read_stream_paths", lambda stream=None: ["pipe1.txt", "pipe2.txt"]
    )
    args = build_parser().parse_args(["rename"])
    cli_mod._cmd_rename(args)
    assert captured["paths"] == ["pipe1.txt", "pipe2.txt"]


def test_cmd_rename_tty_without_paths_keeps_empty(monkeypatch, isolated_config):
    """stdin 为终端且未提供路径时，不读管道（原逻辑：走剪贴板）。"""
    import onomedit.cli as cli_mod

    captured = {}

    class _Result:
        success = []
        failed = []
        skipped = []
        log_errors = []
        identity_warnings = []
        total = 0

    class FakeOutcome:
        dry_run = False
        result = _Result()
        pairs = []
        preview = None

    class FakePipeline:
        def __init__(self, cfg, **kw):
            pass

        def run_editor_mode(self, paths, dry_run=False):
            captured["paths"] = paths
            return FakeOutcome()

    class FakeStdin:
        def isatty(self):
            return True  # 终端：不读管道

    monkeypatch.setattr(cli_mod, "RenamePipeline", FakePipeline)
    monkeypatch.setattr(cli_mod.sys, "stdin", FakeStdin())
    args = build_parser().parse_args(["rename"])
    cli_mod._cmd_rename(args)
    assert captured["paths"] == []  # 保持原逻辑（读剪贴板）


def test_cmd_rename_stdin_empty_pipe_aborts(monkeypatch, isolated_config):
    """空管道：报错且不回退剪贴板（不调用 pipeline）。"""
    import onomedit.cli as cli_mod
    from onomedit.core import collection

    called = {"run": False}

    class FakePipeline:
        def __init__(self, cfg, **kw):
            pass

        def run_editor_mode(self, paths, dry_run=False):
            called["run"] = True
            raise AssertionError("空管道不应进入 pipeline")

    class FakeStdin:
        def isatty(self):
            return False

    monkeypatch.setattr(cli_mod, "RenamePipeline", FakePipeline)
    monkeypatch.setattr(cli_mod.sys, "stdin", FakeStdin())
    monkeypatch.setattr(collection, "read_stream_paths", lambda stream=None: [])

    args = build_parser().parse_args(["rename"])
    code = cli_mod._cmd_rename(args)
    assert code == 1
    assert called["run"] is False


def test_rename_path_type_parses():
    args = build_parser().parse_args(["rename", "a.txt", "--path-type", "name"])
    assert args.path_type == "name"


def test_rename_path_type_invalid_rejected():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["rename", "a.txt", "--path-type", "zzz"])


def test_rename_path_type_absent_none():
    args = build_parser().parse_args(["rename", "a.txt"])
    assert args.path_type is None


def test_rename_path_type_all_choices_are_valid():
    args = build_parser().parse_args(
        ["rename", "a.txt", "--path-type", config_mod.PATH_TYPES[-1]]
    )
    assert args.path_type == config_mod.PATH_TYPES[-1]


def test_cmd_rename_path_type_overrides_cfg(monkeypatch, isolated_config):
    """--path-type 临时覆盖配置 path_type（不改配置文件）。"""
    import onomedit.cli as cli_mod

    captured = {}

    class _Result:
        success = []
        failed = []
        skipped = []
        log_errors = []
        identity_warnings = []
        total = 0

    class FakeOutcome:
        dry_run = False
        result = _Result()
        pairs = []
        preview = None

    class FakePipeline:
        def __init__(self, cfg, **kw):
            captured["cfg"] = cfg

        def run_editor_mode(self, paths, dry_run=False):
            captured["paths"] = paths
            return FakeOutcome()

    monkeypatch.setattr(cli_mod, "RenamePipeline", FakePipeline)
    args = build_parser().parse_args(["rename", "a.txt", "--path-type", "full"])
    cli_mod._cmd_rename(args)
    assert captured["cfg"].path_type == "full"


def test_pipe_hint_windows_mentions_powershell(monkeypatch):
    """Windows 平台提示给出 PowerShell 语法，并提醒对象渲染成表格的坑。"""
    import onomedit.cli as cli_mod

    monkeypatch.setattr(cli_mod.os, "name", "nt")
    hint = cli_mod._pipe_hint()
    assert "Get-ChildItem" in hint and "cd" in hint
    assert "表头" in hint  # 仅 Windows 有对象渲染问题


def test_pipe_hint_posix_mentions_bash(monkeypatch):
    """POSIX 平台提示给出 bash/zsh 语法（find/cd），不含 PowerShell 表格提醒。"""
    import onomedit.cli as cli_mod

    monkeypatch.setattr(cli_mod.os, "name", "posix")
    hint = cli_mod._pipe_hint()
    assert "find" in hint and "cd /some/dir" in hint
    assert "Get-ChildItem" not in hint  # POSIX 无 PowerShell 表格问题


def _restore_entry(tmp_path, index):
    log = RenameLogger(config_mod.log_dir())
    log.begin_session()
    old = tmp_path / f"old-{index}.txt"
    new = tmp_path / f"new-{index}.txt"
    new.write_text(f"content-{index}", encoding="utf-8")
    log.record(str(old), str(new))
    return log, old, new


def _restore_entry_with_legacy_history(tmp_path):
    log, old, new = _restore_entry(tmp_path, 0)
    log.history_path.write_bytes(
        b"older<-->older-target\n" + log.history_path.read_bytes()
    )
    log.identity_path.write_bytes(
        (
            json.dumps(
                {
                    "version": 1,
                    "old": "older",
                    "new": "older-target",
                    "identity": None,
                    "legacy": True,
                }
            )
            + "\n"
        ).encode()
        + log.identity_path.read_bytes()
    )
    return log, old, new


@pytest.mark.parametrize("response", ["", "\n", "n\n", "no\n", "yep\n", " \t\n"])
def test_restore_defaults_to_cancel(
    tmp_path, isolated_config, monkeypatch, capsys, response
):
    import onomedit.cli as cli_mod

    log, old, new = _restore_entry_with_legacy_history(tmp_path)
    paths = (log.last_path, log.history_path, log.identity_path)
    logs_before = [path.read_bytes() for path in paths]
    monkeypatch.setattr(cli_mod.sys, "stdin", io.StringIO(response))

    assert cli_mod.main(["restore"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "本次将恢复 1 条记录\n确认执行恢复? [y/N] 已取消恢复\n"
    assert captured.err == ""
    assert not old.exists()
    assert new.read_text(encoding="utf-8") == "content-0"
    assert [path.read_bytes() for path in paths] == logs_before
    assert not log.undo_path.exists()


@pytest.mark.parametrize(
    ("log_name", "args"),
    [
        ("history.log", []),
        ("last.log", ["--all"]),
        ("identity.jsonl", []),
        ("undo.json", []),
    ],
)
def test_restore_rejects_each_changed_log_after_confirmation(
    tmp_path, isolated_config, monkeypatch, capsys, log_name, args
):
    import onomedit.cli as cli_mod

    log, old, new = _restore_entry_with_legacy_history(tmp_path)
    before = {path.name: path.read_bytes() for path in log.log_dir.iterdir()}

    def confirm():
        (log.log_dir / log_name).write_bytes(b"changed\n")
        return "y"

    monkeypatch.setattr("builtins.input", confirm)
    assert cli_mod.main(["restore", *args]) == 1
    assert "恢复日志已变化" in capsys.readouterr().err
    assert not old.exists()
    assert new.read_text(encoding="utf-8") == "content-0"
    before[log_name] = b"changed\n"
    assert {path.name: path.read_bytes() for path in log.log_dir.iterdir()} == before


@pytest.mark.parametrize("response", ["y\n", " YES \n", "YeS\n"])
def test_restore_accepts_yes_response(
    tmp_path, isolated_config, monkeypatch, capsys, response
):
    import onomedit.cli as cli_mod

    _, old, new = _restore_entry(tmp_path, 0)
    monkeypatch.setattr(cli_mod.sys, "stdin", io.StringIO(response))

    assert cli_mod.main(["restore"]) == 0
    captured = capsys.readouterr()
    assert captured.out == (
        "本次将恢复 1 条记录\n"
        "确认执行恢复? [y/N] 恢复完成: 成功 1 / 失败 0 / 无变化 0 / 总计 1\n"
    )
    assert captured.err == ""
    assert old.read_text(encoding="utf-8") == "content-0"
    assert not new.exists()


def test_restore_all_counts_history_and_restores(
    tmp_path, isolated_config, monkeypatch, capsys
):
    import onomedit.cli as cli_mod

    _, first_old, first_new = _restore_entry(tmp_path, 0)
    _, second_old, second_new = _restore_entry(tmp_path, 1)
    monkeypatch.setattr(cli_mod.sys, "stdin", io.StringIO("y\n"))

    assert cli_mod.main(["restore", "--all"]) == 0
    captured = capsys.readouterr()
    assert captured.out == (
        "本次将恢复 2 条记录\n"
        "确认执行恢复? [y/N] 恢复完成: 成功 2 / 失败 0 / 无变化 0 / 总计 2\n"
    )
    assert captured.err == ""
    assert first_old.read_text(encoding="utf-8") == "content-0"
    assert second_old.read_text(encoding="utf-8") == "content-1"
    assert not first_new.exists()
    assert not second_new.exists()


@pytest.mark.parametrize("all_history", [False, True])
def test_restore_yes_skips_confirmation(
    tmp_path, isolated_config, monkeypatch, capsys, all_history
):
    import onomedit.cli as cli_mod

    _, old, new = _restore_entry(tmp_path, 0)
    monkeypatch.setattr(
        "builtins.input", lambda: pytest.fail("--yes must not read confirmation")
    )
    args = ["restore", "--yes", *(["--all"] if all_history else [])]

    assert cli_mod.main(args) == 0
    captured = capsys.readouterr()
    assert captured.out == "恢复完成: 成功 1 / 失败 0 / 无变化 0 / 总计 1\n"
    assert captured.err == ""
    assert old.read_text(encoding="utf-8") == "content-0"
    assert not new.exists()


@pytest.mark.parametrize("args", [["--yes"], ["--all", "--yes"], [], ["--partial"]])
def test_restore_empty_stack_reports_nothing_to_restore(
    isolated_config, monkeypatch, capsys, args
):
    import onomedit.cli as cli_mod

    monkeypatch.setattr(
        "builtins.input",
        lambda: pytest.fail("empty restore must not read confirmation"),
    )

    assert cli_mod.main(["restore", *args]) == 0
    captured = capsys.readouterr()
    assert captured.out == "没有可恢复的记录\n"
    assert captured.err == ""


@pytest.mark.parametrize("args", [["--partial"], ["--all", "--partial", "--yes"]])
def test_restore_partial_skips_confirmation_and_keeps_priority(
    tmp_path, isolated_config, monkeypatch, capsys, fake_editor, args
):
    import onomedit.cli as cli_mod

    _, first_old, first_new = _restore_entry(tmp_path, 0)
    _, second_old, second_new = _restore_entry(tmp_path, 1)
    cfg = config_mod.default_config()
    cfg.editor = fake_editor("set", "1", f"{second_old}<-->{second_new}")
    config_mod.save_config(cfg)
    monkeypatch.setattr(
        "builtins.input", lambda: pytest.fail("--partial must not read confirmation")
    )

    assert cli_mod.main(["restore", *args]) == 0
    captured = capsys.readouterr()
    assert "本次将恢复" not in captured.out
    assert "确认执行恢复" not in captured.out
    assert "恢复完成: 成功 1 / 失败 0 / 无变化 0 / 总计 1" in captured.out
    assert captured.err == ""
    assert not first_old.exists()
    assert first_new.read_text(encoding="utf-8") == "content-0"
    assert second_old.read_text(encoding="utf-8") == "content-1"
    assert not second_new.exists()


def test_restore_partial_can_remove_one_of_two_rows(
    tmp_path, isolated_config, capsys, fake_editor
):
    import onomedit.cli as cli_mod

    log, first_old, first_new = _restore_entry(tmp_path, 0)
    second_old = tmp_path / "old-1.txt"
    second_new = tmp_path / "new-1.txt"
    second_new.write_text("content-1", encoding="utf-8")
    log.record(str(second_old), str(second_new))
    cfg = config_mod.default_config()
    cfg.editor = fake_editor("truncate", "1")
    config_mod.save_config(cfg)

    assert cli_mod.main(["restore", "--partial"]) == 0
    captured = capsys.readouterr()
    assert "恢复完成: 成功 1" in captured.out
    assert "失败:" not in captured.err
    assert first_old.exists()
    assert first_new.exists() is False
    assert second_old.exists() is False
    assert second_new.read_text(encoding="utf-8") == "content-1"


def test_restore_partial_all_rows_removed_is_zero_item_success(
    tmp_path, isolated_config, capsys, fake_editor
):
    import onomedit.cli as cli_mod

    log, old, new = _restore_entry_with_legacy_history(tmp_path)
    paths = (log.last_path, log.history_path, log.identity_path)
    before = [path.read_bytes() for path in paths]
    cfg = config_mod.default_config()
    cfg.editor = fake_editor("truncate", "0")
    config_mod.save_config(cfg)

    assert cli_mod.main(["restore", "--partial"]) == 0
    assert "恢复完成: 成功 0 / 失败 0 / 无变化 0 / 总计 0" in capsys.readouterr().out
    assert old.exists() is False
    assert new.read_text(encoding="utf-8") == "content-0"
    assert [path.read_bytes() for path in paths] == before
    assert not log.undo_path.exists()


def test_restore_partial_rejects_modified_record_before_moving(
    tmp_path, isolated_config, fake_editor, capsys
):
    import onomedit.cli as cli_mod

    _, old, new = _restore_entry(tmp_path, 0)
    cfg = config_mod.default_config()
    cfg.editor = fake_editor("set", "1", f"{old}<-->forged.txt")
    config_mod.save_config(cfg)

    assert cli_mod.main(["restore", "--partial"]) == 1
    captured = capsys.readouterr()
    assert captured.err
    assert "恢复完成: 成功 1" not in captured.out
    assert not old.exists()
    assert new.read_text(encoding="utf-8") == "content-0"


def test_restore_partial_missing_editor_cleans_up_temp_file(
    tmp_path, isolated_config, monkeypatch, capsys
):
    import onomedit.cli as cli_mod
    import tempfile

    _restore_entry(tmp_path, 0)
    cfg = config_mod.default_config()
    cfg.editor = ""
    config_mod.save_config(cfg)
    monkeypatch.setattr(config_mod, "detect_default_editor", lambda: "")
    temp_paths = []
    mkstemp = tempfile.mkstemp

    def capture_tempfile(*args, **kwargs):
        fd, path = mkstemp(*args, **kwargs)
        temp_paths.append(path)
        return fd, path

    monkeypatch.setattr(tempfile, "mkstemp", capture_tempfile)

    assert cli_mod.main(["restore", "--partial"]) == 1
    assert "未配置编辑器" in capsys.readouterr().err
    assert len(temp_paths) == 1
    assert not Path(temp_paths[0]).exists()


def test_restore_partial_editor_error_cleans_up_temp_file(
    tmp_path, isolated_config, monkeypatch, fake_editor
):
    import onomedit.cli as cli_mod
    import tempfile

    _restore_entry(tmp_path, 0)
    cfg = config_mod.default_config()
    cfg.editor = fake_editor("truncate", "1")
    config_mod.save_config(cfg)
    temp_paths = []
    mkstemp = tempfile.mkstemp

    def capture_tempfile(*args, **kwargs):
        fd, path = mkstemp(*args, **kwargs)
        temp_paths.append(path)
        return fd, path

    monkeypatch.setattr(tempfile, "mkstemp", capture_tempfile)
    monkeypatch.setattr(
        cli_mod.editor,
        "launch_and_wait",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            cli_mod.editor.EditorError("editor failed")
        ),
    )

    with pytest.raises(cli_mod.editor.EditorError, match="editor failed"):
        cli_mod.main(["restore", "--partial"])
    assert len(temp_paths) == 1
    assert not Path(temp_paths[0]).exists()


@pytest.mark.parametrize("edited_lines", ["", "invalid record", "<-->"])
def test_restore_partial_rejects_malformed_rows_and_cleans_up(
    tmp_path, isolated_config, monkeypatch, fake_editor, capsys, edited_lines
):
    import onomedit.cli as cli_mod
    import tempfile

    _restore_entry(tmp_path, 0)
    cfg = config_mod.default_config()
    cfg.editor = fake_editor("exit")
    config_mod.save_config(cfg)
    temp_paths = []
    mkstemp = tempfile.mkstemp

    def capture_tempfile(*args, **kwargs):
        fd, path = mkstemp(*args, **kwargs)
        temp_paths.append(path)
        return fd, path

    monkeypatch.setattr(tempfile, "mkstemp", capture_tempfile)
    monkeypatch.setattr(
        cli_mod.editor,
        "launch_and_wait",
        lambda _cmd, path, *_args, **_kwargs: Path(path).write_text(
            edited_lines + "\n", encoding="utf-8"
        ),
    )

    assert cli_mod.main(["restore", "--partial"]) == 1
    assert capsys.readouterr().err
    assert len(temp_paths) == 1
    assert not Path(temp_paths[0]).exists()


def test_restore_partial_rejects_duplicate_valid_rows(
    tmp_path, isolated_config, monkeypatch, fake_editor, capsys
):
    import onomedit.cli as cli_mod

    _, old, new = _restore_entry(tmp_path, 0)
    cfg = config_mod.default_config()
    cfg.editor = fake_editor("exit")
    config_mod.save_config(cfg)
    monkeypatch.setattr(
        cli_mod.editor,
        "launch_and_wait",
        lambda _cmd, path, *_args, **_kwargs: Path(path).write_text(
            f"{old}<-->{new}\n{old}<-->{new}\n", encoding="utf-8"
        ),
    )

    assert cli_mod.main(["restore", "--partial"]) == 1
    assert capsys.readouterr().err
    assert not old.exists()
    assert new.read_text(encoding="utf-8") == "content-0"


def test_restore_english_confirmation(tmp_path, isolated_config, monkeypatch, capsys):
    import onomedit.cli as cli_mod

    cfg = config_mod.default_config()
    cfg.language = "en-US"
    config_mod.save_config(cfg)
    _, old, new = _restore_entry(tmp_path, 0)
    monkeypatch.setattr(cli_mod.sys, "stdin", io.StringIO(""))

    assert cli_mod.main(["restore"]) == 0
    captured = capsys.readouterr()
    assert captured.out == (
        "Entries to restore: 1\nProceed with restore? [y/N] Restore cancelled\n"
    )
    assert captured.err == ""
    assert not old.exists()
    assert new.read_text(encoding="utf-8") == "content-0"


def test_restore_input_error_does_not_execute(
    tmp_path, isolated_config, monkeypatch, capsys
):
    import onomedit.cli as cli_mod

    _, old, new = _restore_entry(tmp_path, 0)

    def fail_input():
        raise OSError("stdin failed")

    monkeypatch.setattr("builtins.input", fail_input)

    assert cli_mod.main(["restore"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "本次将恢复 1 条记录\n确认执行恢复? [y/N] "
    assert captured.err == "错误: stdin failed\n"
    assert not old.exists()
    assert new.read_text(encoding="utf-8") == "content-0"


def test_restore_two_sessions_then_empty_stack(tmp_path, isolated_config, capsys):
    import onomedit.cli as cli_mod

    _, first_old, _ = _restore_entry(tmp_path, 0)
    _, second_old, _ = _restore_entry(tmp_path, 1)

    assert cli_mod.main(["restore", "--yes"]) == 0
    assert second_old.exists() and not first_old.exists()
    assert cli_mod.main(["restore", "--yes"]) == 0
    assert first_old.exists()
    assert cli_mod.main(["restore", "--yes"]) == 0
    assert capsys.readouterr().out.endswith("没有可恢复的记录\n")


@pytest.mark.parametrize(
    ("mode", "extra_args"),
    [("sleep", []), ("exit", []), ("sleep", ["--multi-tab"])],
)
def test_rename_editor_timeouts_abort_and_clean_temp_file(
    tmp_path, isolated_config, fake_editor, capsys, mode, extra_args
):
    import onomedit.cli as cli_mod

    source = tmp_path / "source.txt"
    source.write_text("original", encoding="utf-8")
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    cfg = config_mod.default_config()
    cfg.editor = fake_editor(mode, "0.3") if mode == "sleep" else fake_editor(mode)
    cfg.editor_timeout = 0.02
    cfg.temp_dir = str(temp_dir)
    config_mod.save_config(cfg)

    assert cli_mod.main(["rename", str(source), *extra_args]) == 1
    assert "已中止" in capsys.readouterr().err
    assert source.read_text(encoding="utf-8") == "original"
    assert list(temp_dir.iterdir()) == []
    assert not RenameLogger(config_mod.log_dir()).last_path.exists()


def test_restore_partial_timeout_preserves_undo_and_cleans_temp_file(
    tmp_path, isolated_config, fake_editor, capsys
):
    import onomedit.cli as cli_mod

    log, old, new = _restore_entry(tmp_path, 0)
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    cfg = config_mod.default_config()
    cfg.editor = fake_editor("sleep", "0.3")
    cfg.editor_timeout = 0.02
    cfg.temp_dir = str(temp_dir)
    config_mod.save_config(cfg)
    undo_before = log.undo.read_bytes()
    last_before = log.last_path.read_bytes()

    assert cli_mod.main(["restore", "--partial"]) == 1
    assert "已中止" in capsys.readouterr().err
    assert not old.exists() and new.read_text(encoding="utf-8") == "content-0"
    assert log.undo.read_bytes() == undo_before
    assert log.last_path.read_bytes() == last_before
    assert list(temp_dir.iterdir()) == []


def test_restore_corrupt_undo_returns_error_without_moving(
    tmp_path, isolated_config, capsys
):
    import onomedit.cli as cli_mod

    log, old, new = _restore_entry(tmp_path, 0)
    log.undo_path.write_text("not json", encoding="utf-8")

    assert cli_mod.main(["restore", "--yes"]) == 1
    assert "撤销状态文件格式损坏" in capsys.readouterr().err
    assert not old.exists() and new.read_text(encoding="utf-8") == "content-0"


def test_gui_restore_reports_empty_stack_and_state_errors(
    tmp_path, isolated_config, monkeypatch
):
    from onomedit.gui.app import MainWindow, messagebox

    monkeypatch.setattr(messagebox, "showerror", lambda *_args, **_kwargs: None)

    class Status:
        text = ""

        def configure(self, **values):
            self.text = values["text"]

    window = MainWindow.__new__(MainWindow)
    window.root = None
    window._status = Status()
    window._restore_last()
    assert window._status.text == "没有可恢复的记录"

    log = RenameLogger(config_mod.log_dir())
    log.log_dir.mkdir(parents=True, exist_ok=True)
    log.undo_path.write_text("invalid", encoding="utf-8")
    window._restore_last()
    assert window._status.text.startswith("错误: 撤销状态文件格式损坏")
