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
    expected = (
        {str(paths[0])}
        if respect_gitignore
        else {str(path) for path in paths}
    )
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


def test_async_refresh_discards_stale_generation_and_clear_cancels(tmp_path, monkeypatch):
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
            return [window.cfg and __import__("onomedit.core.pathitem", fromlist=["PathItem"]).PathItem(str(a))]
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
