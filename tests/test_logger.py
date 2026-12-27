"""日志：记录、轮转、读取、恢复方向解析。"""

import json
import os
from pathlib import Path

import pytest

from onomedit.core.logger import RenameLogger, parse_line
from onomedit.core.undo import UndoStore, parse_state


@pytest.fixture
def logger(tmp_path):
    return RenameLogger(tmp_path)


def test_begin_session_clears_last(logger):
    logger.begin_session()
    logger.record("a", "b")
    logger.begin_session()  # 新会话清空最近一次
    assert logger.read_last() == []


def test_begin_session_propagates_last_log_write_failure(logger):
    logger.last_path.mkdir()

    with pytest.raises(OSError):
        logger.begin_session()


def test_record_appends_both(logger):
    logger.begin_session()
    logger.record("a.txt", "b.txt")
    logger.record("c.txt", "d.txt")
    assert logger.read_last() == [("a.txt", "b.txt"), ("c.txt", "d.txt")]
    assert logger.read_history() == [("a.txt", "b.txt"), ("c.txt", "d.txt")]


def test_record_reports_each_failed_log_without_skipping_other_log(logger):
    logger.begin_session()
    logger.last_path.unlink()
    logger.last_path.mkdir()

    with pytest.raises(OSError):
        logger.record("a.txt", "b.txt")

    assert logger.read_history() == [("a.txt", "b.txt")]


def test_record_error(logger):
    logger.record_error("boom")
    assert "boom" in logger.error_path.read_text(encoding="utf-8")


def test_parse_line_roundtrip(logger):
    logger.begin_session()
    logger.record("旧 名<-->.txt", "新 名.txt")
    pairs = logger.read_last()
    assert pairs == [("旧 名<-->.txt", "新 名.txt")]  # 路径内含分隔符从右分割
    old, new = parse_line("a<-->b<-->c")
    assert (old, new) == ("a<-->b", "c")


def test_parse_line_invalid():
    with pytest.raises(ValueError):
        parse_line("no separator")


def test_rotation(logger, monkeypatch):
    import onomedit.core.logger as logger_mod

    monkeypatch.setattr(logger_mod, "ROTATE_BYTES", 20)
    logger.begin_session()
    for i in range(10):
        logger.record(f"old{i}.txt", f"new{i}.txt")
    assert logger.history_path.exists()
    # 轮转后至少产生 history.1.log
    assert (
        logger.log_dir / "history.1.log"
    ).exists() or logger.history_path.stat().st_size <= 20


def test_read_empty(logger):
    assert logger.read_last() == []
    assert logger.read_history() == []


def test_missing_files_no_error(logger):
    assert logger.read_last() == []
    logger.record_error("x")  # 不崩


def test_clear_history_removes_only_history_targets_and_preserves_lock_and_unrelated_files(
    logger,
):
    targets = [
        "last.log",
        "history.log",
        *(f"history.{i}.log" for i in range(1, 6)),
        "error.log",
        "identity.jsonl",
        "undo.json",
    ]
    logger.log_dir.mkdir(exist_ok=True)
    for name in [*targets, "operation.lock", "unrelated.txt"]:
        (logger.log_dir / name).write_text("keep", encoding="utf-8")

    logger.clear_history()

    assert {path.name for path in logger.log_dir.iterdir()} == {
        "operation.lock",
        "unrelated.txt",
    }


def test_clear_history_succeeds_when_targets_are_missing(logger):
    logger.clear_history()
    assert logger.log_dir.is_dir()
    assert (logger.log_dir / "operation.lock").exists()


def test_clear_history_reports_failing_target_path(logger):
    logger.log_dir.mkdir(exist_ok=True)
    blocked = logger.log_dir / "last.log"
    blocked.mkdir()

    with pytest.raises(OSError, match="last.log"):
        logger.clear_history()


def test_identity_matching_keeps_older_record_when_newer_identity_is_missing(
    logger, tmp_path
):
    old_target = tmp_path / "old-target"
    old_target.write_text("old", encoding="utf-8")
    logger.begin_session()
    logger.record("old-source", str(old_target))
    logger.record("new-source", str(tmp_path / "missing-target"))

    identities = logger.read_identities(logger.read_last())

    assert identities[0] is not None
    assert identities[1] is None


@pytest.mark.parametrize("crash_point", ["clear", "cursor"])
def test_begin_session_crash_retry_does_not_duplicate_archive(
    logger, monkeypatch, crash_point
):
    logger.begin_session()
    logger.history_path.write_bytes(b"older<-->older-new\n")
    logger.record("a", "b")
    if crash_point == "clear":
        write_text = Path.write_text

        def fail_clear(self, data, *args, **kwargs):
            if self == logger.last_path and data == "":
                raise OSError("simulated crash")
            return write_text(self, data, *args, **kwargs)

        monkeypatch.setattr(Path, "write_text", fail_clear)
    else:
        save = UndoStore.save

        def fail_final_cursor(self, state):
            if state.cursor == "Last" and state.sessions:
                raise OSError("simulated crash")
            return save(self, state)

        monkeypatch.setattr(UndoStore, "save", fail_final_cursor)

    with pytest.raises(OSError, match="simulated crash"):
        logger.begin_session()
    assert logger.undo.load().cursor == 2

    monkeypatch.undo()
    logger.begin_session()

    state = logger.undo.load()
    assert state.cursor == "Last"
    assert [session.id for session in state.sessions] == [1, 2]
    archived = [[entry.pair for entry in session.entries] for session in state.sessions]
    assert archived == [
        [("older", "older-new")],
        [("a", "b")],
    ]
    assert logger.last_path.read_bytes() == b""


def test_undo_atomic_save_failure_preserves_previous_state(logger, monkeypatch):
    logger.begin_session()
    logger.record("a", "b")
    logger.begin_session()
    before = logger.undo.read_bytes()
    state = logger.undo.load()

    def fail_replace(*_args):
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        logger.undo.save(state)

    assert logger.undo.read_bytes() == before
    assert list(logger.log_dir.glob(".onomedit-undo-*")) == []


@pytest.mark.parametrize(
    "state",
    [
        {"version": 2, "next_session_id": 1, "cursor": "Last", "sessions": []},
        {"version": 1, "next_session_id": 1, "cursor": 1, "sessions": []},
        {
            "version": 1,
            "next_session_id": 2,
            "cursor": "Last",
            "sessions": [
                {
                    "id": 1,
                    "entries": [
                        {"id": 0, "old": "a", "new": "b", "identity": None},
                        {"id": 0, "old": "c", "new": "d", "identity": None},
                    ],
                }
            ],
        },
    ],
)
def test_undo_schema_rejects_invalid_state(state):
    with pytest.raises(ValueError):
        parse_state(json.dumps(state).encode("utf-8"))


def test_undo_first_save_failure_never_leaves_zero_byte_undo_json(logger, monkeypatch):
    from onomedit.core.undo import UndoState

    def fail_replace(*_args):
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        logger.undo.save(UndoState())

    assert not logger.undo_path.exists()
    assert list(logger.log_dir.glob(".onomedit-undo-*")) == []

    monkeypatch.undo()
    logger.begin_session()
    logger.record("a.txt", "b.txt")
    assert logger.read_last() == [("a.txt", "b.txt")]


@pytest.mark.parametrize(
    "filename",
    ["undo.json", "last.log", "history.log", "identity.jsonl", "operation.lock"],
)
def test_log_operations_reject_symlink_targets(tmp_path, monkeypatch, filename):
    import stat as stat_mod
    from types import SimpleNamespace

    from onomedit.core import undo as undo_mod

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    target = log_dir / filename
    target.write_text("placeholder", encoding="utf-8")
    real_lstat = os.lstat

    def fake_lstat(path, *args, **kwargs):
        if Path(path) == target:
            return SimpleNamespace(st_mode=stat_mod.S_IFLNK | 0o777, st_reparse_tag=0)
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(undo_mod.os, "lstat", fake_lstat)
    log = RenameLogger(log_dir)

    with pytest.raises((OSError, ValueError)):
        if filename == "undo.json":
            log.undo.read_bytes()
        elif filename == "operation.lock":
            with log.operation_lock():
                pass
        elif filename == "last.log":
            log.read_last()
        elif filename == "history.log":
            log.read_history()
        else:
            log.read_identities([])

    with pytest.raises(OSError):
        if filename == "undo.json":
            log.undo.save(undo_mod.UndoState())
        elif filename == "operation.lock":
            with log.operation_lock():
                pass
        else:
            log._append(target, "line\n")


def test_legacy_history_imported_into_undo_before_rotation(tmp_path, monkeypatch):
    import onomedit.core.logger as logger_mod
    from onomedit.core.pipeline import restore

    monkeypatch.setattr(logger_mod, "ROTATE_BYTES", 10)
    log = RenameLogger(tmp_path / "logs")
    log.log_dir.mkdir()
    old1, new1 = tmp_path / "old1.txt", tmp_path / "new1.txt"
    old2, new2 = tmp_path / "old2.txt", tmp_path / "new2.txt"
    old3, new3 = tmp_path / "old3.txt", tmp_path / "new3.txt"
    new1.write_text("one", encoding="utf-8")
    new2.write_text("two", encoding="utf-8")
    new3.write_text("three", encoding="utf-8")

    # Legacy pre-undo.json state: history.log > ROTATE_BYTES, no undo.json.
    log.history_path.write_text(
        f"{old1}<-->{new1}\n{old2}<-->{new2}\n", encoding="utf-8"
    )
    log.last_path.write_text(f"{old2}<-->{new2}\n", encoding="utf-8")

    # Direct record triggers rotation on first upgrade run.
    log.record(str(old3), str(new3))

    assert (log.log_dir / "history.1.log").exists()
    assert log.undo_path.exists()
    result = restore(log, all_history=True)
    assert not result.failed
    assert old1.read_text(encoding="utf-8") == "one"
    assert old2.read_text(encoding="utf-8") == "two"
    assert old3.read_text(encoding="utf-8") == "three"
