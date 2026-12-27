"""数据管理：文件收集、子文件夹展开、排除过滤。"""

import os
import subprocess

import pytest

from onomedit.core import collection
from onomedit.core.collection import display_base
from onomedit.core.config import ExcludeOptions
from onomedit.core.pathitem import PathItem


class _Stream:
    """模拟管道 stdout（delimiter 分隔）：含 Windows CRLF 与空行。"""

    def __init__(self, content):
        self._data = iter(content.split("\n"))

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._data)


def test_read_stream_paths_strips_newlines_preserves_spaces_and_skips_empty():
    stream = _Stream(" a.txt\n\n   \nb.txt \r\nc.txt\n")
    assert collection.read_stream_paths(stream) == [" a.txt", "b.txt ", "c.txt"]


def test_read_stream_paths_empty():
    assert collection.read_stream_paths(_Stream("\n\n")) == []


def _make_tree(root):
    (root / "a.txt").write_text("1", encoding="utf-8")
    (root / "sub").mkdir()
    (root / "sub" / "b.txt").write_text("2", encoding="utf-8")
    (root / "sub" / "deep").mkdir()
    (root / "sub" / "deep" / "c.txt").write_text("3", encoding="utf-8")


def test_collect_filters_nonexistent(tmp_path):
    p1 = tmp_path / "exists.txt"
    p1.write_text("x", encoding="utf-8")
    got = collection.collect_paths([str(p1), str(tmp_path / "nope.txt")])
    assert got == [str(p1)]


def _init_git_repo(root):
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)


def test_filter_gitignored_uses_git_rules_and_preserves_order(tmp_path):
    root = tmp_path / "repo"
    _init_git_repo(root)
    (root / ".gitignore").write_text("*.log\n!keep.log\n", encoding="utf-8")
    (root / "nested").mkdir()
    (root / "nested" / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
    candidates = [
        root / "keep.log",
        root / "drop.log",
        root / "nested" / "drop.tmp",
        root / "nested" / "keep.txt",
    ]
    for path in candidates:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    items = [PathItem(str(path)) for path in candidates]

    assert [item.full for item in collection.filter_gitignored(items)] == [
        str(candidates[0]),
        str(candidates[3]),
    ]


def test_filter_gitignored_keeps_tracked_ignored_file(tmp_path):
    root = tmp_path / "repo"
    _init_git_repo(root)
    tracked = root / "tracked.log"
    tracked.touch()
    (root / ".gitignore").write_text("*.log\n", encoding="utf-8")
    subprocess.run(["git", "add", "-f", "tracked.log"], cwd=root, check=True)
    ignored = root / "ignored.log"
    ignored.touch()

    items = [PathItem(str(ignored)), PathItem(str(tracked))]

    assert collection.filter_gitignored(items) == [items[1]]


def test_filter_gitignored_supports_newline_paths(tmp_path):
    root = tmp_path / "repo"
    _init_git_repo(root)
    (root / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
    ignored = root / "line\nbreak.tmp"
    kept = root / "line\nbreak.txt"
    # Git can evaluate not-yet-existing paths, including names Windows forbids.
    if os.name != "nt":
        ignored.touch()
        kept.touch()
    items = [PathItem(str(ignored), is_dir=False), PathItem(str(kept), is_dir=False)]

    assert collection.filter_gitignored(items) == [items[1]]


def test_filter_gitignored_treats_pathspec_magic_name_literally(tmp_path):
    _init_git_repo(tmp_path)
    (tmp_path / ".gitignore").write_text(":(top)foo\n", encoding="utf-8")
    candidate = tmp_path / ":(top)foo"
    items = [PathItem(str(candidate), is_dir=False)]

    assert collection.filter_gitignored(items) == []


@pytest.mark.parametrize("path", [":(top)foo", ":/foo", ":!foo", ":^foo"])
def test_pathspec_magic_detection_covers_short_and_long_forms(path):
    assert collection._has_pathspec_magic(path)


@pytest.mark.skipif(os.name == "nt", reason="Windows filenames cannot contain colons")
@pytest.mark.parametrize("name", [":/foo", ":!foo", ":^foo"])
def test_filter_gitignored_treats_short_pathspec_magic_literally(tmp_path, name):
    _init_git_repo(tmp_path)
    (tmp_path / ".gitignore").write_text(f"{name}\n", encoding="utf-8")
    candidate = tmp_path / name
    candidate.parent.mkdir(parents=True, exist_ok=True)
    candidate.touch()
    items = [PathItem(str(candidate), is_dir=False)]

    assert collection.filter_gitignored(items) == []


def test_filter_gitignored_resolves_candidate_repo_outside_cwd(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    _init_git_repo(root)
    (root / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
    ignored = root / "ignored.tmp"
    ignored.touch()
    monkeypatch.chdir(tmp_path)

    items = [PathItem(str(ignored))]

    assert collection.filter_gitignored(items) == []


def test_filter_gitignored_leaves_paths_without_repository_unchanged(tmp_path):
    candidate = tmp_path / "ordinary.tmp"
    candidate.touch()
    items = [PathItem(str(candidate))]

    assert collection.filter_gitignored(items) == items


def test_filter_gitignored_relative_duplicates_and_spelling(tmp_path, monkeypatch):
    _init_git_repo(tmp_path)
    (tmp_path / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
    (tmp_path / "ignored.tmp").touch()
    (tmp_path / "keep.txt").touch()
    monkeypatch.chdir(tmp_path)
    items = [
        PathItem("./keep.txt"),
        PathItem("ignored.tmp"),
        PathItem("./ignored.tmp"),
        PathItem("keep.txt"),
    ]

    result = collection.filter_gitignored(items)

    assert [item.full for item in result] == ["./keep.txt", "keep.txt"]
    assert result[0] is items[0]
    assert result[1] is items[3]


def test_filter_gitignored_filters_ignored_directories_and_children(tmp_path):
    _init_git_repo(tmp_path)
    (tmp_path / ".gitignore").write_text("build/\n", encoding="utf-8")
    ignored = tmp_path / "build"
    ignored.mkdir()
    (ignored / "child.txt").touch()
    kept = tmp_path / "source"
    kept.mkdir()
    items = [
        PathItem(str(ignored)),
        PathItem(str(ignored / "child.txt")),
        PathItem(str(kept)),
    ]

    assert collection.filter_gitignored(items) == [items[2]]


def test_filter_gitignored_keeps_unignored_batch(tmp_path):
    _init_git_repo(tmp_path)
    (tmp_path / "keep.txt").touch()
    items = [PathItem(str(tmp_path / "keep.txt"))]

    assert collection.filter_gitignored(items) == items


@pytest.mark.skipif(
    os.name == "nt", reason="Windows forbids newlines in directory names"
)
def test_filter_gitignored_handles_newline_in_repository_root(tmp_path):
    root = tmp_path / "repo\n"
    _init_git_repo(root)
    (root / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
    (root / "ignored.tmp").touch()

    assert collection.filter_gitignored([PathItem(str(root / "ignored.tmp"))]) == []


def test_filter_gitignored_groups_repositories_and_caches_directories(
    tmp_path, monkeypatch
):
    first = tmp_path / "first"
    second = tmp_path / "second"
    for root in (first, second):
        _init_git_repo(root)
        (root / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
        (root / "sub").mkdir()
        for directory in (root, root / "sub"):
            for index in range(20):
                (directory / f"{index}.tmp").touch()
    real_run = subprocess.run
    calls = []

    def record_run(args, **kwargs):
        calls.append((args, kwargs))
        return real_run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", record_run)
    items = [
        PathItem(str(path)) for root in (first, second) for path in root.rglob("*.tmp")
    ]

    assert collection.filter_gitignored(items) == []
    assert len([args for args, _ in calls if "rev-parse" in args]) == 2
    if os.name == "nt":
        assert all(
            kwargs.get("creationflags") == subprocess.CREATE_NO_WINDOW
            for _, kwargs in calls
        )
    batches = [(args, kwargs) for args, kwargs in calls if "check-ignore" in args]
    assert len(batches) == 2
    assert {os.path.normcase(args[2]) for args, _ in batches} == {
        os.path.normcase(str(first)),
        os.path.normcase(str(second)),
    }
    assert all(kwargs["input"].count(b"\0") == 40 for _, kwargs in batches)
    # The discovery cache must not leak between invocations.
    calls.clear()
    assert collection.filter_gitignored(items) == []
    assert len([args for args, _ in calls if "rev-parse" in args]) == 2


def test_filter_gitignored_outside_repo_spawns_no_git(tmp_path, monkeypatch):
    deep = tmp_path / "a" / "b" / "c"
    deep.mkdir(parents=True)
    files = [deep / "one.txt", tmp_path / "a" / "two.txt"]
    for path in files:
        path.touch()
    monkeypatch.delenv("GIT_DIR", raising=False)
    monkeypatch.delenv("GIT_WORK_TREE", raising=False)
    monkeypatch.delenv("GIT_CEILING_DIRECTORIES", raising=False)
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: calls.append((a, kw)))
    items = [PathItem(str(p)) for p in files]

    assert collection.filter_gitignored(items) == items
    assert calls == []


def test_filter_gitignored_honors_git_dir_env_var(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    gitdir = tmp_path / "external.git"
    subprocess.run(
        ["git", "init", "-q", f"--separate-git-dir={gitdir}"],
        cwd=work,
        check=True,
    )
    # Remove the .git gitfile so only GIT_DIR locates the repository.
    (work / ".git").unlink()
    (work / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
    ignored = work / "drop.tmp"
    kept = work / "keep.txt"
    ignored.touch()
    kept.touch()
    monkeypatch.setenv("GIT_DIR", str(gitdir))
    monkeypatch.setenv("GIT_WORK_TREE", str(work))

    items = [PathItem(str(ignored)), PathItem(str(kept))]
    assert collection.filter_gitignored(items) == [items[1]]


def test_filter_gitignored_handles_nested_repositories(tmp_path):
    outer = tmp_path / "outer"
    inner = outer / "sub" / "inner"
    _init_git_repo(outer)
    _init_git_repo(inner)
    (outer / ".gitignore").write_text("*.outer\n", encoding="utf-8")
    (inner / ".gitignore").write_text("*.inner\n", encoding="utf-8")
    files = [
        outer / "a.outer",
        outer / "a.inner",
        inner / "b.outer",
        inner / "b.inner",
    ]
    for path in files:
        path.touch()
    items = [PathItem(str(p)) for p in files]

    assert collection.filter_gitignored(items) == [items[1], items[2]]


def _create_dir_link(link, target):
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/C", "mklink", "/J", str(link), str(target)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return proc.returncode == 0
    try:
        os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        return False
    return True


def test_filter_gitignored_handles_external_and_cross_repo_dir_links(tmp_path):
    repo = tmp_path / "repo"
    sub = repo / "sub"
    sub.mkdir(parents=True)
    _init_git_repo(repo)
    (repo / ".gitignore").write_text("*.log\nlink_out\n", encoding="utf-8")
    (sub / "ignored.log").write_text("drop", encoding="utf-8")
    (sub / "keep.txt").write_text("keep", encoding="utf-8")
    (sub / "keep.outer").write_text("keep in inner", encoding="utf-8")

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "outside.log").write_text("keep outside", encoding="utf-8")

    link_sub = outside / "link_sub"
    if not _create_dir_link(link_sub, sub):
        pytest.skip("directory link creation unavailable")
    link_out = repo / "link_out"
    assert _create_dir_link(link_out, outside)

    outer = tmp_path / "outer"
    outer.mkdir()
    _init_git_repo(outer)
    (outer / ".gitignore").write_text("*.outer\n", encoding="utf-8")
    cross_link = outer / "cross_sub"
    assert _create_dir_link(cross_link, sub)

    items = [
        PathItem(str(link_sub / "ignored.log")),
        PathItem(str(link_sub / "keep.txt")),
        PathItem(str(link_sub)),
        PathItem(str(outside / "outside.log")),
        PathItem(str(link_out)),
        PathItem(str(link_out / "outside.log")),
        PathItem(str(cross_link / "ignored.log")),
        PathItem(str(cross_link / "keep.outer")),
    ]

    assert collection.filter_gitignored(items) == [
        items[1],
        items[2],
        items[3],
        items[5],
        items[7],
    ]


def test_collect_paths_prefers_literal_match_with_glob_metacharacters(tmp_path):
    literal_brackets = tmp_path / "[2024] report.txt"
    literal_brackets.write_text("bracket", encoding="utf-8")
    literal_charclass = tmp_path / "[a].txt"
    literal_charclass.write_text("exact", encoding="utf-8")
    other = tmp_path / "a.txt"
    other.write_text("other", encoding="utf-8")

    assert collection.collect_paths([str(literal_brackets)]) == [str(literal_brackets)]
    assert collection.collect_paths([str(literal_brackets)], recursive=True) == [
        str(literal_brackets)
    ]
    assert collection.collect_paths([str(literal_charclass)]) == [
        str(literal_charclass)
    ]


def test_filter_overlapping_directories_fast_path_and_realpath_cache(
    tmp_path, monkeypatch
):
    files = [tmp_path / f"f{i}.txt" for i in range(5)]
    for path in files:
        path.write_text("x", encoding="utf-8")
    calls = []
    real_realpath = os.path.realpath

    def counting_realpath(path):
        calls.append(path)
        return real_realpath(path)

    monkeypatch.setattr(os.path, "realpath", counting_realpath)

    file_items = [PathItem(str(p)) for p in files]
    assert collection.filter_overlapping_directories(file_items) == file_items
    assert calls == []

    folder = tmp_path / "folder"
    folder.mkdir()
    mixed_items = [PathItem(str(folder)), *file_items]
    assert collection.filter_overlapping_directories(mixed_items) == mixed_items
    # All 6 items share the same parent tmp_path -> realpath called only once!
    assert len(calls) == 1


def test_sort_items_name_is_case_insensitive_across_mixed_case(tmp_path):
    names = ["b.txt", "Z.txt", "a.txt", "M.txt"]
    for name in names:
        (tmp_path / name).write_text("x", encoding="utf-8")
    items = [PathItem(str(tmp_path / name)) for name in names]
    got = collection.sort_items(items, "name")
    assert [item.name for item in got] == ["a.txt", "b.txt", "M.txt", "Z.txt"]


def test_creation_time_falls_back_to_mtime_on_posix_without_birthtime(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(collection.os, "name", "posix")
    st_with_birth = SimpleNamespace(st_birthtime=100.0, st_mtime=200.0, st_ctime=300.0)
    st_without_birth = SimpleNamespace(st_mtime=200.0, st_ctime=300.0)

    assert collection.creation_time(st_with_birth) == 100.0
    assert collection.creation_time(st_without_birth) == 200.0


def test_path_case_key_handles_macos_case_insensitive_volume(tmp_path, monkeypatch):
    from onomedit.core import absolute_path

    absolute_path._VOLUME_CASE_INSENSITIVE.clear()
    monkeypatch.setattr(absolute_path.os, "name", "posix")
    monkeypatch.setattr(absolute_path.sys, "platform", "darwin")
    monkeypatch.setattr(absolute_path.os.path, "normcase", lambda p: p)
    monkeypatch.setattr(absolute_path.os, "pathconf", lambda _p, _n: 0, raising=False)

    assert absolute_path.path_case_key(str(tmp_path / "File.TXT")) == (
        absolute_path.path_case_key(str(tmp_path / "file.txt"))
    )

    absolute_path._VOLUME_CASE_INSENSITIVE.clear()
    monkeypatch.setattr(absolute_path.os, "pathconf", lambda _p, _n: 1, raising=False)
    assert absolute_path.path_case_key(str(tmp_path / "File.TXT")) != (
        absolute_path.path_case_key(str(tmp_path / "file.txt"))
    )
    absolute_path._VOLUME_CASE_INSENSITIVE.clear()


@pytest.mark.parametrize("failure", ["missing", "discovery", "batch", "malformed"])
def test_filter_gitignored_fails_open(tmp_path, monkeypatch, failure):
    _init_git_repo(tmp_path)
    (tmp_path / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
    (tmp_path / "ignored.tmp").touch()
    items = [PathItem(str(tmp_path / "ignored.tmp"))]
    real_run = subprocess.run

    def fail_run(args, **kwargs):
        if failure == "missing":
            raise FileNotFoundError("git unavailable")
        if failure == "discovery" and "rev-parse" in args:
            return subprocess.CompletedProcess(args, 128, stdout=b"")
        if "check-ignore" in args:
            return subprocess.CompletedProcess(
                args,
                128 if failure == "batch" else 0,
                stdout=b"ignored.tmp\0" if failure == "batch" else b"ignored.tmp",
            )
        return real_run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fail_run)

    assert collection.filter_gitignored(items) == items


def test_filter_gitignored_failed_batch_does_not_disable_other_repositories(
    tmp_path, monkeypatch
):
    first = tmp_path / "first"
    second = tmp_path / "second"
    for root in (first, second):
        _init_git_repo(root)
        (root / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
        (root / "ignored.tmp").touch()
    items = [PathItem(str(root / "ignored.tmp")) for root in (first, second)]
    real_run = subprocess.run

    def fail_first(args, **kwargs):
        if "check-ignore" in args and os.path.normcase(args[2]) == os.path.normcase(
            str(first)
        ):
            raise OSError("cannot evaluate first repository")
        return real_run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fail_first)

    assert collection.filter_gitignored(items) == [items[0]]


def test_collect_glob(tmp_path):
    (tmp_path / "g1.txt").write_text("1", encoding="utf-8")
    (tmp_path / "g2.txt").write_text("2", encoding="utf-8")
    (tmp_path / "g3.md").write_text("3", encoding="utf-8")
    got = collection.collect_paths([str(tmp_path / "*.txt")])
    assert sorted(os.path.basename(p) for p in got) == ["g1.txt", "g2.txt"]


@pytest.mark.parametrize(
    "pattern, recursive", [("report*.docx", True), ("**/report*.docx", False)]
)
def test_collect_recursive_glob(tmp_path, pattern, recursive):
    root = tmp_path / "test_files"
    deep = root.joinpath(*[f"level{i}" for i in range(12)])
    deep.mkdir(parents=True)
    expected = [root / "report1.docx", deep / "report2.docx"]
    for path in expected + [deep / "other.docx", deep / "report3.txt"]:
        path.write_text("x", encoding="utf-8")

    got = collection.collect_paths([str(root / pattern)], recursive=recursive)
    assert set(map(os.path.normpath, got)) == set(map(str, expected))
    assert len(got) == len(expected)


def test_collect_recursive_globs_exclude_directories_but_keep_other_inputs(tmp_path):
    matching_dir = tmp_path / "report-folder.docx"
    matching_dir.mkdir()
    root_file = tmp_path / "report-root.docx"
    nested_file = matching_dir / "report-nested.docx"
    root_file.write_text("root", encoding="utf-8")
    nested_file.write_text("nested", encoding="utf-8")

    cases = [("report*.docx", True), ("**/report*.docx", False)]
    expected = {str(root_file), str(nested_file)}
    for pattern, recursive in cases:
        got = collection.collect_paths([str(tmp_path / pattern)], recursive=recursive)
        assert set(got) == expected
        assert len(got) == len(expected)

    assert str(matching_dir) in collection.collect_paths([str(tmp_path / "*")])
    assert collection.collect_paths([str(matching_dir)], recursive=True) == [
        str(matching_dir)
    ]


@pytest.mark.parametrize("pattern", ["*.txt", "**.txt"])
def test_collect_glob_without_globstar_stays_shallow(tmp_path, pattern):
    _make_tree(tmp_path)
    assert collection.collect_paths([str(tmp_path / pattern)]) == [
        str(tmp_path / "a.txt")
    ]


@pytest.mark.parametrize(
    "pattern, recursive, expected",
    [
        ("./sub/**", False, ["sub/b.txt", "sub/deep/c.txt"]),
        ("./sub/**/", False, []),
        ("./**/sub/*.txt", True, ["sub/b.txt"]),
        ("./sub/**/../b.txt", True, ["sub/b.txt"]),
        ("./s?b/", True, []),
        pytest.param(
            r".\**\sub\*.txt",
            True,
            ["sub/b.txt"],
            marks=pytest.mark.skipif(os.altsep is None, reason="Windows separators"),
        ),
    ],
)
def test_collect_globstar_segments(tmp_path, monkeypatch, pattern, recursive, expected):
    _make_tree(tmp_path)
    monkeypatch.chdir(tmp_path)
    got = collection.collect_paths([pattern], recursive=recursive)
    assert sorted(map(os.path.normpath, got)) == sorted(map(os.path.normpath, expected))
    assert all(os.path.basename(path) for path in got)


@pytest.mark.parametrize("pattern", ["*.txt", "sub/*.txt", "s?b/[bc].txt"])
def test_collect_recursive_relative_glob(tmp_path, monkeypatch, pattern):
    _make_tree(tmp_path)
    monkeypatch.chdir(tmp_path)
    got = collection.collect_paths([pattern], recursive=True)
    expected = {"b.txt", "c.txt"}
    if pattern == "*.txt":
        expected.add("a.txt")
    assert {os.path.basename(p) for p in got} == expected


def test_collect_recursive_preserves_explicit_paths(tmp_path):
    _make_tree(tmp_path)
    paths = [str(tmp_path / "a.txt"), str(tmp_path / "sub")]
    assert collection.collect_paths(paths, recursive=True) == paths
    assert (
        collection.collect_paths([str(tmp_path / "missing*.docx")], recursive=True)
        == []
    )


def test_collect_clipboard(monkeypatch, tmp_path):
    p = tmp_path / "clip.txt"
    p.write_text("x", encoding="utf-8")
    import onomedit.utils.clipboard as cb

    monkeypatch.setattr(cb, "get_paths", lambda: [str(p), str(tmp_path / "ghost.txt")])
    got = collection.collect_paths(None, use_clipboard=True)
    assert got == [str(p)]  # 不存在的路径被过滤


def test_expand_subdirs_depth1(tmp_path):
    _make_tree(tmp_path)
    items = [PathItem(str(tmp_path))]
    expanded = collection.expand_subdirs(items, 1)
    names = sorted(os.path.basename(i.full) for i in expanded)
    assert "a.txt" in names and "sub" in names
    assert "b.txt" not in names  # 第 2 层文件（sub 内）不展开
    assert "c.txt" not in names  # 第 3 层不展开


def test_expand_subdirs_depth2(tmp_path):
    _make_tree(tmp_path)
    items = [PathItem(str(tmp_path))]
    expanded = collection.expand_subdirs(items, 2)
    names = sorted(os.path.basename(i.full) for i in expanded)
    assert "a.txt" in names and "sub" in names
    assert "b.txt" in names and "deep" in names  # 第 2 层内容
    assert "c.txt" not in names  # 第 3 层不展开


def test_expand_subdirs_depth3(tmp_path):
    _make_tree(tmp_path)
    items = [PathItem(str(tmp_path))]
    expanded = collection.expand_subdirs(items, 3)
    names = sorted(os.path.basename(i.full) for i in expanded)
    assert "a.txt" in names and "sub" in names
    assert "b.txt" in names and "deep" in names
    assert "c.txt" in names  # 第 3 层内容


def test_expand_subdirs_zero_keeps_dir(tmp_path):
    _make_tree(tmp_path)
    items = [PathItem(str(tmp_path))]
    expanded = collection.expand_subdirs(items, 0)
    assert len(expanded) == 1 and expanded[0].full == str(tmp_path)


def test_dedupe_items_removes_exact_duplicates(tmp_path):
    p = tmp_path / "a.txt"
    p.write_text("x", encoding="utf-8")
    other = tmp_path / "b.txt"
    other.write_text("y", encoding="utf-8")
    items = [PathItem(str(p)), PathItem(str(p)), PathItem(str(other))]
    got = collection.dedupe_items(items)
    assert [i.full for i in got] == [str(p), str(other)]


def test_dedupe_items_uses_platform_case_rules(tmp_path):
    """大小写不敏感卷折叠路径键，大小写敏感卷保留原拼写。"""
    from onomedit.core import absolute_path

    upper = tmp_path / "A.TXT"
    lower = tmp_path / "a.txt"
    upper.write_text("x", encoding="utf-8")
    items = [PathItem(str(upper)), PathItem(str(lower))]
    got = collection.dedupe_items(items)
    expected = (
        [str(upper)]
        if absolute_path.is_case_insensitive_volume(str(tmp_path))
        else [str(upper), str(lower)]
    )
    assert [i.full for i in got] == expected


def test_dedupe_items_relative_alias(tmp_path):
    """相对/带 . 的路径与绝对路径指向同一文件：视为重复。"""
    p = tmp_path / "a.txt"
    p.write_text("x", encoding="utf-8")
    items = [PathItem(str(p)), PathItem(os.path.join(str(tmp_path), ".", "a.txt"))]
    got = collection.dedupe_items(items)
    assert len(got) == 1


def test_dedupe_items_keeps_distinct(tmp_path):
    p1 = tmp_path / "a.txt"
    p2 = tmp_path / "b.txt"
    p1.write_text("1", encoding="utf-8")
    p2.write_text("2", encoding="utf-8")
    got = collection.dedupe_items([PathItem(str(p1)), PathItem(str(p2))])
    assert len(got) == 2


def test_filter_overlapping_directories_uses_all_candidate_descendants(tmp_path):
    parent = tmp_path / "foo"
    child = parent / "bar"
    child.mkdir(parents=True)
    nested_file = child / "image.tif"
    nested_file.write_text("image", encoding="utf-8")
    sibling = tmp_path / "foobar"
    sibling.mkdir()

    items = [
        PathItem(str(parent)),
        PathItem(str(child)),
        PathItem(str(nested_file)),
        PathItem(str(sibling)),
    ]

    filtered = collection.filter_overlapping_directories(items)

    assert [item.full for item in filtered] == [
        str(nested_file),
        str(sibling),
    ]


def test_filter_overlapping_directories_keeps_boundary_and_independent_dirs(
    tmp_path,
):
    boundary = tmp_path / "boundary"
    independent = tmp_path / "independent"
    boundary.mkdir()
    independent.mkdir()
    internal = boundary / "not-selected.txt"
    internal.write_text("content", encoding="utf-8")

    items = [PathItem(str(boundary)), PathItem(str(independent))]

    assert collection.filter_overlapping_directories(items) == items


@pytest.mark.skipif(os.name != "nt", reason="Windows path identity is case-insensitive")
def test_filter_overlapping_directories_uses_platform_case_rules(tmp_path):
    parent = tmp_path / "Parent"
    child = parent / "Child"
    child.mkdir(parents=True)

    filtered = collection.filter_overlapping_directories(
        [PathItem(str(parent)), PathItem(str(parent).lower() + os.sep + "child")]
    )

    assert len(filtered) == 1
    assert filtered[0].is_dir is True


def test_filter_overlapping_directories_recognizes_symlinked_parent(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    child = real / "child.txt"
    child.write_text("content", encoding="utf-8")
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(real, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"directory symlink unavailable: {exc}")

    items = [PathItem(str(real)), PathItem(str(alias / "child.txt"))]

    assert collection.filter_overlapping_directories(items) == [items[1]]


def test_filter_overlapping_directories_keeps_symlink_entry_separate_from_target(
    tmp_path,
):
    real = tmp_path / "real"
    real.mkdir()
    child = real / "child.txt"
    child.write_text("content", encoding="utf-8")
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(real, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"directory symlink unavailable: {exc}")

    items = [PathItem(str(alias)), PathItem(str(child))]

    assert collection.filter_overlapping_directories(items) == items


def test_exclude_files(tmp_path):
    _make_tree(tmp_path)
    items = [PathItem(str(tmp_path / "a.txt")), PathItem(str(tmp_path / "sub"))]
    ex = ExcludeOptions(files=True)
    kept = collection.apply_excludes(items, ex)
    assert [i.full for i in kept] == [str(tmp_path / "sub")]


def test_exclude_dirs(tmp_path):
    _make_tree(tmp_path)
    items = [PathItem(str(tmp_path / "a.txt")), PathItem(str(tmp_path / "sub"))]
    ex = ExcludeOptions(dirs=True)
    kept = collection.apply_excludes(items, ex)
    assert [i.full for i in kept] == [str(tmp_path / "a.txt")]


def test_display_base_single_dir(tmp_path):
    d = tmp_path / "a" / "b"
    d.mkdir(parents=True)
    # 单目录输入 → 基准向上取一级（显示 b\...）
    assert display_base([str(d)]) == str(d.parent)


def test_display_base_multi_files(tmp_path):
    f1 = tmp_path / "x" / "1.txt"
    f2 = tmp_path / "x" / "2.txt"
    f1.parent.mkdir(parents=True)
    f1.write_text("1", encoding="utf-8")
    f2.write_text("2", encoding="utf-8")
    assert display_base([str(f1), str(f2)]) == str(tmp_path / "x")


def test_display_base_empty_and_missing(tmp_path):
    assert display_base([]) == ""
    assert display_base([str(tmp_path / "nope.txt")]) == str(tmp_path)


def test_exclude_symlink(tmp_path):
    target = tmp_path / "target.txt"
    target.write_text("x", encoding="utf-8")
    link = tmp_path / "link.txt"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("当前平台不支持符号链接")
    items = [PathItem(str(target)), PathItem(str(link))]
    ex = ExcludeOptions(symlinks=True)
    kept = collection.apply_excludes(items, ex)
    assert [i.full for i in kept] == [str(target)]


def test_sort_items_default_keeps_order(tmp_path):
    _make_tree(tmp_path)
    items = [PathItem(str(tmp_path / "sub")), PathItem(str(tmp_path / "a.txt"))]
    got = collection.sort_items(items, "default")
    assert got is items  # 不排序：原列表直接返回


def test_sort_items_by_name_case_insensitive(tmp_path):
    (tmp_path / "z.txt").write_text("1", encoding="utf-8")
    (tmp_path / "A.txt").write_text("2", encoding="utf-8")
    items = [PathItem(str(tmp_path / "z.txt")), PathItem(str(tmp_path / "A.txt"))]
    got = collection.sort_items(items, "name")
    assert [i.name for i in got] == ["A.txt", "z.txt"]  # normcase：A 排在 z 前


def test_sort_items_by_path(tmp_path):
    _make_tree(tmp_path)
    items = [
        PathItem(str(tmp_path / "sub" / "b.txt")),
        PathItem(str(tmp_path / "a.txt")),
    ]
    got = collection.sort_items(items, "path")
    assert [i.full for i in got] == [
        str(tmp_path / "a.txt"),
        str(tmp_path / "sub" / "b.txt"),
    ]


def test_sort_items_by_mtime(tmp_path):
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    a.write_text("1", encoding="utf-8")
    b.write_text("2", encoding="utf-8")
    past = 1_000_000_000
    os.utime(a, (past, past))
    os.utime(b, (past + 10, past + 10))
    items = [PathItem(str(b)), PathItem(str(a))]  # 输入顺序：b 在前
    got = collection.sort_items(items, "mtime")
    assert [i.name for i in got] == ["a.txt", "b.txt"]  # 修改时间早的在前


def test_sort_items_by_size(tmp_path):
    small = tmp_path / "small.txt"
    big = tmp_path / "big.txt"
    small.write_text("x", encoding="utf-8")
    big.write_text("x" * 100, encoding="utf-8")
    items = [PathItem(str(big)), PathItem(str(small))]
    got = collection.sort_items(items, "size")
    assert [i.name for i in got] == ["small.txt", "big.txt"]


def test_sort_items_unknown_key_keeps_order(tmp_path):
    items = [PathItem(str(tmp_path / "b.txt")), PathItem(str(tmp_path / "a.txt"))]
    got = collection.sort_items(items, "bogus")
    assert got is items  # 未知值安全回退原顺序


def test_sort_items_default_reverse_reverses_order(tmp_path):
    """default + reverse：反转收集顺序。"""
    items = [PathItem(str(tmp_path / "a.txt")), PathItem(str(tmp_path / "b.txt"))]
    got = collection.sort_items(items, "default", reverse=True)
    assert [i.name for i in got] == ["b.txt", "a.txt"]
    assert got is not items  # 反转产生新列表


def test_sort_items_reverse_name_descending(tmp_path):
    (tmp_path / "z.txt").write_text("1", encoding="utf-8")
    (tmp_path / "A.txt").write_text("2", encoding="utf-8")
    items = [PathItem(str(tmp_path / "A.txt")), PathItem(str(tmp_path / "z.txt"))]
    got = collection.sort_items(items, "name", reverse=True)
    assert [i.name for i in got] == ["z.txt", "A.txt"]  # 降序


def test_sort_items_reverse_mtime_descending(tmp_path):
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    a.write_text("1", encoding="utf-8")
    b.write_text("2", encoding="utf-8")
    past = 1_000_000_000
    os.utime(a, (past, past))
    os.utime(b, (past + 10, past + 10))
    items = [PathItem(str(a)), PathItem(str(b))]
    got = collection.sort_items(items, "mtime", reverse=True)
    assert [i.name for i in got] == ["b.txt", "a.txt"]  # 修改时间新的在前
