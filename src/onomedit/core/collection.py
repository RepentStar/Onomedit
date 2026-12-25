"""数据管理：文件数组构建、子文件夹展开、排除过滤、重命名排序。"""

from __future__ import annotations

import glob
import os
import stat
import subprocess
import sys
from pathlib import Path

from onomedit.core.absolute_path import (
    AbsoluteItem,
    SourceEntry,
    path_case_key,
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


def path_key(path: str) -> str:
    """Return a normalized, volume-aware comparison key for ``path``."""
    return path_case_key(os.path.normpath(os.path.abspath(path)))


def creation_time(st: os.stat_result) -> float:
    """Return file creation timestamp, falling back to mtime when unsupported."""
    birthtime = getattr(st, "st_birthtime", None)
    if birthtime is not None:
        return birthtime
    if os.name == "nt":
        return st.st_ctime
    return st.st_mtime


def read_stream_paths(stream=None) -> list[str]:
    """从 stdin 逐行读取路径（管道输入），去掉行尾换行并跳过空行。

    配合 shell 管道：``dir /b | onomedit rename`` 之类把外部命令输出直接当作
    待重命名路径列表。相对路径按进程当前工作目录解析（与 glob 一致）。
    """
    stream = stream if stream is not None else sys.stdin
    out: list[str] = []
    for line in stream:
        cleaned = line.rstrip("\r\n")
        if cleaned.strip():
            out.append(cleaned)
    return out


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
        if os.path.exists(p):
            expanded.append(p)
        elif glob.has_magic(p):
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
    指向同一文件，故以规范化绝对路径键去重（Linux 保留大小写，Windows 及
    macOS 大小写不敏感卷自动折叠大小写）。
    """
    seen: set[str] = set()
    out: list[PathItem] = []
    for item in items:
        key = path_key(item.full)
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def _git_subprocess_kwargs() -> dict:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


def _run_git_toplevel(directory: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", directory, "rev-parse", "--show-toplevel"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            **_git_subprocess_kwargs(),
        )
        root = (
            os.fsdecode(result.stdout.removesuffix(b"\r\n").removesuffix(b"\n"))
            if result.returncode == 0 and result.stdout
            else None
        )
        return os.path.abspath(root) if root else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _is_redirect_link(path: str) -> bool:
    trimmed = path.rstrip(os.sep + (os.altsep or "")) or path
    try:
        st = os.lstat(trimmed)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    if os.name == "nt":
        tag = getattr(st, "st_reparse_tag", 0)
        return tag in (
            getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C),
            getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003),
        )
    return False


def _discover_git_root_ancestors(
    directory: str,
    discovered: dict[str, str | None],
    *,
    stop_at_link: bool,
) -> tuple[str | None, bool]:
    visited: list[str] = []
    cur = directory
    while True:
        cur_key = path_case_key(cur)
        if cur_key in discovered:
            root = discovered[cur_key]
            for key in visited:
                discovered[key] = root
            return root, False
        visited.append(cur_key)
        base = os.path.basename(cur)
        if base == ".git" or (os.name == "nt" and base.lower() == ".git"):
            for key in visited:
                discovered[key] = None
            return None, False
        if os.path.lexists(os.path.join(cur, ".git")):
            root = _run_git_toplevel(cur)
            for key in visited:
                discovered[key] = root
            return root, False
        if stop_at_link and _is_redirect_link(cur):
            return None, True
        parent = os.path.dirname(cur)
        if parent == cur:
            for key in visited:
                discovered[key] = None
            return None, False
        cur = parent


def _discover_git_root(
    directory: str, discovered: dict[str, str | None], *, use_env_override: bool
) -> str | None:
    normalized = os.path.normpath(directory)
    directory_key = path_case_key(normalized)
    if directory_key in discovered:
        return discovered[directory_key]
    if use_env_override:
        root = _run_git_toplevel(normalized)
        discovered[directory_key] = root
        return root

    root, hit_link = _discover_git_root_ancestors(
        normalized, discovered, stop_at_link=True
    )
    if hit_link:
        real_dir = os.path.normpath(os.path.realpath(normalized))
        root, _ = _discover_git_root_ancestors(
            real_dir, discovered, stop_at_link=False
        )
        discovered[directory_key] = root
    return root


def _git_relative_directory(directory: str, root: str) -> str | None:
    for candidate_dir, candidate_root in (
        (directory, root),
        (os.path.realpath(directory), os.path.realpath(root)),
    ):
        try:
            relative = os.path.relpath(candidate_dir, candidate_root)
        except (OSError, ValueError):
            continue
        if relative != os.pardir and not relative.startswith(os.pardir + os.sep):
            return "" if relative == "." else relative
    return None


def filter_gitignored(items: list[PathItem]) -> list[PathItem]:
    """Remove candidates ignored by Git, preserving input order and spelling.

    Repository discovery walks parent directories in-process and caches ancestor
    results for this call. Git receives repository-relative paths separated by
    NUL bytes so unusual names cannot be confused with record boundaries.
    """
    if not items:
        return items

    use_env_override = bool(
        os.environ.get("GIT_DIR")
        or os.environ.get("GIT_WORK_TREE")
        or os.environ.get("GIT_CEILING_DIRECTORIES")
    )
    repositories: dict[str, tuple[str, list[tuple[int, str]]]] = {}
    discovered: dict[str, str | None] = {}
    for index, item in enumerate(items):
        absolute = os.path.abspath(item.full)
        is_real_dir = os.path.isdir(absolute) and not _is_redirect_link(absolute)
        directory = absolute if is_real_dir else os.path.dirname(absolute)
        root = _discover_git_root(
            directory, discovered, use_env_override=use_env_override
        )
        if root is None:
            continue
        rel_dir = _git_relative_directory(directory, root)
        if rel_dir is None:
            continue
        if is_real_dir:
            relative = rel_dir or "."
        else:
            name = os.path.basename(absolute)
            relative = os.path.join(rel_dir, name) if rel_dir else name
        relative = relative.replace(os.sep, "/")
        if os.altsep:
            relative = relative.replace(os.altsep, "/")
        root_key = path_case_key(os.path.normpath(root))
        repositories.setdefault(root_key, (root, []))[1].append((index, relative))

    ignored_indices: set[int] = set()
    git_kwargs = _git_subprocess_kwargs()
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
                **git_kwargs,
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
                    **git_kwargs,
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
    if not any(item.is_dir for item in items):
        return items
    real_parents: dict[str, str] = {}
    identities = [_candidate_path_keys(item.full, real_parents) for item in items]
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
            if (key := path_case_key(str(parent))) in lexical_directories
        )
        resolved_overlaps.update(
            key
            for parent in Path(resolved_path).parents
            if (key := path_case_key(str(parent))) in resolved_directories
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


def _candidate_path_keys(
    path: str, real_parents: dict[str, str] | None = None
) -> tuple[str, str]:
    """Return lexical and parent-resolved identities for one directory entry."""
    lexical_path = os.path.normpath(os.path.abspath(path))
    parent = os.path.dirname(lexical_path)
    if real_parents is not None:
        resolved_parent = real_parents.get(parent)
        if resolved_parent is None:
            resolved_parent = os.path.realpath(parent)
            real_parents[parent] = resolved_parent
    else:
        resolved_parent = os.path.realpath(parent)
    resolved_entry = os.path.join(resolved_parent, os.path.basename(lexical_path))
    return (
        path_case_key(lexical_path),
        path_case_key(os.path.normpath(resolved_entry)),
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
        key = lambda i: i.name.lower()
    elif sort_by == SORT_BY_PATH:
        key = lambda i: path_case_key(i.full)
    elif sort_by == SORT_BY_MTIME:
        key = lambda i: _stat_attr(i.full, "st_mtime")
    elif sort_by == SORT_BY_CTIME:
        key = lambda i: _stat_ctime(i.full)
    else:  # SORT_BY_SIZE
        key = lambda i: _stat_attr(i.full, "st_size")
    return sorted(items, key=key, reverse=reverse)


def _stat_attr(path: str, attr: str):
    try:
        return getattr(os.stat(path), attr)
    except OSError:
        return 0.0


def _stat_ctime(path: str) -> float:
    try:
        return creation_time(os.stat(path))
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
