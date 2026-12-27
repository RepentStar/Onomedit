"""Preflight and execute an absolute path rename batch."""

from __future__ import annotations

import errno
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from onomedit.core import debug_log, pathitem
from onomedit.core.absolute_path import (
    AbsoluteItem,
    DirectoryEntry,
    Identity,
    ParentState,
    SourceEntry,
    entry_identity,
    inspect_parent,
    matching_entry_names,
    path_case_key,
    row_error,
    validate_target,
)
from onomedit.core.logger import RenameLogger
from onomedit.i18n import tr
from onomedit.utils import safename

if TYPE_CHECKING:
    from onomedit.core.pipeline import RenameResult


@dataclass(frozen=True)
class AbsoluteMove:
    line: int
    source: SourceEntry
    target: str
    parent: ParentState
    occupant: Identity | None
    skipped: bool
    case_only: bool
    is_dir: bool = False

    @property
    def key(self) -> str:
        return self.parent.child_key(self.target)

    def describe(self, error: Exception | str) -> str:
        return row_error(self.line, self.source.path, self.target, error)


def _same_entry(
    source: SourceEntry, target: str, parent: ParentState, occupant: Identity | None
) -> tuple[bool, bool]:
    """Distinguish equivalent spellings, case-only moves and separate hard links."""
    if parent.key != source.parent.key or occupant != source.identity:
        return False, False
    return matching_entry_names(source.path, target)


def _require_source(source: SourceEntry, path: str) -> None:
    if entry_identity(path) != source.identity:
        raise OSError(tr("源目录项已变化或不存在: {path}", path=path))


def _protect_logs(log_dir: Path, moves: list[AbsoluteMove]) -> None:
    log_parent = inspect_parent(os.path.abspath(log_dir))
    log_ancestors = log_parent.ancestors()
    log_entries = set()
    if not log_parent.missing:
        log = RenameLogger(log_dir)
        paths = [
            log.last_path,
            log.history_path,
            log.error_path,
            log.identity_path,
            log.undo_path,
            log.lock_path,
            *log_dir.glob(".onomedit-undo-*"),
        ]
        for path in paths:
            identity = entry_identity(str(path))
            if identity is not None:
                log_entries.add(identity)
                if os.path.islink(path) or identity.reparse_tag:
                    log_entries.add(entry_identity(os.path.realpath(path)))
    for move in moves:
        if (
            move.source.key in log_ancestors
            or move.key in log_ancestors
            or log_parent.key in move.source.parent.ancestors()
            or log_parent.key in move.parent.ancestors()
            or move.source.identity in log_entries
            or (move.occupant is not None and move.occupant in log_entries)
        ):
            raise ValueError(move.describe(tr("路径与活动日志目录冲突")))


def build_absolute_moves(
    items: list[AbsoluteItem], pairs: list[tuple[str, str]], log_dir: Path
) -> list[AbsoluteMove]:
    enabled = debug_log.is_enabled()
    t0 = time.monotonic() if enabled else 0.0
    moves = []
    goals: dict[str, AbsoluteMove] = {}
    source_ancestors = set()
    target_ancestors = set()
    for line, (item, (old, target)) in enumerate(zip(items, pairs, strict=True), 1):
        source = item.source
        try:
            if inspect_parent(os.path.dirname(old)) != source.parent:
                raise OSError(tr("源父目录已变化"))
            _require_source(source, old)
            parent = inspect_parent(os.path.dirname(target))
            occupant = entry_identity(target) if not parent.missing else None
            skipped, case_only = _same_entry(source, target, parent, occupant)
            if not skipped and source.parent.device != parent.device:
                if enabled:
                    debug_log.warn(
                        "absolute_rename",
                        f"build_absolute_moves cross_volume line={line} old={old} target={target}",
                    )
                raise OSError(tr("跨卷移动需要在同一卷内执行"))
        except OSError as exc:
            raise ValueError(row_error(line, old, target, exc)) from exc

        move = AbsoluteMove(
            line,
            source,
            target,
            parent,
            occupant,
            skipped,
            case_only,
            is_dir=item.is_dir,
        )
        moves.append(move)
        source_ancestors.update(source.parent.ancestors())
        if not skipped:
            if conflict := goals.get(move.key):
                if enabled:
                    debug_log.warn(
                        "absolute_rename",
                        f"build_absolute_moves duplicate_target line={line} target={target}",
                    )
                reason = tr("检测到目标重名")
                raise ValueError(
                    f"{conflict.describe(reason)}\n{move.describe(reason)}"
                )
            goals[move.key] = move
            target_ancestors.update(parent.ancestors())

    try:
        _protect_logs(log_dir, moves)
    except ValueError:
        if enabled:
            debug_log.warn(
                "absolute_rename",
                f"build_absolute_moves log_protection_conflict log_dir={log_dir}",
            )
        raise
    except OSError as exc:
        if enabled:
            debug_log.warn(
                "absolute_rename",
                f"build_absolute_moves log_protection_error log_dir={log_dir} error={exc}",
            )
        raise ValueError(
            tr("无法检查活动日志目录 {path}: {error}", path=log_dir, error=exc)
        ) from exc
    ancestors = source_ancestors | target_ancestors
    for move in goals.values():
        if move.key in ancestors or move.source.key in ancestors:
            if enabled:
                debug_log.warn(
                    "absolute_rename",
                    f"build_absolute_moves directory_dependency line={move.line} "
                    f"old={move.source.path} target={move.target}",
                )
            raise ValueError(move.describe(tr("存在目录依赖，请拆成多次执行")))
    if enabled:
        skipped_count = sum(1 for m in moves if m.skipped)
        case_only_count = sum(1 for m in moves if m.case_only)
        debug_log.event(
            "absolute_rename",
            f"build_absolute_moves ok count={len(moves)} skipped={skipped_count} "
            f"case_only={case_only_count} log_protected=True same_volume=True "
            f"dependencies_ok=True elapsed_ms={debug_log.elapsed_ms(t0)}",
        )
    return moves


class AbsoluteRenamer:
    def __init__(self, log: RenameLogger, result: RenameResult):
        self.log = log
        self.result = result
        self._created: dict[str, DirectoryEntry] = {}
        self._reserved: set[str] = set()
        self._tmp_seq = 0

    def run(self, moves: list[AbsoluteMove]) -> RenameResult:
        enabled = debug_log.is_enabled()
        t0 = time.monotonic() if enabled else 0.0
        moving = {
            move.source.key: index
            for index, move in enumerate(moves)
            if not move.skipped
        }
        dependencies: list[int | None] = []
        for index, move in enumerate(moves):
            if move.skipped:
                dependencies.append(None)
                continue
            occupant_index = index if move.case_only else moving.get(move.key)
            if (
                occupant_index is not None
                and move.occupant == moves[occupant_index].source.identity
            ):
                dependencies.append(occupant_index)
            else:
                dependencies.append(None)

        staged_indices = {dep for dep in dependencies if dep is not None}
        staged: dict[int, str] = {}
        stage_failures: set[int] = set()
        for move in moves:
            self._reserved.update(
                move.parent.ancestors() | move.source.parent.ancestors()
            )
            self._reserved.update((move.key, move.source.key))

        for index, move in enumerate(moves):
            if index in staged_indices:
                try:
                    staged[index] = self._stage(move)
                except (OSError, ValueError) as exc:
                    stage_failures.add(index)
                    self._record_failure(move, exc)

        if enabled:
            debug_log.event(
                "absolute_rename",
                f"AbsoluteRenamer.run moves={len(moves)} staged={len(staged)} "
                f"stage_failures={len(stage_failures)}",
            )

        done = [False] * len(moves)
        failed_dependencies = set(stage_failures)

        for start in range(len(moves)):
            if done[start]:
                continue
            if moves[start].skipped:
                done[start] = True
                self.result.skipped.append(moves[start].source.path)
                if enabled:
                    debug_log.event(
                        "absolute_rename",
                        f"AbsoluteRenamer skip line={moves[start].line} path={moves[start].source.path}",
                    )
                continue
            if start in stage_failures:
                done[start] = True
                continue

            chain: list[int] = []
            visited: dict[int, int] = {}
            current: int | None = start
            cycle_start: int | None = None
            while (
                current is not None
                and not done[current]
                and not moves[current].skipped
                and current not in stage_failures
            ):
                if current in visited:
                    cycle_start = visited[current]
                    break
                visited[current] = len(chain)
                chain.append(current)
                current = dependencies[current]

            if cycle_start is not None:
                cycle = chain[cycle_start:]
                for idx in cycle:
                    done[idx] = True
                self._run_cycle(cycle, moves, staged, failed_dependencies)
                for idx in reversed(chain[:cycle_start]):
                    done[idx] = True
                    self._run_single(
                        idx, moves, dependencies, staged, failed_dependencies
                    )
            else:
                for idx in reversed(chain):
                    done[idx] = True
                    self._run_single(
                        idx, moves, dependencies, staged, failed_dependencies
                    )
        if enabled:
            debug_log.event(
                "absolute_rename",
                f"AbsoluteRenamer.run done total={self.result.total} "
                f"success={len(self.result.success)} failed={len(self.result.failed)} "
                f"skipped={len(self.result.skipped)} log_errors={len(self.result.log_errors)} "
                f"elapsed_ms={debug_log.elapsed_ms(t0)}",
            )
        return self.result

    def _run_single(
        self,
        index: int,
        moves: list[AbsoluteMove],
        dependencies: list[int | None],
        staged: dict[int, str],
        failed_dependencies: set[int],
    ) -> None:
        move = moves[index]
        temp = staged.pop(index, None)
        dependency = dependencies[index]
        try:
            if dependency is not None and dependency in failed_dependencies:
                raise OSError(tr("待移动的目标占用项暂存或放置失败"))
            landed = self._place(move, temp or move.source.path, dependency is not None)
        except (OSError, ValueError) as exc:
            failed_dependencies.add(index)
            self._record_failure(move, exc, temp)
        else:
            self._record_success(move, landed)

    def _run_cycle(
        self,
        cycle: list[int],
        moves: list[AbsoluteMove],
        staged: dict[int, str],
        failed_dependencies: set[int],
    ) -> None:
        temps = [(idx, staged.pop(idx)) for idx in cycle]

        # Pre-validate every cycle member before placing any member so all source
        # slots remain free for clean rollback if any member cannot be placed.
        precheck_failure: tuple[int, Exception] | None = None
        for idx, temp in temps:
            move = moves[idx]
            try:
                self._check_parent(move.source.parent, move.source.path)
                _require_source(move.source, temp)
                self._check_parent(move.parent, move.target, create=True)
                validate_target(move.target, final_name=True)
                if entry_identity(move.target) is not None:
                    raise OSError(
                        tr("待移动的目标占用项已变化: {path}", path=move.target)
                    )
            except (OSError, ValueError) as exc:
                precheck_failure = (idx, exc)
                break

        if precheck_failure is not None:
            failed_idx, error = precheck_failure
            if debug_log.is_enabled():
                debug_log.warn(
                    "absolute_rename",
                    f"AbsoluteRenamer cycle_precheck_failed size={len(cycle)} "
                    f"failed_line={moves[failed_idx].line} error={error}; rolling back",
                )
            for idx, temp in temps:
                failed_dependencies.add(idx)
                move = moves[idx]
                exc: Exception = (
                    error
                    if idx == failed_idx
                    else OSError(tr("交换环中其他项目验证失败，已回滚"))
                )
                self._record_failure(move, exc, temp)
            return

        if debug_log.is_enabled():
            debug_log.event(
                "absolute_rename",
                f"AbsoluteRenamer cycle_precheck_ok size={len(cycle)}",
            )

        placed: list[tuple[int, str, str]] = []
        placement_failure: tuple[int, Exception] | None = None
        for idx, temp in temps:
            move = moves[idx]
            try:
                landed = self._place(move, temp, True)
            except (OSError, ValueError) as exc:
                placement_failure = (idx, exc)
                break
            placed.append((idx, landed, temp))

        if placement_failure is not None:
            failed_idx, error = placement_failure
            if debug_log.is_enabled():
                debug_log.warn(
                    "absolute_rename",
                    f"AbsoluteRenamer cycle_place_failed size={len(cycle)} "
                    f"placed={len(placed)} failed_line={moves[failed_idx].line} error={error}; rolling back",
                )
            # Move already-placed members back to their temporary paths first so
            # all original source slots are free for full cycle rollback.
            undo_errors: dict[int, str] = {}
            for idx, landed, temp in reversed(placed):
                move = moves[idx]
                try:
                    self._check_parent(move.parent, landed)
                    _require_source(move.source, landed)
                    self._check_parent(move.source.parent, move.source.path)
                    pathitem.rename_no_replace(landed, temp)
                except OSError as undo_exc:
                    undo_errors[idx] = tr(
                        "回滚已放置项失败，当前路径: {path}；{error}",
                        path=landed,
                        error=undo_exc,
                    )
            for idx, temp in temps:
                failed_dependencies.add(idx)
                move = moves[idx]
                exc = (
                    error
                    if idx == failed_idx
                    else OSError(tr("交换环中其他项目放置失败，已尝试回滚"))
                )
                if idx in undo_errors:
                    self._record_failure(
                        move,
                        OSError(f"{exc}\n{undo_errors[idx]}"),
                        temp=None,
                    )
                else:
                    self._record_failure(move, exc, temp)
            return

        for idx, landed, _temp in placed:
            self._record_success(moves[idx], landed)

    def _record_success(self, move: AbsoluteMove, landed: str) -> None:
        self.result.success.append((move.source.path, landed))
        if debug_log.is_enabled():
            debug_log.event(
                "absolute_rename",
                f"AbsoluteRenamer move ok line={move.line} {move.source.path} -> {landed}"
                + (f" requested={move.target}" if landed != move.target else ""),
            )
        try:
            self.log.record(move.source.path, landed)
        except OSError as exc:
            self.result.log_errors.append(f"{move.source.path} -> {landed}: {exc}")
            if debug_log.is_enabled():
                debug_log.warn(
                    "absolute_rename",
                    f"AbsoluteRenamer log_record_fail line={move.line} error={exc}",
                )

    def _check_parent(
        self, parent: ParentState, path: str, *, create: bool = False
    ) -> None:
        parent_path = os.path.dirname(path)
        count = len(parent.existing)
        while True:
            current = inspect_parent(parent_path)
            if current.existing[:count] != parent.existing or current.key != parent.key:
                raise OSError(tr("父目录已变化: {path}", path=parent_path))
            for entry in current.existing[count:]:
                real_key = path_case_key(os.path.realpath(entry.path, strict=True))
                created = self._created.get(real_key)
                if created is None or (entry.link, entry.directory) != (
                    created.link,
                    created.directory,
                ):
                    raise OSError(tr("父目录已变化: {path}", path=entry.path))
            if not current.missing:
                return
            new_parent = os.path.join(current.existing[-1].path, current.missing[0])
            first_missing_key = current.key
            for _ in current.missing[1:]:
                first_missing_key = os.path.dirname(first_missing_key)
            if first_missing_key in self._created:
                raise OSError(tr("父目录已变化: {path}", path=new_parent))
            if not create:
                return
            os.mkdir(new_parent)
            state = inspect_parent(new_parent)
            entry = state.existing[-1]
            if (
                state.missing
                or state.existing[:-1] != current.existing
                or entry.link.reparse_tag
                or entry.link != entry.directory
            ):
                raise OSError(tr("父目录已变化: {path}", path=new_parent))
            self._created[state.key] = entry

    def _stage(self, move: AbsoluteMove) -> str:
        source = move.source
        self._check_parent(source.parent, source.path)
        self._check_parent(move.parent, move.target)
        parent = source.parent.resolved
        while True:
            self._tmp_seq += 1
            candidate = os.path.join(
                parent, f".__onomedit_tmp_{os.getpid()}_{self._tmp_seq}"
            )
            key = source.parent.child_key(candidate)
            if key in self._reserved or entry_identity(candidate) is not None:
                continue
            self._check_parent(source.parent, source.path)
            _require_source(source, source.path)
            validate_target(candidate, final_name=True)
            try:
                pathitem.rename_no_replace(source.path, candidate)
            except FileExistsError:
                continue
            self._reserved.add(key)
            return candidate

    def _place(self, move: AbsoluteMove, path: str, has_dependency: bool) -> str:
        source = move.source
        self._check_parent(source.parent, source.path)
        _require_source(source, path)
        self._check_parent(move.parent, move.target, create=True)
        target = Path(move.target)
        candidate = move.target
        number = 0
        while True:
            self._check_parent(source.parent, source.path)
            _require_source(source, path)
            self._check_parent(move.parent, candidate)
            key = move.parent.child_key(candidate)
            if (number == 0 or key not in self._reserved) and entry_identity(
                candidate
            ) is None:
                validate_target(candidate, final_name=True)
                try:
                    pathitem.rename_no_replace(path, candidate)
                except OSError as exc:
                    if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                        raise
                else:
                    self._reserved.add(key)
                    if debug_log.is_enabled():
                        debug_log.event(
                            "absolute_rename",
                            f"AbsoluteRenamer place line={move.line} from={path} -> {candidate}"
                            + (f" conflict_number={number}" if number > 0 else ""),
                        )
                    return candidate
            if has_dependency:
                raise OSError(tr("待移动的目标占用项已变化: {path}", path=candidate))
            number += 1
            candidate = str(safename.numbered_path(target, number, is_dir=move.is_dir))

    def _record_failure(
        self, move: AbsoluteMove, error: Exception, temp: str | None = None
    ) -> None:
        reason = str(error)
        if isinstance(error, OSError) and (
            error.errno == errno.EXDEV or getattr(error, "winerror", None) == 17
        ):
            reason = tr("跨卷移动需要在同一卷内执行") + f" ({reason})"
        if temp is not None:
            try:
                self._check_parent(move.source.parent, move.source.path)
                _require_source(move.source, temp)
                pathitem.rename_no_replace(temp, move.source.path)
            except OSError as exc:
                reason += "\n" + tr(
                    "暂存恢复失败，恢复路径: {path}；{error}", path=temp, error=exc
                )
        self.result.failed.append((move.source.path, move.target, reason))
        if debug_log.is_enabled():
            debug_log.warn(
                "absolute_rename",
                f"AbsoluteRenamer move fail line={move.line} {move.source.path} -> {move.target} error={reason}",
            )
        try:
            self.log.record_error(move.describe(reason))
        except OSError as exc:
            self.result.log_errors.append(f"error.log: {exc}")
