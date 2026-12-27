import subprocess

import pytest

from onomedit.core import config
from onomedit.gui.app import MainWindow


class Value:
    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value


class Listbox:
    def __init__(self):
        self.items = []

    def delete(self, *_args):
        self.items.clear()

    def insert(self, _index, value):
        self.items.append(value)


def _window(root, *, depth, respect_gitignore):
    window = MainWindow.__new__(MainWindow)
    window.depth_var = Value(str(depth))
    window.subdirs_var = Value(True)
    window._listed_depth = None
    window.listbox = Listbox()
    window.paths = [str(root)]
    window.cfg = config.default_config()
    window.cfg.respect_gitignore = respect_gitignore
    return window


def _init_repo(root):
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)


@pytest.mark.parametrize("respect_gitignore", [True, False])
def test_refresh_filters_expanded_gitignored_items(tmp_path, respect_gitignore):
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    root = repo / "album"
    root.mkdir()
    (repo / ".gitignore").write_text("*.log\nignored-dir/\n", encoding="utf-8")
    (root / "ignored-dir" / "nested").mkdir(parents=True)
    paths = [
        root / "visible.txt",
        root / "ignored.log",
        root / "ignored-dir" / "child.txt",
        root / "ignored-dir" / "nested" / "descendant.txt",
    ]
    for path in paths:
        path.touch()

    window = _window(root, depth=3, respect_gitignore=respect_gitignore)

    assert window._refresh() == 3
    expected = {str(paths[0])} if respect_gitignore else {str(path) for path in paths}
    assert set(window.listbox.items) == expected


def test_refresh_filters_selected_ignored_directory_at_zero_depth(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _init_repo(root)
    (root / ".gitignore").write_text("ignored-dir/\n", encoding="utf-8")
    selected = root / "ignored-dir"
    selected.mkdir()

    window = _window(selected, depth=0, respect_gitignore=True)

    assert window._refresh() == 0
    assert window.listbox.items == []


def test_async_refresh_discards_stale_generation_and_clear_cancels(
    tmp_path, monkeypatch
):
    import threading

    first_started = threading.Event()
    release_first = threading.Event()
    callbacks = []

    class AsyncRoot:
        def after(self, _delay, fn):
            callbacks.append(fn)

    window = _window(tmp_path, depth=1, respect_gitignore=False)
    window.root = AsyncRoot()
    window._status = type(
        "Status",
        (),
        {"configure": lambda self, **kw: setattr(self, "text", kw["text"])},
    )()
    window._refresh_gen = 0
    window._refresh_in_flight = False

    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    a.touch()
    b.touch()

    calls = {"n": 0}
    real_collect = MainWindow._collect_display_items

    def slow_then_fast(self, paths, expand, depth, *, cfg=None):
        calls["n"] += 1
        if calls["n"] == 1:
            first_started.set()
            release_first.wait(timeout=5)
            return [
                window.cfg
                and __import__(
                    "onomedit.core.pathitem", fromlist=["PathItem"]
                ).PathItem(str(a))
            ]
        return real_collect(self, [str(b)], False, depth, cfg=cfg)

    monkeypatch.setattr(MainWindow, "_collect_display_items", slow_then_fast)

    assert window._refresh() == 1
    assert first_started.wait(timeout=5)
    window.depth_var = Value("2")
    assert window._refresh() == 2

    # Wait until the 2nd refresh queues its callback, then release the 1st.
    deadline = __import__("time").monotonic() + 5
    while len(callbacks) < 1 and __import__("time").monotonic() < deadline:
        __import__("time").sleep(0.01)
    release_first.set()
    while len(callbacks) < 2 and __import__("time").monotonic() < deadline:
        __import__("time").sleep(0.01)

    for cb in callbacks:
        cb()

    assert window.listbox.items == [str(b)]
    assert window._listed_depth == 2

    # Clear cancels any in-flight refresh callback.
    callbacks.clear()
    first_started.clear()
    release_first.clear()
    calls["n"] = 0
    window._refresh()
    assert first_started.wait(timeout=5)
    window._clear()
    release_first.set()
    deadline = __import__("time").monotonic() + 5
    while len(callbacks) < 1 and __import__("time").monotonic() < deadline:
        __import__("time").sleep(0.01)
    for cb in callbacks:
        cb()
    assert window.listbox.items == []


def test_async_refresh_exception_clears_in_flight_and_allows_retry(
    tmp_path, monkeypatch
):
    import threading
    import time

    callbacks = []
    started = threading.Event()
    release = threading.Event()

    class AsyncRoot:
        def after(self, _delay, fn):
            callbacks.append(fn)

    window = _window(tmp_path, depth=1, respect_gitignore=False)
    window.root = AsyncRoot()
    window._status = type(
        "Status",
        (),
        {"text": "", "configure": lambda self, **kw: setattr(self, "text", kw["text"])},
    )()
    window._refresh_gen = 0
    window._refresh_in_flight = False

    sample = tmp_path / "sample.txt"
    sample.touch()

    calls = {"n": 0}
    real_collect = MainWindow._collect_display_items

    def fail_once_then_succeed(self, paths, expand, depth, *, cfg=None):
        calls["n"] += 1
        if calls["n"] == 1:
            started.set()
            release.wait(timeout=5)
            raise RuntimeError("boom during collect")
        return real_collect(self, paths, expand, depth, cfg=cfg)

    monkeypatch.setattr(MainWindow, "_collect_display_items", fail_once_then_succeed)

    assert window._refresh() == 1
    assert started.wait(timeout=5)
    assert window._refresh_in_flight is True
    release.set()

    deadline = time.monotonic() + 5
    while len(callbacks) < 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(callbacks) == 1

    callbacks.pop(0)()
    assert window._refresh_in_flight is False
    assert window._listed_depth is None
    assert "boom during collect" in window._status.text

    # A subsequent refresh must not remain stuck and should populate the listbox.
    assert window._refresh(force=False) == 1
    deadline = time.monotonic() + 5
    while len(callbacks) < 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(callbacks) == 1

    callbacks.pop(0)()
    assert window._refresh_in_flight is False
    assert window._listed_depth == 1
    assert window.listbox.items == [str(sample)]


class _Status:
    def __init__(self, text: str = ""):
        self.text = text

    def configure(self, **kw):
        self.text = kw["text"]


def _add_window(*, depth=0, expand=False, respect_gitignore=True, root=None):
    window = MainWindow.__new__(MainWindow)
    window.depth_var = Value(str(depth))
    window.subdirs_var = Value(expand)
    window._listed_depth = None
    window._refresh_gen = 0
    window._refresh_in_flight = False
    window._pending_add_baseline = None
    window._shown_paths = []
    window.listbox = Listbox()
    window.paths = []
    window.cfg = config.default_config()
    window.cfg.respect_gitignore = respect_gitignore
    window._status = _Status("就绪")
    if root is not None:
        window.root = root
    return window


@pytest.mark.parametrize(
    "language, expected",
    [
        (
            "zh-CN",
            [
                "已添加 0 项，共 0 项",
                "已添加 0 项，共 0 项",
                "已添加 1 项，共 1 项",
                "已添加 0 项，共 1 项",
                "已添加 1 项，共 2 项",
                "已添加 0 项，共 2 项",
            ],
        ),
        (
            "en-US",
            [
                "Added 0 items; 0 total",
                "Added 0 items; 0 total",
                "Added 1 items; 1 total",
                "Added 0 items; 1 total",
                "Added 1 items; 2 total",
                "Added 0 items; 2 total",
            ],
        ),
    ],
)
def test_add_paths_excludes_gitignored_and_duplicate_items_in_both_languages(
    tmp_path, language, expected
):
    from onomedit.i18n import get_language, set_language

    previous_language = get_language()
    try:
        set_language(language)
        repo = tmp_path / "repo"
        repo.mkdir()
        _init_repo(repo)
        (repo / ".gitignore").write_text("*.log\nignored_dir/\n", encoding="utf-8")
        ignored_a = repo / "a.log"
        ignored_b = repo / "b.log"
        ignored_c = repo / "c.log"
        ignored_dir = repo / "ignored_dir"
        visible_a = repo / "visible-a.txt"
        visible_b = repo / "visible-b.txt"
        ignored_dir.mkdir()
        for path in (ignored_a, ignored_b, ignored_c, visible_a, visible_b):
            path.write_text("payload", encoding="utf-8")

        window = _add_window(depth=0, expand=False, respect_gitignore=True)

        # 1. All Git-ignored files -> 0 added, 0 total, list empty, raw paths retained.
        window._add_paths([str(ignored_a), str(ignored_b)])
        assert window.listbox.items == []
        assert len(window.paths) == 2
        assert window._status.text == expected[0]

        # 2. Ignored folder at depth 0 -> 0 added, 0 total.
        window._add_paths([str(ignored_dir)])
        assert window.listbox.items == []
        assert window._status.text == expected[1]

        # 3. Partial: 1 visible + 1 already-added ignored -> 1 added, 1 total.
        window._add_paths([str(visible_a), str(ignored_a)])
        assert window.listbox.items == [str(visible_a)]
        assert window._status.text == expected[2]

        # 4. Duplicate visible + duplicate ignored -> 0 added, 1 total.
        window._add_paths([str(visible_a), str(ignored_b)])
        assert window.listbox.items == [str(visible_a)]
        assert window._status.text == expected[3]

        # 5. Additional visible item -> 1 added, 2 total.
        window._add_paths([str(visible_b)])
        assert len(window.listbox.items) == 2
        assert window._status.text == expected[4]

        # 6. Adding ignored item when list already has 2 visible items -> 0 added, 2 total.
        window._add_paths([str(ignored_c)])
        assert len(window.listbox.items) == 2
        assert window._status.text == expected[5]

        # Toggling respect_gitignore off later reveals the retained raw paths.
        window.cfg.respect_gitignore = False
        window._refresh()
        assert len(window.listbox.items) == 6
    finally:
        set_language(previous_language)


def test_add_paths_counts_expanded_visible_children_and_respects_excludes(tmp_path):
    from onomedit.i18n import get_language, set_language

    previous_language = get_language()
    try:
        set_language("zh-CN")
        repo = tmp_path / "repo"
        repo.mkdir()
        _init_repo(repo)
        (repo / ".gitignore").write_text("album/ignored.jpg\n", encoding="utf-8")
        album = repo / "album"
        (album / "sub").mkdir(parents=True)
        visible_a = album / "a.jpg"
        visible_b = album / "b.jpg"
        ignored = album / "ignored.jpg"
        for path in (visible_a, visible_b, ignored):
            path.write_text("payload", encoding="utf-8")

        window = _add_window(depth=1, expand=True, respect_gitignore=True)
        window.cfg.exclude.dirs = True
        window._add_paths([str(album)])
        assert set(window.listbox.items) == {str(visible_a), str(visible_b)}
        assert window._status.text == "已添加 2 项，共 2 项"

        excluded = _add_window(depth=0, expand=False, respect_gitignore=True)
        excluded.cfg.exclude.files = True
        excluded._add_paths([str(visible_a), str(visible_b)])
        assert excluded.listbox.items == []
        assert excluded._status.text == "已添加 0 项，共 0 项"

        excluded.cfg.exclude.files = False
        excluded._refresh()
        assert len(excluded.listbox.items) == 2
    finally:
        set_language(previous_language)


def test_async_add_paths_defers_status_and_handles_races_and_drop_clipboard(
    tmp_path, monkeypatch
):
    import threading
    import time
    from types import SimpleNamespace

    from onomedit.i18n import get_language, set_language
    from onomedit.utils import clipboard as clipboard_mod

    previous_language = get_language()
    try:
        set_language("zh-CN")
        repo = tmp_path / "repo"
        repo.mkdir()
        _init_repo(repo)
        (repo / ".gitignore").write_text("*.log\n", encoding="utf-8")
        ignored = repo / "ignored.log"
        visible_a = repo / "a.txt"
        visible_b = repo / "b.txt"
        visible_c = repo / "c.txt"
        for path in (ignored, visible_a, visible_b, visible_c):
            path.write_text("payload", encoding="utf-8")

        callbacks = []

        class AsyncRoot:
            def __init__(self):
                self.tk = SimpleNamespace(splitlist=lambda data: tuple(data))

            def after(self, _delay, fn):
                callbacks.append(fn)

        def drain_callbacks(expected_count=1):
            deadline = time.monotonic() + 5
            while len(callbacks) < expected_count and time.monotonic() < deadline:
                time.sleep(0.01)
            assert len(callbacks) >= expected_count
            while callbacks:
                callbacks.pop(0)()

        window = _add_window(
            depth=0, expand=False, respect_gitignore=True, root=AsyncRoot()
        )

        # Non-existent path on empty list settles synchronously to 0 added, 0 total.
        window._add_paths([str(repo / "missing.txt")])
        assert window._refresh_in_flight is False
        assert window._status.text == "已添加 0 项，共 0 项"

        # Async add of an ignored file defers status until worker finishes.
        first_started = threading.Event()
        release_first = threading.Event()
        real_collect = MainWindow._collect_display_items

        def gated_collect(self, paths, expand, depth, *, cfg=None):
            first_started.set()
            release_first.wait(timeout=5)
            return real_collect(self, paths, expand, depth, cfg=cfg)

        monkeypatch.setattr(MainWindow, "_collect_display_items", gated_collect)
        window._status.text = "就绪"
        window._add_paths([str(ignored)])
        assert first_started.wait(timeout=5)
        assert window._refresh_in_flight is True
        assert window._status.text == "就绪"
        release_first.set()
        drain_callbacks(1)
        assert window.listbox.items == []
        assert window._status.text == "已添加 0 项，共 0 项"

        # Back-to-back async adds accumulate visible items from the prior baseline.
        first_started.clear()
        release_first.clear()
        calls = {"n": 0}

        def block_first_only(self, paths, expand, depth, *, cfg=None):
            calls["n"] += 1
            if calls["n"] == 1:
                first_started.set()
                release_first.wait(timeout=5)
            return real_collect(self, paths, expand, depth, cfg=cfg)

        monkeypatch.setattr(MainWindow, "_collect_display_items", block_first_only)
        window._add_paths([str(visible_a)])
        assert first_started.wait(timeout=5)
        window._add_paths([str(visible_b), str(ignored)])
        release_first.set()
        drain_callbacks(2)
        assert set(window.listbox.items) == {str(visible_a), str(visible_b)}
        assert window._status.text == "已添加 2 项，共 2 项"

        # Non-add refresh (e.g., settings save / toggle) supersedes pending add status.
        monkeypatch.setattr(MainWindow, "_collect_display_items", real_collect)
        window._add_paths([str(visible_c)])
        window._refresh()
        window._status.text = "设置已保存"
        drain_callbacks(2)
        assert window._status.text == "设置已保存"
        assert len(window.listbox.items) == 3

        # Clipboard and drag-and-drop entry points use the same filtered counting.
        window._clear()
        assert window._status.text == "已清空"
        monkeypatch.setattr(clipboard_mod, "get_paths", lambda: [str(ignored)])
        window._from_clipboard()
        drain_callbacks(1)
        assert window.listbox.items == []
        assert window._status.text == "已添加 0 项，共 0 项"

        window._on_drop(SimpleNamespace(data=[str(visible_a), str(ignored)]))
        drain_callbacks(1)
        assert window.listbox.items == [str(visible_a)]
        assert window._status.text == "已添加 1 项，共 1 项"

        # Invalid depth leaves error status and does not overwrite with added count.
        window.depth_var = Value("bad")
        window._add_paths([str(visible_b)])
        assert window._status.text == "展开层级必须是大于等于 0 的整数"
    finally:
        set_language(previous_language)


def test_adding_ignored_file_during_in_flight_non_add_refresh_reports_zero_added(
    tmp_path, monkeypatch
):
    import threading
    import time
    from types import SimpleNamespace

    from onomedit.i18n import get_language, set_language

    previous_language = get_language()
    try:
        set_language("zh-CN")
        repo = tmp_path / "repo"
        repo.mkdir()
        _init_repo(repo)
        (repo / ".gitignore").write_text("*.log\n", encoding="utf-8")
        album = repo / "album"
        album.mkdir()
        f1 = album / "f1.txt"
        f2 = album / "f2.txt"
        f3 = album / "f3.txt"
        ignored = repo / "ignored.log"
        extra = repo / "extra.txt"
        for path in (f1, f2, f3, ignored, extra):
            path.write_text("payload", encoding="utf-8")

        callbacks = []

        class AsyncRoot:
            def __init__(self):
                self.tk = SimpleNamespace(splitlist=lambda data: tuple(data))

            def after(self, _delay, fn):
                callbacks.append(fn)

        def drain_callbacks(expected_count=1):
            deadline = time.monotonic() + 5
            while len(callbacks) < expected_count and time.monotonic() < deadline:
                time.sleep(0.01)
            assert len(callbacks) >= expected_count
            while callbacks:
                callbacks.pop(0)()

        window = _add_window(
            depth=1, expand=False, respect_gitignore=True, root=AsyncRoot()
        )
        window._add_paths([str(album)])
        drain_callbacks(1)
        assert window.listbox.items == [str(album)]
        assert window._status.text == "已添加 1 项，共 1 项"

        # Toggle expand_subdirs on; hold its worker so shown_paths is still [album].
        first_started = threading.Event()
        release_first = threading.Event()
        real_collect = MainWindow._collect_display_items
        calls = {"n": 0}

        def block_first_only(self, paths, expand, depth, *, cfg=None):
            calls["n"] += 1
            if calls["n"] == 1:
                first_started.set()
                release_first.wait(timeout=5)
            return real_collect(self, paths, expand, depth, cfg=cfg)

        monkeypatch.setattr(MainWindow, "_collect_display_items", block_first_only)
        window.subdirs_var = Value(True)
        window._refresh()
        assert first_started.wait(timeout=5)
        assert window._refresh_in_flight is True
        assert window._pending_add_baseline is None

        # Drop an ignored file while the non-add refresh is still in flight.
        window._add_paths([str(ignored)])
        release_first.set()
        drain_callbacks(2)
        assert set(window.listbox.items) == {str(f1), str(f2), str(f3)}
        assert window._status.text == "已添加 0 项，共 3 项"

        # Non-add refresh followed by back-to-back adds (ignored + visible).
        calls["n"] = 0
        first_started.clear()
        release_first.clear()
        window.subdirs_var = Value(False)
        window._refresh()
        assert first_started.wait(timeout=5)
        window._add_paths([str(ignored)])
        window._add_paths([str(extra)])
        release_first.set()
        drain_callbacks(3)
        assert set(window.listbox.items) == {str(album), str(extra)}
        assert window._status.text == "已添加 1 项，共 2 项"
    finally:
        set_language(previous_language)


def test_overlapping_dirs_case_dupes_cancel_picker_start_and_sync_error(
    tmp_path, monkeypatch
):
    import os
    import time
    from types import SimpleNamespace

    from onomedit.gui import app as app_mod
    from onomedit.i18n import get_language, set_language
    from onomedit.utils import clipboard as clipboard_mod

    previous_language = get_language()
    try:
        set_language("zh-CN")
        repo = tmp_path / "repo"
        repo.mkdir()
        _init_repo(repo)
        (repo / ".gitignore").write_text("*.log\n", encoding="utf-8")
        folder = repo / "folder"
        folder.mkdir()
        child = folder / "child.txt"
        child.write_text("payload", encoding="utf-8")
        extra = repo / "extra.txt"
        extra.write_text("extra", encoding="utf-8")

        window = _add_window(depth=0, expand=False, respect_gitignore=True)
        window._add_paths([str(folder)])
        assert window.listbox.items == [str(folder)]
        assert window._status.text == "已添加 1 项，共 1 项"

        # Child replaces overlapping parent folder -> 1 new visible item.
        window._add_paths([str(child)])
        assert window.listbox.items == [str(child)]
        assert window._status.text == "已添加 1 项，共 1 项"

        # Re-adding parent folder is filtered out -> 0 added, 1 total.
        window._add_paths([str(folder)])
        assert window.listbox.items == [str(child)]
        assert window._status.text == "已添加 0 项，共 1 项"

        if os.name == "nt":
            window._add_paths([str(folder / "CHILD.TXT")])
            assert window.listbox.items == [str(child)]
            assert window._status.text == "已添加 0 项，共 1 项"

        # Cancelling _pick_files or empty _on_drop is a no-op and preserves status.
        window.root = SimpleNamespace(
            tk=SimpleNamespace(splitlist=lambda data: tuple(data))
        )
        window._status.text = "设置已保存"
        monkeypatch.setattr(app_mod.filedialog, "askopenfilenames", lambda **_kw: "")
        window._pick_files()
        assert window._status.text == "设置已保存"
        monkeypatch.setattr(app_mod.filedialog, "askopenfilenames", lambda **_kw: ())
        window._pick_files()
        assert window._status.text == "设置已保存"
        window._on_drop(SimpleNamespace(data=()))
        assert window._status.text == "设置已保存"

        # Sync _refresh exception does not leak _pending_add_baseline.
        def boom(*_args, **_kwargs):
            raise RuntimeError("sync boom")

        monkeypatch.setattr(window, "_collect_display_items", boom)
        with pytest.raises(RuntimeError, match="sync boom"):
            window._add_paths([str(extra)])
        assert window._pending_add_baseline is None

        # _start and empty clipboard while async add is in flight do not get clobbered.
        callbacks = []

        class AsyncRoot:
            def __init__(self):
                self.tk = SimpleNamespace(splitlist=lambda data: tuple(data))

            def after(self, _delay, fn):
                callbacks.append(fn)

            def configure(self, **_kw):
                pass

        async_win = _add_window(
            depth=0, expand=False, respect_gitignore=True, root=AsyncRoot()
        )
        async_win._busy = False
        async_win.path_type_var = Value("stem")
        async_win.depth_spin = SimpleNamespace(focus_set=lambda: None)
        async_win.listbox.get = lambda *_args: tuple(async_win.listbox.items)

        async_win._add_paths([str(child)])
        assert async_win._pending_add_baseline is not None
        monkeypatch.setattr(clipboard_mod, "get_paths", lambda: [])
        async_win._from_clipboard()
        assert async_win._pending_add_baseline is None
        assert async_win._status.text == "剪贴板为空或不可读"
        deadline = time.monotonic() + 5
        while len(callbacks) < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        callbacks.pop(0)()
        assert async_win._status.text == "剪贴板为空或不可读"

        # _start clears pending add status before running sync refresh.
        import threading

        real_thread = threading.Thread

        def intercept_start_worker(*args, **kwargs):
            target = kwargs.get("target")
            if target is not None and "MainWindow._start." in getattr(
                target, "__qualname__", ""
            ):
                return SimpleNamespace(start=lambda: None)
            return real_thread(*args, **kwargs)

        async_win._add_paths([str(extra)])
        assert async_win._pending_add_baseline is not None
        monkeypatch.setattr(app_mod.config_mod, "load_config", lambda: async_win.cfg)
        monkeypatch.setattr(app_mod.config_mod, "validate_config", lambda _c: None)
        monkeypatch.setattr(app_mod.threading, "Thread", intercept_start_worker)
        async_win._start(dry_run=True)
        assert async_win._pending_add_baseline is None
        assert async_win._status.text == "后台线程：准备文件并等待编辑器…"
        deadline = time.monotonic() + 5
        while len(callbacks) < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        while callbacks:
            callbacks.pop(0)()
        assert async_win._status.text == "后台线程：准备文件并等待编辑器…"
    finally:
        set_language(previous_language)
