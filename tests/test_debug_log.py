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
from onomedit.core.pipeline import RenamePipeline, Renamer, restore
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


def test_unwritable_and_symlink_target_degrade_gracefully(tmp_path, monkeypatch, capsys):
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

        pipeline = RenamePipeline(cfg, temp_dir=tmp_path, clipboard_text="SECRET_CLIPBOARD_DO_NOT_LOG")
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
        moves = build_absolute_moves(items, [(str(src), str(dst))], config_mod.log_dir())
        from onomedit.core.pipeline import RenameResult

        res = AbsoluteRenamer(logger, RenameResult()).run(moves)
        assert len(res.success) == 1

    text = log_file.read_text(encoding="utf-8")
    assert "[absolute_rename]" in text
    assert "build_absolute_moves ok" in text
    assert "AbsoluteRenamer.run done" in text
