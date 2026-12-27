"""调试日志基础设施与核心埋点测试。"""

from __future__ import annotations

import os
import re
import stat
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from onomedit.core import config as config_mod
from onomedit.core import debug_log
from onomedit.core.absolute_rename import AbsoluteRenamer, build_absolute_moves
from onomedit.core.logger import RenameLogger
from onomedit.core.pipeline import RenamePipeline, restore
from onomedit.core.rules import Rule

LINE_RE = re.compile(
    r"^\[\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}[+-]\d{2}:\d{2}\] "
    r"\[[A-Z]+\] \[pid=\d+\] \[[^\]]+\] \[[^\]]+\] .+$"
)


@pytest.fixture(autouse=True)
def _reset_debug_log():
    debug_log.reset()
    try:
        yield
    finally:
        debug_log.reset()


def test_disabled_by_default_no_file_created(tmp_path, capsys):
    log_file = tmp_path / "debug.log"
    assert debug_log.is_enabled() is False

    debug_log.event("test", "should not write")
    debug_log.warn("test", "should not warn")
    debug_log.log("test", "lazy {}", "arg")

    assert not log_file.exists()
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out == ""


def test_default_debug_log_path_uses_config_dir(isolated_config):
    expected = config_mod.config_dir() / "debug.log"
    assert debug_log.default_debug_log_path() == expected


def test_realtime_write_and_append_across_two_sessions(tmp_path, capsys):
    log_file = tmp_path / "debug.log"

    err1 = debug_log.start_session(
        console_stderr=False,
        file_path=log_file,
        binary="onomedit",
        mode="cli",
        args=["rename", "--debug"],
    )
    assert err1 is None
    assert debug_log.is_enabled() is True

    debug_log.event("probe", "first session event")
    # 必须实时刷盘：end_session 之前即可直接读到内容
    mid_text = log_file.read_text(encoding="utf-8")
    assert "=== session start:" in mid_text
    assert "bin=onomedit" in mid_text
    assert "mode=cli" in mid_text
    assert "first session event" in mid_text
    assert "[main]" in mid_text
    assert "=== session end:" not in mid_text
    # console_stderr=False 时不输出到 stderr
    assert capsys.readouterr().err == ""

    debug_log.end_session(exit_code=0)
    assert debug_log.is_enabled() is False

    after_first = log_file.read_text(encoding="utf-8")
    assert "=== session end: exit_code=0" in after_first

    # 第二次会话应追加而非覆盖
    with debug_log.debug_session(
        console_stderr=True,
        file_path=log_file,
        binary="onomedit-gui",
        mode="gui",
        args=["--debug"],
    ) as handle:
        assert handle.file_init_error is None
        debug_log.event("probe", "second session event")
        handle.exit_code = 2

    assert debug_log.is_enabled() is False
    combined = log_file.read_text(encoding="utf-8")
    assert combined.count("=== session start:") == 2
    assert combined.count("=== session end:") == 2
    assert "first session event" in combined
    assert "second session event" in combined
    assert "exit_code=2" in combined

    stderr_text = capsys.readouterr().err
    assert "=== session start:" in stderr_text
    assert "second session event" in stderr_text
    assert "=== session end: exit_code=2" in stderr_text

    for line in combined.splitlines():
        assert LINE_RE.match(line), f"unexpected line format: {line!r}"


def test_multithreaded_concurrent_writes_stay_intact(tmp_path):
    log_file = tmp_path / "debug.log"
    err = debug_log.start_session(console_stderr=False, file_path=log_file)
    assert err is None

    n_threads = 6
    n_messages = 30
    barrier = threading.Barrier(n_threads)

    def worker(idx: int) -> None:
        barrier.wait()
        for seq in range(n_messages):
            debug_log.event("worker", f"t={idx} seq={seq}")

    threads = [
        threading.Thread(target=worker, args=(i,), name=f"worker-{i}")
        for i in range(n_threads)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    debug_log.end_session(0)

    lines = log_file.read_text(encoding="utf-8").splitlines()
    # start + n_threads * n_messages + end
    assert len(lines) == 2 + n_threads * n_messages
    for line in lines:
        assert LINE_RE.match(line), f"corrupted line: {line!r}"
    worker_lines = [ln for ln in lines if "[worker]" in ln]
    assert len(worker_lines) == n_threads * n_messages
    for i in range(n_threads):
        assert sum(f"[worker-{i}]" in ln for ln in worker_lines) == n_messages


def test_embedded_newlines_escaped_to_single_line(tmp_path):
    log_file = tmp_path / "debug.log"
    with debug_log.debug_session(console_stderr=False, file_path=log_file):
        debug_log.event("multiline", "line1\nline2\r\nline3\rline4")

    lines = log_file.read_text(encoding="utf-8").splitlines()
    # start + 1 event + end = strictly 3 lines
    assert len(lines) == 3
    assert r"line1\nline2\r\nline3\rline4" in lines[1]
    assert LINE_RE.match(lines[1])


def test_unwritable_and_symlink_target_degrade_gracefully(
    tmp_path, monkeypatch, capsys
):
    # 1. 目标是目录（不可作为普通文件打开）
    dir_target = tmp_path / "as_dir"
    dir_target.mkdir()
    err = debug_log.start_session(console_stderr=True, file_path=dir_target)
    assert err is not None
    # console_stderr 仍应正常工作
    assert debug_log.is_enabled() is True
    debug_log.event("probe", "stderr still works")
    debug_log.end_session(0)
    captured = capsys.readouterr().err
    assert "stderr still works" in captured
    assert "failed to open debug log file" in captured

    # 2. 目标文件是符号链接（通过 monkeypatch os.lstat 跨平台稳定模拟）
    symlink_file = tmp_path / "debug_link.log"
    symlink_file.write_text("", encoding="utf-8")
    real_lstat = os.lstat

    def fake_lstat(path, *args, **kwargs):
        if Path(path) == symlink_file:
            return SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_reparse_tag=0)
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(debug_log.os, "lstat", fake_lstat)
    err_sym = debug_log.start_session(console_stderr=False, file_path=symlink_file)
    assert err_sym is not None
    assert debug_log.is_enabled() is False

    # 3. 父目录是符号链接 / 重解析点
    monkeypatch.undo()
    link_dir = tmp_path / "link_dir"
    link_dir.mkdir()
    target_under_link = link_dir / "debug.log"

    def fake_parent_lstat(path, *args, **kwargs):
        if Path(path) == link_dir:
            return SimpleNamespace(
                st_mode=stat.S_IFDIR | 0o755, st_reparse_tag=0xA0000003
            )
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(debug_log.os, "lstat", fake_parent_lstat)
    err_parent = debug_log.start_session(
        console_stderr=False, file_path=target_under_link
    )
    assert err_parent is not None
    assert debug_log.is_enabled() is False


def test_mid_session_file_write_error_degrades_once(tmp_path, capsys):
    log_file = tmp_path / "debug.log"
    err = debug_log.start_session(console_stderr=True, file_path=log_file)
    assert err is None

    class BrokenStream:
        def write(self, _s: str) -> int:
            raise OSError("disk full")

        def flush(self) -> None:
            raise OSError("disk full")

        def close(self) -> None:
            pass

    original_file = debug_log._file
    assert original_file is not None
    original_file.close()
    debug_log._file = BrokenStream()
    debug_log.event("probe", "first after break")
    debug_log.event("probe", "second after break")
    debug_log.end_session(0)

    stderr_text = capsys.readouterr().err
    assert stderr_text.count("file sink disabled") == 1
    assert "first after break" in stderr_text
    assert "second after break" in stderr_text


def test_none_stderr_does_not_crash(tmp_path, monkeypatch):
    log_file = tmp_path / "debug.log"
    monkeypatch.setattr(sys, "stderr", None)
    with debug_log.debug_session(console_stderr=True, file_path=log_file):
        debug_log.event("gui", "no console attached")

    text = log_file.read_text(encoding="utf-8")
    assert "no console attached" in text


def test_core_pipeline_and_restore_emit_stage_traces(tmp_path, isolated_config):
    work = tmp_path / "work"
    work.mkdir()
    a = work / "alpha.txt"
    b = work / "beta.txt"
    a.write_text("1", encoding="utf-8")
    b.write_text("2", encoding="utf-8")

    log_file = tmp_path / "debug.log"
    with debug_log.debug_session(console_stderr=False, file_path=log_file):
        cfg = config_mod.load_config()
        cfg.open_editor = False
        cfg.apply_rules = True
        cfg.enable_auto_rules = True
        cfg.auto_rules = [
            Rule(scope="stem", kind="replace", find="alpha", replace="gamma")
        ]

        pipeline = RenamePipeline(
            cfg, temp_dir=tmp_path, clipboard_text="SECRET_CLIPBOARD_DO_NOT_LOG"
        )
        outcome = pipeline.run_editor_mode([str(a), str(b)])
        assert len(outcome.result.success) == 1
        assert len(outcome.result.skipped) == 1

        logger = RenameLogger(config_mod.log_dir())
        restored = restore(logger)
        assert len(restored.success) == 1

    text = log_file.read_text(encoding="utf-8")
    assert "[config]" in text
    assert "[collection]" in text
    assert "[tempfile_mgr]" in text
    assert "[pipeline]" in text
    assert "[logger]" in text
    assert "[undo]" in text
    assert "collect_paths" in text
    assert "apply_excludes" in text
    assert "plan start" in text
    assert "Renamer.run done" in text
    assert "restore done" in text
    assert "SECRET_CLIPBOARD_DO_NOT_LOG" not in text
    for line in text.splitlines():
        assert LINE_RE.match(line), f"bad line: {line!r}"


def test_clipboard_never_logs_raw_text(tmp_path, monkeypatch):
    from onomedit.utils import clipboard

    log_file = tmp_path / "debug.log"
    secret = "TOP_SECRET_PASSWORD_12345"
    if os.name == "nt":
        monkeypatch.setattr(clipboard, "_win_get_text", lambda: secret)
    else:
        monkeypatch.setattr(clipboard, "_run", lambda _cmd: secret)

    with debug_log.debug_session(console_stderr=False, file_path=log_file):
        got = clipboard.get_text()
        assert got == secret

    text = log_file.read_text(encoding="utf-8")
    assert f"len={len(secret)}" in text
    assert secret not in text


def test_absolute_rename_emits_traces(tmp_path, isolated_config):
    from onomedit.core.absolute_path import AbsoluteItem, SourceEntry

    work = tmp_path / "abs_work"
    work.mkdir()
    src = work / "one.txt"
    dst = work / "two.txt"
    src.write_text("hi", encoding="utf-8")

    log_file = tmp_path / "debug.log"
    with debug_log.debug_session(console_stderr=False, file_path=log_file):
        items = [AbsoluteItem(SourceEntry.read(str(src)), is_dir=False)]
        logger = RenameLogger(config_mod.log_dir())
        logger.begin_session()
        moves = build_absolute_moves(
            items, [(str(src), str(dst))], config_mod.log_dir()
        )
        from onomedit.core.pipeline import RenameResult

        res = AbsoluteRenamer(logger, RenameResult()).run(moves)
        assert len(res.success) == 1

    text = log_file.read_text(encoding="utf-8")
    assert "[absolute_rename]" in text
    assert "build_absolute_moves ok" in text
    assert "AbsoluteRenamer.run done" in text


def test_cli_without_debug_creates_no_debug_log_and_empty_stderr(
    tmp_path, isolated_config, capsys
):
    from onomedit.cli import main

    sample = tmp_path / "sample.txt"
    sample.write_text("hi", encoding="utf-8")

    assert main(["rename", str(sample), "--no-editor", "--dry-run"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert "sample.txt" in captured.out
    assert not debug_log.default_debug_log_path().exists()
    assert debug_log.is_enabled() is False


@pytest.mark.parametrize(
    "argv_factory",
    [
        lambda f: ["--debug", "rename", str(f), "--no-editor", "--dry-run"],
        lambda f: ["rename", str(f), "--no-editor", "--dry-run", "--debug"],
        lambda _f: ["--debug", "config"],
        lambda _f: ["config", "--debug"],
        lambda _f: ["--debug", "history"],
        lambda _f: ["history", "--debug"],
        lambda _f: ["--debug", "restore"],
        lambda _f: ["restore", "--debug"],
        lambda _f: ["--debug", "version"],
        lambda _f: ["version", "--debug"],
        lambda _f: ["--debug", "help"],
        lambda _f: ["help", "--debug"],
    ],
)
def test_cli_debug_prefix_and_suffix_keep_stdout_pure_and_log_stderr_and_file(
    tmp_path, isolated_config, capsys, argv_factory
):
    from onomedit.cli import main

    sample = tmp_path / "demo.txt"
    sample.write_text("x", encoding="utf-8")

    assert main(argv_factory(sample)) == 0
    captured = capsys.readouterr()

    # stdout 绝不包含调试日志
    assert "[DEBUG]" not in captured.out
    assert "=== session start:" not in captured.out
    assert "=== session end:" not in captured.out

    # stderr 包含实时调试轨迹
    assert "=== session start:" in captured.err
    assert "[DEBUG]" in captured.err
    assert "=== session end: exit_code=0" in captured.err

    # <config_dir>/debug.log 写入完整会话
    log_path = debug_log.default_debug_log_path()
    assert log_path.exists()
    content = log_path.read_text(encoding="utf-8")
    assert "=== session start:" in content
    assert "[DEBUG]" in content
    assert "=== session end: exit_code=0" in content
    assert debug_log.is_enabled() is False


def test_cli_completion_with_debug_keeps_pure_lf_stdout_and_appends_across_runs(
    isolated_config, capsys
):
    from onomedit.cli import main

    assert main(["completion", "pwsh", "--debug"]) == 0
    captured1 = capsys.readouterr()
    assert "Register-ArgumentCompleter" in captured1.out
    assert "\r\n" not in captured1.out
    assert "[DEBUG]" not in captured1.out
    assert "=== session start:" not in captured1.out
    assert "=== session start:" in captured1.err
    assert "[DEBUG]" in captured1.err

    assert main(["--debug", "version"]) == 0
    captured2 = capsys.readouterr()
    assert captured2.out.startswith("onomedit ")
    assert "[DEBUG]" not in captured2.out
    assert "=== session end: exit_code=0" in captured2.err

    log_path = debug_log.default_debug_log_path()
    content = log_path.read_text(encoding="utf-8")
    assert content.count("=== session start:") == 2
    assert content.count("=== session end: exit_code=0") == 2
    for line in content.splitlines():
        assert LINE_RE.match(line), f"unexpected debug.log line: {line!r}"


def test_cli_rename_double_dash_debug_is_literal_filename(
    tmp_path, isolated_config, monkeypatch, capsys
):
    from onomedit.cli import main

    monkeypatch.chdir(tmp_path)
    literal = tmp_path / "--debug"
    literal.write_text("literal", encoding="utf-8")

    assert main(["rename", "--no-editor", "--dry-run", "--", "--debug"]) == 0
    captured = capsys.readouterr()
    assert "--debug" in captured.out
    assert captured.err == ""
    assert not debug_log.default_debug_log_path().exists()
    assert debug_log.is_enabled() is False


def test_cli_config_set_editor_debug_position_semantics(isolated_config, capsys):
    from onomedit.cli import main

    # set-editor 之后（经由 --）的 --debug 属于编辑器命令，不启用 Onomedit 调试
    assert main(["config", "set-editor", "--", "myed", "--debug"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert not debug_log.default_debug_log_path().exists()
    assert config_mod.load_config().editor == "myed --debug"

    # 前置于 config 或位于 config 与 set-editor 之间的 --debug 启用 Onomedit 调试
    assert main(["--debug", "config", "set-editor", "myed1"]) == 0
    captured = capsys.readouterr()
    assert "=== session start:" in captured.err
    assert config_mod.load_config().editor == "myed1"

    assert main(["config", "--debug", "set-editor", "myed2"]) == 0
    captured = capsys.readouterr()
    assert "=== session start:" in captured.err
    assert config_mod.load_config().editor == "myed2"

    content = debug_log.default_debug_log_path().read_text(encoding="utf-8")
    assert content.count("=== session start:") == 2
    assert content.count("=== session end: exit_code=0") == 2


def test_cli_bare_debug_launches_gui_with_active_debug_session(
    isolated_config, monkeypatch, capsys
):
    import onomedit.gui.app as gui_app
    from onomedit.cli import main

    observed: list[tuple[bool, bool]] = []

    def fake_gui_main(argv=None, *, from_cli=False):
        observed.append((from_cli, debug_log.is_enabled()))
        debug_log.event("gui.test", "fake gui ran")
        return 0

    monkeypatch.setattr(gui_app, "main", fake_gui_main)

    assert main(["--debug"]) == 0
    captured = capsys.readouterr()
    assert observed == [(True, True)]
    assert "Onomedit" in captured.out
    assert "[DEBUG]" not in captured.out
    assert "mode=gui" in captured.err
    assert "fake gui ran" in captured.err
    assert "=== session end: exit_code=0" in captured.err

    content = debug_log.default_debug_log_path().read_text(encoding="utf-8")
    assert "mode=gui" in content
    assert "fake gui ran" in content
    assert "=== session end: exit_code=0" in content
    assert debug_log.is_enabled() is False


def test_cli_bare_debug_cli_only_import_error_logs_and_returns_1(
    isolated_config, monkeypatch, capsys
):
    import builtins

    from onomedit.cli import main

    real_import = builtins.__import__

    def fail_gui_import(name, *args, **kwargs):
        if name == "onomedit.gui.app":
            raise ImportError("No module named 'ttkbootstrap'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fail_gui_import)

    assert main(["--debug"]) == 1
    captured = capsys.readouterr()
    assert "ttkbootstrap" in captured.err
    assert "gui import failed" in captured.err
    assert "=== session end: exit_code=1" in captured.err

    content = debug_log.default_debug_log_path().read_text(encoding="utf-8")
    assert "gui import failed" in content
    assert "=== session end: exit_code=1" in content
    assert debug_log.is_enabled() is False


@pytest.mark.parametrize(
    "language, err_label", [("zh-CN", "错误:"), ("en-US", "error:")]
)
def test_cli_debug_parse_error_exits_2_and_closes_debug_session(
    isolated_config, capsys, language, err_label
):
    from onomedit import i18n
    from onomedit.cli import main

    previous = i18n.get_language()
    try:
        cfg = config_mod.default_config()
        cfg.language = language
        config_mod.save_config(cfg)

        with pytest.raises(SystemExit) as exc:
            main(["--debug", "rename", "--path-type", "bad"])
        assert exc.value.code == 2
    finally:
        i18n.set_language(previous)

    captured = capsys.readouterr()
    assert captured.out == ""
    assert err_label in captured.err
    assert "'bad'" in captured.err
    assert "=== session start:" in captured.err
    assert "=== session end: exit_code=2" in captured.err

    content = debug_log.default_debug_log_path().read_text(encoding="utf-8")
    assert "=== session start:" in content
    assert "=== session end: exit_code=2" in content
    assert debug_log.is_enabled() is False


def test_gui_standalone_debug_is_file_only_and_cleans_up(
    isolated_config, monkeypatch, capsys
):
    import types

    import onomedit.gui.app as gui_app

    events: list[str] = []

    class FakeRoot:
        def mainloop(self):
            events.append(f"mainloop:enabled={debug_log.is_enabled()}")
            debug_log.event("gui.test", "standalone gui mainloop")

    class FakeMainWindow:
        def __init__(self, root):
            events.append(f"init:enabled={debug_log.is_enabled()}")
            self.root = root

    fake_tb = types.ModuleType("ttkbootstrap")
    fake_tb.Window = lambda **_kwargs: FakeRoot()
    monkeypatch.setitem(sys.modules, "ttkbootstrap", fake_tb)
    monkeypatch.setattr(gui_app, "MainWindow", FakeMainWindow)

    rc = gui_app.main(["--debug"])
    assert rc == 0
    assert events == ["init:enabled=True", "mainloop:enabled=True"]
    assert debug_log.is_enabled() is False

    # 独立 GUI 仅写文件，不向 stderr 输出任何内容
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""

    log_path = debug_log.default_debug_log_path()
    assert log_path.exists()
    content = log_path.read_text(encoding="utf-8")
    assert "bin=onomedit-gui mode=gui" in content
    assert "console=False" in content
    assert "standalone gui mainloop" in content
    assert "=== session end: exit_code=0" in content
    for line in content.splitlines():
        assert LINE_RE.match(line), f"unexpected debug.log line: {line!r}"


@pytest.mark.parametrize(
    "language, expected_title, expected_msg",
    [
        ("zh-CN", "参数错误", "仅支持 --debug 参数"),
        ("en-US", "Invalid arguments", "Only --debug is supported"),
    ],
)
def test_gui_standalone_rejects_unknown_arg_with_localized_error(
    isolated_config, monkeypatch, capsys, language, expected_title, expected_msg
):
    import onomedit.gui.app as gui_app
    from onomedit import i18n

    previous = i18n.get_language()
    dialogs: list[tuple[str, str]] = []
    try:
        cfg = config_mod.default_config()
        cfg.language = language
        config_mod.save_config(cfg)
        monkeypatch.setattr(
            gui_app.messagebox,
            "showerror",
            lambda title, message, **_kw: dialogs.append((title, message)),
        )

        rc = gui_app.main(["--unknown"])
        assert rc == 2
    finally:
        i18n.set_language(previous)

    assert len(dialogs) == 1
    assert dialogs[0][0] == expected_title
    assert "--unknown" in dialogs[0][1]
    assert expected_msg in dialogs[0][1]
    assert not debug_log.default_debug_log_path().exists()
    assert debug_log.is_enabled() is False


def test_gui_standalone_unknown_arg_falls_back_to_stderr_when_tk_fails(
    isolated_config, monkeypatch, capsys
):
    import onomedit.gui.app as gui_app
    from onomedit import i18n

    previous = i18n.get_language()
    try:

        def broken_dialog(*_args, **_kwargs):
            raise RuntimeError("no display")

        monkeypatch.setattr(gui_app.messagebox, "showerror", broken_dialog)
        rc = gui_app.main(["--unknown"])
        assert rc == 2
    finally:
        i18n.set_language(previous)

    captured = capsys.readouterr()
    assert "--unknown" in captured.err
    assert not debug_log.default_debug_log_path().exists()


def test_cli_gui_subcommand_debug_reuses_single_session(
    isolated_config, monkeypatch, capsys
):
    import types

    import onomedit.gui.app as gui_app
    from onomedit.cli import main

    class FakeRoot:
        def mainloop(self):
            debug_log.event("gui.test", "inside cli gui")

    class FakeMainWindow:
        def __init__(self, root):
            self.root = root

    fake_tb = types.ModuleType("ttkbootstrap")
    fake_tb.Window = lambda **_kwargs: FakeRoot()
    monkeypatch.setitem(sys.modules, "ttkbootstrap", fake_tb)
    monkeypatch.setattr(gui_app, "MainWindow", FakeMainWindow)

    assert main(["gui", "--debug"]) == 0
    captured = capsys.readouterr()
    assert "inside cli gui" in captured.err
    assert captured.err.count("=== session start:") == 1
    assert captured.err.count("=== session end: exit_code=0") == 1
    content = debug_log.default_debug_log_path().read_text(encoding="utf-8")
    assert content.count("=== session start:") == 1
    assert content.count("=== session end: exit_code=0") == 1


def test_surrogate_characters_do_not_disable_file_sink(tmp_path, capsys):
    log_file = tmp_path / "debug.log"
    with debug_log.debug_session(console_stderr=True, file_path=log_file):
        debug_log.event("surrogate", "path=\udc80/name.txt")
        debug_log.event("surrogate", "after-surrogate-still-logged")

    stderr_text = capsys.readouterr().err
    assert "file sink disabled" not in stderr_text

    content = log_file.read_text(encoding="utf-8")
    assert r"path=\udc80/name.txt" in content
    assert "after-surrogate-still-logged" in content
    assert "=== session end: exit_code=0" in content
    for line in content.splitlines():
        assert LINE_RE.match(line), f"unexpected debug.log line: {line!r}"


def test_cli_config_set_editor_value_named_set_editor_with_debug(
    isolated_config, capsys
):
    from onomedit.cli import main

    assert main(["config", "set", "editor", "set-editor", "--debug"]) == 0
    captured = capsys.readouterr()
    assert "[DEBUG]" not in captured.out
    assert "=== session start:" not in captured.out
    assert "=== session start:" in captured.err
    assert "[DEBUG]" in captured.err
    assert "=== session end: exit_code=0" in captured.err
    assert config_mod.load_config().editor == "set-editor"

    log_path = debug_log.default_debug_log_path()
    assert log_path.exists()
    content = log_path.read_text(encoding="utf-8")
    assert "=== session start:" in content
    assert "config set: key='editor'" in content
    assert "=== session end: exit_code=0" in content
    assert debug_log.is_enabled() is False


def test_cli_repeated_bare_debug_launches_gui(isolated_config, monkeypatch, capsys):
    import onomedit.gui.app as gui_app
    from onomedit.cli import main

    observed: list[tuple[bool, bool]] = []

    def fake_gui_main(argv=None, *, from_cli=False):
        observed.append((from_cli, debug_log.is_enabled()))
        debug_log.event("gui.test", "repeated debug gui")
        return 0

    monkeypatch.setattr(gui_app, "main", fake_gui_main)

    assert main(["--debug", "--debug"]) == 0
    captured = capsys.readouterr()
    assert observed == [(True, True)]
    assert "[DEBUG]" not in captured.out
    assert "mode=gui" in captured.err
    assert "repeated debug gui" in captured.err
    assert "=== session end: exit_code=0" in captured.err

    content = debug_log.default_debug_log_path().read_text(encoding="utf-8")
    assert "mode=gui" in content
    assert "repeated debug gui" in content
    assert "=== session end: exit_code=0" in content
    assert debug_log.is_enabled() is False


def test_cli_leading_debug_help_topic_keeps_stdout_pure(isolated_config, capsys):
    from onomedit.cli import main

    assert main(["--debug", "help", "rename"]) == 0
    captured = capsys.readouterr()
    assert "--dry-run" in captured.out
    assert "[DEBUG]" not in captured.out
    assert "=== session start:" not in captured.out
    assert "=== session end:" not in captured.out

    assert "=== session start:" in captured.err
    assert "help: topic='rename'" in captured.err
    assert "=== session end: exit_code=0" in captured.err

    log_path = debug_log.default_debug_log_path()
    assert log_path.exists()
    content = log_path.read_text(encoding="utf-8")
    assert "help: topic='rename'" in content
    assert "=== session end: exit_code=0" in content
    assert debug_log.is_enabled() is False


def test_gui_standalone_unknown_arg_tk_fails_and_stderr_none_no_crash(
    isolated_config, monkeypatch
):
    import onomedit.gui.app as gui_app
    from onomedit import i18n

    previous = i18n.get_language()
    try:

        def broken_dialog(*_args, **_kwargs):
            raise RuntimeError("no display")

        monkeypatch.setattr(gui_app.messagebox, "showerror", broken_dialog)
        monkeypatch.setattr(sys, "stderr", None)
        rc = gui_app.main(["--unknown"])
        assert rc == 2
    finally:
        i18n.set_language(previous)

    assert not debug_log.default_debug_log_path().exists()
    assert debug_log.is_enabled() is False


@pytest.mark.parametrize(
    "exc_code, expected_exit_code",
    [
        (0, 0),
        (3, 3),
        (None, 0),
        ("fatal", 1),
    ],
)
def test_gui_standalone_debug_preserves_system_exit_code(
    isolated_config, monkeypatch, exc_code, expected_exit_code
):
    import onomedit.gui.app as gui_app

    def exit_gui():
        raise SystemExit(exc_code)

    monkeypatch.setattr(gui_app, "_run_gui_window", exit_gui)

    with pytest.raises(SystemExit) as exc:
        gui_app.main(["--debug"])
    assert exc.value.code == exc_code

    content = debug_log.default_debug_log_path().read_text(encoding="utf-8")
    assert f"=== session end: exit_code={expected_exit_code}" in content
    assert debug_log.is_enabled() is False


def test_poll_save_does_not_spam_tempfile_signature_logs(tmp_path, monkeypatch):
    import time

    from onomedit.core import editor, tempfile_mgr

    temp_file = tmp_path / "edit.txt"
    temp_file.write_text("a.txt\n", encoding="utf-8")
    initial_sig = tempfile_mgr.signature(temp_file)
    changed_sig = (initial_sig[0] + 1.0, initial_sig[1] + 5)

    # First 5 polls see unchanged signature; 6th poll sees changed signature.
    calls = {"count": 0}
    real_signature = tempfile_mgr.signature

    def fake_signature(path):
        # Exercise real tempfile_mgr.signature() to prove it emits no debug log.
        real_signature(path)
        calls["count"] += 1
        return changed_sig if calls["count"] >= 6 else initial_sig

    class FakeProc:
        pid = 4242

        def poll(self):
            return 0

    monkeypatch.setattr(editor, "POLL_INTERVAL", 0.0)
    monkeypatch.setattr(editor, "_focus_editor_window", lambda _pid: None)
    monkeypatch.setattr(editor, "_resolve_command", lambda args: (args[0], False))
    monkeypatch.setattr(editor.subprocess, "Popen", lambda _cmd: FakeProc())
    monkeypatch.setattr(tempfile_mgr, "signature", fake_signature)

    log_file = tmp_path / "debug.log"
    with debug_log.debug_session(console_stderr=False, file_path=log_file):
        editor.launch_and_wait(
            "fake-editor",
            temp_file,
            initial_sig,
            multi_tab=True,
            timeout=5.0,
        )
        # Also verify direct _poll_save call with multiple unchanged ticks.
        calls["count"] = 0
        editor._poll_save(
            temp_file,
            initial_sig,
            time.monotonic() + 5.0,
            lambda _msg: None,
        )

    content = log_file.read_text(encoding="utf-8")
    assert "[tempfile_mgr]" not in content
    assert "signature path=" not in content
    assert "launch_and_wait started pid=4242" in content
    assert f"sig={initial_sig}" in content
    assert content.count("poll_save hit") == 2
    assert "polls=6" in content
