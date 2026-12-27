"""日志与恢复：兼容正向文本日志，并持久化逐级撤销状态。"""

from __future__ import annotations

import io
import json
import os
import stat
from dataclasses import replace
from pathlib import Path

from onomedit.core import debug_log
from onomedit.core.undo import (
    SEPARATOR,
    EntryRef,
    RestoreGroup,
    RestoreSnapshot,
    UndoEntry,
    UndoSession,
    UndoState,
    UndoStore,
    check_log_dir,
    check_log_path,
    open_log_file,
    parse_state,
    read_optional,
    valid_identity,
)
from onomedit.i18n import tr

# 历史日志轮转阈值（字节）
ROTATE_BYTES = 1024 * 1024
# 保留的轮转份数
ROTATE_KEEP = 5


def parse_line(line: str) -> tuple[str, str]:
    """解析单行日志 ``旧<-->新``；无法解析抛 ValueError。"""
    old, sep, new = line.rstrip("\n").rpartition(SEPARATOR)
    if not sep:
        raise ValueError(tr("无法解析日志行: {line!r}", line=line))
    return old, new


class RenameLogger:
    def __init__(self, log_dir: Path):
        self.log_dir = Path(log_dir)
        self.history_path = self.log_dir / "history.log"
        self.last_path = self.log_dir / "last.log"
        self.error_path = self.log_dir / "error.log"
        self.identity_path = self.log_dir / "identity.jsonl"
        self.undo = UndoStore(self.log_dir)
        self.undo_path = self.undo.path
        self.lock_path = self.undo.lock_path
        self._session_open = False

    def operation_lock(self):
        return self.undo.lock()

    def clear_history(self) -> None:
        """Remove history and undo files while holding the operation lock."""
        with self.operation_lock():
            removed = 0
            for name in (
                "last.log",
                "history.log",
                *(f"history.{index}.log" for index in range(1, ROTATE_KEEP + 1)),
                "error.log",
                "identity.jsonl",
                "undo.json",
            ):
                path = self.log_dir / name
                try:
                    path.unlink()
                    removed += 1
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    if debug_log.is_enabled():
                        debug_log.warn(
                            "logger", f"clear_history failed path={path} error={exc}"
                        )
                    raise OSError(
                        exc.errno, f"{path}: {exc.strerror}", str(path)
                    ) from exc
            if debug_log.is_enabled():
                debug_log.event(
                    "logger", f"clear_history done dir={self.log_dir} removed={removed}"
                )

    def begin_session(self) -> None:
        """开始一次重命名会话：幂等归档旧会话并清空最近一次日志。"""
        with self.operation_lock():
            undo_bytes = self.undo.read_bytes()
            state = parse_state(undo_bytes)
            archived_session_id = None
            if state.cursor == "Last":
                last_pairs = self._parse_pairs(read_optional(self.last_path))
                history_bytes = (
                    read_optional(self.history_path) if not undo_bytes else None
                )
                if last_pairs or history_bytes:
                    identity_bytes = self._read_identity_bytes()
                    if last_pairs:
                        session = self._archive_last(
                            state, last_pairs, history_bytes, identity_bytes
                        )
                    else:
                        entries = self._entries(
                            self._parse_pairs(history_bytes), identity_bytes
                        )
                        session = (
                            self._append_session(state, entries) if entries else None
                        )
                    if session is not None:
                        archived_session_id = session.id
                        state.cursor = session.id
                        self.undo.save(state)
            check_log_dir(self.log_dir)
            check_log_path(self.last_path)
            self.last_path.write_text("", encoding="utf-8")
            if undo_bytes is not None or state.cursor != "Last":
                state.cursor = "Last"
                self.undo.save(state)
            self._session_open = True
            if debug_log.is_enabled():
                debug_log.event(
                    "logger",
                    f"begin_session dir={self.log_dir} archived_session={archived_session_id} "
                    f"sessions={len(state.sessions)} cursor={state.cursor}",
                )

    def record(self, old: str, new: str) -> None:
        """记录一次成功重命名（追加历史 + 最近一次）。"""
        errors = []
        try:
            self._migrate_legacy_identities()
        except (OSError, ValueError) as exc:
            errors.append(exc)
        identity_ready = not errors
        line = f"{old}{SEPARATOR}{new}\n"
        for append in (
            lambda: self._append_history(line),
            lambda: self._append(self.last_path, line),
            *((lambda: self._append_identity(old, new),) if identity_ready else ()),
        ):
            try:
                append()
            except OSError as exc:
                errors.append(exc)
        if errors:
            raise OSError("; ".join(str(error) for error in errors)) from errors[0]

    def _append_identity(self, old: str, new: str) -> None:
        try:
            st = os.lstat(new)
        except FileNotFoundError:
            identity = None  # 路径导入 API 的旧日志兼容入口。
        else:
            identity = [
                st.st_dev,
                st.st_ino,
                stat.S_IFMT(st.st_mode),
                getattr(st, "st_reparse_tag", 0),
            ]
        record = json.dumps(
            {
                "version": 1,
                "old": old,
                "new": new,
                "identity": identity,
                "legacy": identity is None,
            },
            ensure_ascii=False,
        )
        self._append(self.identity_path, record + "\n")

    def _read_identity_bytes(self) -> bytes | None:
        try:
            return read_optional(self.identity_path)
        except OSError as exc:
            raise ValueError(tr("身份校验失败: {error}", error=exc)) from exc

    def _migrate_legacy_identities(self) -> None:
        if self._read_identity_bytes() is not None:
            return
        pairs = self._parse_pairs(read_optional(self.history_path))
        last_pairs = self._parse_pairs(read_optional(self.last_path))
        if last_pairs and pairs[-len(last_pairs) :] != last_pairs:
            pairs.extend(last_pairs)
        if pairs:
            self._append(
                self.identity_path,
                "".join(
                    json.dumps(
                        {
                            "version": 1,
                            "old": old,
                            "new": new,
                            "identity": None,
                            "legacy": True,
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                    for old, new in pairs
                ),
            )
            if debug_log.is_enabled():
                debug_log.event(
                    "logger",
                    f"migrate_legacy_identities migrated={len(pairs)} path={self.identity_path}",
                )

    def read_identities(
        self, pairs: list[tuple[str, str]]
    ) -> list[tuple[int, int, int, int] | None]:
        return self._identities_from_bytes(pairs, self._read_identity_bytes())

    @staticmethod
    def _identities_from_bytes(
        pairs: list[tuple[str, str]], data: bytes | None
    ) -> list[tuple[int, int, int, int] | None]:
        if data is None:
            return [None] * len(pairs)
        try:
            contents = data.decode("utf-8")
            records = []
            for line in io.StringIO(contents, newline=None):
                value = json.loads(line)
                if (
                    not isinstance(value, dict)
                    or type(value.get("version")) is not int
                    or value["version"] != 1
                ):
                    raise ValueError(tr("身份数据版本无效"))
                old, new, identity = value["old"], value["new"], value["identity"]
                legacy = value.get("legacy", False)
                if (
                    not isinstance(old, str)
                    or not isinstance(new, str)
                    or not isinstance(legacy, bool)
                    or (legacy and identity is not None)
                    or (not legacy and not valid_identity(identity))
                ):
                    raise ValueError(tr("身份数据条目格式无效"))
                records.append(
                    (old, new, tuple(identity) if identity is not None else None)
                )
        except (UnicodeDecodeError, ValueError, TypeError, KeyError) as exc:
            raise ValueError(tr("身份校验失败: {error}", error=exc)) from exc
        found = [None] * len(pairs)
        cursor = len(records)
        for index in range(len(pairs) - 1, -1, -1):
            old, new = pairs[index]
            for position in range(cursor - 1, -1, -1):
                record_old, record_new, identity = records[position]
                if (record_old, record_new) == (old, new):
                    found[index] = identity
                    cursor = position
                    break
            else:
                raise ValueError(
                    tr(
                        "身份校验失败: {error}",
                        error=tr("身份数据缺少恢复记录: {path}", path=new),
                    )
                )
        return found

    def record_error(self, message: str) -> None:
        self._append(self.error_path, message.rstrip("\n") + "\n")

    def read_last(self) -> list[tuple[str, str]]:
        return self._read_pairs(self.last_path)

    def read_history(self) -> list[tuple[str, str]]:
        return self._read_pairs(self.history_path)

    def restore_snapshot(self, all_history: bool = False) -> RestoreSnapshot:
        with self.operation_lock():
            return self._restore_snapshot(all_history)

    def _restore_snapshot(self, all_history: bool) -> RestoreSnapshot:
        undo_bytes = self.undo.read_bytes()
        state = parse_state(undo_bytes)
        legacy_history = all_history and not undo_bytes
        last_bytes = read_optional(self.last_path)
        history_bytes = read_optional(self.history_path)
        identity_bytes = self._read_identity_bytes()
        groups: list[RestoreGroup] = []

        if legacy_history:
            entries = self._entries(self._parse_pairs(history_bytes), identity_bytes)
            if entries:
                groups.append(RestoreGroup(None, "history", entries))
        elif all_history:
            for session in state.sessions:
                if session.entries:
                    groups.append(
                        RestoreGroup(session.id, None, tuple(session.entries))
                    )
            if state.cursor == "Last":
                entries = self._entries(self._parse_pairs(last_bytes), identity_bytes)
                if entries:
                    groups.append(RestoreGroup(None, "last", entries))
        elif state.cursor == "Last":
            entries = self._entries(self._parse_pairs(last_bytes), identity_bytes)
            if entries:
                groups.append(RestoreGroup(None, "last", entries))
            else:
                for session in reversed(state.sessions):
                    if session.entries:
                        groups.append(
                            RestoreGroup(session.id, None, tuple(session.entries))
                        )
                        break
        elif state.cursor == "Done":
            pass
        else:
            session = state.session(state.cursor)
            if session.entries:
                groups.append(RestoreGroup(session.id, None, tuple(session.entries)))

        snapshot = RestoreSnapshot(
            tuple(groups),
            all_history,
            last_bytes,
            history_bytes,
            identity_bytes,
            undo_bytes,
        )
        if debug_log.is_enabled():
            debug_log.event(
                "logger",
                f"restore_snapshot all_history={all_history} cursor={state.cursor} "
                f"legacy_history={legacy_history} groups={len(groups)} "
                f"entries={len(snapshot.entries)}",
            )
        return snapshot

    def _verify_restore_snapshot(self, snapshot: RestoreSnapshot) -> None:
        if (
            read_optional(self.last_path) != snapshot.last_bytes
            or read_optional(self.history_path) != snapshot.history_bytes
            or self._read_identity_bytes() != snapshot.identity_bytes
            or self.undo.read_bytes() != snapshot.undo_bytes
        ):
            if debug_log.is_enabled():
                debug_log.warn(
                    "logger",
                    f"verify_restore_snapshot mismatch dir={self.log_dir}",
                )
            raise ValueError(tr("恢复日志已变化，请重新检查并确认"))
        if debug_log.is_enabled():
            debug_log.event(
                "logger",
                f"verify_restore_snapshot ok groups={len(snapshot.groups)} "
                f"entries={len(snapshot.entries)}",
            )

    def _materialize_restore(self, snapshot: RestoreSnapshot) -> list[RestoreGroup]:
        state = parse_state(snapshot.undo_bytes)
        materialized = []
        for group in snapshot.groups:
            if group.session_id is not None:
                session = state.session(group.session_id)
            elif group.source == "last" and not snapshot.undo_bytes:
                session = self._archive_last(
                    state,
                    [entry.pair for entry in group.entries],
                    snapshot.history_bytes,
                    snapshot.identity_bytes,
                )
            else:
                session = self._append_session(state, group.entries)
            materialized.append(RestoreGroup(session.id, None, tuple(session.entries)))
        if materialized:
            state.cursor = materialized[-1].session_id
            self.undo.save(state)
        return materialized

    def _consume_restore(self, ref: EntryRef) -> None:
        state = self.undo.load()
        session = state.session(ref.session_id)
        remaining = [entry for entry in session.entries if entry.id != ref.entry_id]
        if len(remaining) == len(session.entries):
            raise ValueError(tr("恢复记录与撤销状态不匹配"))
        session.entries = remaining
        if remaining:
            state.cursor = ref.session_id
        else:
            state.sessions.remove(session)
            state.cursor = state.sessions[-1].id if state.sessions else "Done"
        self.undo.save(state)
        if debug_log.is_enabled():
            debug_log.event(
                "logger",
                f"consume_restore session_id={ref.session_id} entry_id={ref.entry_id} "
                f"remaining={len(remaining)} cursor={state.cursor}",
            )

    def _archive_last(
        self,
        state: UndoState,
        last_pairs: list[tuple[str, str]],
        history_bytes: bytes | None,
        identity_bytes: bytes | None,
    ) -> UndoSession:
        history = self._parse_pairs(history_bytes)
        prefix_size = len(history) - len(last_pairs)
        if prefix_size > 0 and history[prefix_size:] == last_pairs:
            # 先按完整历史配对，避免较早会话用到同一路径的新身份。
            entries = self._entries(history, identity_bytes)
            self._append_session(state, entries[:prefix_size])
            last_entries = tuple(
                replace(entry, id=index)
                for index, entry in enumerate(entries[prefix_size:])
            )
        else:
            last_entries = self._entries(last_pairs, identity_bytes)
        return self._append_session(state, last_entries)

    @staticmethod
    def _append_session(
        state: UndoState, entries: tuple[UndoEntry, ...]
    ) -> UndoSession:
        session_id = state.next_session_id
        state.next_session_id += 1
        session = UndoSession(session_id, list(entries))
        state.sessions.append(session)
        return session

    def _entries(
        self, pairs: list[tuple[str, str]], identity_bytes: bytes | None
    ) -> tuple[UndoEntry, ...]:
        identities = self._identities_from_bytes(pairs, identity_bytes)
        return tuple(
            UndoEntry(index, old, new, identity)
            for index, ((old, new), identity) in enumerate(zip(pairs, identities))
        )

    @staticmethod
    def _parse_pairs(data: bytes | None) -> list[tuple[str, str]]:
        if not data:
            return []
        try:
            lines = io.StringIO(data.decode("utf-8"), newline=None)
        except UnicodeDecodeError as exc:
            raise ValueError(tr("恢复日志必须使用 UTF-8 编码")) from exc
        return [parse_line(line) for line in lines if line != "\n"]

    def _append(self, path: Path, text: str) -> None:
        check_log_dir(path.parent)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open_log_file(path, "a", encoding="utf-8") as f:
            f.write(text)

    def _import_legacy_before_rotate(self) -> None:
        """Import legacy history into undo.json before rotating history.log."""
        with self.operation_lock():
            if self.undo.read_bytes() is not None:
                return
            history = self._parse_pairs(read_optional(self.history_path))
            if not history:
                return
            last_pairs = self._parse_pairs(read_optional(self.last_path))
            identity_bytes = self._read_identity_bytes()
            state = UndoState()
            prefix_size = len(history) - len(last_pairs)
            if last_pairs and prefix_size >= 0 and history[prefix_size:] == last_pairs:
                if prefix_size > 0:
                    entries = self._entries(history, identity_bytes)
                    self._append_session(state, entries[:prefix_size])
            else:
                entries = self._entries(history, identity_bytes)
                self._append_session(state, entries)
            state.cursor = "Last"
            self.undo.save(state)

    def _append_history(self, line: str) -> None:
        check_log_dir(self.log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        if (
            check_log_path(self.history_path)
            and self.history_path.stat().st_size > ROTATE_BYTES
        ):
            self._import_legacy_before_rotate()
            self._rotate()
        self._append(self.history_path, line)

    def _rotate(self) -> None:
        if debug_log.is_enabled():
            try:
                size = self.history_path.stat().st_size
            except OSError:
                size = -1
            debug_log.event(
                "logger",
                f"history_rotate path={self.history_path} size={size} keep={ROTATE_KEEP}",
            )
        for i in range(ROTATE_KEEP - 1, 0, -1):
            src = self.log_dir / f"history.{i}.log"
            dst = self.log_dir / f"history.{i + 1}.log"
            if src.exists():
                if dst.exists():
                    dst.unlink()
                src.rename(dst)
        self.history_path.rename(self.log_dir / "history.1.log")

    @staticmethod
    def _read_pairs(path: Path) -> list[tuple[str, str]]:
        if not check_log_path(path):
            return []
        pairs: list[tuple[str, str]] = []
        try:
            with open_log_file(path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.rstrip("\n")
                    if not line:
                        continue
                    old, _, new = line.rpartition(SEPARATOR)
                    if _:
                        pairs.append((old, new))
        except (OSError, UnicodeDecodeError):
            return []
        return pairs
