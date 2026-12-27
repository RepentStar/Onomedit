"""调试日志基础设施：纯标准库、零额外依赖、实时追加写入、关闭时零开销。

启用前仅做模块级布尔快速判断，不创建文件、不格式化字符串；
启用后以单行格式实时写入并 flush（支持 stderr 与 debug.log 双路输出），
文件打开/写入异常均优雅降级，绝不中断主业务流程。
"""

from __future__ import annotations

import errno
import os
import platform
import stat
import sys
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TextIO

_lock = threading.Lock()
_enabled: bool = False
_console_stderr: bool = False
_file: TextIO | None = None
_file_path: Path | None = None
_file_error_reported: bool = False
_session_start: float = 0.0


@dataclass
class SessionHandle:
    """``debug_session`` 上下文管理器返回的会话句柄。"""

    file_init_error: str | None = None
    exit_code: int = 0


def is_enabled() -> bool:
    """当前调试日志是否处于启用状态（快速路径）。"""
    return _enabled


def elapsed_ms(start: float) -> int:
    """计算自 ``start``（``time.monotonic()``）以来的非负毫秒耗时。"""
    return max(0, int((time.monotonic() - start) * 1000))


def default_debug_log_path() -> Path:
    """默认调试日志文件路径：``<config_dir>/debug.log``。"""
    from onomedit.core import config as config_mod

    return config_mod.config_dir() / "debug.log"


def _is_reparse_or_link(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_reparse_tag", 0))


def _check_debug_dir(directory: Path) -> None:
    try:
        st = os.lstat(directory)
    except FileNotFoundError:
        directory.mkdir(parents=True, exist_ok=True)
        st = os.lstat(directory)
    if not stat.S_ISDIR(st.st_mode) or _is_reparse_or_link(st):
        code = getattr(errno, "ELOOP", errno.EINVAL)
        raise OSError(
            code,
            "debug log directory must be an ordinary directory, not a symlink or reparse point",
            str(directory),
        )


def _check_debug_file_path(path: Path) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if _is_reparse_or_link(st) or not stat.S_ISREG(st.st_mode):
        code = getattr(errno, "ELOOP", errno.EINVAL)
        raise OSError(
            code,
            "debug log must be an ordinary regular file",
            str(path),
        )


def _open_debug_file(path: Path) -> TextIO:
    """拒绝符号链接/重解析点并以实时 UTF-8 追加模式打开日志文件。

    Windows 下 ``os.open`` 使用共享读写模式，允许 ``Get-Content -Wait`` 实时查看。
    """
    _check_debug_dir(path.parent)
    _check_debug_file_path(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    flags |= getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or _is_reparse_or_link(st):
            raise OSError(
                errno.EINVAL,
                "debug log must be an ordinary regular file",
                str(path),
            )
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, "a", encoding="utf-8", errors="backslashreplace", newline="\n")


def _sanitize_single_line(text: str) -> str:
    return text.replace("\r", "\\r").replace("\n", "\\n")


def _thread_name() -> str:
    name = threading.current_thread().name
    return "main" if name == "MainThread" else _sanitize_single_line(name)


def _format_line(level: str, target: str, message: str) -> str:
    ts = datetime.now().astimezone().isoformat(timespec="milliseconds")
    safe_target = _sanitize_single_line(target)
    safe_message = _sanitize_single_line(message)
    return (
        f"[{ts}] [{level.upper()}] [pid={os.getpid()}] "
        f"[{_thread_name()}] [{safe_target}] {safe_message}\n"
    )


def _write_stderr_locked(line: str) -> None:
    err = sys.stderr
    if err is None:
        return
    try:
        err.write(line)
        err.flush()
    except (OSError, ValueError):
        pass


def _write_file_locked(line: str) -> None:
    global _file, _file_error_reported, _enabled
    if _file is None:
        return
    try:
        _file.write(line)
        _file.flush()
    except (OSError, ValueError) as exc:
        failed_path = _file_path
        try:
            _file.close()
        except (OSError, ValueError):
            pass
        _file = None
        if not _file_error_reported:
            _file_error_reported = True
            if _console_stderr:
                warn_line = _format_line(
                    "WARN",
                    "debug_log",
                    f"failed writing debug log ({failed_path}): {exc}; file sink disabled",
                )
                _write_stderr_locked(warn_line)
        if not _console_stderr:
            _enabled = False


def _close_file_quietly_locked() -> None:
    global _file
    if _file is not None:
        try:
            _file.flush()
        except (OSError, ValueError):
            pass
        try:
            _file.close()
        except (OSError, ValueError):
            pass
        _file = None


def _package_version() -> str:
    try:
        from onomedit import __version__

        return __version__
    except Exception:  # noqa: BLE001
        return "unknown"


def _is_compiled_build() -> bool:
    return bool("__compiled__" in globals() or getattr(sys, "frozen", False))


def start_session(
    *,
    console_stderr: bool,
    file_path: Path | None,
    binary: str = "onomedit",
    mode: str = "cli",
    args: Sequence[str] = (),
) -> str | None:
    """启动调试日志会话。

    若 ``file_path`` 打开失败，返回错误描述字符串但不抛异常；
    当 ``console_stderr=True`` 时仍保持 stderr 输出正常工作。
    """
    global \
        _enabled, \
        _console_stderr, \
        _file, \
        _file_path, \
        _file_error_reported, \
        _session_start
    init_error: str | None = None
    with _lock:
        _close_file_quietly_locked()
        _file_path = None
        _file_error_reported = False

        if file_path is not None:
            resolved = Path(file_path)
            try:
                _file = _open_debug_file(resolved)
                _file_path = resolved
            except OSError as exc:
                init_error = f"{resolved}: {exc}"
                _file = None
                _file_path = None

        _console_stderr = bool(console_stderr)
        _enabled = _console_stderr or (_file is not None)

        if _enabled:
            _session_start = time.monotonic()
            try:
                cwd = os.getcwd()
            except OSError:
                cwd = "<unknown>"
            file_desc = str(_file_path) if _file is not None else "none"
            banner = (
                f"=== session start: bin={binary} mode={mode} "
                f"version={_package_version()} python={platform.python_version()} "
                f"compiled={_is_compiled_build()} console={_console_stderr} "
                f"file={file_desc} cwd={cwd} args={list(args)!r} ==="
            )
            line = _format_line("INFO", "session", banner)
            if _console_stderr:
                _write_stderr_locked(line)
            if _file is not None:
                _write_file_locked(line)
            if init_error is not None and _console_stderr:
                _file_error_reported = True
                _write_stderr_locked(
                    _format_line(
                        "WARN",
                        "debug_log",
                        f"failed to open debug log file: {init_error}",
                    )
                )
        else:
            _session_start = 0.0

    return init_error


def end_session(exit_code: int = 0) -> None:
    """写入会话结束标记、刷盘关闭文件句柄并重置状态。"""
    global \
        _enabled, \
        _console_stderr, \
        _file, \
        _file_path, \
        _file_error_reported, \
        _session_start
    with _lock:
        if not _enabled and _file is None and not _console_stderr:
            return
        elapsed = elapsed_ms(_session_start)
        line = _format_line(
            "INFO",
            "session",
            f"=== session end: exit_code={exit_code} elapsed_ms={elapsed} ===",
        )
        if _console_stderr:
            _write_stderr_locked(line)
        if _file is not None:
            _write_file_locked(line)
        _close_file_quietly_locked()
        _enabled = False
        _console_stderr = False
        _file_path = None
        _file_error_reported = False
        _session_start = 0.0


@contextmanager
def debug_session(
    *,
    console_stderr: bool,
    file_path: Path | None,
    binary: str = "onomedit",
    mode: str = "cli",
    args: Sequence[str] = (),
) -> Iterator[SessionHandle]:
    """调试日志会话上下文管理器，退出时自动调用 ``end_session``。"""
    init_error = start_session(
        console_stderr=console_stderr,
        file_path=file_path,
        binary=binary,
        mode=mode,
        args=args,
    )
    handle = SessionHandle(file_init_error=init_error)
    try:
        yield handle
    finally:
        end_session(handle.exit_code)


def emit(level: str, target: str, message: str) -> None:
    """按指定级别写入一条单行调试日志（关闭时零开销）。"""
    if not _enabled:
        return
    line = _format_line(level, target, message)
    with _lock:
        if not _enabled:
            return
        if _console_stderr:
            _write_stderr_locked(line)
        if _file is not None:
            _write_file_locked(line)


def event(target: str, message: str) -> None:
    """写入一条 DEBUG 级别调试事件（关闭时零开销）。"""
    if not _enabled:
        return
    emit("DEBUG", target, message)


def warn(target: str, message: str) -> None:
    """写入一条 WARN 级别调试事件（关闭时零开销）。"""
    if not _enabled:
        return
    emit("WARN", target, message)


def log(
    target: str,
    fmt: str,
    *args: object,
    level: str = "DEBUG",
    **kwargs: object,
) -> None:
    """惰性格式化日志：关闭时不执行 ``str.format``。"""
    if not _enabled:
        return
    message = fmt.format(*args, **kwargs) if (args or kwargs) else fmt
    emit(level, target, message)


def reset() -> None:
    """静默关闭句柄并重置全部全局状态（供测试隔离清理使用）。"""
    global \
        _enabled, \
        _console_stderr, \
        _file, \
        _file_path, \
        _file_error_reported, \
        _session_start
    with _lock:
        _close_file_quietly_locked()
        _enabled = False
        _console_stderr = False
        _file_path = None
        _file_error_reported = False
        _session_start = 0.0
