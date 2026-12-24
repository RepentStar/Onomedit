"""编辑器等待策略：单实例/启动器型/多标签/超时/命令解析。"""

import os
import shlex
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import fake_editor_cmd

from onomedit.core import editor, tempfile_mgr
from onomedit.core.editor import EditorTimeoutError
from onomedit.i18n import get_language, set_language


def _write(tmp_path, name="names.txt", content="line1\n"):
    p = tmp_path / name
    p.write_text(content, encoding="utf-8", newline="\n")
    return p


def test_split_command_plain():
    assert editor.split_command("notepad") == ["notepad"]
    assert editor.split_command("code -w") == ["code", "-w"]


def test_split_command_empty_raises():
    with pytest.raises(editor.EditorError):
        editor.split_command("   ")


@pytest.mark.parametrize(
    "executable",
    [
        "nvim",
        "nvim.exe",
        "Nvim.EXE",
        os.path.join("editors", "nvim"),
        os.path.join("editors", "VIM.EXE"),
        os.path.join("usr", "bin", "vim"),
    ],
)
def test_vim_and_neovim_are_foreground_process_editors(executable):
    assert editor._is_foreground_process_editor(executable)


@pytest.mark.parametrize("executable", ["nano", "emacsclient", "code.exe"])
def test_other_editors_are_not_foreground_process_editors(executable):
    assert not editor._is_foreground_process_editor(executable)


def _foreground_editor_cmd(tmp_path, *args):
    wrapper = tmp_path / ("Nvim.CMD" if os.name == "nt" else "Nvim")
    fakeditor = Path(__file__).with_name("fakeditor.py")
    if os.name == "nt":
        wrapper.write_text(
            f'@echo off\r\n"{sys.executable}" "{fakeditor}" %*\r\n',
            encoding="utf-8",
        )
    else:
        wrapper.write_text(
            f"#!/bin/sh\nexec {shlex.quote(sys.executable)} "
            f"{shlex.quote(str(fakeditor))} \"$@\"\n",
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
    return " ".join([shlex.quote(str(wrapper)), *map(shlex.quote, args)])


@pytest.mark.parametrize("multi_tab", [False, True])
def test_neovim_quick_exit_without_changes_returns_on_process_exit(
    tmp_path, multi_tab
):
    p = _write(tmp_path)
    sig = tempfile_mgr.signature(p)

    editor.launch_and_wait(
        _foreground_editor_cmd(tmp_path, "exit"),
        p,
        sig,
        multi_tab=multi_tab,
        timeout=1.5,
    )

    assert p.read_text(encoding="utf-8") == "line1\n"


def test_neovim_quick_exit_after_change_preserves_edited_plan(tmp_path):
    p = _write(tmp_path)
    sig = tempfile_mgr.signature(p)

    editor.launch_and_wait(
        _foreground_editor_cmd(tmp_path, "set", "1", "edited"),
        p,
        sig,
        timeout=1.5,
    )

    assert p.read_text(encoding="utf-8") == "edited\n"


def test_editor_not_found(tmp_path):
    p = _write(tmp_path)
    sig = tempfile_mgr.signature(p)
    with pytest.raises(editor.EditorError):
        editor.launch_and_wait("definitely_not_a_real_editor_xyz", p, sig, timeout=0.5)


@pytest.mark.parametrize(
    "language, expected",
    [
        (
            "zh-CN",
            "找不到可执行文件: C:\\工具\\missing-editor.exe，请检查 PATH 或配置编辑器完整路径",
        ),
        (
            "en-US",
            "Executable not found: C:\\工具\\missing-editor.exe; check PATH or configure the full editor path",
        ),
    ],
)
def test_windows_missing_editor_message_localizes_and_preserves_executable(
    monkeypatch, language, expected
):
    previous = get_language()
    set_language(language)
    monkeypatch.setattr(editor, "_is_windows", lambda: True)
    monkeypatch.setattr(editor.shutil, "which", lambda _name: None)
    try:
        with pytest.raises(editor.EditorError) as exc:
            editor._resolve_command([r"C:\工具\missing-editor.exe"])
    finally:
        set_language(previous)

    assert str(exc.value) == expected


@pytest.mark.skipif(os.name != "nt", reason="Windows 专属：.cmd 批处理启动")
def test_batch_file_editor_launches(tmp_path):
    """Windows：code 等 .cmd 批处理须经 cmd /c 启动（WinError 2 回归）。

    直接 CreateProcess 无法执行 .cmd/.bat（[WinError 2] 系统找不到指定的文件），
    但用户在终端手动执行没问题——必须回退 shell 启动。
    """
    p = _write(tmp_path)
    sig = tempfile_mgr.signature(p)
    batch = tmp_path / "fake_code.cmd"
    batch.write_text(
        "@echo off\r\necho saved>> %1\r\n",
        encoding="utf-8",
    )
    editor.launch_and_wait(str(batch), p, sig, timeout=5)
    assert tempfile_mgr.changed(sig, tempfile_mgr.signature(p))


def test_quoted_editor_argument_is_passed_without_quotes(tmp_path):
    p = _write(tmp_path)
    sig = tempfile_mgr.signature(p)

    editor.launch_and_wait(
        fake_editor_cmd("set", "1", "renamed value"), p, sig, timeout=5
    )

    assert p.read_text(encoding="utf-8") == "renamed value\n"


@pytest.mark.skipif(os.name != "nt", reason="Windows 专属：带空格的编辑器路径")
def test_quoted_batch_editor_path_with_spaces_launches(tmp_path):
    p = _write(tmp_path)
    sig = tempfile_mgr.signature(p)
    tools_dir = tmp_path / "editor tools"
    tools_dir.mkdir()
    batch = tools_dir / "fake editor.cmd"
    batch.write_text(
        "@echo off\r\necho saved>> %1\r\n",
        encoding="utf-8",
    )

    editor.launch_and_wait(f'"{batch}"', p, sig, timeout=5)

    assert tempfile_mgr.changed(sig, tempfile_mgr.signature(p))


def test_save_editor_exits_after_modify(tmp_path):
    """单实例型：编辑器修改文件后退出 → 正常继续。"""
    p = _write(tmp_path)
    sig = tempfile_mgr.signature(p)
    cmd = fake_editor_cmd("save")
    editor.launch_and_wait(cmd, p, sig, timeout=5)
    assert tempfile_mgr.changed(sig, tempfile_mgr.signature(p))


def test_launcher_type_triggers_poll_and_save(tmp_path):
    """启动器型：立即退出且文件未改 → 轮询等待保存。"""
    p = _write(tmp_path)
    sig = tempfile_mgr.signature(p)

    def modify_later():
        import time

        time.sleep(0.4)
        with open(p, "a", encoding="utf-8") as f:
            f.write("saved")

    threading.Thread(target=modify_later, daemon=True).start()
    cmd = fake_editor_cmd("launcher")
    editor.launch_and_wait(cmd, p, sig, timeout=5)
    assert tempfile_mgr.changed(sig, tempfile_mgr.signature(p))  # 轮询捕获保存


def test_launcher_type_timeout_aborts(tmp_path):
    """启动器型超时：轮询等待超时后中止。"""
    p = _write(tmp_path)
    sig = tempfile_mgr.signature(p)
    cmd = fake_editor_cmd("launcher")  # 退出且不改文件
    statuses = []
    with pytest.raises(EditorTimeoutError) as exc_info:
        editor.launch_and_wait(cmd, p, sig, timeout=0.8, on_status=statuses.append)
    assert not tempfile_mgr.changed(sig, tempfile_mgr.signature(p))
    assert any("启动器" in s for s in statuses)
    assert any("等待保存超时" in s and "已中止" in s for s in statuses)
    assert "等待保存超时" in str(exc_info.value)
    assert "已中止" in str(exc_info.value)


def test_running_editor_timeout_aborts(tmp_path):
    """编辑器进程持续存活：达到总等待超时后中止。"""
    p = _write(tmp_path)
    sig = tempfile_mgr.signature(p)
    statuses = []
    cmd = fake_editor_cmd("sleep", "0.5")

    with pytest.raises(EditorTimeoutError) as exc_info:
        editor.launch_and_wait(cmd, p, sig, timeout=0.15, on_status=statuses.append)

    assert not tempfile_mgr.changed(sig, tempfile_mgr.signature(p))
    assert any("等待编辑器超时" in status for status in statuses)
    assert "已中止" in str(exc_info.value)


def test_multi_tab_polls_save(tmp_path):
    """多标签型：不依赖进程退出，直接轮询等待保存。"""
    p = _write(tmp_path)
    sig = tempfile_mgr.signature(p)
    cmd = fake_editor_cmd("delay", "0.3")  # 0.3s 后保存
    editor.launch_and_wait(cmd, p, sig, multi_tab=True, timeout=5)
    assert tempfile_mgr.changed(sig, tempfile_mgr.signature(p))


def test_multi_tab_timeout_aborts(tmp_path):
    p = _write(tmp_path)
    sig = tempfile_mgr.signature(p)
    statuses = []
    cmd = fake_editor_cmd("launcher")
    with pytest.raises(EditorTimeoutError) as exc_info:
        editor.launch_and_wait(
            cmd, p, sig, multi_tab=True, timeout=0.5, on_status=statuses.append
        )
    assert not tempfile_mgr.changed(sig, tempfile_mgr.signature(p))
    assert any("等待保存超时" in status for status in statuses)
    assert "已中止" in str(exc_info.value)


def test_status_callback_receives_messages(tmp_path):
    p = _write(tmp_path)
    sig = tempfile_mgr.signature(p)
    messages = []
    cmd = fake_editor_cmd("save")
    editor.launch_and_wait(
        cmd, p, sig, multi_tab=True, timeout=5, on_status=messages.append
    )
    assert tempfile_mgr.changed(sig, tempfile_mgr.signature(p))
    assert any("多标签模式" in message for message in messages)


def test_launcher_shares_original_deadline(tmp_path):
    """T-03: process wait must not grant a fresh save timeout."""
    p = _write(tmp_path)
    start = time.monotonic()
    with pytest.raises(EditorTimeoutError):
        editor.launch_and_wait(
            fake_editor_cmd("sleep", "0.45"), p, tempfile_mgr.signature(p), timeout=0.7
        )
    elapsed = time.monotonic() - start
    print(f"launcher total wait: {elapsed:.3f}s (T=0.7s)")
    assert elapsed < 1.05


@pytest.mark.parametrize("observation", ["process", "signature", "process_signature"])
@pytest.mark.parametrize("when", ["before", "during"])
@pytest.mark.parametrize("overrun", [0.0, 0.001])
def test_completion_at_deadline_aborts(
    tmp_path, monkeypatch, observation, when, overrun
):
    """T-05,T-06: completion observation before/after the boundary is checked."""
    p = _write(tmp_path)
    sig = tempfile_mgr.signature(p)
    clock = SimpleNamespace(now=0.0)

    def completed():
        if when == "during" and observation == "process":
            clock.now = 1.0 + overrun
        return 0

    def saved(_path):
        if when == "during":
            clock.now = 1.0 + overrun
        return (sig[0], sig[1] + 1)

    def spawn(*_args, **_kwargs):
        if when == "before":
            clock.now = 1.0 + overrun
        return SimpleNamespace(pid=0, poll=completed)

    monkeypatch.setattr(editor.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(editor, "_focus_editor_window", lambda _pid: None)
    monkeypatch.setattr(editor.subprocess, "Popen", spawn)
    monkeypatch.setattr(editor.tempfile_mgr, "signature", saved)
    with pytest.raises(EditorTimeoutError):
        editor.launch_and_wait(
            fake_editor_cmd("exit"),
            p,
            sig,
            multi_tab=observation == "signature",
            timeout=1,
        )


@pytest.mark.parametrize("is_windows", [True, False])
@pytest.mark.parametrize("bad_cmd", ['"unclosed', "'unclosed", 'code "arg'])
def test_split_command_unclosed_quote_raises_editor_error(
    monkeypatch, is_windows, bad_cmd
):
    monkeypatch.setattr(editor, "_is_windows", lambda: is_windows)
    with pytest.raises(editor.EditorError):
        editor.split_command(bad_cmd)


def test_split_command_windows_handles_apostrophes_and_embedded_quotes(monkeypatch):
    monkeypatch.setattr(editor, "_is_windows", lambda: True)
    assert editor.split_command(r"C:\Users\O'Brien\editor.exe -w") == [
        r"C:\Users\O'Brien\editor.exe",
        "-w",
    ]
    assert editor.split_command(
        r'''"C:\Users\O'Brien\editor.exe" --title="hello world"'''
    ) == [
        r"C:\Users\O'Brien\editor.exe",
        "--title=hello world",
    ]
    assert editor.split_command(r'code "say \"hi\""') == ["code", 'say "hi"']
    assert editor.split_command(r"'C:\Program Files\Nvim.CMD' 'exit'") == [
        r"C:\Program Files\Nvim.CMD",
        "exit",
    ]


def test_windows_batch_quoting_rejects_control_characters():
    for bad in ("a\nb", "a\rb", "a\0b"):
        with pytest.raises(editor.EditorError):
            editor._quote_windows_batch_arg(bad)


@pytest.mark.skipif(os.name != "nt", reason="Windows 专属：.cmd 安全参数传递与防注入")
def test_windows_batch_editor_blocks_metacharacter_injection_and_handles_spaces(
    tmp_path,
):
    tools_dir = tmp_path / "editor & tools"
    tools_dir.mkdir()
    batch = tools_dir / "fake editor.cmd"
    batch.write_text("@echo off\r\necho saved>> %1\r\n", encoding="utf-8")

    marker = tmp_path / "pwned"
    safe_amp_dir = tmp_path / "dir & sub&part"
    safe_amp_dir.mkdir()
    p = _write(safe_amp_dir, "names & 1.txt")
    sig = tempfile_mgr.signature(p)

    editor.launch_and_wait(f'"{batch}"', p, sig, timeout=5)
    assert tempfile_mgr.changed(sig, tempfile_mgr.signature(p))
    assert not marker.exists()

    fakeditor = Path(__file__).with_name("fakeditor.py")
    wrapper = tools_dir / "wrap editor.cmd"
    wrapper.write_text(
        f'@echo off\r\n"{sys.executable}" "{fakeditor}" %*\r\n',
        encoding="utf-8",
    )
    injected_value = f"ok&echo pwned>{marker}"
    p2 = _write(safe_amp_dir, "names2.txt")
    sig2 = tempfile_mgr.signature(p2)
    editor.launch_and_wait(
        f'"{wrapper}" set 1 "{injected_value}"', p2, sig2, timeout=5
    )
    assert p2.read_text(encoding="utf-8") == injected_value + "\n"
    assert not marker.exists()


def test_windows_bare_name_resolution_ignores_cwd_shadowing(tmp_path, monkeypatch):
    cwd_dir = tmp_path / "cwd"
    path_dir = tmp_path / "bin"
    cwd_dir.mkdir()
    path_dir.mkdir()
    shadow = cwd_dir / "myedit.cmd"
    real = path_dir / "myedit.cmd"
    shadow.write_text("@echo off\r\n", encoding="utf-8")
    real.write_text("@echo off\r\n", encoding="utf-8")

    monkeypatch.chdir(cwd_dir)
    monkeypatch.setattr(editor, "_is_windows", lambda: True)
    monkeypatch.setenv("PATH", str(path_dir))
    monkeypatch.setenv("PATHEXT", ".com;.exe;.bat;.cmd")

    resolved, via_shell = editor._resolve_command(["myedit"])
    assert Path(resolved) == real
    assert via_shell is True

    only_cwd = cwd_dir / "onlycwd.cmd"
    only_cwd.write_text("@echo off\r\n", encoding="utf-8")
    with pytest.raises(editor.EditorError):
        editor._resolve_command(["onlycwd"])


def test_poll_save_retries_transient_oserror_during_atomic_save(tmp_path, monkeypatch):
    p = _write(tmp_path)
    sig = tempfile_mgr.signature(p)
    calls = {"n": 0}

    def flaky_signature(_path):
        calls["n"] += 1
        if calls["n"] == 1:
            raise FileNotFoundError("atomic rename gap")
        if calls["n"] == 2:
            raise PermissionError("brief editor lock")
        return (sig[0] + 1.0, sig[1] + 5)

    monkeypatch.setattr(editor.tempfile_mgr, "signature", flaky_signature)
    monkeypatch.setattr(editor.time, "sleep", lambda _s: None)
    editor._poll_save(p, sig, time.monotonic() + 5.0, lambda _m: None)
    assert calls["n"] == 3


@pytest.mark.parametrize("wait_flag", ["-w", "--wait", "-W"])
def test_explicit_wait_flag_returns_on_quick_exit_without_polling(
    tmp_path, monkeypatch, wait_flag
):
    p = _write(tmp_path)
    sig = tempfile_mgr.signature(p)
    statuses = []
    polled = []

    def fake_popen(cmd, **_kwargs):
        return SimpleNamespace(pid=0, poll=lambda: 0)

    monkeypatch.setattr(editor, "_resolve_command", lambda args: (args[0], False))
    monkeypatch.setattr(editor, "_focus_editor_window", lambda _pid: None)
    monkeypatch.setattr(editor.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        editor, "_poll_save", lambda *a, **kw: polled.append((a, kw))
    )

    editor.launch_and_wait(
        f"code {wait_flag}",
        p,
        sig,
        multi_tab=False,
        timeout=1.0,
        on_status=statuses.append,
    )
    assert polled == []
    assert statuses == []

    editor.launch_and_wait(
        f"code {wait_flag}",
        p,
        sig,
        multi_tab=True,
        timeout=1.0,
        on_status=statuses.append,
    )
    assert len(polled) == 1
