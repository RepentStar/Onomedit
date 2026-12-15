"""数据管理：文件数组构建、子文件夹展开、排除过滤、重命名排序。"""

from __future__ import annotations

import glob
import os
import subprocess
import sys
from pathlib import Path

from onomedit.core.absolute_path import (
    AbsoluteItem,
    SourceEntry,
    row_error,
    source_path,
)
from onomedit.core.pathitem import PathItem
from onomedit.utils import clipboard as clipboard_util
from onomedit.utils import fileattr

# 重命名顺序可选项目（默认不排序）
SORT_BY_DEFAULT = "default"
SORT_BY_NAME = "name"
SORT_BY_PATH = "path"
SORT_BY_MTIME = "mtime"
SORT_BY_CTIME = "ctime"
SORT_BY_SIZE = "size"
SORT_BY_CHOICES: tuple[str, ...] = (
    SORT_BY_DEFAULT,
    SORT_BY_NAME,
    SORT_BY_PATH,
    SORT_BY_MTIME,
    SORT_BY_CTIME,
    SORT_BY_SIZE,
)


def read_stream_paths(stream=None) -> list[str]:
    """从 stdin 逐行读取路径（管道输入），清洗空白并跳过空行。

    配合 shell 管道：``dir /b | onomedit rename`` 之类把外部命令输出直接当作
    待重命名路径列表。相对路径按进程当前工作目录解析（与 glob 一致）。
    """
    stream = stream if stream is not None else sys.stdin
    return [line.strip() for line in stream if line.strip()]


def collect_paths(
    raw_paths: list[str] | None, *, use_clipboard: bool = True, recursive: bool = False
) -> list[str]:
    """收集文件路径：参数优先，否则读剪贴板；过滤不存在的路径。

    Windows 上 shell 不展开通配符，程序内主动展开（glob）。
    独占路径段的 ** 默认匹配零层或任意多层目录。
    recursive=True 时，为其余通配符模式在最后一个路径段前插入 **。
    """
    paths: list[str] = []
    if raw_paths:
        paths.extend(raw_paths)
    elif use_clipboard:
        # 剪贴板：优先 CF_HDROP（资源管理器复制文件/文件夹），否则解析文本路径
        paths.extend(clipboard_util.get_paths())
    expanded: list[str] = []
    separators = os.sep + (os.altsep or "")
    for p in paths:
        if glob.has_magic(p):
            tail = os.path.splitdrive(p)[1]
            if os.altsep:
                tail = tail.replace(os.altsep, os.sep)
            has_globstar = "**" in tail.split(os.sep)
            recursive_glob = recursive or has_globstar
            if recursive:
                if not has_globstar:
                    trimmed = p.rstrip(separators)
                    parent, name = os.path.split(trimmed)
                    p = os.path.join(parent, "**", name) + p[len(trimmed) :]
            for match in glob.glob(p, recursive=True):
                # 目录匹配项可能自带尾部分隔符，编辑器需要其实际名称。
                parent, name = os.path.split(match)
                candidate = match if name else parent
                if os.path.exists(candidate) and (
                    not recursive_glob or not os.path.isdir(candidate)
                ):
                    expanded.append(candidate)
        else:
            expanded.append(p)
    return [p for p in expanded if os.path.exists(p)]


def build_items(paths: list[str]) -> list[PathItem]:
    return [PathItem(p) for p in paths]


def dedupe_items(items: list[PathItem]) -> list[PathItem]:
    """按规范化绝对路径去重，保留首次出现的条目。

    Windows 文件系统大小写不敏感，且 ``a.txt`` 与 ``.\\a.txt``、``./A.TXT`` 均
    指向同一文件，故以 ``normcase(abspath(...))`` 为去重键（POSIX 上 normcase
    原样返回，大小写不同的文件不会被误合并）。
    """
    seen: set[str] = set()
    out: list[PathItem] = []
    for item in items:
        key = os.path.normcase(os.path.abspath(item.full))
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def filter_gitignored(items: list[PathItem]) -> list[PathItem]:
    """Remove candidates ignored by Git, preserving input order and spelling.

    Repository discovery is cached by candidate directory for this call. Git
    receives repository-relative paths separated by NUL bytes so unusual names
    cannot be confused with record boundaries.
    """
    if not items:
        return items

    repositories: dict[str, tuple[str, list[tuple[int, str]]]] = {}
    discovered: dict[str, str | None] = {}
    for index, item in enumerate(items):
        absolute = os.path.abspath(item.full)
        directory = absolute if os.path.isdir(absolute) else os.path.dirname(absolute)
        directory_key = os.path.normcase(os.path.normpath(directory))
        if directory_key not in discovered:
            try:
                result = subprocess.run(
                    ["git", "-C", directory, "rev-parse", "--show-toplevel"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                root = (
                    os.fsdecode(result.stdout.removesuffix(b"\n"))
                    if result.returncode == 0 and result.stdout
                    else None
                )
                discovered[directory_key] = os.path.abspath(root) if root else None
            except (OSError, subprocess.SubprocessError, ValueError):
                discovered[directory_key] = None
        root = discovered[directory_key]
        if root is None:
            continue
        try:
            relative = os.path.relpath(absolute, root)
            if relative == os.pardir or relative.startswith(os.pardir + os.sep):
                continue
            relative = relative.replace(os.sep, "/")
            if os.altsep:
                relative = relative.replace(os.altsep, "/")
        except (OSError, ValueError):
            continue
        root_key = os.path.normcase(os.path.normpath(root))
        repositories.setdefault(root_key, (root, []))[1].append((index, relative))

    ignored_indices: set[int] = set()
    for root, candidates in repositories.values():
        payload = b"".join(os.fsencode(path) + b"\0" for _, path in candidates)
        has_pathspec_magic = any(_has_pathspec_magic(path) for _, path in candidates)
        command = ["git"]
        if has_pathspec_magic:
            command.append("--literal-pathspecs")
        command.extend(["-C", root, "check-ignore", "-z", "--stdin"])
        try:
            result = subprocess.run(
                command,
                input=payload,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
        except (OSError, subprocess.SubprocessError, ValueError):
            continue
        if (
            has_pathspec_magic
            and result.returncode != 0
            and b"pathspec magic not supported by this command: 'literal'"
            in result.stderr
        ):
            # Some Git versions reject --literal-pathspecs for check-ignore.
            # A ./ prefix prevents leading pathspec magic while preserving the
            # literal repository-relative path on those versions.
            fallback_payload = b"".join(
                b"./" + os.fsencode(path) + b"\0" for _, path in candidates
            )
            try:
                result = subprocess.run(
                    ["git", "-C", root, "check-ignore", "-z", "--stdin"],
                    input=fallback_payload,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError, ValueError):
                continue
        if result.returncode not in (0, 1):
            continue
        output = result.stdout
        if output and not output.endswith(b"\0"):
            continue
        try:
            ignored_paths = {
                os.path.normcase(os.path.normpath(os.fsdecode(path)))
                for path in output.split(b"\0")
                if path
            }
        except UnicodeError:
            continue
        candidate_paths = {
            os.path.normcase(os.path.normpath(path)) for _, path in candidates
        }
        if not ignored_paths <= candidate_paths:
            continue
        ignored_indices.update(
            index
            for index, path in candidates
            if os.path.normcase(os.path.normpath(path)) in ignored_paths
        )

    return [item for index, item in enumerate(items) if index not in ignored_indices]


def _has_pathspec_magic(path: str) -> bool:
    """Conservatively treat colon-prefixed Git paths as possible magic."""
    return path.startswith(":")


def filter_overlapping_directories(items: list[PathItem]) -> list[PathItem]:
    """Remove directory candidates that have another selected descendant."""
    identities = [_candidate_path_keys(item.full) for item in items]
    lexical_directories = {
        identities[index][0] for index, item in enumerate(items) if item.is_dir
    }
    resolved_directories = {
        identities[index][1] for index, item in enumerate(items) if item.is_dir
    }
    lexical_overlaps: set[str] = set()
    resolved_overlaps: set[str] = set()
    for lexical_path, resolved_path in identities:
        lexical_overlaps.update(
            key
            for parent in Path(lexical_path).parents
            if (key := os.path.normcase(str(parent))) in lexical_directories
        )
        resolved_overlaps.update(
            key
            for parent in Path(resolved_path).parents
            if (key := os.path.normcase(str(parent))) in resolved_directories
        )
    out: list[PathItem] = []
    for index, item in enumerate(items):
        lexical_path, resolved_path = identities[index]
        if not item.is_dir or (
            lexical_path not in lexical_overlaps
            and resolved_path not in resolved_overlaps
        ):
            out.append(item)
    return out


def _candidate_path_keys(path: str) -> tuple[str, str]:
    """Return lexical and parent-resolved identities for one directory entry."""
    lexical_path = os.path.normpath(os.path.abspath(path))
    parent = os.path.dirname(lexical_path)
    resolved_entry = os.path.join(os.path.realpath(parent), os.path.basename(lexical_path))
    return (
        os.path.normcase(lexical_path),
        os.path.normcase(os.path.normpath(resolved_entry)),
    )


def absolute_items(items: list[PathItem], cwd: str) -> list[AbsoluteItem]:
    """Prepare and deduplicate by resolved parent and final directory entry."""
    selected: dict[str, AbsoluteItem] = {}
    for line, item in enumerate(items, 1):
        try:
            source = SourceEntry.read(source_path(item.full, cwd))
        except (OSError, ValueError) as exc:
            raise ValueError(row_error(line, item.full, "", exc)) from exc
        if source.key not in selected:
            selected[source.key] = AbsoluteItem(source, is_dir=item.is_dir)
    return list(selected.values())


def expand_subdirs(items: list[PathItem], depth: int) -> list[PathItem]:
    """把目录项展开为其（限层级）子内容：depth=1 为直接子项，depth=2 再含下一层；
    depth<=0 不展开；展开后的目录项本身不再保留。"""
    if depth <= 0:
        return items
    out: list[PathItem] = []
    for item in items:
        p = item.full
        if not os.path.isdir(p):
            out.append(item)
            continue
        for root, dirs, files in os.walk(p):
            rel = os.path.relpath(root, p)
            level = 0 if rel == "." else rel.count(os.sep) + 1
            if level >= depth:
                # 到达层级边界：剪枝（其内容属于更深层级），本层内容不加入
                dirs[:] = []
                continue
            for d in dirs:
                out.append(PathItem(os.path.join(root, d)))
            for f in files:
                out.append(PathItem(os.path.join(root, f)))
    return out


def display_base(paths: list[str]) -> str:
    """确认窗口显示基准：输入路径的公共父目录。

    单目录输入再向上取一级（选 ``C:\\a\\b`` 展开 → 显示 ``b\\...``）；
    无法计算（不同盘符等）时返回空串。"""
    if not paths:
        return ""
    abs_paths = [os.path.abspath(p) for p in paths]
    try:
        common = os.path.commonpath(abs_paths)
    except ValueError:
        return ""
    if len(paths) == 1:
        common = os.path.dirname(common)
    return common


def sort_items(
    items: list[PathItem], sort_by: str = SORT_BY_DEFAULT, reverse: bool = False
) -> list[PathItem]:
    """按指定项目排序重命名顺序；default 或未知值保持原顺序（不复制列表）。

    - reverse=True 时：default 下反转原顺序，其余按排序键降序；
    - 名称/路径排序用 ``normcase`` 保证 Windows 上大小写不敏感且结果可预测；
      时间/大小排序取 stat 值，stat 失败（权限等）时按 0 处理不中断流程。
    """
    if sort_by == SORT_BY_DEFAULT or sort_by not in SORT_BY_CHOICES:
        if reverse:
            return list(reversed(items))
        return items
    if sort_by == SORT_BY_NAME:
        key = lambda i: os.path.normcase(i.name)
    elif sort_by == SORT_BY_PATH:
        key = lambda i: os.path.normcase(i.full)
    elif sort_by == SORT_BY_MTIME:
        key = lambda i: _stat_attr(i.full, "st_mtime")
    elif sort_by == SORT_BY_CTIME:
        key = lambda i: _stat_attr(i.full, "st_ctime")
    else:  # SORT_BY_SIZE
        key = lambda i: _stat_attr(i.full, "st_size")
    return sorted(items, key=key, reverse=reverse)


def _stat_attr(path: str, attr: str):
    try:
        return getattr(os.stat(path), attr)
    except OSError:
        return 0.0


def apply_excludes(
    items: list[PathItem], exclude, *, absolute: bool = False
) -> list[PathItem]:
    """应用六类排除开关（文件/目录/符号链接/只读/隐藏/系统）。

    符号链接用 ``islink`` 而非存在性；隐藏/系统/只读 Windows 按属性位，
    其他平台由 fileattr 降级。
    """
    out: list[PathItem] = []
    for item in items:
        p = item.full
        if exclude.files and os.path.isfile(p):
            continue
        if exclude.dirs and os.path.isdir(p):
            continue
        link_path = (p.rstrip(os.sep + (os.altsep or "")) or p) if absolute else p
        if exclude.symlinks and os.path.islink(link_path):
            continue
        if exclude.readonly and fileattr.is_readonly(p):
            continue
        if exclude.hidden:
            hidden_path = p
            if absolute and os.name == "posix":
                # A final dot segment names the referenced directory for hidden filtering.
                hidden_path = link_path
                if os.path.basename(link_path) in (".", ".."):
                    hidden_path = os.path.realpath(link_path)
            if fileattr.is_hidden(hidden_path):
                continue
        if exclude.system and fileattr.is_system(p):
            continue
        out.append(item)
    return out
