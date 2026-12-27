"""重命名主流程编排：收集 → 编辑器 → 读回 → 应用规则 → 执行 → 日志。"""

from __future__ import annotations

import difflib
import errno
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import cast

from onomedit.core import collection, debug_log, editor, pathitem, rules, tempfile_mgr
from onomedit.core import config as config_mod
from onomedit.core.absolute_path import (
    AbsoluteItem,
    Identity,
    SourceEntry,
    entry_identity,
    matching_entry_names,
    path_case_key,
    row_error,
    validate_name_segment,
    validate_target,
    validate_text,
)
from onomedit.core.absolute_rename import (
    AbsoluteMove,
    AbsoluteRenamer,
    build_absolute_moves,
)
from onomedit.core.logger import RenameLogger
from onomedit.core.pathitem import PathItem
from onomedit.core.template import (
    BatchContext,
    CompiledBatch,
    ProjectContext,
    TemplateError,
    compile_batch,
)
from onomedit.core.template.parser import Literal
from onomedit.core.undo import EntryRef, RestoreSnapshot, partial_indexes
from onomedit.i18n import tr
from onomedit.utils import safename


class PipelineError(RuntimeError):
    """主流程中止级错误（无文件、未配置编辑器、行数校验失败等）。"""


class DuplicateTargetError(PipelineError):
    """目标重名：编辑结果中多个文件指向同一目标路径，中止执行（不执行任何重命名）。"""

    def __init__(self, conflicts: list[tuple[str, list[str]]]):
        self.conflicts = conflicts
        lines = [tr("检测到目标重名，已中止（未执行任何重命名）:")]
        for new, olds in conflicts:
            lines.append(tr("  目标: {target}", target=new))
            for old in olds:
                lines.append(f"    <- {old}")
        super().__init__("\n".join(lines))

    @property
    def summary(self) -> str:
        """状态栏用的一句话摘要。"""
        groups = len(self.conflicts)
        involved = sum(len(olds) for _, olds in self.conflicts)
        return tr(
            "检测到目标重名，已中止（未执行任何重命名）: {groups} 组目标、涉及 {files} 个文件",
            groups=groups,
            files=involved,
        )


def find_duplicate_targets(pairs: list[tuple[str, str]]) -> list[tuple[str, list[str]]]:
    """找出目标重名组：不同源文件最终指向同一目标路径。

    - Windows 文件系统大小写不敏感：``same.txt`` 与 ``SAME.TXT`` 视为同一目标。
    - 无变化项（``old == new``，保持原名）不算"重命名到重名目标"，不参与判定。

    返回 ``[(目标路径, [源路径, ...]), ...]``，按目标首次出现顺序，仅含重复组。
    """
    groups: dict[str, list[str]] = {}
    first: dict[str, str] = {}
    for old, new in pairs:
        if old == new:
            continue
        key = path_case_key(new)
        first.setdefault(key, new)
        groups.setdefault(key, []).append(old)
    return [(first[key], groups[key]) for key in groups if len(groups[key]) > 1]


def _contains_template_expression(text: str) -> bool:
    index = 0
    while index < len(text):
        if text.startswith("$$", index):
            index += 2
        elif text.startswith("${", index):
            return True
        else:
            index += 1
    return False


@dataclass
class RenameResult:
    """批量重命名结果：成功 / 失败 / 无变化（跳过）。"""

    success: list[tuple[str, str]] = field(default_factory=list)
    failed: list[tuple[str, str, str]] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    log_errors: list[str] = field(default_factory=list)
    state_errors: list[str] = field(default_factory=list)
    identity_warnings: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.success) + len(self.failed) + len(self.skipped)

    @property
    def changed(self) -> int:
        return len(self.success) + len(self.failed)


@dataclass
class PreviewRow:
    """列表窗口/预览用：原文件名、新文件名、差异、距离。"""

    old: str
    new: str
    diff: str
    distance: int


@dataclass
class PipelineOutcome:
    result: RenameResult = field(default_factory=RenameResult)
    pairs: list[tuple[str, str]] = field(default_factory=list)
    preview: list[PreviewRow] | None = None
    dry_run: bool = False
    temp_path: str | Path = ""
    template_detected: bool = False
    template_plan: FrozenTemplatePlan | None = None


@dataclass(frozen=True)
class FrozenTemplatePlan:
    editable_lines: tuple[str, ...]
    requested_targets: tuple[str, ...]
    actual_targets: tuple[str, ...]
    statuses: tuple[str, ...]
    source_identities: tuple[Identity | None, ...]
    execution_pairs: tuple[tuple[str, str], ...]
    context: BatchContext
    compiled: CompiledBatch
    moves: tuple[AbsoluteMove, ...]
    requested_moves: tuple[AbsoluteMove, ...]
    path_type: str
    sanitize: bool


@dataclass(frozen=True)
class PlanOutcome:
    items: tuple[PathItem, ...]
    pairs: tuple[tuple[str, str], ...]
    template_detected: bool
    template_plan: FrozenTemplatePlan | None = None
    preview: tuple[PreviewRow, ...] | None = None
    temp_path: str | Path = ""
    moves: tuple[AbsoluteMove, ...] = ()


class _FrozenRenamer(AbsoluteRenamer):
    def _place(self, move: AbsoluteMove, path: str, has_dependency: bool) -> str:
        # A race after preflight is an operation error, never permission to
        # choose another suffix than the one the user confirmed.
        return super()._place(move, path, True)


def levenshtein(a: str, b: str) -> int:
    """编辑距离（单行内存版）。"""
    if len(a) < len(b):
        a, b = b, a
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def diff_text(a: str, b: str) -> str:
    """单行字符级差异标注：删除 [-x-] 插入 [+y+]。"""
    sm = difflib.SequenceMatcher(None, a, b)
    parts: list[str] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            parts.append(a[i1:i2])
        elif tag == "delete":
            parts.append(f"[-{a[i1:i2]}-]")
        elif tag == "insert":
            parts.append(f"[+{b[j1:j2]}+]")
        else:  # replace
            parts.append(f"[-{a[i1:i2]}-][+{b[j1:j2]}+]")
    return "".join(parts)


@dataclass
class _WorkItem:
    old: str
    new: str
    ref: EntryRef | None
    expected: tuple[int, int, int, int] | None
    is_dir: bool = False


class Renamer:
    """批量重命名执行器：目标重复预检、真冲突序号化、链/环两阶段解环、单文件失败不中断。"""

    def __init__(
        self,
        log: RenameLogger | None = None,
        expected_sources: dict[str, tuple[int, int, int, int]] | None = None,
        *,
        restore_mode: bool = False,
    ):
        self.log = log
        self.result = RenameResult()
        self._pending: dict[str, _WorkItem] = {}
        self._removed: set[int] = set()
        self._moved: dict[str, _WorkItem] = {}
        self._reserved: set[str] = set()
        self._tmp_seq = 0
        self._restore_mode = restore_mode
        self._expected_sources = {
            path: list(identities)
            for path, identities in (expected_sources or {}).items()
        }

    def run(
        self,
        pairs: list[tuple[str, str]],
        *,
        entry_refs: list[EntryRef | None] | None = None,
        expected_identities: list[tuple[int, int, int, int] | None] | None = None,
    ) -> RenameResult:
        enabled = debug_log.is_enabled()
        t0 = time.monotonic() if enabled else 0.0
        conflicts = find_duplicate_targets(pairs)
        if conflicts:
            if enabled:
                debug_log.warn(
                    "pipeline",
                    f"Renamer.run duplicate_targets groups={len(conflicts)} "
                    f"pairs={len(pairs)} restore_mode={self._restore_mode}",
                )
            raise DuplicateTargetError(conflicts)
        if enabled:
            debug_log.event(
                "pipeline",
                f"Renamer.run start pairs={len(pairs)} restore_mode={self._restore_mode}",
            )
        refs = entry_refs if entry_refs is not None else [None] * len(pairs)
        if len(refs) != len(pairs):
            raise ValueError("entry reference count mismatch")
        if expected_identities is not None and len(expected_identities) != len(pairs):
            raise ValueError("identity count mismatch")
        items = []
        for index, ((old, new), ref) in enumerate(zip(pairs, refs)):
            if expected_identities is not None:
                expected = expected_identities[index]
            else:
                expected_values = self._expected_sources.get(old, [])
                expected = expected_values.pop(0) if expected_values else None
            is_dir = os.path.isdir(old) and not os.path.islink(old)
            items.append(_WorkItem(old, new, ref, expected, is_dir=is_dir))

        # 第一阶段：过滤无变化项，保留全部计划目标，再移走冲突目标并完成改名
        self._pending = {}
        self._reserved = set()
        active_items: list[_WorkItem] = []
        for item in items:
            old_key = collection.path_key(item.old)
            new_key = collection.path_key(item.new)
            self._reserved.add(old_key)
            self._reserved.add(new_key)
            if item.old == item.new and not self._restore_mode:
                self.result.skipped.append(item.old)
                if enabled:
                    debug_log.event(
                        "pipeline", f"Renamer skip unchanged path={item.old}"
                    )
                continue
            if item.old != item.new:
                self._pending[old_key] = item
            active_items.append(item)

        for item in active_items:
            if id(item) in self._removed:
                continue
            self._do(item)

        # 第二阶段：被移走的内容落位到最终目标
        for tmp, item in list(self._moved.items()):
            try:
                if self._restore_mode:
                    self._check_identity(tmp, item.expected)
                target = self._place_available(tmp, item.new, is_dir=item.is_dir)
                self.result.success.append((item.old, target))
                if enabled:
                    debug_log.event(
                        "pipeline",
                        f"Renamer phase2_move ok tmp={tmp} orig={item.old} -> actual={target}",
                    )
                self._log_record(item.old, target, item.ref)
            except OSError as e:
                message = self._rollback_temp_after_failure(tmp, item, e)
                self.result.failed.append((item.old, item.new, message))
                if enabled:
                    debug_log.warn(
                        "pipeline",
                        f"Renamer phase2_move fail tmp={tmp} orig={item.old} -> target={item.new} error={message}",
                    )
                self._log_error(f"{item.old} -> {item.new}: {message}")
        if enabled:
            debug_log.event(
                "pipeline",
                f"Renamer.run done restore_mode={self._restore_mode} "
                f"total={self.result.total} success={len(self.result.success)} "
                f"failed={len(self.result.failed)} skipped={len(self.result.skipped)} "
                f"log_errors={len(self.result.log_errors)} state_errors={len(self.result.state_errors)} "
                f"elapsed_ms={debug_log.elapsed_ms(t0)}",
            )
        return self.result

    def _check_identity(
        self, path: str, expected: tuple[int, int, int, int] | None
    ) -> Identity:
        current = entry_identity(path)
        if current is None or (expected is not None and current != expected):
            if debug_log.is_enabled():
                debug_log.warn(
                    "pipeline",
                    f"identity_mismatch path={path} expected={expected} actual={current}",
                )
            raise OSError(tr("恢复源目录项已变化，已跳过: {path}", path=path))
        if debug_log.is_enabled() and self._restore_mode:
            status = "legacy_no_identity" if expected is None else "matched"
            debug_log.event(
                "pipeline",
                f"restore_identity status={status} path={path}",
            )
        return current

    def _do(self, item: _WorkItem) -> None:
        old, new = item.old, item.new
        old_key = collection.path_key(old)
        if old == new and not self._restore_mode:
            if self._pending.get(old_key) is item:
                self._pending.pop(old_key, None)
            self.result.skipped.append(old)
            if debug_log.is_enabled():
                debug_log.event("pipeline", f"Renamer skip unchanged path={old}")
            return
        staged_occupant: tuple[str, _WorkItem] | None = None
        try:
            same_entry = old == new
            case_identity = None
            if self._restore_mode:
                identity = self._check_identity(old, item.expected)
                if (
                    not same_entry
                    and entry_identity(new) == identity
                    and os.path.samefile(
                        os.path.dirname(old) or os.curdir,
                        os.path.dirname(new) or os.curdir,
                    )
                ):
                    same_entry, change_name = matching_entry_names(old, new)
                    if change_name:
                        case_identity = identity
            elif item.expected is not None:
                self._check_identity(old, item.expected)
            if same_entry:
                if self._pending.get(old_key) is item:
                    self._pending.pop(old_key, None)
                self.result.skipped.append(old)
                if debug_log.is_enabled():
                    debug_log.event("pipeline", f"Renamer skip same_entry path={old}")
                self._log_record(old, new, item.ref)
                return
            if case_identity is not None:
                self._move_case_only(old, new, case_identity)
                actual = new
            else:
                staged_occupant = self._stage_occupant(item)
                actual = self._place_available(old, new, is_dir=item.is_dir)
            if self._pending.get(old_key) is item:
                self._pending.pop(old_key, None)
            self.result.success.append((old, actual))
            if debug_log.is_enabled():
                debug_log.event(
                    "pipeline",
                    f"Renamer move ok old={old} -> actual={actual}"
                    + (f" requested={new}" if actual != new else ""),
                )
            self._log_record(old, actual, item.ref)
        except OSError as e:
            if staged_occupant is not None:
                self._rollback_staged_occupant(*staged_occupant)
            if self._pending.get(old_key) is item:
                self._pending.pop(old_key, None)
            self.result.failed.append((old, new, str(e)))
            if debug_log.is_enabled():
                debug_log.warn(
                    "pipeline", f"Renamer move fail old={old} -> new={new} error={e}"
                )
            self._log_error(f"{old} -> {new}: {e}")

    def _stage_occupant(self, item: _WorkItem) -> tuple[str, _WorkItem] | None:
        new_key = collection.path_key(item.new)
        occupant = self._pending.get(new_key)
        if occupant is None or occupant is item or not os.path.lexists(occupant.old):
            return None
        if self._restore_mode:
            self._check_identity(occupant.old, occupant.expected)
        # 链/环：先把尚未执行的目标占用项移出。
        tmp = self._stage(occupant.old)
        self._removed.add(id(occupant))
        self._moved[tmp] = self._pending.pop(new_key)
        return tmp, occupant

    def _rollback_staged_occupant(self, tmp: str, occupant: _WorkItem) -> None:
        if os.path.lexists(occupant.old):
            return
        try:
            if self._restore_mode:
                self._check_identity(tmp, occupant.expected)
            pathitem.rename_no_replace(tmp, occupant.old)
        except OSError:
            # Rollback failed; keep ``tmp`` in ``self._moved`` so Phase 2 can
            # either place it cleanly or report its recovery path.
            return
        self._moved.pop(tmp, None)
        self._removed.discard(id(occupant))
        self._pending[collection.path_key(occupant.old)] = occupant

    def _rollback_temp_after_failure(
        self, tmp: str, item: _WorkItem, error: OSError
    ) -> str:
        try:
            if self._restore_mode:
                self._check_identity(tmp, item.expected)
            if os.path.lexists(item.old):
                raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), item.old)
            pathitem.rename_no_replace(tmp, item.old)
        except OSError as rollback_error:
            reason = tr(
                "暂存恢复失败，恢复路径: {path}；{error}",
                path=tmp,
                error=rollback_error,
            )
            return f"{error}\n{reason}"
        return str(error)

    def _stage(self, path: str) -> str:
        parent = os.path.dirname(path)
        while True:
            self._tmp_seq += 1
            candidate = os.path.join(
                parent, f".__onomedit_tmp_{os.getpid()}_{self._tmp_seq}"
            )
            if os.path.lexists(candidate):
                continue
            try:
                pathitem.rename_no_replace(path, candidate)
            except FileExistsError:
                continue
            else:
                if debug_log.is_enabled():
                    debug_log.event(
                        "pipeline", f"Renamer stage temp {path} -> {candidate}"
                    )
                return candidate

    def _move_case_only(self, old: str, new: str, identity: Identity) -> None:
        self._check_identity(old, identity)
        tmp = self._stage(old)
        try:
            self._check_identity(tmp, identity)
            pathitem.rename_no_replace(tmp, new)
        except OSError as error:
            try:
                self._check_identity(tmp, identity)
                pathitem.rename_no_replace(tmp, old)
            except OSError as rollback_error:
                reason = tr(
                    "暂存恢复失败，恢复路径: {path}；{error}",
                    path=tmp,
                    error=rollback_error,
                )
                raise OSError(f"{error}\n{reason}") from rollback_error
            raise

    def _place_available(self, old: str, target: str, *, is_dir: bool = False) -> str:
        if self._move_available is _DEFAULT_MOVE_AVAILABLE:
            return self._move_available(
                old, target, is_dir=is_dir, reserved=self._reserved
            )
        return self._move_available(old, target)

    @staticmethod
    def _move_available(
        old: str,
        target: str,
        *,
        is_dir: bool = False,
        reserved: set[str] | None = None,
    ) -> str:
        target_path = Path(target)
        candidate = target
        number = 0
        while True:
            blocked = os.path.lexists(candidate) or (
                number > 0
                and reserved is not None
                and collection.path_key(candidate) in reserved
            )
            if blocked:
                number += 1
                candidate = str(
                    safename.numbered_path(target_path, number, is_dir=is_dir)
                )
                continue
            try:
                pathitem.rename_no_replace_ensure_parent(old, candidate)
                if reserved is not None:
                    reserved.add(collection.path_key(candidate))
                if number > 0 and debug_log.is_enabled():
                    debug_log.event(
                        "pipeline",
                        f"Renamer conflict_auto_number requested={target} -> actual={candidate} number={number}",
                    )
                return candidate
            except OSError as exc:
                if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                    raise
                number += 1
                candidate = str(
                    safename.numbered_path(target_path, number, is_dir=is_dir)
                )

    def _log_record(self, old: str, new: str, ref: EntryRef | None) -> None:
        if self.log:
            try:
                if self._restore_mode:
                    if ref is None:
                        raise ValueError(tr("恢复记录与撤销状态不匹配"))
                    self.log._consume_restore(ref)
                else:
                    self.log.record(old, new)
            except (OSError, ValueError) as exc:
                errors = (
                    self.result.state_errors
                    if self._restore_mode
                    else self.result.log_errors
                )
                errors.append(f"{old} -> {new}: {exc}")

    def _log_error(self, message: str) -> None:
        if self.log:
            try:
                self.log.record_error(message)
            except OSError as exc:
                self.result.log_errors.append(f"error.log: {exc}")


_DEFAULT_MOVE_AVAILABLE = Renamer._move_available


def restore(
    logger: RenameLogger,
    *,
    all_history: bool = False,
    partial_lines: list[str] | None = None,
    snapshot: RestoreSnapshot | None = None,
) -> RenameResult:
    """按撤销会话反向执行，成功及确认无变化的项目按稳定 ID 消费。"""
    enabled = debug_log.is_enabled()
    t0 = time.monotonic() if enabled else 0.0
    if partial_lines is not None:
        all_history = False
    with logger.operation_lock():
        provided_snapshot = snapshot is not None
        if snapshot is None:
            snapshot = logger._restore_snapshot(all_history)
        else:
            logger._verify_restore_snapshot(snapshot)
        if enabled:
            debug_log.event(
                "pipeline",
                f"restore snapshot groups={len(snapshot.groups)} entries={len(snapshot.entries)} "
                f"all_history={all_history} verified_snapshot={provided_snapshot} "
                f"partial_lines={len(partial_lines) if partial_lines is not None else 'none'}",
            )
        selected_ids = None
        if partial_lines is not None:
            if snapshot.all_history:
                raise ValueError(tr("部分恢复只能处理当前撤销会话"))
            indexes = partial_indexes(snapshot.pairs, partial_lines)
            if enabled:
                debug_log.event(
                    "pipeline",
                    f"restore partial selected={len(indexes)} of={len(snapshot.pairs)}",
                )
            if not indexes:
                return RenameResult()
            selected_ids = {snapshot.groups[0].entries[index].id for index in indexes}
        groups = logger._materialize_restore(snapshot)
        result = RenameResult()
        for group in reversed(groups):
            entries = list(group.entries)
            if selected_ids is not None:
                entries = [entry for entry in entries if entry.id in selected_ids]
            entries.reverse()
            legacy = sum(entry.identity is None for entry in entries)
            if legacy:
                if enabled:
                    debug_log.warn(
                        "pipeline",
                        f"restore session={group.session_id} legacy_entries={legacy} total={len(entries)}",
                    )
                result.identity_warnings.append(
                    tr("{count} 条旧日志没有文件身份记录，已按路径恢复", count=legacy)
                )
            pairs = [(entry.new, entry.old) for entry in entries]
            refs = [EntryRef(group.session_id, entry.id) for entry in entries]
            identities = [entry.identity for entry in entries]
            current = Renamer(log=logger, restore_mode=True).run(
                pairs,
                entry_refs=refs,
                expected_identities=identities,
            )
            result.success.extend(current.success)
            result.failed.extend(current.failed)
            result.skipped.extend(current.skipped)
            result.log_errors.extend(current.log_errors)
            result.state_errors.extend(current.state_errors)
            if current.failed or current.log_errors or current.state_errors:
                break
        if enabled:
            debug_log.event(
                "pipeline",
                f"restore done total={result.total} success={len(result.success)} "
                f"failed={len(result.failed)} skipped={len(result.skipped)} "
                f"warnings={len(result.identity_warnings)} log_errors={len(result.log_errors)} "
                f"state_errors={len(result.state_errors)} elapsed_ms={debug_log.elapsed_ms(t0)}",
            )
        return result


@dataclass
class _RowDraft:
    dir_prefix: str
    full_mode: bool
    full: str
    stem: str
    ext: str
    name_only: bool
    name: str
    stem_active: bool
    ext_active: bool
    name_active: bool


class RenamePipeline:
    """主流程编排。所有阶段可被调用方注入（测试/多实例隔离）。"""

    def __init__(
        self,
        cfg=None,
        *,
        temp_dir=None,
        on_status=None,
        clipboard_text: str | None = None,
        recursive: bool = False,
        absolute: bool = False,
        confirm_template=None,
    ):
        self.cfg = cfg or config_mod.load_config()
        self.temp_dir = temp_dir or (self.cfg.temp_dir or None)
        self.on_status = on_status or (lambda msg: None)
        self.clipboard_text = (
            collection.clipboard_util.get_text()
            if clipboard_text is None
            else clipboard_text
        )
        self.batch_now = datetime.now().astimezone()
        self.batch_context: BatchContext | None = None
        self._editable_lines: list[str] = []
        self.recursive = recursive
        self.absolute = absolute
        self.confirm_template = confirm_template

    def prepare(
        self, raw_paths: list[str] | None = None
    ) -> tuple[list[PathItem], list[str], str | Path]:
        """流程前半：收集 → 展开 → 过滤 → 写临时文件 → 等待编辑 → 读回。

        返回 (items, new_full 列表, 临时文件路径)。行数校验失败抛 LineCountError。
        """
        if self.absolute and self.cfg.path_type != pathitem.PATH_TYPE_FULL:
            raise PipelineError(tr("--absolute 仅适用于 full 路径类型"))
        cwd = os.getcwd() if self.absolute else ""
        paths = collection.collect_paths(
            raw_paths,
            use_clipboard=True,
            recursive=self.recursive,
        )
        if not paths:
            raise PipelineError(tr("没有可处理的文件（路径不存在或剪贴板为空）"))
        items = collection.build_items(paths)
        if self.cfg.expand_subdirs:
            items = collection.expand_subdirs(items, self.cfg.subdirs_depth)
        if self.cfg.respect_gitignore:
            items = collection.filter_gitignored(items)
        items = collection.apply_excludes(
            items, self.cfg.exclude, absolute=self.absolute
        )
        if self.absolute:
            try:
                items = collection.absolute_items(items, cwd)
            except ValueError as exc:
                raise PipelineError(str(exc)) from exc
        else:
            items = collection.dedupe_items(items)
        items = collection.filter_overlapping_directories(items)
        items = collection.sort_items(
            items, self.cfg.sort_by, reverse=self.cfg.sort_reverse
        )
        if not items:
            raise PipelineError(tr("应用排除规则后没有可处理的文件"))
        self.batch_context = self._snapshot_context(items)
        try:
            self._source_entries = tuple(
                item.source
                if isinstance(item, AbsoluteItem)
                else SourceEntry.read(os.path.abspath(item.full))
                for item in items
            )
        except OSError as exc:
            raise PipelineError(tr("无法读取源文件状态: {error}", error=exc)) from exc
        if self.absolute and not self.cfg.open_editor:
            self._editable_lines = [
                item.serialize(self.cfg.path_type) for item in items
            ]
            return items, [item.full for item in items], ""
        if not self.absolute:
            for line, item in enumerate(items, 1):
                try:
                    validate_text(item.full)
                except ValueError as exc:
                    raise PipelineError(row_error(line, item.full, "", exc)) from exc

        temp_path, _ = tempfile_mgr.write_items(
            items, self.cfg.path_type, temp_dir=self.temp_dir
        )
        try:
            lines = self._edit_items(temp_path, len(items))
        except BaseException:
            self._cleanup_temp(temp_path)
            raise
        self._editable_lines = list(lines)
        new_fulls = [
            item.with_field(self.cfg.path_type, line)
            for item, line in zip(items, lines)
        ]
        return items, new_fulls, temp_path

    def _snapshot_context(self, items: list[PathItem]) -> BatchContext:
        now = self.batch_now
        projects = []
        for index, item in enumerate(items, 1):
            try:
                metadata = os.stat(item.full)
            except OSError:
                # ``plan`` is also a compatibility API used with synthetic
                # PathItems; collected pipeline entries always exist here.
                metadata = None
            mtime = (
                datetime.fromtimestamp(metadata.st_mtime).astimezone()
                if metadata
                else now
            )
            ctime = (
                datetime.fromtimestamp(collection.creation_time(metadata)).astimezone()
                if metadata
                else now
            )
            projects.append(
                ProjectContext(
                    value=item.serialize(self.cfg.path_type),
                    stem=item.stem,
                    name=item.name,
                    ext=item.ext,
                    path=os.path.abspath(item.full),
                    parent=os.path.basename(
                        os.path.dirname(os.path.abspath(item.full))
                    ),
                    mtime=mtime,
                    ctime=ctime,
                    size=metadata.st_size if metadata else 0,
                    index=index,
                    count=len(items),
                )
            )
        return BatchContext(now, self.clipboard_text, tuple(projects))

    def _edit_items(self, temp_path: Path, count: int) -> list[str]:
        sig = tempfile_mgr.signature(temp_path)
        if self.cfg.open_editor:
            editor_cmd = self.cfg.editor
            if not editor_cmd.strip():
                raise PipelineError(
                    tr(
                        "未配置编辑器，请先运行: onomedit config set-editor <命令>\n"
                        "（或使用 --no-editor 跳过编辑器）"
                    )
                )
            self.on_status(
                tr(
                    "已写入临时文件: {path}\n请在编辑器中修改后保存并退出…",
                    path=temp_path,
                )
            )
            editor.launch_and_wait(
                editor_cmd,
                temp_path,
                sig,
                multi_tab=self.cfg.multi_tab,
                timeout=self.cfg.editor_timeout,
                on_status=self.on_status,
            )

        try:
            return tempfile_mgr.read_lines(
                temp_path,
                count,
                absolute=self.absolute,
                path_type=self.cfg.path_type,
            )
        except UnicodeDecodeError as exc:
            raise PipelineError(tr("编辑文件必须使用 UTF-8 编码")) from exc

    def plan(
        self, items: list[PathItem], new_fulls: list[str]
    ) -> list[tuple[str, str]]:
        """Apply automatic rules, compile edited rows, and build target pairs."""
        enabled = debug_log.is_enabled()
        t0 = time.monotonic() if enabled else 0.0
        context = self.batch_context or self._snapshot_context(items)
        compiled_rules = (
            rules.compile_rules(self.cfg.auto_rules)
            if self.cfg.apply_rules and self.cfg.enable_auto_rules
            else []
        )
        if enabled:
            debug_log.event(
                "pipeline",
                f"plan start items={len(items)} path_type={self.cfg.path_type} "
                f"apply_rules={self.cfg.apply_rules} auto_rules={len(compiled_rules)} "
                f"sanitize={self.cfg.safety.sanitize} absolute={self.absolute}",
            )
        drafts: list[_RowDraft] = []
        compile_lines: list[str] = []
        compile_kinds: list[str] = []
        compile_offsets: list[int] = []
        planned_lines: list[str] = []

        for line_number, (item, full) in enumerate(
            zip(items, new_fulls, strict=True), 1
        ):
            try:
                draft = self._build_row_draft(item, full, line_number)
                self._apply_compiled_rules(draft, item, compiled_rules)
            except ValueError as exc:
                raise PipelineError(
                    row_error(line_number, item.full, full, exc)
                ) from exc
            drafts.append(draft)
            compile_line, kind, offset, planned = self._compile_spec(draft)
            compile_lines.append(compile_line)
            compile_kinds.append(kind)
            compile_offsets.append(offset)
            planned_lines.append(planned)

        if self.cfg.apply_rules:
            has_any_expression = any(
                _contains_template_expression(line) for line in compile_lines
            )
            empty_placeholders = [
                line == ""
                and (kind == pathitem.PATH_TYPE_EXT or not has_any_expression)
                for line, kind in zip(compile_lines, compile_kinds, strict=True)
            ]
            effective_compile_lines = [
                "\ue000" if is_empty else line
                for line, is_empty in zip(
                    compile_lines, empty_placeholders, strict=True
                )
            ]

            try:
                compiled = compile_batch(effective_compile_lines, context)
                expanded = compiled.evaluate()
            except TemplateError as exc:
                if enabled:
                    debug_log.warn(
                        "pipeline",
                        f"plan template_error row={exc.row} error={exc}",
                    )
                offset = compile_offsets[exc.row - 1]
                message = str(exc).split(": ", 1)[-1]
                raise TemplateError(
                    message,
                    row=exc.row,
                    column_start=max(1, exc.column_start - offset),
                    column_end=max(1, exc.column_end - offset),
                ) from exc
            except ValueError as exc:
                raise PipelineError(str(exc)) from exc

            for idx, is_empty in enumerate(empty_placeholders):
                if is_empty:
                    expanded[idx] = ""

            self._compiled = compiled
            self._planned_lines = tuple(planned_lines)
            self._template_detected = any(
                not isinstance(part, Literal)
                for source_line in compiled.lines
                for part in source_line.parts
            )
            if enabled:
                debug_log.event(
                    "pipeline",
                    f"plan template compiled=True evaluated={len(expanded)} "
                    f"template_detected={self._template_detected}",
                )
        else:
            compiled = None
            expanded = list(planned_lines)
            self._compiled = None
            self._planned_lines = tuple(planned_lines)
            self._template_detected = False

        pairs = []
        sanitized_count = 0
        for line, (item, draft, kind, value) in enumerate(
            zip(items, drafts, compile_kinds, expanded, strict=True), 1
        ):
            full = (
                value if kind == pathitem.PATH_TYPE_FULL else draft.dir_prefix + value
            )
            try:
                has_expression = compiled is not None and any(
                    not isinstance(part, Literal)
                    for part in compiled.lines[line - 1].parts
                )
                if kind == pathitem.PATH_TYPE_FULL:
                    full = value
                    if self.absolute and not self._template_detected:
                        validate_target(full)
                    if not full and not (
                        self._template_detected
                        and self.cfg.path_type == pathitem.PATH_TYPE_FULL
                    ):
                        raise ValueError(tr("目标路径不能为空"))
                    before_sanitize = full
                    full = self._sanitize_plan_target(full, item)
                    if full != before_sanitize:
                        sanitized_count += 1
                    if self.absolute or (
                        self._template_detected
                        and self.cfg.path_type == pathitem.PATH_TYPE_FULL
                    ):
                        full = validate_target(full, final_name=True)
                    else:
                        validate_text(full)
                else:
                    if has_expression:
                        validate_name_segment(value)
                    raw_name = (
                        value + draft.ext
                        if kind == pathitem.PATH_TYPE_STEM
                        else (
                            draft.stem + value
                            if kind == pathitem.PATH_TYPE_EXT
                            else value
                        )
                    )
                    final_name = self._assemble_safe_name(
                        item, draft, kind, value, has_expression=has_expression
                    )
                    if self.cfg.safety.sanitize and final_name != raw_name:
                        sanitized_count += 1
                    full = draft.dir_prefix + final_name
                    validate_text(full)
            except ValueError as exc:
                raise PipelineError(row_error(line, item.full, full, exc)) from exc
            pairs.append((item.full, full))
        if enabled:
            dups = find_duplicate_targets(pairs)
            changed_count = sum(1 for old, new in pairs if old != new)
            debug_log.event(
                "pipeline",
                f"plan done pairs={len(pairs)} changed={changed_count} "
                f"sanitized={sanitized_count} duplicate_groups={len(dups)} "
                f"template_detected={self._template_detected} "
                f"elapsed_ms={debug_log.elapsed_ms(t0)}",
            )
        return pairs

    def _build_row_draft(
        self, item: PathItem, full: str, line_number: int
    ) -> _RowDraft:
        dir_prefix = item.with_field(pathitem.PATH_TYPE_NAME, "")
        if self.cfg.path_type == pathitem.PATH_TYPE_FULL:
            return _RowDraft(
                dir_prefix=dir_prefix,
                full_mode=True,
                full=full,
                stem="",
                ext="",
                name_only=False,
                name="",
                stem_active=False,
                ext_active=False,
                name_active=False,
            )
        if line_number <= len(self._editable_lines):
            raw = self._editable_lines[line_number - 1]
            if item.with_field(self.cfg.path_type, raw) == full:
                if self.cfg.path_type == pathitem.PATH_TYPE_STEM:
                    return _RowDraft(
                        dir_prefix=dir_prefix,
                        full_mode=False,
                        full=full,
                        stem=raw,
                        ext=item.ext,
                        name_only=False,
                        name="",
                        stem_active=True,
                        ext_active=False,
                        name_active=False,
                    )
                if self.cfg.path_type == pathitem.PATH_TYPE_EXT:
                    return _RowDraft(
                        dir_prefix=dir_prefix,
                        full_mode=False,
                        full=full,
                        stem=item.stem,
                        ext=raw,
                        name_only=False,
                        name="",
                        stem_active=False,
                        ext_active=True,
                        name_active=False,
                    )
                return _RowDraft(
                    dir_prefix=dir_prefix,
                    full_mode=False,
                    full=full,
                    stem="",
                    ext="",
                    name_only=True,
                    name=raw,
                    stem_active=False,
                    ext_active=False,
                    name_active=True,
                )
        if full.startswith(dir_prefix):
            tail = full[len(dir_prefix) :]
            if self.cfg.path_type == pathitem.PATH_TYPE_STEM and (
                not item.ext or tail.endswith(item.ext)
            ):
                stem = tail[: len(tail) - len(item.ext)] if item.ext else tail
                return _RowDraft(
                    dir_prefix=dir_prefix,
                    full_mode=False,
                    full=full,
                    stem=stem,
                    ext=item.ext,
                    name_only=False,
                    name="",
                    stem_active=True,
                    ext_active=False,
                    name_active=False,
                )
            if self.cfg.path_type == pathitem.PATH_TYPE_EXT and tail.startswith(
                item.stem
            ):
                return _RowDraft(
                    dir_prefix=dir_prefix,
                    full_mode=False,
                    full=full,
                    stem=item.stem,
                    ext=tail[len(item.stem) :],
                    name_only=False,
                    name="",
                    stem_active=False,
                    ext_active=True,
                    name_active=False,
                )
            return _RowDraft(
                dir_prefix=dir_prefix,
                full_mode=False,
                full=full,
                stem="",
                ext="",
                name_only=True,
                name=tail,
                stem_active=False,
                ext_active=False,
                name_active=True,
            )
        return _RowDraft(
            dir_prefix=dir_prefix,
            full_mode=True,
            full=full,
            stem="",
            ext="",
            name_only=False,
            name="",
            stem_active=False,
            ext_active=False,
            name_active=False,
        )

    @staticmethod
    def _mask_expressions(text: str) -> str:
        masked = list(text)
        index = 0
        while index < len(text):
            if text.startswith("$${", index):
                index += 3
                continue
            if not text.startswith("${", index):
                index += 1
                continue
            start = index
            index += 2
            quoted = False
            while index < len(text):
                char = text[index]
                if quoted and char == "\\":
                    index += 2
                    continue
                if char == '"':
                    quoted = not quoted
                if char == "}" and not quoted:
                    index += 1
                    break
                index += 1
            masked[start:index] = "_" * (index - start)
        return "".join(masked)

    @classmethod
    def _split_masked_name(cls, name: str, *, is_dir: bool) -> tuple[str, str]:
        if is_dir:
            return name, ""
        masked = cls._mask_expressions(name)
        stem_masked, ext_masked = os.path.splitext(masked)
        split_at = len(stem_masked)
        assert len(ext_masked) == len(name) - split_at
        return name[:split_at], name[split_at:]

    @classmethod
    def _template_field(
        cls, full: str, item: PathItem, scope: str
    ) -> tuple[str, int, int]:
        """Find a path field without interpreting punctuation inside expressions."""
        pi = PathItem(cls._mask_expressions(full), is_dir=item.is_dir)
        if scope == pathitem.PATH_TYPE_FULL:
            start, end = 0, len(full)
        elif scope == pathitem.PATH_TYPE_EXT:
            end = len(full)
            start = end - len(pi.ext)
        else:
            start = len(full) - len(pi.name)
            end = len(full) - (len(pi.ext) if scope == pathitem.PATH_TYPE_STEM else 0)
        return full[start:end], start, end

    def _apply_compiled_rules(
        self,
        draft: _RowDraft,
        item: PathItem,
        compiled_rules: list[rules.CompiledRule],
    ) -> None:
        for compiled_rule in compiled_rules:
            rule = compiled_rule.rule
            if draft.full_mode:
                value, start, end = self._template_field(draft.full, item, rule.scope)
                updated = rules.apply_compiled_rule(value, compiled_rule)
                if self.absolute and rule.scope != pathitem.PATH_TYPE_FULL:
                    if "${" not in updated:
                        validate_name_segment(updated)
                draft.full = draft.full[:start] + updated + draft.full[end:]
                if self.absolute and "${" not in draft.full:
                    validate_target(draft.full)
                continue

            if rule.scope == pathitem.PATH_TYPE_FULL:
                cur_name = draft.name if draft.name_only else draft.stem + draft.ext
                cur_full = draft.dir_prefix + cur_name
                updated = rules.apply_compiled_rule(cur_full, compiled_rule)
                if updated != cur_full:
                    draft.full_mode = True
                    draft.full = updated
                    if self.absolute and "${" not in draft.full:
                        validate_target(draft.full)
            elif rule.scope == pathitem.PATH_TYPE_NAME:
                cur_name = draft.name if draft.name_only else draft.stem + draft.ext
                updated = rules.apply_compiled_rule(cur_name, compiled_rule)
                if updated != cur_name:
                    was_active = (
                        draft.name_active
                        if draft.name_only
                        else (draft.stem_active or draft.ext_active)
                    )
                    draft.name_only = True
                    draft.name = updated
                    draft.name_active = was_active or _contains_template_expression(
                        updated
                    )
            elif rule.scope == pathitem.PATH_TYPE_STEM:
                if draft.name_only:
                    s, e = self._split_masked_name(draft.name, is_dir=item.is_dir)
                    updated = rules.apply_compiled_rule(s, compiled_rule)
                    if updated != s:
                        draft.name_only = False
                        draft.stem = updated
                        draft.ext = e
                        draft.stem_active = (
                            draft.name_active or _contains_template_expression(updated)
                        )
                        draft.ext_active = draft.name_active
                else:
                    updated = rules.apply_compiled_rule(draft.stem, compiled_rule)
                    if updated != draft.stem:
                        draft.stem = updated
                        draft.stem_active = (
                            draft.stem_active or _contains_template_expression(updated)
                        )
            elif rule.scope == pathitem.PATH_TYPE_EXT:
                if draft.name_only:
                    s, e = self._split_masked_name(draft.name, is_dir=item.is_dir)
                    updated = rules.apply_compiled_rule(e, compiled_rule)
                    if updated != e:
                        draft.name_only = False
                        draft.stem = s
                        draft.ext = updated
                        draft.stem_active = draft.name_active
                        draft.ext_active = (
                            draft.name_active or _contains_template_expression(updated)
                        )
                else:
                    updated = rules.apply_compiled_rule(draft.ext, compiled_rule)
                    if updated != draft.ext:
                        draft.ext = updated
                        draft.ext_active = (
                            draft.ext_active or _contains_template_expression(updated)
                        )

    def _compile_spec(self, draft: _RowDraft) -> tuple[str, str, int, str]:
        if draft.full_mode:
            return draft.full, pathitem.PATH_TYPE_FULL, 0, draft.full
        if draft.name_only:
            line = draft.name if draft.name_active else draft.name.replace("$", "$$")
            return line, pathitem.PATH_TYPE_NAME, 0, draft.name
        if draft.stem_active and not draft.ext_active:
            return draft.stem, pathitem.PATH_TYPE_STEM, 0, draft.stem
        if draft.ext_active and not draft.stem_active:
            return draft.ext, pathitem.PATH_TYPE_EXT, 0, draft.ext
        if draft.stem_active and draft.ext_active:
            combined = draft.stem + draft.ext
            offset = (
                len(draft.stem)
                if self.cfg.path_type == pathitem.PATH_TYPE_EXT
                and not _contains_template_expression(draft.stem)
                else 0
            )
            return combined, pathitem.PATH_TYPE_NAME, offset, combined
        combined = draft.stem + draft.ext
        return combined.replace("$", "$$"), pathitem.PATH_TYPE_NAME, 0, combined

    @staticmethod
    def _validate_unsanitized_name(name: str) -> str:
        if (
            not name
            or name in (".", "..")
            or name.endswith(os.sep)
            or bool(os.altsep and name.endswith(os.altsep))
        ):
            raise ValueError(tr("目标文件名不能为空或指向目录"))
        return name

    def _assemble_safe_name(
        self,
        item: PathItem,
        draft: _RowDraft,
        kind: str,
        value: str,
        *,
        has_expression: bool,
    ) -> str:
        sanitize = self.cfg.safety.sanitize
        if kind == pathitem.PATH_TYPE_STEM:
            if has_expression and not item.is_dir and value == "":
                raise ValueError(tr("展开后的主文件名不能为空"))
            if not sanitize:
                return self._validate_unsanitized_name(value + draft.ext)
            if item.is_dir:
                cleaned = safename.sanitize_name(value)
                return cleaned if cleaned else "_"
            cleaned_stem = safename.sanitize_name(value)
            combined = cleaned_stem + draft.ext
            if not combined:
                return "_"
            cleaned = safename.sanitize_name(combined)
            return cleaned if cleaned else "_"
        if kind == pathitem.PATH_TYPE_EXT:
            combined = draft.stem + value
            if not sanitize:
                return self._validate_unsanitized_name(combined)
            cleaned = safename.sanitize_name(combined)
            return cleaned if cleaned else "_"
        # kind == PATH_TYPE_NAME
        if (
            has_expression
            and self.cfg.path_type == pathitem.PATH_TYPE_STEM
            and not item.is_dir
            and value == item.ext
        ):
            raise ValueError(tr("展开后的主文件名不能为空"))
        if not sanitize:
            return self._validate_unsanitized_name(value)
        cleaned = safename.sanitize_name(value)
        return cleaned if cleaned else "_"

    def _sanitize_plan_target(
        self, full: str, item: PathItem, *, stem_sanitized: bool = False
    ) -> str:
        if self.cfg.path_type == pathitem.PATH_TYPE_FULL and self._template_detected:
            # Validate structure before cleaning names; dot-dot and relative
            # paths must never become valid by sanitization.
            validate_text(full)
            drive, tail = os.path.splitdrive(full)
            normalized = tail.replace(os.altsep, os.sep) if os.altsep else tail
            parts = normalized.split(os.sep)
            if (
                not normalized.startswith(os.sep)
                or normalized.endswith(os.sep)
                or ".." in parts
                or parts[-1] == "."
            ):
                raise ValueError(tr("请填写完整的绝对路径和名称"))
            if self.cfg.safety.sanitize:
                return drive + os.sep.join(
                    safename.sanitize_name(part) if part not in ("", ".") else part
                    for part in parts
                )
            return full
        if not self.cfg.safety.sanitize or stem_sanitized:
            return full
        pi = PathItem(full, is_dir=item.is_dir)
        name = pi.name
        if self.cfg.path_type == pathitem.PATH_TYPE_STEM and not item.is_dir:
            name = safename.sanitize_name(pi.stem) + pi.ext
        return os.path.join(pi.directory, safename.sanitize_name(name))

    def plan_editor_mode(
        self,
        raw_paths: list[str] | None = None,
        *,
        edited_lines: list[str] | None = None,
    ) -> PlanOutcome:
        """Shared GUI/CLI planning entry point; never changes source entries."""
        items, fulls, temp_path = self.prepare(raw_paths)
        try:
            if edited_lines is not None:
                if len(items) != len(edited_lines):
                    raise PipelineError(tr("每个源文件都必须对应一行编辑结果"))
                self._editable_lines = list(edited_lines)
                fulls = [
                    item.with_field(self.cfg.path_type, text)
                    for item, text in zip(items, edited_lines)
                ]
            pairs = self.plan(items, fulls)
            template = None
            moves = ()
            if self._template_detected:
                absolute_items = [
                    AbsoluteItem(source, is_dir=item.is_dir)
                    for source, item in zip(self._source_entries, items)
                ]
                absolute_pairs = [
                    (source.path, os.path.abspath(target))
                    for source, (_, target) in zip(self._source_entries, pairs)
                ]
                requested_moves = tuple(
                    build_absolute_moves(
                        absolute_items, absolute_pairs, config_mod.log_dir()
                    )
                )
                source_keys = {source.key for source in self._source_entries}
                moving_keys = {
                    move.source.key for move in requested_moves if not move.skipped
                }
                reserved = source_keys | {move.key for move in requested_moves}
                actual_pairs = []
                statuses = []
                for (old, requested), move in zip(pairs, requested_moves):
                    actual = requested
                    if (
                        move.occupant is not None
                        and not move.skipped
                        and not move.case_only
                        and move.key not in moving_keys
                    ):
                        number = 0
                        while True:
                            number += 1
                            candidate = str(
                                safename.numbered_path(
                                    Path(requested), number, is_dir=move.is_dir
                                )
                            )
                            if move.parent.child_key(
                                candidate
                            ) not in reserved and not os.path.lexists(candidate):
                                actual = candidate
                                reserved.add(move.parent.child_key(candidate))
                                break
                    actual_pairs.append((old, actual))
                    statuses.append(
                        "unchanged"
                        if move.skipped
                        else "conflict-resolved"
                        if actual != requested
                        else "ready"
                    )
                frozen_moves = tuple(
                    build_absolute_moves(
                        absolute_items,
                        [
                            (source.path, os.path.abspath(target))
                            for source, (_, target) in zip(
                                self._source_entries, actual_pairs
                            )
                        ],
                        config_mod.log_dir(),
                    )
                )
                actual_pairs = [
                    (move.source.path, move.target) for move in frozen_moves
                ]
                template = FrozenTemplatePlan(
                    editable_lines=self._planned_lines,
                    requested_targets=tuple(move.target for move in requested_moves),
                    actual_targets=tuple(move.target for move in frozen_moves),
                    statuses=tuple(statuses),
                    source_identities=tuple(
                        source.identity for source in self._source_entries
                    ),
                    execution_pairs=tuple(
                        (move.source.path, move.target) for move in frozen_moves
                    ),
                    context=self.batch_context,
                    compiled=self._compiled,
                    moves=frozen_moves,
                    requested_moves=requested_moves,
                    path_type=self.cfg.path_type,
                    sanitize=self.cfg.safety.sanitize,
                )
                if debug_log.is_enabled():
                    ready_count = sum(1 for s in statuses if s == "ready")
                    unchanged_count = sum(1 for s in statuses if s == "unchanged")
                    conflict_count = sum(
                        1 for s in statuses if s == "conflict-resolved"
                    )
                    debug_log.event(
                        "pipeline",
                        f"plan_editor_mode frozen_template_plan total={len(statuses)} "
                        f"ready={ready_count} unchanged={unchanged_count} "
                        f"conflict_resolved={conflict_count}",
                    )
                pairs = actual_pairs
            elif self.absolute:
                moves = tuple(
                    build_absolute_moves(
                        cast(list[AbsoluteItem], items), pairs, config_mod.log_dir()
                    )
                )
            preview = (
                tuple(preview_rows(items, pairs, self.cfg))
                if self.cfg.preview.diff or self.cfg.preview.distance
                else None
            )
            return PlanOutcome(
                tuple(items),
                tuple(pairs),
                self._template_detected,
                template,
                preview,
                temp_path,
                moves,
            )
        except (ValueError, OSError) as exc:
            raise PipelineError(str(exc)) from exc
        finally:
            if temp_path:
                self._cleanup_temp(temp_path)

    def execute_plan(
        self,
        outcome: PlanOutcome,
        *,
        confirmed: bool = False,
        selected_indexes: list[int] | None = None,
    ) -> RenameResult:
        if outcome.template_detected and not confirmed:
            raise PipelineError("Template execution requires explicit confirmation")
        selected_moves = None
        if outcome.template_plan:
            plan = outcome.template_plan
            indexes = (
                list(range(len(plan.moves)))
                if selected_indexes is None
                else selected_indexes
            )
            if len(set(indexes)) != len(indexes) or any(
                index < 0 or index >= len(plan.moves) for index in indexes
            ):
                raise PipelineError(tr("无效的计划选择"))
            selected_moves = [plan.moves[index] for index in indexes]
            items = [
                AbsoluteItem(move.source, is_dir=outcome.items[index].is_dir)
                for index, move in zip(indexes, selected_moves)
            ]
            try:
                # Check every selected row, including requested targets that
                # were resolved to a suffix, before beginning any filesystem move.
                for originals in (plan.requested_moves, plan.moves):
                    expected = [originals[index] for index in indexes]
                    current = build_absolute_moves(
                        items,
                        [(move.source.path, move.target) for move in expected],
                        config_mod.log_dir(),
                    )
                    if any(
                        new.source.identity != old.source.identity
                        or new.parent != old.parent
                        or new.target != old.target
                        or new.occupant != old.occupant
                        or new.skipped != old.skipped
                        or new.case_only != old.case_only
                        for new, old in zip(current, expected)
                    ):
                        raise ValueError(tr("源路径或目标路径状态已变化"))
                moving = {
                    move.source.key for move in selected_moves if not move.skipped
                }
                for move in selected_moves:
                    if (
                        move.occupant is not None
                        and not move.skipped
                        and not move.case_only
                        and move.key not in moving
                    ):
                        raise ValueError("selection leaves a target occupied")
            except (OSError, ValueError) as exc:
                raise PipelineError(
                    f"Frozen plan is stale; generate a new preview: {exc}"
                ) from exc
        if self.absolute or outcome.template_plan:
            moves = selected_moves if selected_moves is not None else outcome.moves
            if any(not move.skipped for move in moves):
                try:
                    pathitem.require_rename_no_replace()
                except OSError as exc:
                    raise PipelineError(str(exc)) from exc
        log = RenameLogger(config_mod.log_dir())
        try:
            log.begin_session()
        except (OSError, ValueError) as exc:
            raise PipelineError(tr("无法初始化恢复日志: {error}", error=exc)) from exc
        if outcome.template_plan:
            if debug_log.is_enabled():
                debug_log.event(
                    "pipeline",
                    f"execute_plan mode=frozen_template moves={len(selected_moves)} confirmed={confirmed}",
                )
            return _FrozenRenamer(log, RenameResult()).run(selected_moves)
        if self.absolute:
            if debug_log.is_enabled():
                debug_log.event(
                    "pipeline",
                    f"execute_plan mode=absolute moves={len(outcome.moves)}",
                )
            return AbsoluteRenamer(log, RenameResult()).run(list(outcome.moves))
        if debug_log.is_enabled():
            debug_log.event(
                "pipeline",
                f"execute_plan mode=standard pairs={len(outcome.pairs)}",
            )
        return Renamer(log=log).run(list(outcome.pairs))

    def prepare_plan(
        self, raw_paths: list[str] | None = None
    ) -> tuple[list[PathItem], list[tuple[str, str]]]:
        """Prepare and plan while owning and always removing the editor file."""
        items, new_fulls, temp_path = self.prepare(raw_paths)
        try:
            return items, self.plan(items, new_fulls)
        finally:
            if temp_path:
                self._cleanup_temp(temp_path)

    def run_editor_mode(
        self,
        raw_paths: list[str] | None = None,
        *,
        dry_run: bool = False,
    ) -> PipelineOutcome:
        """编辑器模式全流程（流程 1）。dry_run 仅预览（差异/距离）不执行。"""
        plan = self.plan_editor_mode(raw_paths)
        outcome = PipelineOutcome(
            pairs=list(plan.pairs),
            preview=list(plan.preview) if plan.preview else None,
            dry_run=dry_run,
            temp_path=plan.temp_path,
            template_detected=plan.template_detected,
            template_plan=plan.template_plan,
        )
        confirmed = False
        if plan.template_detected:
            if self.confirm_template is not None:
                confirmed = self.confirm_template(plan, dry_run)
            elif not dry_run:
                raise PipelineError(
                    "Template execution requires explicit confirmation capability"
                )
            if not dry_run and not confirmed:
                return outcome
        if not dry_run:
            outcome.result = self.execute_plan(plan, confirmed=confirmed)
        return outcome

    @staticmethod
    def _cleanup_temp(temp_path: str | Path) -> None:
        try:
            os.unlink(temp_path)
        except OSError:
            pass


def preview_rows(
    items: list[PathItem], pairs: list[tuple[str, str]], cfg
) -> list[PreviewRow]:
    """生成列表窗口/预览所需行（差异 / 距离按配置开关）。"""
    rows: list[PreviewRow] = []
    for item, (old, new) in zip(items, pairs):
        rows.append(
            PreviewRow(
                old=old,
                new=new,
                diff=diff_text(old, new) if cfg.preview.diff else "",
                distance=levenshtein(old, new) if cfg.preview.distance else 0,
            )
        )
    return rows
