"""Cross-version acceptance: real files and persistent undo state."""

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from onomedit.core import config
from onomedit.core.logger import RenameLogger
from onomedit.core.pipeline import RenamePipeline, Renamer, restore
from onomedit.core.undo import UndoStore


MODES = ["default", "all", "partial"]


def renamed_batch(tmp_path, count=2, log_dir=None):
    log = RenameLogger(log_dir or tmp_path / "logs")
    log.begin_session()
    pairs = []
    for index in range(count):
        old, new = tmp_path / f"a{index}", tmp_path / f"b{index}"
        old.write_text(f"payload-{index}", encoding="utf-8")
        result = Renamer(log).run([(str(old), str(new))])
        assert result.success == [(str(old), str(new))]
        pairs.append((old, new))
    return log, pairs


def run_restore(log, pairs, mode):
    options = {"all_history": True} if mode == "all" else {}
    if mode == "partial":
        options["partial_lines"] = [f"{old}<-->{new}" for old, new in pairs]
    return restore(log, **options)


def state_bytes(log):
    return {
        path.name: path.read_bytes() if path.exists() else None
        for path in (log.last_path, log.history_path, log.undo_path)
    }


def corrupt_sidecar(log, damage):
    original = log.identity_path.read_bytes()
    records = [json.loads(line) for line in original.splitlines()]
    if damage == "truncate":
        data = b'{"version":1'
    elif damage == "empty":
        data = b""
    elif damage == "missing_record":
        data = json.dumps(records[1]).encode()
    else:
        if damage == "missing_identity":
            del records[0]["identity"]
        elif damage == "missing_old":
            del records[0]["old"]
        elif damage == "version":
            records[0]["version"] = 99
        elif damage == "identity":
            records[0]["identity"] = [True, -1, "file", 0]
        elif damage == "null":
            records[0]["identity"] = None
        data = "\n".join(json.dumps(record) for record in records).encode()
    log.identity_path.write_bytes(data)
    return original


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("replacement", ["original", "file", "directory"])
@pytest.mark.parametrize(
    "damage",
    [
        "truncate",
        "empty",
        "missing_record",
        "missing_identity",
        "missing_old",
        "version",
        "identity",
        "null",
    ],
)
def test_identity_corruption_aborts_batch_and_allows_repair(
    tmp_path, mode, replacement, damage
):
    """I-01..I-05,I-08: corrupted first record stops even the valid second move."""
    log, pairs = renamed_batch(tmp_path)
    old, new = pairs[0]
    saved = tmp_path / "saved"
    if replacement != "original":
        new.rename(saved)
        if replacement == "file":
            new.write_text("replacement", encoding="utf-8")
        else:
            new.mkdir()
            (new / "child").write_text("replacement", encoding="utf-8")
    original = corrupt_sidecar(log, damage)
    before = state_bytes(log)
    with pytest.raises((OSError, ValueError)):
        run_restore(log, pairs, mode)
    after = state_bytes(log)
    assert after["history.log"] == before["history.log"]
    assert after["last.log"] == before["last.log"]
    assert after["undo.json"] == before["undo.json"]
    assert all(not old.exists() and new.exists() for old, new in pairs)
    assert pairs[1][1].read_text() == "payload-1"
    if replacement == "original":
        assert new.read_text() == "payload-0"
    else:
        target = new if replacement == "file" else new / "child"
        assert target.read_text() == "replacement"
        assert saved.read_text() == "payload-0"
    log.identity_path.write_bytes(original)
    result = run_restore(log, pairs, mode)
    assert pairs[1][0].read_text() == "payload-1"
    if replacement == "original":
        assert len(result.success) == 2 and not result.failed
        assert old.read_text() == "payload-0"
        assert log.undo.load().cursor == "Done"
    else:
        assert len(result.success) == 1 and len(result.failed) == 1
        assert target.read_text() == "replacement"
        assert saved.read_text() == "payload-0"
        assert len(log.restore_snapshot().entries) == 1


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "fault", ["directory", "permission", "read_disappeared", "dangling"]
)
def test_identity_read_failure_preserves_replacement(
    tmp_path, monkeypatch, mode, fault
):
    """I-06,I-09: unreadable existing entries never become legacy logs."""
    log, pairs = renamed_batch(tmp_path, 1)
    old, new = pairs[0]
    saved = tmp_path / "saved"
    new.rename(saved)
    new.write_text("replacement", encoding="utf-8")
    before = state_bytes(log)
    if fault in ("permission", "read_disappeared"):
        read_bytes = Path.read_bytes

        def denied(path):
            if path == log.identity_path:
                error = PermissionError if fault == "permission" else FileNotFoundError
                raise error("identity read denied")
            return read_bytes(path)

        monkeypatch.setattr(Path, "read_bytes", denied)
    else:
        log.identity_path.unlink()
        if fault == "directory":
            log.identity_path.mkdir()
        else:
            try:
                log.identity_path.symlink_to(tmp_path / "missing")
            except OSError as exc:
                pytest.skip(f"symlink unavailable: {exc}")
    with pytest.raises((OSError, ValueError)):
        run_restore(log, pairs, mode)
    assert state_bytes(log) == before
    assert new.read_text() == "replacement" and saved.read_text() == "payload-0"
    assert not old.exists()


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("action", ["none", "diagnostic", "append"])
def test_legacy_compatibility_survives_diagnostics_and_append(tmp_path, mode, action):
    """I-07,I-10,I-11: adding new identities preserves legacy provenance."""
    log, pairs = renamed_batch(tmp_path, 1)
    log.identity_path.unlink()
    if action == "diagnostic":
        log.record_error("diagnostic")
    elif action == "append":
        old, new = tmp_path / "extra-old", tmp_path / "extra-new"
        old.write_text("extra", encoding="utf-8")
        assert Renamer(log).run([(str(old), str(new))]).success
        pairs.append((old, new))
    result = run_restore(log, pairs, mode)
    assert len(result.success) == len(pairs) and not result.failed
    assert result.identity_warnings
    assert pairs[0][0].read_text() == "payload-0"
    assert log.undo.load().cursor == "Done"


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("damage", ["missing_identity", "null", "version", "empty"])
def test_archived_identity_damage_aborts_before_moving(tmp_path, damage, mode):
    log, pairs = renamed_batch(tmp_path)
    log.begin_session()
    state = json.loads(log.undo_path.read_bytes())
    if damage == "empty":
        log.undo_path.write_bytes(b"")
    else:
        entry = state["sessions"][0]["entries"][0]
        if damage == "missing_identity":
            del entry["identity"]
        elif damage == "null":
            entry["identity"] = None
        else:
            state["version"] = 99
        log.undo_path.write_text(json.dumps(state), encoding="utf-8")
    before = state_bytes(log)
    with pytest.raises(ValueError):
        run_restore(log, pairs, mode)
    assert state_bytes(log) == before
    assert all(
        new.read_text() == f"payload-{i}" and not old.exists()
        for i, (old, new) in enumerate(pairs)
    )


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("count", [1, 3])
def test_restore_state_failure_reports_actual_moves(tmp_path, monkeypatch, mode, count):
    """S-02,S-03: only the undo save after a real move fails."""
    log, pairs = renamed_batch(tmp_path, count)
    real_save = UndoStore.save
    calls = 0

    def fail_after_restore_move(store, state):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise PermissionError("undo replace denied")
        return real_save(store, state)

    monkeypatch.setattr(UndoStore, "save", fail_after_restore_move)
    result = run_restore(log, pairs, mode)
    assert len(result.success) == count
    assert result.state_errors and "undo replace denied" in result.state_errors[0]
    moved_old, actual = result.success[0]
    assert Path(actual).read_text(encoding="utf-8").startswith("payload-")
    assert not Path(moved_old).exists()
    assert not result.log_errors


def test_restore_state_failure_and_move_failure_are_reported_together(
    tmp_path, monkeypatch
):
    """S-04: a failed item and a moved item retain separate outcomes."""
    log, pairs = renamed_batch(tmp_path, 2)
    pairs[0][1].rename(tmp_path / "saved")
    pairs[0][1].write_text("replacement", encoding="utf-8")
    real_save = UndoStore.save
    calls = 0

    def fail_after_first_move(store, state):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise PermissionError("undo write denied")
        return real_save(store, state)

    monkeypatch.setattr(UndoStore, "save", fail_after_first_move)
    result = restore(log)
    assert len(result.success) == 1 and len(result.failed) == 1
    assert result.state_errors and "undo write denied" in result.state_errors[0]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("damage", ["truncate", "version", "directory"])
def test_cli_identity_failure_aborts_all_modes(
    tmp_path, isolated_config, monkeypatch, capsys, mode, damage
):
    from onomedit import cli

    log, pairs = renamed_batch(tmp_path, log_dir=config.log_dir())
    before = state_bytes(log)
    if damage == "directory":
        log.identity_path.unlink()
        log.identity_path.mkdir()
    else:
        corrupt_sidecar(log, damage)
    args = ["--all"] if mode == "all" else ["--partial"] if mode == "partial" else []
    monkeypatch.setattr(
        "builtins.input", lambda: pytest.fail("must abort before confirmation")
    )
    assert cli.main(["restore", "--yes", *args]) == 1
    captured = capsys.readouterr()
    assert "身份校验失败" in captured.err
    assert "已中止" in captured.err and "0" in captured.err
    assert state_bytes(log) == before
    assert all(
        not old.exists() and new.read_text() == f"payload-{index}"
        for index, (old, new) in enumerate(pairs)
    )


def persistence_fault(monkeypatch, pairs, fail_after):
    """Keep preparation/early consumption real, then fail after N actual moves."""
    save = UndoStore.save
    evidence = SimpleNamespace(last_persisted=None, failures=0)

    def save_after_move(store, state):
        moved = sum(old.exists() and not new.exists() for old, new in pairs)
        if moved >= fail_after:
            evidence.failures += 1
            raise PermissionError("undo persist denied")
        save(store, state)
        evidence.last_persisted = store.read_bytes()

    monkeypatch.setattr(UndoStore, "save", save_after_move)
    return evidence


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("scenario", ["single", "many", "late", "mixed"])
def test_cli_partial_completion_keeps_moves_state_and_details(
    tmp_path, isolated_config, monkeypatch, capsys, fake_editor, mode, scenario
):
    """S-02..S-05: CLI reports actual targets and retained undo entries."""
    from onomedit import cli

    log, pairs = renamed_batch(
        tmp_path, 1 if scenario == "single" else 3, log_dir=config.log_dir()
    )
    if scenario == "mixed":
        pairs[0][1].rename(tmp_path / "saved")
        pairs[0][1].write_text("replacement", encoding="utf-8")
    evidence = persistence_fault(monkeypatch, pairs, 2 if scenario == "late" else 1)
    cfg = config.default_config()
    cfg.editor = fake_editor("truncate", str(len(pairs)))
    config.save_config(cfg)
    args = ["--all"] if mode == "all" else ["--partial"] if mode == "partial" else []
    assert cli.main(["restore", "--yes", *args]) == 1
    captured = capsys.readouterr()
    assert "恢复部分完成" in captured.out
    assert (
        "撤销状态持久化失败" in captured.err and "undo persist denied" in captured.err
    )
    assert "再次恢复前" in captured.err and "核对" in captured.err
    moved_pairs = pairs[1:] if scenario == "mixed" else pairs
    assert f"成功 {len(moved_pairs)}" in captured.out
    for index, (old, new) in enumerate(pairs):
        if scenario == "mixed" and index == 0:
            assert new.read_text() == "replacement" and not old.exists()
            assert "恢复源目录项已变化" in captured.err
        else:
            assert old.read_text() == f"payload-{index}" and not new.exists()
            assert str(old) in captured.err and str(new) in captured.err
    assert evidence.failures > 0
    assert log.undo.read_bytes() == evidence.last_persisted
    pending = log.restore_snapshot().entries
    assert len(pending) == len(pairs) - (1 if scenario == "late" else 0)


class GuiRoot:
    def __init__(self):
        self.scheduled = []
        self.destroyed = False

    def configure(self, **_values):
        pass

    def after(self, delay, callback):
        self.scheduled.append((delay, callback))

    def destroy(self):
        self.destroyed = True


class GuiStatus:
    text = ""

    def configure(self, **values):
        self.text = values["text"]


def gui_window(monkeypatch):
    from onomedit.gui.app import MainWindow, messagebox

    window = MainWindow.__new__(MainWindow)
    window.root = GuiRoot()
    window._status = GuiStatus()
    window.cfg = config.default_config()
    window.cfg.exit_after = True
    window._busy = False
    window.dialogs = []
    monkeypatch.setattr(
        messagebox,
        "showerror",
        lambda title, text, **_kw: window.dialogs.append((title, text)),
    )
    monkeypatch.setattr(
        messagebox,
        "askyesno",
        lambda _title, _text, **_kw: True,
    )
    return window


@pytest.mark.parametrize("scenario", ["single", "many", "late", "mixed"])
def test_gui_restore_partial_completion_keeps_window_and_details(
    tmp_path, isolated_config, monkeypatch, scenario
):
    """S-06: real restore -> GUI handler, exit_after enabled."""
    log, pairs = renamed_batch(
        tmp_path, 1 if scenario == "single" else 3, log_dir=config.log_dir()
    )
    if scenario == "mixed":
        pairs[0][1].rename(tmp_path / "saved")
        pairs[0][1].write_text("replacement", encoding="utf-8")
    evidence = persistence_fault(monkeypatch, pairs, 2 if scenario == "late" else 1)
    window = gui_window(monkeypatch)
    window._restore_last()
    assert "恢复部分完成" in window._status.text
    assert not window.root.destroyed and not window.root.scheduled
    assert not window._busy
    title, details = window.dialogs[-1]
    assert "恢复" in title and "完成" not in title
    assert "撤销状态持久化失败" in details and "undo persist denied" in details
    assert "再次恢复前" in details and "核对" in details
    for index, (old, new) in enumerate(pairs):
        if scenario == "mixed" and index == 0:
            assert "恢复源目录项已变化" in details and new.read_text() == "replacement"
        else:
            assert old.read_text() == f"payload-{index}" and not new.exists()
            assert str(old) in details and str(new) in details
    assert log.undo.read_bytes() == evidence.last_persisted


@pytest.mark.parametrize("failure", ["identity", "read", "timeout"])
def test_gui_abort_retains_error_details_and_sources(
    tmp_path, isolated_config, monkeypatch, failure
):
    from onomedit.core.editor import EditorTimeoutError

    window = gui_window(monkeypatch)
    log, pairs = renamed_batch(tmp_path, log_dir=config.log_dir())
    valid_identity = log.identity_path.read_bytes()
    before = state_bytes(log)
    if failure == "identity":
        corrupt_sidecar(log, "truncate")
        window._restore_last()
    elif failure == "read":
        log.identity_path.unlink()
        log.identity_path.mkdir()
        window._restore_last()
    else:
        window._busy = True
        window._finish_with_error(EditorTimeoutError("编辑器超时，已中止"))
    assert "已中止" in window._status.text
    assert window.dialogs and "已中止" in window.dialogs[-1][1]
    assert "完成" not in window.dialogs[-1][0]
    assert not window._busy and not window.root.scheduled
    assert state_bytes(log) == before
    assert all(
        new.read_text() == f"payload-{i}" and not old.exists()
        for i, (old, new) in enumerate(pairs)
    )
    if failure == "identity":
        log.identity_path.write_bytes(valid_identity)
        window._restore_last()
        assert "恢复完成" in window._status.text
        assert all(
            old.read_text() == f"payload-{i}" and not new.exists()
            for i, (old, new) in enumerate(pairs)
        )
        assert log.undo.load().cursor == "Done"


@pytest.mark.parametrize("multi_tab", [False, True])
def test_gui_real_editor_timeout_cleans_up_and_keeps_sources(
    tmp_path, isolated_config, monkeypatch, fake_editor, multi_tab
):
    from onomedit.core.editor import EditorTimeoutError

    window = gui_window(monkeypatch)
    source = tmp_path / "source.txt"
    source.write_text("source payload", encoding="utf-8")
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    window.cfg.editor = fake_editor("sleep", "0.3")
    window.cfg.editor_timeout = 0.03
    window.cfg.multi_tab = multi_tab
    pipeline = RenamePipeline(window.cfg, temp_dir=temp_dir)
    window._busy = True
    with pytest.raises(EditorTimeoutError) as error:
        pipeline.prepare_plan([str(source)])
    window._finish_with_error(error.value)
    assert "超时" in window._status.text and "已中止" in window._status.text
    assert "超时" in window.dialogs[-1][1]
    assert source.read_text() == "source payload" and list(temp_dir.iterdir()) == []
    assert not window._busy and not window.root.scheduled


def test_legacy_archive_explicit_null_remains_compatible(tmp_path):
    log, pairs = renamed_batch(tmp_path, 1)
    log.identity_path.unlink()
    log.begin_session()
    state = json.loads(log.undo_path.read_bytes())
    entry = state["sessions"][0]["entries"][0]
    assert entry["identity"] is None
    del entry["legacy_identity"]  # Python 0.2.2 archive format.
    log.undo_path.write_text(json.dumps(state), encoding="utf-8")
    result = restore(log)
    assert result.identity_warnings and result.success == [
        (str(pairs[0][1]), str(pairs[0][0]))
    ]
    assert pairs[0][0].read_text() == "payload-0"


def test_restore_reports_actual_numbered_target_and_ordinary_log_error(
    tmp_path, monkeypatch
):
    from onomedit.core.restore_report import restore_report

    log, pairs = renamed_batch(tmp_path, 2)
    pairs[0][1].rename(tmp_path / "saved")
    pairs[0][1].write_text("replacement", encoding="utf-8")
    pairs[1][0].write_text("occupied", encoding="utf-8")
    persistence_fault(monkeypatch, pairs, 1)

    def fail_diagnostic(_message):
        raise PermissionError("diagnostic log denied")

    monkeypatch.setattr(log, "record_error", fail_diagnostic)
    result = restore(log)
    summary, details = restore_report(result)
    actual = tmp_path / "a1 (1)"
    assert result.success == [(str(pairs[1][1]), str(actual))]
    assert actual.read_text() == "payload-1" and pairs[1][0].read_text() == "occupied"
    assert "部分完成" in summary and str(actual) in "\n".join(details)
    assert len(result.failed) == len(result.state_errors) == len(result.log_errors) == 1
    assert "diagnostic log denied" in result.log_errors[0]
    assert "undo persist denied" in result.state_errors[0]


def test_successful_restore_with_only_diagnostic_error_has_no_state_error(
    tmp_path, monkeypatch
):
    log, pairs = renamed_batch(tmp_path, 2)
    pairs[0][1].rename(tmp_path / "saved")
    pairs[0][1].write_text("replacement", encoding="utf-8")

    def fail_diagnostic(_message):
        raise PermissionError("diagnostic log denied")

    monkeypatch.setattr(log, "record_error", fail_diagnostic)
    result = restore(log)
    assert len(result.success) == len(result.failed) == len(result.log_errors) == 1
    assert result.state_errors == []
    assert log.restore_snapshot().pairs == [(str(pairs[0][0]), str(pairs[0][1]))]


@pytest.mark.parametrize("mode", MODES)
def test_cli_subprocess_state_replace_failure_after_real_moves(
    tmp_path, isolated_config, fake_editor, mode
):
    """S-05: actual CLI process, atomic replacement fault after real moves."""
    log, pairs = renamed_batch(tmp_path, log_dir=config.log_dir())
    with log.operation_lock():
        log._materialize_restore(log._restore_snapshot(False))
    before = state_bytes(log)
    cfg = config.default_config()
    cfg.editor = fake_editor("truncate", "2")
    config.save_config(cfg)
    script = """
import os, sys
from pathlib import Path
from onomedit import cli
from onomedit.core import config
from onomedit.core.logger import RenameLogger
undo = RenameLogger(config.log_dir()).undo_path
real_replace = os.replace
def fail_after_move(source, target):
    if Path(target) == undo and Path(sys.argv[1]).exists():
        raise PermissionError("atomic undo replacement denied")
    return real_replace(source, target)
os.replace = fail_after_move
raise SystemExit(cli.main(sys.argv[2:]))
"""
    args = ["--all"] if mode == "all" else ["--partial"] if mode == "partial" else []
    completed = subprocess.run(
        [sys.executable, "-c", script, str(pairs[1][0]), "restore", "--yes", *args],
        capture_output=True,
        encoding="utf-8",
        timeout=10,
    )
    assert completed.returncode == 1
    assert "恢复部分完成" in completed.stdout
    assert "atomic undo replacement denied" in completed.stderr
    assert "再次恢复前" in completed.stderr
    for index, (old, new) in enumerate(pairs):
        assert old.read_text() == f"payload-{index}" and not new.exists()
        assert str(old) in completed.stderr and str(new) in completed.stderr
    assert state_bytes(log) == before
    assert len(log.restore_snapshot().entries) == 2
    assert not list(log.log_dir.glob(".onomedit-undo-*"))


@pytest.mark.parametrize("operation", ["rename", "partial"])
@pytest.mark.parametrize("multi_tab", [False, True])
def test_cli_subprocess_timeout_preserves_files_and_cleans_temp(
    tmp_path, isolated_config, fake_editor, operation, multi_tab
):
    log, pairs = renamed_batch(tmp_path, 1, log_dir=config.log_dir())
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    before = state_bytes(log)
    cfg = config.default_config()
    cfg.editor = fake_editor("sleep", "0.3")
    cfg.editor_timeout = 0.03
    cfg.multi_tab = multi_tab
    cfg.temp_dir = str(temp_dir)
    config.save_config(cfg)
    args = (
        ["restore", "--partial"]
        if operation == "partial"
        else ["rename", str(pairs[0][1])]
    )
    completed = subprocess.run(
        [sys.executable, "-m", "onomedit", *args],
        capture_output=True,
        encoding="utf-8",
        timeout=10,
    )
    assert completed.returncode == 1
    assert "超时" in completed.stderr and "已中止" in completed.stderr
    assert state_bytes(log) == before
    assert not pairs[0][0].exists() and pairs[0][1].read_text() == "payload-0"
    assert list(temp_dir.iterdir()) == []


@pytest.mark.parametrize("mode", MODES)
def test_legacy_append_checks_new_record_identity(tmp_path, mode):
    log, pairs = renamed_batch(tmp_path, 1)
    log.identity_path.unlink()
    old, new = tmp_path / "extra-old", tmp_path / "extra-new"
    old.write_text("extra payload", encoding="utf-8")
    assert Renamer(log).run([(str(old), str(new))]).success
    new.rename(tmp_path / "saved-extra")
    new.write_text("replacement", encoding="utf-8")
    pairs.append((old, new))
    result = run_restore(log, pairs, mode)
    assert len(result.success) == len(result.failed) == 1
    assert result.identity_warnings
    assert pairs[0][0].read_text() == "payload-0"
    assert not old.exists() and new.read_text() == "replacement"
    assert (tmp_path / "saved-extra").read_text() == "extra payload"
    assert log.restore_snapshot().pairs == [(str(old), str(new))]


def test_legacy_append_migrates_history_and_unmatched_last_records(tmp_path):
    log = RenameLogger(tmp_path / "logs")
    log.history_path.parent.mkdir(parents=True)
    archived, archived_new = tmp_path / "archived", tmp_path / "archived-new"
    current, current_new = tmp_path / "current", tmp_path / "current-new"
    log.history_path.write_text(f"{archived}<-->{archived_new}\n", encoding="utf-8")
    log.last_path.write_text(f"{current}<-->{current_new}\n", encoding="utf-8")
    archived_new.write_text("archived payload", encoding="utf-8")
    current_new.write_text("current payload", encoding="utf-8")
    added_old, added_new = tmp_path / "added", tmp_path / "added-new"
    added_new.write_text("added payload", encoding="utf-8")

    log.record(str(added_old), str(added_new))
    result = restore(log)

    assert result.success == [
        (str(added_new), str(added_old)),
        (str(current_new), str(current)),
    ]
    assert archived_new.read_text() == "archived payload"
    assert current.read_text() == "current payload"
    assert added_old.read_text() == "added payload"
    assert log.undo.load().cursor == "Done"


def test_cli_rename_reports_corrupt_identity_during_session_init(
    tmp_path, isolated_config, capsys
):
    from onomedit import cli

    source = tmp_path / "source"
    source.write_text("payload", encoding="utf-8")
    log, _pairs = renamed_batch(tmp_path, 1, log_dir=config.log_dir())
    corrupt_sidecar(log, "truncate")
    cfg = config.default_config()
    cfg.open_editor = False
    config.save_config(cfg)

    assert cli.main(["rename", str(source)]) == 1
    assert "身份校验失败" in capsys.readouterr().err
    assert source.read_text() == "payload"


@pytest.mark.parametrize("mode", ["skip", "confirmation"])
def test_gui_rename_reports_corrupt_identity_during_session_init(
    tmp_path, isolated_config, monkeypatch, mode
):
    from onomedit.gui.app import MainWindow, messagebox
    from onomedit.gui.listview import ListWindow

    log, _pairs = renamed_batch(tmp_path, 1, log_dir=config.log_dir())
    corrupt_sidecar(log, "truncate")
    errors = []
    monkeypatch.setattr(
        messagebox, "showerror", lambda title, text, **_kw: errors.append((title, text))
    )
    source, target = tmp_path / "source", tmp_path / "target"
    source.write_text("payload", encoding="utf-8")
    window = MainWindow.__new__(MainWindow)
    window._busy = False
    window.root = GuiRoot()
    window._status = GuiStatus()
    window.cfg = config.default_config()
    if mode == "skip":
        window._show_list(
            [(str(source), str(target))],
            str(tmp_path),
            dry_run=False,
            skip_confirmation=True,
        )
    else:
        window = ListWindow.__new__(ListWindow)
        window.pairs = [(str(source), str(target))]
        window._executed = False
        window._status = GuiStatus()
        window._selected = lambda: [0]
        window.on_done = None
        window.after = lambda *_args: pytest.fail(
            "failed initialization must not close"
        )
        window._execute()
    assert errors and "身份校验失败" in errors[-1][1]
    assert "已中止" in window._status.text
    assert source.read_text() == "payload" and not target.exists()
