from types import SimpleNamespace

import pytest

from onomedit.core import config
from onomedit.i18n import get_language, set_language


@pytest.fixture(autouse=True)
def restore_language():
    previous = get_language()
    set_language("zh-CN")
    yield
    set_language(previous)


class GuiRoot:
    def configure(self, **_kwargs):
        pass


class GuiStatus:
    def configure(self, **kwargs):
        self.text = kwargs["text"]


def _template_outcome(*, requested=None):
    requested = requested or ("/batch/edited-target.txt",)
    actual = ("/batch/actual-target.txt",)
    return SimpleNamespace(
        template_detected=True,
        template_plan=SimpleNamespace(
            editable_lines=("edited-${stem}",),
            requested_targets=requested,
            actual_targets=actual,
            statuses=("conflict-resolved",),
            execution_pairs=(("/batch/source.txt", actual[0]),),
        ),
        pairs=(("/batch/source.txt", actual[0]),),
    )


def test_template_confirmation_cannot_be_skipped_when_config_requests_it(monkeypatch):
    from onomedit.gui import app

    created = []
    monkeypatch.setattr(
        app, "ListWindow", lambda *args, **kwargs: created.append((args, kwargs))
    )
    window = app.MainWindow.__new__(app.MainWindow)
    window._busy = True
    window.root = GuiRoot()
    window._status = GuiStatus()
    window.cfg = config.default_config()
    outcome = _template_outcome()
    pipeline = object()

    window._show_list(
        outcome.pairs,
        "/batch",
        dry_run=False,
        skip_confirmation=True,
        pipeline=pipeline,
        outcome=outcome,
    )

    assert len(created) == 1
    assert created[0][1]["pipeline"] is pipeline
    assert created[0][1]["outcome"] is outcome
    assert created[0][1]["dry_run"] is False


def test_editor_and_direct_rules_both_use_shared_plan_entry(monkeypatch, tmp_path):
    from onomedit.gui import app

    calls = []
    outcome = _template_outcome()

    class Pipeline:
        def __init__(self, *_args, **_kwargs):
            pass

        def plan_editor_mode(self, paths):
            calls.append(("plan", paths))
            return outcome

        def prepare_plan(self, *_args, **_kwargs):
            raise AssertionError("GUI flows must use the shared planning entry")

    class Thread:
        def __init__(self, *, target, daemon):
            assert daemon is True
            self.target = target

        def start(self):
            self.target()

    class Value:
        def __init__(self, value):
            self.value = value

        def get(self):
            return self.value

    class Root(GuiRoot):
        def after(self, _delay, callback):
            callback()

    cfg = config.default_config()
    monkeypatch.setattr(app.config_mod, "load_config", lambda: cfg)
    monkeypatch.setattr(app.config_mod, "validate_config", lambda _cfg: None)
    monkeypatch.setattr(app, "RenamePipeline", Pipeline)
    monkeypatch.setattr(app.threading, "Thread", Thread)
    for no_editor in (False, True):
        window = app.MainWindow.__new__(app.MainWindow)
        window._busy = False
        window._listed_depth = 0
        window.root = Root()
        window._status = GuiStatus()
        window.paths = [str(tmp_path / "source.txt")]
        window.cfg = cfg
        window.path_type_var = Value(cfg.path_type)
        window.depth_var = Value("0")
        window.depth_spin = SimpleNamespace(focus_set=lambda: None)
        window.listbox = SimpleNamespace(
            get=lambda *_args: (str(tmp_path / "source.txt"),)
        )
        window._refresh = lambda **_kwargs: 0
        shown = []
        window._show_list = lambda *args, **kwargs: shown.append((args, kwargs))

        window._start(no_editor=no_editor)

        assert shown[0][1]["outcome"] is outcome
        assert shown[0][1]["pipeline"] is not None
    assert calls == [
        ("plan", [str(tmp_path / "source.txt")]),
        ("plan", [str(tmp_path / "source.txt")]),
    ]


def test_cancelling_template_confirmation_does_not_execute_or_change_files(tmp_path):
    from onomedit.gui import listview

    source = tmp_path / "source.txt"
    source.write_text("payload", encoding="utf-8")
    calls = []

    class Pipeline:
        def execute_plan(self, *_args, **_kwargs):
            calls.append("execute")

    window = listview.ListWindow.__new__(listview.ListWindow)
    window.pipeline = Pipeline()
    window.outcome = _template_outcome()
    window.pairs = list(window.outcome.pairs)
    window.dry_run = False
    window.on_cancel = lambda: calls.append("cancel")
    window._executed = False
    window.destroy = lambda: calls.append("destroy")
    window._on_close()

    assert calls == ["cancel", "destroy"]
    assert source.read_text(encoding="utf-8") == "payload"


def test_confirmation_executes_selected_frozen_indexes_without_replanning(
    monkeypatch,
):
    from onomedit.core.pipeline import RenameResult
    from onomedit.gui import listview

    outcome = _template_outcome()
    calls = []

    class Pipeline:
        def plan_editor_mode(self, *_args, **_kwargs):
            raise AssertionError("confirmation must not reevaluate or replan")

        def execute_plan(self, actual_outcome, *, confirmed, selected_indexes):
            calls.append((actual_outcome, confirmed, selected_indexes))
            return RenameResult()

    class Log:
        def begin_session(self):
            pass

    monkeypatch.setattr(listview, "RenameLogger", lambda *_args: Log())
    monkeypatch.setattr(listview.config_mod, "log_dir", lambda: ".")
    window = listview.ListWindow.__new__(listview.ListWindow)
    window.pipeline = Pipeline()
    window.outcome = outcome
    window.dry_run = False
    window.pairs = list(outcome.pairs)
    window._selected = lambda: [1, 0]
    window._status = GuiStatus()
    window._executed = False
    window.on_done = None
    window.after = lambda *_args: None
    window.destroy = lambda: None

    window._execute()

    assert calls == [(outcome, True, [1, 0])]
    assert window._executed is True


def test_preview_confirmation_window_cannot_execute():
    from onomedit.gui import listview

    called = []

    class Pipeline:
        def execute_plan(self, *_args, **_kwargs):
            called.append("execute")

    window = listview.ListWindow.__new__(listview.ListWindow)
    window.dry_run = True
    window.pipeline = Pipeline()
    window.outcome = _template_outcome()
    window.pairs = list(window.outcome.pairs)
    window._selected = lambda: [0]
    window._status = GuiStatus()
    window._execute()

    assert called == []
    assert "未执行" in window._status.text


def test_template_rows_show_required_fields_with_horizontal_scroll(monkeypatch):
    from onomedit.gui import listview

    set_language("en-US")

    class Widget:
        def __init__(self, *_args, **kwargs):
            self.kwargs = kwargs
            self.options = {}
            self.rows = []
            self.headings = {}
            self.widths = {}
            if kwargs.get("orient"):
                scrollbars.append(kwargs["orient"])
            if "columns" in kwargs:
                self.columns = kwargs["columns"]
                tree_widget.append(self)

        def configure(self, **kwargs):
            self.options.update(kwargs)

        def heading(self, col, **kwargs):
            self.headings[col] = kwargs["text"]

        def column(self, col, **kwargs):
            self.widths[col] = kwargs["width"]

        def insert(self, *_args, **kwargs):
            self.rows.append(kwargs["values"])

        def pack(self, **_kwargs):
            pass

        def bind(self, *_args):
            pass

        def yview(self, *_args):
            pass

        def xview(self, *_args):
            pass

        def set(self, *_args):
            pass

    scrollbars = []
    tree_widget = []
    for name in ("Frame", "Button", "Label", "Scrollbar"):
        monkeypatch.setattr(listview.ttk, name, Widget)
    monkeypatch.setattr(listview.ttk, "Treeview", Widget)
    outcome = _template_outcome()
    window = listview.ListWindow.__new__(listview.ListWindow)
    window.outcome = outcome
    window.pairs = list(outcome.pairs)
    window.cfg = config.default_config()
    window.cfg.preview.diff = False
    window.cfg.preview.distance = False
    window.base = "/batch"
    window.dry_run = False
    window._build()

    tree = tree_widget[0]
    assert tree.columns == ["old", "template", "requested", "actual", "status"]
    assert tree.rows == [
        [
            "source.txt",
            "edited-${stem}",
            "edited-target.txt",
            "actual-target.txt",
            "Conflict resolved",
        ]
    ]
    assert "horizontal" in scrollbars
    assert tree.options["xscrollcommand"] is not None
    assert sum(tree.widths.values()) > 900
    assert window.execute_button.kwargs["state"] == "normal"

    window.dry_run = True
    window._build()
    assert window.execute_button.kwargs["state"] == "disabled"


def test_selected_template_row_with_occupied_destination_stops_before_any_move(
    tmp_path, monkeypatch
):
    from onomedit.core.pipeline import RenamePipeline
    from onomedit.gui import listview

    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    first.write_text("first", encoding="utf-8")
    second.write_text("second", encoding="utf-8")
    cfg = config.default_config()
    cfg.open_editor = False
    cfg.expand_subdirs = False
    pipeline = RenamePipeline(cfg, clipboard_text="")
    outcome = pipeline.plan_editor_mode(
        [str(first), str(second)], edited_lines=["second", "free-${stem}"]
    )
    errors = []
    monkeypatch.setattr(listview.config_mod, "log_dir", lambda: tmp_path / "logs")
    monkeypatch.setattr(
        listview.messagebox,
        "showerror",
        lambda title, text, **_kwargs: errors.append((title, text)),
    )
    window = listview.ListWindow.__new__(listview.ListWindow)
    window.pipeline = pipeline
    window.outcome = outcome
    window.dry_run = False
    window.pairs = list(outcome.pairs)
    window._selected = lambda: [0]
    window._status = GuiStatus()
    window._executed = False
    window.on_done = None
    window.after = lambda *_args: None
    window.destroy = lambda: None

    window._execute()

    assert isinstance(errors, list) and errors
    assert "selection leaves a target occupied" in errors[0][1]
    assert first.read_text(encoding="utf-8") == "first"
    assert second.read_text(encoding="utf-8") == "second"
    assert not (tmp_path / "free.txt").exists()
    assert window._executed is False


def test_start_open_editor_overrides_config_open_editor_false(monkeypatch, tmp_path):
    from onomedit.gui import app

    seen_open_editor = []

    class Pipeline:
        def __init__(self, cfg, **_kwargs):
            seen_open_editor.append(cfg.open_editor)

        def plan_editor_mode(self, _paths):
            return _template_outcome()

    class Thread:
        def __init__(self, *, target, daemon):
            self.target = target

        def start(self):
            self.target()

    class Value:
        def __init__(self, value):
            self.value = value

        def get(self):
            return self.value

    class Root(GuiRoot):
        def after(self, _delay, callback):
            callback()

    def load_cfg():
        cfg = config.default_config()
        cfg.open_editor = False
        return cfg

    monkeypatch.setattr(app.config_mod, "load_config", load_cfg)
    monkeypatch.setattr(app.config_mod, "validate_config", lambda _cfg: None)
    monkeypatch.setattr(app, "RenamePipeline", Pipeline)
    monkeypatch.setattr(app.threading, "Thread", Thread)

    window = app.MainWindow.__new__(app.MainWindow)
    window._busy = False
    window._listed_depth = 0
    window.root = Root()
    window._status = GuiStatus()
    window.paths = [str(tmp_path / "source.txt")]
    window.cfg = load_cfg()
    window.path_type_var = Value(window.cfg.path_type)
    window.depth_var = Value("0")
    window.depth_spin = SimpleNamespace(focus_set=lambda: None)
    window.listbox = SimpleNamespace(get=lambda *_args: (str(tmp_path / "source.txt"),))
    window._refresh = lambda **_kwargs: 0
    window._show_list = lambda *_args, **_kwargs: None

    window._start(no_editor=False)
    window._busy = False
    window._start(no_editor=True)

    assert seen_open_editor == [True, False]


@pytest.mark.parametrize(
    "language, expected",
    [
        ("zh-CN", ["就绪", "无变化", "已处理冲突"]),
        ("en-US", ["Ready", "Unchanged", "Conflict resolved"]),
    ],
)
def test_listview_localizes_template_status_without_changing_internal_keys(
    language, expected
):
    from onomedit.gui import listview

    set_language(language)
    internal_keys = ("ready", "unchanged", "conflict-resolved")
    assert [
        listview._localize_template_status(key) for key in internal_keys
    ] == expected


@pytest.mark.parametrize(
    "language, expected_title, expected_message",
    [
        (
            "zh-CN",
            "提示",
            "当前已关闭“应用规则（模板与自动规则）”，无法直接应用规则；请在设置中开启后再试",
        ),
        (
            "en-US",
            "Notice",
            "Apply rules (templates and automatic rules) is disabled; enable it in Settings before applying rules directly",
        ),
    ],
)
def test_direct_apply_rules_intercepted_when_apply_rules_false(
    monkeypatch, tmp_path, language, expected_title, expected_message
):
    from onomedit.gui import app

    set_language(language)
    warnings = []

    class Value:
        def __init__(self, value):
            self.value = value

        def get(self):
            return self.value

    def load_cfg():
        cfg = config.default_config()
        cfg.apply_rules = False
        return cfg

    def fail_pipeline(*_args, **_kwargs):
        raise AssertionError("RenamePipeline must not be called when intercepted")

    def fail_thread(*_args, **_kwargs):
        raise AssertionError("Worker thread must not be started when intercepted")

    monkeypatch.setattr(app.config_mod, "load_config", load_cfg)
    monkeypatch.setattr(app.config_mod, "validate_config", lambda _cfg: None)
    monkeypatch.setattr(app, "RenamePipeline", fail_pipeline)
    monkeypatch.setattr(app.threading, "Thread", fail_thread)
    monkeypatch.setattr(
        app.messagebox,
        "showwarning",
        lambda title, message, **kwargs: warnings.append((title, message, kwargs)),
    )

    window = app.MainWindow.__new__(app.MainWindow)
    window._busy = False
    window._listed_depth = 0
    window.root = GuiRoot()
    window._status = GuiStatus()
    window.paths = [str(tmp_path / "source.txt")]
    window.cfg = load_cfg()
    window.path_type_var = Value(window.cfg.path_type)
    window.depth_var = Value("0")
    window.depth_spin = SimpleNamespace(focus_set=lambda: None)
    window.listbox = SimpleNamespace(get=lambda *_args: (str(tmp_path / "source.txt"),))
    window._refresh = lambda **_kwargs: 0

    window._start(no_editor=True)

    assert window._busy is False
    assert window._status.text == expected_message
    assert warnings == [(expected_title, expected_message, {"parent": window.root})]


@pytest.mark.parametrize("dry_run", [False, True])
def test_editor_and_preview_still_proceed_when_apply_rules_false(
    monkeypatch, tmp_path, dry_run
):
    from onomedit.gui import app

    planned = []
    ordinary_outcome = SimpleNamespace(
        template_detected=False,
        template_plan=None,
        pairs=((str(tmp_path / "source.txt"), str(tmp_path / "source.txt")),),
    )

    class Pipeline:
        def __init__(self, cfg, **_kwargs):
            self.cfg = cfg

        def plan_editor_mode(self, paths):
            planned.append((self.cfg.apply_rules, paths))
            return ordinary_outcome

    class Thread:
        def __init__(self, *, target, daemon):
            self.target = target

        def start(self):
            self.target()

    class Value:
        def __init__(self, value):
            self.value = value

        def get(self):
            return self.value

    class Root(GuiRoot):
        def after(self, _delay, callback):
            callback()

    def load_cfg():
        cfg = config.default_config()
        cfg.apply_rules = False
        return cfg

    monkeypatch.setattr(app.config_mod, "load_config", load_cfg)
    monkeypatch.setattr(app.config_mod, "validate_config", lambda _cfg: None)
    monkeypatch.setattr(app, "RenamePipeline", Pipeline)
    monkeypatch.setattr(app.threading, "Thread", Thread)
    monkeypatch.setattr(
        app.messagebox,
        "showwarning",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("Editor and preview flows must not be intercepted")
        ),
    )

    window = app.MainWindow.__new__(app.MainWindow)
    window._busy = False
    window._listed_depth = 0
    window.root = Root()
    window._status = GuiStatus()
    window.paths = [str(tmp_path / "source.txt")]
    window.cfg = load_cfg()
    window.path_type_var = Value(window.cfg.path_type)
    window.depth_var = Value("0")
    window.depth_spin = SimpleNamespace(focus_set=lambda: None)
    window.listbox = SimpleNamespace(get=lambda *_args: (str(tmp_path / "source.txt"),))
    window._refresh = lambda **_kwargs: 0
    shown = []
    window._show_list = lambda *args, **kwargs: shown.append((args, kwargs))

    window._start(no_editor=False, dry_run=dry_run)

    assert planned == [(False, [str(tmp_path / "source.txt")])]
    assert len(shown) == 1
    assert shown[0][1]["dry_run"] is dry_run


def test_settings_window_syncs_auto_rules_state_and_preserves_value_on_save(
    monkeypatch,
):
    from onomedit.gui import settings

    class FakeVar:
        def __init__(self, value=None):
            self._value = value

        def get(self):
            return self._value

        def set(self, value):
            self._value = value

    class FakeWidget:
        def __init__(self, *_args, **kwargs):
            self.kwargs = kwargs
            self.options = dict(kwargs)
            self._slaves = []

        def pack(self, **_kwargs):
            pass

        def grid(self, **_kwargs):
            pass

        def grid_slaves(self):
            return self._slaves

        def bind(self, *_args, **_kwargs):
            pass

        def configure(self, **kwargs):
            self.options.update(kwargs)

        def create_window(self, *_args, **_kwargs):
            return 1

        def yview(self, *_args):
            pass

        def set(self, *_args):
            pass

        def bbox(self, *_args):
            return (0, 0, 100, 100)

        def itemconfigure(self, *_args, **_kwargs):
            pass

        def lookup(self, *_args, **_kwargs):
            return "#ffffff"

        def winfo_reqwidth(self):
            return 400

        def winfo_reqheight(self):
            return 300

    monkeypatch.setattr(settings.tk, "StringVar", FakeVar)
    monkeypatch.setattr(settings.tk, "BooleanVar", FakeVar)
    monkeypatch.setattr(settings.tk, "Canvas", FakeWidget)
    for name in (
        "Frame",
        "LabelFrame",
        "Label",
        "Combobox",
        "Entry",
        "Checkbutton",
        "Button",
        "Scrollbar",
        "Style",
    ):
        monkeypatch.setattr(settings.ttk, name, FakeWidget)

    saved = []
    monkeypatch.setattr(
        settings.config_mod, "save_config", lambda cfg: saved.append(cfg)
    )
    monkeypatch.setattr(settings.config_mod, "validate_config", lambda _cfg: None)
    monkeypatch.setattr(settings.config_mod, "ensure_default_editor", lambda _cfg: None)

    cfg = config.default_config()
    cfg.apply_rules = False
    cfg.enable_auto_rules = True

    win = settings.SettingsWindow.__new__(settings.SettingsWindow)
    win.cfg = cfg
    win._on_save = None
    win._vars = {}
    win._checks = {}
    win.bind = lambda *_args, **_kwargs: None
    win.update_idletasks = lambda: None
    win.winfo_screenwidth = lambda: 1920
    win.winfo_screenheight = lambda: 1080
    win.minsize = lambda *_args: None
    win.maxsize = lambda *_args: None
    win.destroy = lambda: None
    win._build()

    assert win._checks["apply_rules"].kwargs["text"] == "应用规则（模板与自动规则）"
    assert win._checks["apply_rules"].kwargs["command"] == win._sync_rule_controls
    assert win._checks["enable_auto_rules"].options["state"] == "disabled"

    # Toggle apply_rules on -> enable_auto_rules becomes normal
    win._vars["apply_rules"].set(True)
    win._sync_rule_controls()
    assert win._checks["enable_auto_rules"].options["state"] == "normal"

    # Toggle apply_rules off again and save -> enable_auto_rules remains True in saved cfg
    win._vars["apply_rules"].set(False)
    win._sync_rule_controls()
    assert win._checks["enable_auto_rules"].options["state"] == "disabled"
    win._save()
    assert len(saved) == 1
    assert saved[0].apply_rules is False
    assert saved[0].enable_auto_rules is True

    # Reset restores defaults (apply_rules=True) and re-enables enable_auto_rules
    win._reset()
    assert win._vars["apply_rules"].get() is True
    assert win._vars["enable_auto_rules"].get() is True
    assert win._checks["enable_auto_rules"].options["state"] == "normal"
