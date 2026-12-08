"""重命名主流程编排：收集 → 编辑器 → 读回 → 应用规则 → 执行 → 日志。"""

from __future__ import annotations

import difflib
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from onomedit.core import collection, editor, envvars, pathitem, rules, tempfile_mgr
from onomedit.core import config as config_mod
from onomedit.core.absolute_path import (
    AbsoluteItem,
    Identity,
    entry_identity,
    matching_entry_names,
    row_error,
    validate_name_segment,
    validate_target,
    validate_text,
)
from onomedit.core.absolute_rename import AbsoluteRenamer, build_absolute_moves
from onomedit.core.logger import RenameLogger
from onomedit.core.pathitem import PathItem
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
        key = os.path.normcase(new)
        first.setdefault(key, new)
        groups.setdefault(key, []).append(old)
    return [(first[key], groups[key]) for key in groups if len(groups[key]) > 1]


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
        self._removed: set[str] = set()
        self._moved: dict[str, _WorkItem] = {}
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
        conflicts = find_duplicate_targets(pairs)
        if conflicts:
            raise DuplicateTargetError(conflicts)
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
            items.append(_WorkItem(old, new, ref, expected))

        # 第一阶段：移走冲突目标 + 完成无冲突改名
        self._pending = {item.old: item for item in items}
        for item in items:
            if item.old in self._removed:
                continue
            self._do(item)

        # 第二阶段：被移走的内容落位到最终目标
        for tmp, item in list(self._moved.items()):
            try:
                if self._restore_mode:
                    self._check_identity(tmp, item.expected)
                target = self._move_available(tmp, item.new)
                self.result.success.append((item.old, target))
                self._log_record(item.old, target, item.ref)
            except OSError as e:
                self.result.failed.append((item.old, item.new, str(e)))
                self._log_error(f"{item.old} -> {item.new}: {e}")
        return self.result

    def _check_identity(
        self, path: str, expected: tuple[int, int, int, int] | None
    ) -> Identity:
        current = entry_identity(path)
        if current is None or (expected is not None and current != expected):
            raise OSError(tr("恢复源目录项已变化，已跳过: {path}", path=path))
        return current

    def _do(self, item: _WorkItem) -> None:
        old, new = item.old, item.new
        if old == new and not self._restore_mode:
            self._pending.pop(old, None)
            self.result.skipped.append(old)
            return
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
                self._pending.pop(old, None)
                self.result.skipped.append(old)
                self._log_record(old, new, item.ref)
                return
            if case_identity is not None:
                self._move_case_only(old, new, case_identity)
                actual = new
            else:
                self._stage_occupant(new)
                actual = self._move_available(old, new)
            self._pending.pop(old, None)
            self.result.success.append((old, actual))
            self._log_record(old, actual, item.ref)
        except OSError as e:
            self._pending.pop(old, None)
            self.result.failed.append((old, new, str(e)))
            self._log_error(f"{old} -> {new}: {e}")

    def _stage_occupant(self, new: str) -> None:
        if new in self._pending and os.path.exists(new):
            occupant = self._pending[new]
            if self._restore_mode:
                self._check_identity(new, occupant.expected)
            # 链/环：先把尚未执行的目标占用项移出。
            tmp = self._stage(new)
            self._removed.add(new)
            self._moved[tmp] = self._pending.pop(new)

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

    @staticmethod
    def _move_available(old: str, target: str) -> str:
        candidate = target
        while True:
            if os.path.lexists(candidate):
                candidate = str(safename.unique_path(Path(target)))
                continue
            try:
                pathitem.rename_no_replace_ensure_parent(old, candidate)
                return candidate
            except FileExistsError:
                candidate = str(safename.unique_path(Path(target)))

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


def restore(
    logger: RenameLogger,
    *,
    all_history: bool = False,
    partial_lines: list[str] | None = None,
    snapshot: RestoreSnapshot | None = None,
) -> RenameResult:
    """按撤销会话反向执行，成功及确认无变化的项目按稳定 ID 消费。"""
    if partial_lines is not None:
        all_history = False
    with logger.operation_lock():
        if snapshot is None:
            snapshot = logger._restore_snapshot(all_history)
        else:
            logger._verify_restore_snapshot(snapshot)
        selected_ids = None
        if partial_lines is not None:
            if snapshot.all_history:
                raise ValueError(tr("部分恢复只能处理当前撤销会话"))
            indexes = partial_indexes(snapshot.pairs, partial_lines)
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
        return result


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
    ):
        self.cfg = cfg or config_mod.load_config()
        self.temp_dir = temp_dir or (self.cfg.temp_dir or None)
        self.on_status = on_status or (lambda msg: None)
        self.clipboard_text = clipboard_text
        self.recursive = recursive
        self.absolute = absolute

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
            use_clipboard=self.clipboard_text is None,
            recursive=self.recursive,
        )
        if not paths:
            raise PipelineError(tr("没有可处理的文件（路径不存在或剪贴板为空）"))
        items = collection.build_items(paths)
        if self.cfg.expand_subdirs:
            items = collection.expand_subdirs(items, self.cfg.subdirs_depth)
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
        if self.absolute and not self.cfg.open_editor:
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
        new_fulls = [
            item.with_field(self.cfg.path_type, line)
            for item, line in zip(items, lines)
        ]
        return items, new_fulls, temp_path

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
            return tempfile_mgr.read_lines(temp_path, count, absolute=self.absolute)
        except UnicodeDecodeError as exc:
            raise PipelineError(tr("编辑文件必须使用 UTF-8 编码")) from exc

    def plan(
        self, items: list[PathItem], new_fulls: list[str]
    ) -> list[tuple[str, str]]:
        """应用规则（顺序固定）+ 环境变量展开 + 安全命名，生成 (old, new) 计划对。

        规则顺序：替换/转换/插入（按配置列表顺序）→ 环境变量展开 → 安全命名。
        """
        pairs: list[tuple[str, str]] = []
        env = envvars.EnvVars()
        for line, (item, new_full) in enumerate(zip(items, new_fulls), 1):
            full = new_full
            try:
                if self.absolute:
                    validate_target(full)
                full = self._apply_plan_rules(full, item, env)
                full = self._sanitize_plan_target(full, item)
                if self.absolute:
                    full = validate_target(full, final_name=True)
            except ValueError as exc:
                if not self.absolute:
                    raise
                raise PipelineError(row_error(line, item.full, full, exc)) from exc
            if not self.absolute:
                try:
                    validate_text(full)
                except ValueError as exc:
                    raise PipelineError(row_error(line, item.full, full, exc)) from exc
            pairs.append((item.full, full))
        return pairs

    def _apply_plan_rules(self, full: str, item: PathItem, env: envvars.EnvVars) -> str:
        if not self.cfg.apply_rules:
            return full
        if self.cfg.enable_auto_rules:
            for rule in self.cfg.auto_rules:
                pi = PathItem(full, is_dir=item.is_dir)
                value = rules.apply_rule(pi.get_field(rule.scope), rule)
                if self.absolute and rule.scope != pathitem.PATH_TYPE_FULL:
                    validate_name_segment(value)
                full = pi.with_field(rule.scope, value, native=self.absolute)
                if self.absolute:
                    validate_target(full)
        if self.cfg.enable_envvars:
            pi = PathItem(full, is_dir=item.is_dir)
            context = envvars.EnvContext(file=item.full, clip_text=self.clipboard_text)
            new_name = env.expand(pi.name, context=context)
            if self.absolute:
                validate_name_segment(new_name)
                if new_name in ("", ".", ".."):
                    raise ValueError(tr("请填写完整的绝对路径和名称"))
            join = pathitem.join_name if self.absolute else os.path.join
            full = join(pi.directory, new_name)
        return full

    def _sanitize_plan_target(self, full: str, item: PathItem) -> str:
        if not self.cfg.safety.sanitize:
            return full
        pi = PathItem(full, is_dir=item.is_dir)
        name = pi.name
        if self.cfg.path_type == pathitem.PATH_TYPE_STEM and not item.is_dir:
            name = safename.sanitize_name(pi.stem) + pi.ext
        return os.path.join(pi.directory, safename.sanitize_name(name))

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
        try:
            items, new_fulls, temp_path = self.prepare(raw_paths)
        except OSError as exc:
            if not self.absolute:
                raise
            raise PipelineError(str(exc)) from exc
        try:
            pairs = self.plan(items, new_fulls)
            if self.absolute:
                log_dir = config_mod.log_dir()
                try:
                    moves = build_absolute_moves(
                        cast(list[AbsoluteItem], items), pairs, log_dir
                    )
                except ValueError as exc:
                    raise PipelineError(str(exc)) from exc
        finally:
            if temp_path:
                self._cleanup_temp(temp_path)

        if dry_run:
            rows = (
                preview_rows(items, pairs, self.cfg)
                if self.cfg.preview.diff or self.cfg.preview.distance
                else None
            )
            return PipelineOutcome(
                pairs=pairs, preview=rows, dry_run=True, temp_path=temp_path
            )

        if self.absolute:
            log = RenameLogger(log_dir)
            try:
                if any(not move.skipped for move in moves):
                    pathitem.require_rename_no_replace()
                log.begin_session()
            except (OSError, ValueError) as exc:
                raise PipelineError(str(exc)) from exc
            result = AbsoluteRenamer(log, RenameResult()).run(moves)
        else:
            log = RenameLogger(config_mod.log_dir())
            try:
                log.begin_session()
            except (OSError, ValueError) as exc:
                raise PipelineError(
                    tr("无法初始化恢复日志: {error}", error=exc)
                ) from exc
            result = Renamer(log=log).run(pairs)
        return PipelineOutcome(result=result, pairs=pairs, temp_path=temp_path)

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
