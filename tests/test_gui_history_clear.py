import tkinter as tk

import pytest

from onomedit.core import config
from onomedit.core.logger import RenameLogger
from onomedit.i18n import get_language, set_language, tr


@pytest.fixture(autouse=True)
def restore_language():
    previous = get_language()
    yield
    set_language(previous)


@pytest.fixture
def gui_window(monkeypatch):
    from onomedit.gui import app

    window = app.MainWindow.__new__(app.MainWindow)
    window.root = tk.Tcl()
    window.cfg = config.default_config()
    window._status = type(
        "Status",
        (),
        {"configure": lambda self, **kw: setattr(self, "text", kw["text"])},
    )()
    return app, window


@pytest.mark.parametrize(
    "language, prompt, cancelled",
    [
        ("zh-CN", "确认清空历史记录及撤销数据？此操作无法撤销。", "已取消清空历史"),
        (
            "en-US",
            "Clear rename history and undo data? This cannot be undone.",
            "History clear cancelled",
        ),
    ],
)
def test_clear_history_cancel_keeps_log_files(
    tmp_path, monkeypatch, gui_window, language, prompt, cancelled
):
    app, window = gui_window
    monkeypatch.setattr(app.config_mod, "log_dir", lambda: tmp_path)
    logger = RenameLogger(tmp_path)
    logger.log_dir.mkdir(parents=True, exist_ok=True)
    for path in (
        logger.last_path,
        logger.history_path,
        logger.error_path,
        logger.identity_path,
        logger.undo_path,
    ):
        path.write_text("preserve me", encoding="utf-8")
    before = {path: path.read_bytes() for path in tmp_path.iterdir()}
    dialogs = []
    set_language(language)
    monkeypatch.setattr(
        app.messagebox,
        "askyesno",
        lambda title, message, **kw: dialogs.append((title, message)) or False,
    )
    window._clear_history()
    assert dialogs == [(tr("清除历史"), prompt)]
    assert window._status.text == cancelled
    assert {path: path.read_bytes() for path in tmp_path.iterdir()} == before


@pytest.mark.parametrize(
    "language, success", [("zh-CN", "历史记录已清空"), ("en-US", "History cleared")]
)
def test_clear_history_confirmation_calls_logger_and_reports_success(
    tmp_path, monkeypatch, gui_window, language, success
):
    app, window = gui_window
    monkeypatch.setattr(app.config_mod, "log_dir", lambda: tmp_path)
    calls = []
    monkeypatch.setattr(
        RenameLogger, "clear_history", lambda self: calls.append(self.log_dir)
    )
    monkeypatch.setattr(app.messagebox, "askyesno", lambda *args, **kw: True)
    set_language(language)
    window._clear_history()
    assert calls == [tmp_path]
    assert window._status.text == success


@pytest.mark.parametrize("language", ["zh-CN", "en-US"])
def test_clear_history_oserror_reports_path_in_status_and_dialog(
    tmp_path, monkeypatch, gui_window, language
):
    app, window = gui_window
    error = OSError(f"cannot clear {tmp_path / 'history.log'}")
    monkeypatch.setattr(
        RenameLogger, "clear_history", lambda self: (_ for _ in ()).throw(error)
    )
    monkeypatch.setattr(app.config_mod, "log_dir", lambda: tmp_path)
    monkeypatch.setattr(app.messagebox, "askyesno", lambda *args, **kw: True)
    dialogs = []
    monkeypatch.setattr(
        app.messagebox,
        "showerror",
        lambda title, message, **kw: dialogs.append((title, message)),
    )
    set_language(language)
    window._clear_history()
    assert str(error) in window._status.text
    assert dialogs == [(tr("清除历史失败"), str(error))]


@pytest.mark.parametrize(
    "language, label", [("zh-CN", "清除历史"), ("en-US", "Clear history")]
)
def test_main_window_clear_history_button_invokes_action(monkeypatch, language, label):
    from onomedit.gui import app

    class Widget:
        instances = []

        def __init__(self, *_args, **kwargs):
            self.kwargs = kwargs
            self.instances.append(self)

        def pack(self, **_kwargs):
            pass

        def configure(self, **_kwargs):
            pass

        def insert(self, *_args):
            pass

        def delete(self, *_args):
            pass

        def set(self, *_args):
            pass

        def yview(self, *_args):
            pass

        def invoke(self):
            self.kwargs["command"]()

    class Root:
        def title(self, *_args):
            pass

        def iconphoto(self, *_args):
            pass

        def geometry(self, *_args):
            pass

    monkeypatch.setattr(app.tk, "PhotoImage", lambda **_kwargs: object())
    monkeypatch.setattr(app.tk, "Listbox", Widget)
    monkeypatch.setattr(app.tk, "StringVar", lambda **_kwargs: Widget())
    monkeypatch.setattr(app.tk, "BooleanVar", lambda **_kwargs: Widget())
    for name in (
        "Frame",
        "LabelFrame",
        "Scrollbar",
        "Button",
        "Label",
        "Combobox",
        "Checkbutton",
        "Spinbox",
    ):
        monkeypatch.setattr(app.ttk, name, Widget)

    cfg = config.default_config()
    cfg.language = language
    set_language(language)
    window = app.MainWindow.__new__(app.MainWindow)
    window.root = Root()
    window.cfg = cfg
    window.paths = []
    window._busy = False
    window._listed_depth = None
    calls = []
    window._clear_history = lambda: calls.append(True)
    window._build()
    button = next(
        widget
        for widget in app.ttk.Button.instances
        if widget.kwargs.get("text") == label
    )
    button.invoke()
    assert calls == [True]


def test_close_window_blocked_while_busy_and_allowed_when_idle(monkeypatch):
    from onomedit.gui import app

    destroyed = []

    class Root:
        def destroy(self):
            destroyed.append(True)

    window = app.MainWindow.__new__(app.MainWindow)
    window.root = Root()
    window._busy = True
    window._status = type(
        "Status",
        (),
        {"configure": lambda self, **kw: setattr(self, "text", kw["text"])},
    )()

    window._on_close()
    assert destroyed == []
    assert "操作进行中" in window._status.text

    window._busy = False
    window._on_close()
    assert destroyed == [True]


def test_busy_guards_block_restore_and_clear_history(tmp_path, monkeypatch, gui_window):
    app, window = gui_window
    window._busy = True
    monkeypatch.setattr(app.config_mod, "log_dir", lambda: tmp_path)
    monkeypatch.setattr(
        app.messagebox,
        "askyesno",
        lambda *_args, **_kw: pytest.fail("must not prompt while busy"),
    )
    monkeypatch.setattr(
        RenameLogger,
        "clear_history",
        lambda self: pytest.fail("must not clear history while busy"),
    )
    monkeypatch.setattr(
        RenameLogger,
        "restore_snapshot",
        lambda self: pytest.fail("must not read restore snapshot while busy"),
    )

    window._restore_last()
    window._clear_history()


@pytest.mark.parametrize(
    "language, cancelled",
    [("zh-CN", "已取消恢复"), ("en-US", "Restore cancelled")],
)
def test_gui_restore_last_asks_confirmation_and_cancels_cleanly(
    tmp_path, monkeypatch, gui_window, language, cancelled
):
    app, window = gui_window
    window._busy = False
    log_dir = tmp_path / "logs"
    monkeypatch.setattr(app.config_mod, "log_dir", lambda: log_dir)
    old = tmp_path / "old.txt"
    new = tmp_path / "new.txt"
    new.write_text("payload", encoding="utf-8")
    logger = RenameLogger(log_dir)
    logger.begin_session()
    logger.record(str(old), str(new))

    dialogs = []
    set_language(language)
    monkeypatch.setattr(
        app.messagebox,
        "askyesno",
        lambda title, message, **kw: dialogs.append((title, message)) or False,
    )

    window._restore_last()
    assert len(dialogs) == 1
    assert "1" in dialogs[0][1]
    assert window._status.text == cancelled
    assert not old.exists() and new.read_text(encoding="utf-8") == "payload"
