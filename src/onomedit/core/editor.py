"""编辑器等待策略（多次踩坑，语义必须保留）。

- 单实例型（记事本等）：进程退出即编辑结束。
- 启动器/多实例型（VSCode、已运行的 Notepad++ 等）：启动器把文件交给已有实例后立即退出，
  进程退出不代表编辑结束，须轮询等待文件被保存。
- 终端型（vim/nvim）：始终等待其前台进程退出。

默认等进程退出；未知编辑器快速退出且文件未改 → 判定为启动器型，改为轮询等待保存。
显式"多标签"配置时不依赖进程退出，直接轮询等待保存（vim/nvim 除外）。"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import threading
import time

from onomedit.core import debug_log, tempfile_mgr
from onomedit.i18n import tr

# 快速退出经验阈值（秒）：更短且文件未改 → 判定启动器型
QUICK_EXIT_SECONDS = 2.0
# 轮询间隔（秒）
POLL_INTERVAL = 0.3
# 进程退出轮询间隔（秒）
PROCESS_POLL_INTERVAL = 0.05
# 等待编辑器主窗口出现并聚焦的最长时间（秒）
FOCUS_TIMEOUT = 5.0
# 显式要求等待编辑器进程退出的常见参数
_WAIT_FLAGS = frozenset({"-w", "--wait", "-W"})
# Windows cmd.exe 需要保护的元字符集合
_CMD_METACHARS = frozenset(" \t&|<>^()%!;,=\"'")


class EditorError(RuntimeError):
    """编辑器命令无法启动或等待编辑器失败。"""


class EditorTimeoutError(EditorError):
    """等待编辑器或文件保存超时。"""


def _split_windows_command(cmd: str) -> list[str]:
    """按 Windows 习惯拆分编辑器命令：保留反斜杠路径与词中撇号，支持双引号与首字符单引号。"""
    args: list[str] = []
    current: list[str] = []
    quote: str | None = None
    token_started = False
    i = 0
    length = len(cmd)

    while i < length:
        ch = cmd[i]
        if quote == '"':
            if ch == "\\":
                backslashes = 0
                while i < length and cmd[i] == "\\":
                    backslashes += 1
                    i += 1
                if i < length and cmd[i] == '"':
                    current.append("\\" * (backslashes // 2))
                    if backslashes % 2 == 1:
                        current.append('"')
                    else:
                        quote = None
                    i += 1
                else:
                    current.append("\\" * backslashes)
                continue
            if ch == '"':
                quote = None
            else:
                current.append(ch)
            i += 1
            continue

        if quote == "'":
            if ch == "'":
                quote = None
            else:
                current.append(ch)
            i += 1
            continue

        if ch.isspace():
            if token_started:
                args.append("".join(current))
                current = []
                token_started = False
        elif ch == '"':
            quote = '"'
            token_started = True
        elif ch == "'" and not token_started:
            quote = "'"
            token_started = True
        else:
            current.append(ch)
            token_started = True
        i += 1

    if quote is not None:
        raise EditorError(tr("编辑器命令中的引号未闭合"))
    if token_started:
        args.append("".join(current))
    return args


def _is_windows() -> bool:
    return os.name == "nt"


def split_command(cmd: str) -> list[str]:
    """解析编辑器命令字符串为参数列表（支持带引号的路径）。"""
    if not cmd.strip():
        raise EditorError(
            tr("编辑器命令为空，请先配置（config set-editor / config set editor）")
        )
    if _is_windows():
        args = _split_windows_command(cmd)
    else:
        try:
            args = shlex.split(cmd)
        except ValueError as exc:
            raise EditorError(tr("编辑器命令中的引号未闭合")) from exc
    if not args or not args[0].strip():
        raise EditorError(
            tr("编辑器命令为空，请先配置（config set-editor / config set editor）")
        )
    return args


def _has_windows_path_component(command: str) -> bool:
    return (
        "\\" in command
        or "/" in command
        or (len(command) >= 2 and command[1] == ":")
    )


def _which_windows_path_only(command: str) -> str | None:
    """在 PATH 中查找裸命令名，避免 Windows 上当前工作目录文件劫持 PATH。"""
    path_env = os.environ.get("PATH", "")
    if not path_env:
        return None
    pathext_env = os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD"
    pathext = [ext for ext in pathext_env.split(";") if ext]
    if any(command.lower().endswith(ext.lower()) for ext in pathext):
        candidates = [command]
    else:
        candidates = [command + ext for ext in pathext]
    seen: set[str] = set()
    for raw_dir in path_env.split(os.pathsep):
        directory = raw_dir.strip().strip('"')
        if not directory or directory in (".", os.curdir):
            continue
        norm_dir = os.path.normcase(directory)
        if norm_dir in seen:
            continue
        seen.add(norm_dir)
        for filename in candidates:
            full = os.path.join(directory, filename)
            if os.path.isfile(full):
                return full
    return None


def _resolve_command(args: list[str]) -> tuple[str, bool]:
    """解析命令第一个 token，返回 (实际命令, 是否需经 cmd.exe 批处理执行)。

    Windows 上 ``code`` 等命令实际是 ``.cmd``/``.bat`` 批处理脚本，
    CreateProcess 无法直接执行（报 WinError 2，但用户在终端手动执行没问题），
    须经 ``cmd.exe /V:OFF /D /S /C`` 安全启动。找不到可执行文件时抛 EditorError。
    """
    first = args[0]
    if not _is_windows():
        return first, False
    if _has_windows_path_component(first):
        exe = shutil.which(first)
    else:
        exe = _which_windows_path_only(first)
    if exe is None:
        raise EditorError(
            tr(
                "找不到可执行文件: {executable}，请检查 PATH 或配置编辑器完整路径",
                executable=first,
            )
        )
    return exe, exe.lower().endswith((".cmd", ".bat"))


def _quote_windows_batch_arg(arg: str) -> str:
    """将单个参数安全编码为 cmd.exe /V:OFF /D /S /C 内部片段，防止元字符注入。"""
    if any(ch in arg for ch in ("\r", "\n", "\0")):
        raise EditorError(tr("编辑器命令包含非法控制字符"))
    if not arg:
        return '""'
    if not any(ch in _CMD_METACHARS for ch in arg):
        return arg
    quoted_parts: list[str] = []
    for part in arg.split("%"):
        if not part:
            quoted_parts.append("")
            continue
        buf = ['"']
        backslashes = 0
        for ch in part:
            if ch == "\\":
                backslashes += 1
            elif ch == '"':
                buf.append("\\" * (backslashes * 2))
                buf.append('""')
                backslashes = 0
            else:
                if backslashes:
                    buf.append("\\" * backslashes)
                    backslashes = 0
                buf.append(ch)
        if backslashes:
            buf.append("\\" * (backslashes * 2))
        buf.append('"')
        quoted_parts.append("".join(buf))
    return "^%".join(quoted_parts)


def _build_windows_batch_cmdline(cmd_args: list[str]) -> str:
    """构造无需 shell=True 的 cmd.exe 批处理命令行。"""
    cmd_exe = os.environ.get("COMSPEC") or "cmd.exe"
    cmd_exe_part = _quote_windows_batch_arg(cmd_exe)
    inner = " ".join(_quote_windows_batch_arg(arg) for arg in cmd_args)
    return f'{cmd_exe_part} /V:OFF /D /S /C "{inner}"'


def _is_foreground_process_editor(executable: str) -> bool:
    """Whether the resolved executable is Vim/Neovim, which owns the foreground session."""
    name = os.path.splitext(os.path.basename(executable))[0].lower()
    return name in {"vim", "nvim"}


def _has_wait_flag(args: list[str]) -> bool:
    """Whether editor arguments explicitly request waiting for process exit."""
    return any(arg in _WAIT_FLAGS for arg in args[1:])


def launch_and_wait(
    editor_cmd: str,
    temp_path,
    sig: tuple[float, int],
    *,
    multi_tab: bool = False,
    timeout: float = 120.0,
    on_status=None,
) -> None:
    """启动外部编辑器并等待编辑完成（等待策略核心）。

    :param editor_cmd: 编辑器命令（可带参数）
    :param temp_path: 临时文件路径
    :param sig: 启动前记录的临时文件签名
    :param multi_tab: 显式"多标签"配置
    :param timeout: 总等待超时（秒）
    :param on_status: 状态提示回调
    """
    args = split_command(editor_cmd)
    exe, via_shell = _resolve_command(args)
    # 临时文件路径作为编辑器命令的最后一个参数（编辑器打开它）
    cmd_args = [exe, *args[1:], os.fspath(temp_path)]
    spawn_cmd = _build_windows_batch_cmdline(cmd_args) if via_shell else cmd_args
    foreground_process_editor = _is_foreground_process_editor(exe)
    explicit_wait = _has_wait_flag(args)
    if foreground_process_editor:
        strategy = "foreground"
    elif multi_tab:
        strategy = "multi_tab"
    elif explicit_wait:
        strategy = "explicit_wait"
    else:
        strategy = "process_wait"
    start = time.monotonic()
    deadline = start + timeout
    try:
        proc = subprocess.Popen(spawn_cmd)
    except OSError as e:
        if debug_log.is_enabled():
            debug_log.warn(
                "editor",
                f"launch_and_wait spawn_failed exe={exe!r} via_shell={via_shell} "
                f"strategy={strategy} error={e}",
            )
        raise EditorError(
            tr("无法启动编辑器 {command}: {error}", command=repr(editor_cmd), error=e)
        ) from e

    if debug_log.is_enabled():
        debug_log.event(
            "editor",
            f"launch_and_wait started pid={proc.pid} exe={exe!r} via_shell={via_shell} "
            f"strategy={strategy} timeout={timeout:g} temp={temp_path} sig={sig}",
        )

    # 后台线程把焦点转到编辑器主窗口（GUI 点击「开始」后的体验）
    threading.Thread(target=_focus_editor_window, args=(proc.pid,), daemon=True).start()

    status = on_status or (lambda msg: None)
    message = tr("等待编辑器超时（{timeout}s），已中止", timeout=f"{timeout:g}")

    if not foreground_process_editor and multi_tab:
        # 多标签型：不依赖进程退出，直接轮询等保存
        status(tr("编辑器已启动（多标签模式），等待文件保存…"))
        _poll_save(temp_path, sig, deadline, status, start=start)
        return

    while True:
        _check_deadline(deadline, status, message, start=start)
        exit_code = proc.poll()
        completed = exit_code is not None
        _check_deadline(deadline, status, message, start=start)
        if completed:
            elapsed = time.monotonic() - start
            _check_deadline(deadline, status, message, start=start)
            try:
                current_sig = tempfile_mgr.signature(temp_path)
            except OSError:
                if (
                    not foreground_process_editor
                    and not explicit_wait
                    and elapsed < QUICK_EXIT_SECONDS
                ):
                    changed = False
                else:
                    raise
            else:
                changed = tempfile_mgr.changed(sig, current_sig)
            _check_deadline(deadline, status, message, start=start)
            if (
                not foreground_process_editor
                and not explicit_wait
                and elapsed < QUICK_EXIT_SECONDS
                and not changed
            ):
                # 快速退出且文件未修改 → 启动器型：轮询等待用户保存
                if debug_log.is_enabled():
                    debug_log.event(
                        "editor",
                        f"launch_and_wait quick_exit_fallback pid={proc.pid} "
                        f"exit_code={exit_code} elapsed_ms={max(0, int(elapsed * 1000))}",
                    )
                status(tr("检测到启动器型编辑器，等待文件保存（超时后中止）…"))
                _poll_save(temp_path, sig, deadline, status, start=start)
                return
            if debug_log.is_enabled():
                debug_log.event(
                    "editor",
                    f"launch_and_wait completed pid={proc.pid} strategy={strategy} "
                    f"exit_code={exit_code} changed={changed} "
                    f"elapsed_ms={max(0, int(elapsed * 1000))}",
                )
            return  # 文件已保存或进程存活较久后退出 → 正常继续
        time.sleep(min(PROCESS_POLL_INTERVAL, max(0, deadline - time.monotonic())))


def _check_deadline(
    deadline: float, status, message: str, *, start: float | None = None
) -> None:
    now = time.monotonic()
    if now >= deadline:
        if debug_log.is_enabled():
            elapsed = max(0, int((now - start) * 1000)) if start is not None else -1
            debug_log.warn(
                "editor", f"wait_timeout elapsed_ms={elapsed} message={message}"
            )
        status(message)
        raise EditorTimeoutError(message)


def _poll_save(
    temp_path, sig, deadline: float, status, *, start: float | None = None
) -> None:
    """轮询等待临时文件被修改（用户保存）；超时后中止。"""
    message = tr("等待保存超时，已中止")
    poll_start = time.monotonic() if start is None else start
    polls = 0
    while True:
        _check_deadline(deadline, status, message, start=poll_start)
        polls += 1
        try:
            current_sig = tempfile_mgr.signature(temp_path)
        except OSError:
            _check_deadline(deadline, status, message, start=poll_start)
            time.sleep(min(POLL_INTERVAL, max(0, deadline - time.monotonic())))
            continue
        changed = tempfile_mgr.changed(sig, current_sig)
        _check_deadline(deadline, status, message, start=poll_start)
        if changed:
            if debug_log.is_enabled():
                elapsed = max(0, int((time.monotonic() - poll_start) * 1000))
                debug_log.event(
                    "editor",
                    f"poll_save hit temp={temp_path} polls={polls} "
                    f"sig={sig}->{current_sig} elapsed_ms={elapsed}",
                )
            return
        time.sleep(min(POLL_INTERVAL, max(0, deadline - time.monotonic())))


def _focus_editor_window(pid: int) -> None:
    """后台线程：等待编辑器主窗口出现并把前台焦点转给它（Windows）。

    非 Windows 或无可见窗口（如无 GUI 的假编辑器）时静默跳过，绝不阻塞主流程。
    """
    if os.name != "nt":
        return
    import ctypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    void_p = ctypes.c_void_p
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, void_p, void_p)
    user32.EnumWindows.argtypes = [WNDENUMPROC, void_p]
    user32.EnumWindows.restype = ctypes.c_bool
    user32.GetWindowThreadProcessId.argtypes = [void_p, ctypes.POINTER(ctypes.c_uint)]
    user32.GetWindowThreadProcessId.restype = ctypes.c_uint
    user32.IsWindowVisible.argtypes = [void_p]
    user32.IsWindowVisible.restype = ctypes.c_bool
    user32.SetForegroundWindow.argtypes = [void_p]
    user32.SetForegroundWindow.restype = ctypes.c_bool
    user32.BringWindowToTop.argtypes = [void_p]
    user32.BringWindowToTop.restype = ctypes.c_bool

    found: list[int] = []

    @WNDENUMPROC
    def _enum(hwnd, _lparam) -> bool:
        process_id = ctypes.c_uint()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(process_id))
        if process_id.value == pid and user32.IsWindowVisible(hwnd):
            found.append(hwnd)
        return True

    deadline = time.monotonic() + FOCUS_TIMEOUT
    while time.monotonic() < deadline and not found:
        try:
            user32.EnumWindows(_enum, None)
        except Exception as exc:  # noqa: BLE001 - 聚焦是尽力而为
            if debug_log.is_enabled():
                debug_log.warn(
                    "editor", f"focus_window pid={pid} status=enum_error error={exc}"
                )
            return
        if not found:
            time.sleep(0.3)
    if found:
        try:
            fg_ok = bool(user32.SetForegroundWindow(found[0]))
            top_ok = bool(user32.BringWindowToTop(found[0]))
            if debug_log.is_enabled():
                debug_log.event(
                    "editor",
                    f"focus_window pid={pid} status=focused hwnd={found[0]} "
                    f"set_foreground={fg_ok} bring_to_top={top_ok}",
                )
        except Exception as exc:  # noqa: BLE001 - 聚焦失败不影响流程
            if debug_log.is_enabled():
                debug_log.warn(
                    "editor",
                    f"focus_window pid={pid} status=focus_error hwnd={found[0]} error={exc}",
                )
    elif debug_log.is_enabled():
        debug_log.event("editor", f"focus_window pid={pid} status=no_visible_window")
