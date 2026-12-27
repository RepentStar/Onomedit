"""Persistent undo sessions compatible with the Rust journal format."""

from __future__ import annotations

import errno
import json
import os
import stat
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from onomedit.core import debug_log
from onomedit.i18n import tr

SEPARATOR = "<-->"
UNDO_VERSION = 1


@dataclass(frozen=True)
class EntryRef:
    session_id: int
    entry_id: int


@dataclass(frozen=True)
class UndoEntry:
    id: int
    old: str
    new: str
    identity: tuple[int, int, int, int] | None

    @property
    def pair(self) -> tuple[str, str]:
        return self.old, self.new


@dataclass
class UndoSession:
    id: int
    entries: list[UndoEntry]


@dataclass
class UndoState:
    next_session_id: int = 1
    cursor: str | int = "Last"
    sessions: list[UndoSession] | None = None

    def __post_init__(self) -> None:
        if self.sessions is None:
            self.sessions = []

    def session(self, session_id: int) -> UndoSession:
        for session in self.sessions or []:
            if session.id == session_id:
                return session
        raise ValueError(tr("撤销状态缺少当前会话"))

    def to_dict(self) -> dict:
        cursor = (
            {"Session": self.cursor} if isinstance(self.cursor, int) else self.cursor
        )
        return {
            "version": UNDO_VERSION,
            "next_session_id": self.next_session_id,
            "cursor": cursor,
            "sessions": [
                {
                    "id": session.id,
                    "entries": [
                        {
                            "id": entry.id,
                            "old": entry.old,
                            "new": entry.new,
                            "identity": (
                                list(entry.identity)
                                if entry.identity is not None
                                else None
                            ),
                            "legacy_identity": entry.identity is None,
                        }
                        for entry in session.entries
                    ],
                }
                for session in self.sessions or []
            ],
        }


@dataclass(frozen=True)
class RestoreGroup:
    session_id: int | None
    source: str | None
    entries: tuple[UndoEntry, ...]


@dataclass(frozen=True)
class RestoreSnapshot:
    groups: tuple[RestoreGroup, ...]
    all_history: bool
    last_bytes: bytes | None
    history_bytes: bytes | None
    identity_bytes: bytes | None
    undo_bytes: bytes | None

    @property
    def entries(self) -> list[UndoEntry]:
        return [entry for group in self.groups for entry in group.entries]

    @property
    def pairs(self) -> list[tuple[str, str]]:
        return [entry.pair for entry in self.entries]


def _is_reparse_or_link(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_reparse_tag", 0))


def check_log_dir(log_dir: Path) -> None:
    """Reject symlinked or non-directory log directories."""
    try:
        st = os.lstat(log_dir)
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(st.st_mode) or _is_reparse_or_link(st):
        code = getattr(errno, "ELOOP", errno.EINVAL)
        raise OSError(
            code,
            tr("日志目录必须是普通目录，不能是符号链接或重解析点"),
            str(log_dir),
        )


def check_log_path(path: Path, *, must_exist: bool = False) -> bool:
    """Validate that ``path`` is an ordinary regular file, never a symlink.

    Returns True when the file exists, False when missing (if ``must_exist`` is False).
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        if must_exist:
            raise
        return False
    if _is_reparse_or_link(st) or not stat.S_ISREG(st.st_mode):
        code = getattr(errno, "ELOOP", errno.EINVAL)
        raise OSError(
            code,
            tr("活动日志必须是独立的普通文件"),
            str(path),
        )
    return True


def open_log_file(path: Path, mode: str, *, encoding: str | None = "utf-8"):
    """Open a log file refusing symlinks and non-regular files."""
    check_log_dir(path.parent)
    check_log_path(path, must_exist="r" in mode and "+" not in mode)
    if "a" in mode:
        flags = (os.O_RDWR if "+" in mode else os.O_WRONLY) | os.O_CREAT | os.O_APPEND
    elif "w" in mode:
        flags = (os.O_RDWR if "+" in mode else os.O_WRONLY) | os.O_CREAT | os.O_TRUNC
    else:
        flags = os.O_RDONLY
    flags |= getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or _is_reparse_or_link(st):
            raise OSError(
                errno.EINVAL,
                tr("活动日志必须是独立的普通文件"),
                str(path),
            )
    except BaseException:
        os.close(fd)
        raise
    if "b" in mode:
        return os.fdopen(fd, mode)
    return os.fdopen(fd, mode, encoding=encoding)


def read_optional(path: Path) -> bytes | None:
    if not check_log_path(path):
        return None
    return path.read_bytes()


def partial_indexes(pairs: list[tuple[str, str]], lines: list[str]) -> list[int]:
    available: dict[str, list[int]] = {}
    for index, (old, new) in enumerate(pairs):
        available.setdefault(f"{old}{SEPARATOR}{new}", []).append(index)
    indexes = []
    for line in lines:
        occurrences = available.get(line)
        if not line or not occurrences:
            raise ValueError(tr("部分恢复只能删除原始记录整行，已中止"))
        indexes.append(occurrences.pop(0))
    return sorted(indexes)


def _integer(value, message: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(message)
    return value


def _entry(value) -> UndoEntry:
    if not isinstance(value, dict):
        raise ValueError(tr("撤销状态条目格式无效"))
    entry_id = _integer(value.get("id"), tr("撤销状态条目编号无效"))
    old = value.get("old")
    new = value.get("new")
    if "identity" not in value:
        raise ValueError(tr("撤销状态条目格式无效"))
    identity = value["identity"]
    legacy = value.get("legacy_identity", identity is None)
    if (
        entry_id < 0
        or not isinstance(old, str)
        or not isinstance(new, str)
        or not isinstance(legacy, bool)
        or legacy != (identity is None)
        or not (identity is None or valid_identity(identity))
    ):
        raise ValueError(tr("撤销状态条目格式无效"))
    return UndoEntry(
        entry_id,
        old,
        new,
        tuple(identity) if identity is not None else None,
    )


def valid_identity(value) -> bool:
    return (
        isinstance(value, list)
        and len(value) == 4
        and all(type(part) is int and part >= 0 for part in value)
        and value[2]
        in (0o010000, 0o020000, 0o040000, 0o060000, 0o100000, 0o120000, 0o140000)
        and value[3] <= 0xFFFFFFFF
    )


def parse_state(data: bytes | None) -> UndoState:
    if data is None:
        return UndoState()
    try:
        value = json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(tr("撤销状态文件格式损坏: {error}", error=exc)) from exc
    if (
        not isinstance(value, dict)
        or type(value.get("version")) is not int
        or value["version"] != UNDO_VERSION
    ):
        raise ValueError(tr("撤销状态版本无效"))
    next_id = _integer(value.get("next_session_id"), tr("撤销状态会话编号无效"))
    raw_sessions = value.get("sessions")
    if next_id < 1 or not isinstance(raw_sessions, list):
        raise ValueError(tr("撤销状态版本或会话编号无效"))
    sessions = []
    session_ids = set()
    for raw_session in raw_sessions:
        if not isinstance(raw_session, dict) or not isinstance(
            raw_session.get("entries"), list
        ):
            raise ValueError(tr("撤销状态会话格式无效"))
        session_id = _integer(raw_session.get("id"), tr("撤销状态会话编号无效"))
        entries = [_entry(item) for item in raw_session["entries"]]
        entry_ids = [entry.id for entry in entries]
        if (
            session_id < 1
            or session_id >= next_id
            or session_id in session_ids
            or len(entry_ids) != len(set(entry_ids))
        ):
            raise ValueError(tr("撤销状态包含重复或无效编号"))
        session_ids.add(session_id)
        sessions.append(UndoSession(session_id, entries))
    cursor = value.get("cursor")
    if isinstance(cursor, dict) and set(cursor) == {"Session"}:
        cursor = _integer(cursor["Session"], tr("撤销状态游标无效"))
    if cursor not in ("Last", "Done") and (
        isinstance(cursor, bool)
        or not isinstance(cursor, int)
        or cursor not in session_ids
    ):
        raise ValueError(tr("撤销状态游标无效"))
    return UndoState(next_id, cursor, sessions)


class UndoStore:
    def __init__(self, log_dir: Path):
        self.log_dir = Path(log_dir)
        self.path = self.log_dir / "undo.json"
        self.lock_path = self.log_dir / "operation.lock"

    def read_bytes(self) -> bytes | None:
        return read_optional(self.path)

    def load(self) -> UndoState:
        return parse_state(self.read_bytes())

    def save(self, state: UndoState) -> None:
        check_log_dir(self.log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        # Validate target only if it already exists; never create a 0-byte undo.json before replace.
        check_log_path(self.path)
        data = (
            json.dumps(state.to_dict(), ensure_ascii=False, indent=2) + "\n"
        ).encode("utf-8")
        fd, temporary = tempfile.mkstemp(prefix=".onomedit-undo-", dir=self.log_dir)
        try:
            with os.fdopen(fd, "wb") as target:
                target.write(data)
                target.flush()
                os.fsync(target.fileno())
            check_log_path(self.path)
            os.replace(temporary, self.path)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise

    @contextmanager
    def lock(self):
        check_log_dir(self.log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        enabled = debug_log.is_enabled()
        t0 = time.monotonic() if enabled else 0.0
        with open_log_file(self.lock_path, "a+b") as lock:
            if os.name == "nt":
                import msvcrt

                lock.seek(0, os.SEEK_END)
                if lock.tell() == 0:
                    lock.write(b"\0")
                    lock.flush()
                lock.seek(0)
                waits = 0
                while True:
                    try:
                        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        waits += 1
                        time.sleep(0.05)
                if enabled:
                    debug_log.event(
                        "undo",
                        f"operation_lock acquired path={self.lock_path} waits={waits} "
                        f"wait_ms={debug_log.elapsed_ms(t0)}",
                    )
                try:
                    yield
                finally:
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                    if enabled and debug_log.is_enabled():
                        debug_log.event(
                            "undo",
                            f"operation_lock released path={self.lock_path} "
                            f"held_ms={debug_log.elapsed_ms(t0)}",
                        )
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                if enabled:
                    debug_log.event(
                        "undo",
                        f"operation_lock acquired path={self.lock_path} "
                        f"wait_ms={debug_log.elapsed_ms(t0)}",
                    )
                try:
                    yield
                finally:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
                    if enabled and debug_log.is_enabled():
                        debug_log.event(
                            "undo",
                            f"operation_lock released path={self.lock_path} "
                            f"held_ms={debug_log.elapsed_ms(t0)}",
                        )
