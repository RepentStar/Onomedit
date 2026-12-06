"""路径封装：单个文件路径四段（全路径/目录/名/扩展名）与序列化/重命名。

路径段拆分必须兼容点开头文件（``.gitignore``）与多扩展名文件（``a.tar.gz``），
序列化与反序列化严格对称。"""

from __future__ import annotations

import errno
import os
import sys
from functools import lru_cache

from onomedit.i18n import tr

PATH_TYPE_FULL = "full"
PATH_TYPE_NAME = "name"
PATH_TYPE_STEM = "stem"
PATH_TYPE_EXT = "ext"
PATH_TYPES = (PATH_TYPE_FULL, PATH_TYPE_NAME, PATH_TYPE_STEM, PATH_TYPE_EXT)


class PathItem:
    """封装单个文件路径，提供四段惰性属性与段级读写。"""

    __slots__ = ("full", "is_dir")

    def __init__(self, full: str | os.PathLike, *, is_dir: bool | None = None):
        self.full = os.fspath(full)
        # 编辑后的目标路径通常还不存在，因此允许调用方沿用源项目的类型。
        self.is_dir = os.path.isdir(self.full) if is_dir is None else is_dir

    @property
    def directory(self) -> str:
        return os.path.dirname(self.full)

    @property
    def name(self) -> str:
        return os.path.basename(self.full)

    @property
    def stem(self) -> str:
        if self.is_dir:
            return self.name
        return os.path.splitext(self.name)[0]

    @property
    def ext(self) -> str:
        """扩展名（含点，如 ``.txt``；无扩展名为空串）。"""
        if self.is_dir:
            return ""
        return os.path.splitext(self.name)[1]

    def get_field(self, scope: str) -> str:
        if scope not in PATH_TYPES:
            raise ValueError(tr("未知路径类型: {scope}", scope=scope))
        return getattr(self, scope)

    def with_field(self, scope: str, value: str, *, native: bool = False) -> str:
        """把编辑后的某段写回全路径（序列化/反序列化对称的关键）。

        拼接时保持原路径的分隔符风格（正/反斜杠），不做无谓转换。
        """
        if scope == "full":
            return value
        parent = self.directory
        join = join_name if native else self._join
        if scope == "name":
            return join(parent, value)
        if scope == "stem":
            return join(parent, value + self.ext)
        if scope == "ext":
            return join(parent, self.stem + value)
        raise ValueError(tr("未知路径类型: {scope}", scope=scope))

    @staticmethod
    def _join(parent: str, value: str) -> str:
        if not parent:
            return value
        sep = "/" if "/" in parent else os.sep
        return parent.rstrip("/\\") + sep + value

    def serialize(self, path_type: str) -> str:
        """按路径类型生成临时文件中的一行。"""
        return self.get_field(path_type)

    def rename(self, target: str | os.PathLike) -> None:
        """执行重命名；失败抛 OSError，由调用方记录。"""
        rename_ensure_parent(self.full, os.fspath(target))

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"PathItem({self.full!r})"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, PathItem) and self.full == other.full

    def __hash__(self) -> int:
        return hash(self.full)


def join_name(parent: str, name: str) -> str:
    """Append a literal name without interpreting a leading Windows drive prefix."""
    separators = (os.sep, os.altsep) if os.altsep else (os.sep,)
    return (
        parent + (os.sep if parent and not parent.endswith(separators) else "") + name
    )


def rename_ensure_parent(old: str, new: str) -> None:
    """执行重命名；目标父目录缺失时先递归创建再重试一次。

    全路径模式支持通过重命名移动文件，目标目录可能尚不存在（如
    ``C:\\data\\new\\file.txt``）；此时创建缺失的父目录后再次尝试。
    仅当源仍存在（排除源缺失导致的 ``FileNotFoundError``）时创建目录；
    其余情况原样抛出 OSError，由调用方决定如何处理（记录失败等）。
    """
    try:
        os.rename(old, new)
        return
    except FileNotFoundError:
        if not os.path.exists(old):
            raise
        parent = os.path.dirname(new)
        if not parent:
            raise
        os.makedirs(parent, exist_ok=True)
        os.rename(old, new)


@lru_cache(maxsize=1)
def _native_rename():
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
    except (ImportError, OSError) as exc:
        raise OSError(errno.ENOTSUP, tr("当前平台不支持无覆盖重命名")) from exc
    if sys.platform == "linux" and hasattr(libc, "renameat2"):
        rename = libc.renameat2
        rename.argtypes = (
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        )
        rename.restype = ctypes.c_int

        def move(old: bytes, new: bytes) -> int:
            at_fdcwd = -100
            rename_noreplace = 1
            if rename(at_fdcwd, old, at_fdcwd, new, rename_noreplace) != 0:
                return ctypes.get_errno() or errno.EIO
            return 0

        return move
    if sys.platform == "darwin" and hasattr(libc, "renamex_np"):
        rename = libc.renamex_np
        rename.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
        rename.restype = ctypes.c_int

        def move(old: bytes, new: bytes) -> int:
            rename_excl = 0x00000004
            if rename(old, new, rename_excl) != 0:
                return ctypes.get_errno() or errno.EIO
            return 0

        return move
    raise OSError(errno.ENOTSUP, tr("当前平台不支持无覆盖重命名"))


def require_rename_no_replace() -> None:
    if os.name != "nt":
        _native_rename()


def rename_no_replace(old: str, new: str) -> None:
    """Move one directory entry atomically, failing if the target already exists."""
    if os.name == "nt":
        os.rename(old, new)
        return
    code = _native_rename()(os.fsencode(old), os.fsencode(new))
    if code:
        reason = os.strerror(code)
        if code in (errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EINVAL):
            reason = tr("文件系统不支持无覆盖重命名: {error}", error=reason)
        raise OSError(code, reason, old, None, new)


def rename_no_replace_ensure_parent(old: str, new: str) -> None:
    """Atomically move without replacing a target, creating missing parents as needed."""
    try:
        rename_no_replace(old, new)
    except FileNotFoundError:
        if not os.path.exists(old):
            raise
        parent = os.path.dirname(new)
        if not parent:
            raise
        os.makedirs(parent, exist_ok=True)
        rename_no_replace(old, new)
