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
