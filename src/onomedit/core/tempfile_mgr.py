"""临时文件读写：行序列化、行数校验、文件签名。

行数与文件数不一致必须中止（防错位改名）；临时文件路径可被调用方覆盖（测试隔离/多实例）。"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from onomedit.core import debug_log
from onomedit.i18n import tr


class LineCountError(ValueError):
    """临时文件行数与文件数不一致。"""


def write_items(
    items, path_type: str, temp_dir: str | os.PathLike | None = None
) -> tuple[Path, list[str]]:
    """把路径对象序列化写入 UTF-8 临时文件。

    返回 (临时文件路径, 原始行列表)。每项一行，尾部换行。
    """
    lines = [it.serialize(path_type) for it in items]
    fd, path = tempfile.mkstemp(
        prefix="onomedit_", suffix=".txt", dir=temp_dir, text=True
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            for line in lines:
                f.write(line + "\n")
    except Exception:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    if debug_log.is_enabled():
        debug_log.event(
            "tempfile_mgr",
            f"write_items path={path} count={len(lines)} path_type={path_type}",
        )
    return Path(path), lines


def read_lines(
    path: str | os.PathLike,
    expected_count: int,
    *,
    absolute: bool = False,
    path_type: str | None = None,
) -> list[str]:
    """读回临时文件并校验行数；不一致抛 LineCountError。"""
    with open(path, "r", encoding="utf-8-sig", newline="" if absolute else None) as f:
        data = f.read()
    if data == "" and expected_count == 1 and path_type == "ext":
        if debug_log.is_enabled():
            debug_log.event(
                "tempfile_mgr",
                f"read_lines path={path} encoding=utf-8-sig lines=1 expected=1 empty_ext=True",
            )
        return [""]
    # Keep Unicode line separators inside each field for path validation.
    records = data.split("\n")
    lines = [line.removesuffix("\r") for line in records[:-1]]
    if records[-1]:
        lines.append(records[-1])
    if len(lines) != expected_count:
        if debug_log.is_enabled():
            debug_log.warn(
                "tempfile_mgr",
                f"read_lines line_count_mismatch path={path} actual={len(lines)} "
                f"expected={expected_count}",
            )
        raise LineCountError(
            tr(
                "临时文件行数 {actual} 与文件数 {expected} 不一致，已中止（防止错位改名）",
                actual=len(lines),
                expected=expected_count,
            )
        )
    if debug_log.is_enabled():
        debug_log.event(
            "tempfile_mgr",
            f"read_lines path={path} encoding=utf-8-sig lines={len(lines)} "
            f"expected={expected_count} absolute={absolute}",
        )
    return lines


def read_filtered_lines(path: str | os.PathLike, maximum_count: int) -> list[str]:
    """Read a filtered editor file, allowing any number of records up to its source count."""
    with open(path, "r", encoding="utf-8-sig") as f:
        lines = [line.removesuffix("\n") for line in f]
    if len(lines) > maximum_count:
        if debug_log.is_enabled():
            debug_log.warn(
                "tempfile_mgr",
                f"read_filtered_lines overflow path={path} actual={len(lines)} "
                f"max={maximum_count}",
            )
        raise LineCountError(
            tr(
                "筛选后的行数 {actual} 超过原始记录数 {maximum}",
                actual=len(lines),
                maximum=maximum_count,
            )
        )
    if debug_log.is_enabled():
        debug_log.event(
            "tempfile_mgr",
            f"read_filtered_lines path={path} encoding=utf-8-sig lines={len(lines)} "
            f"max={maximum_count}",
        )
    return lines


def signature(path: str | os.PathLike) -> tuple[float, int]:
    """记录文件签名（修改时间 + 大小），用于检测编辑器是否保存过。"""
    st = os.stat(path)
    sig = (st.st_mtime, st.st_size)
    if debug_log.is_enabled():
        debug_log.event(
            "tempfile_mgr",
            f"signature path={path} mtime={st.st_mtime} size={st.st_size}",
        )
    return sig


def changed(sig1: tuple[float, int], sig2: tuple[float, int]) -> bool:
    return sig1 != sig2
