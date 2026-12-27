"""GUI 主窗口与后台重命名流程。"""

from __future__ import annotations

import copy
import os
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from onomedit.core import collection, debug_log
from onomedit.core import config as config_mod
from onomedit.core.collection import display_base
from onomedit.core.logger import RenameLogger
from onomedit.core.pathitem import PathItem
from onomedit.core.pipeline import (
    DuplicateTargetError,
    PipelineError,
    RenamePipeline,
    Renamer,
    find_duplicate_targets,
    restore,
)
from onomedit.core.restore_report import restore_report
from onomedit.gui.listview import ListWindow
from onomedit.gui.settings import SettingsWindow
from onomedit.i18n import set_language, tr


class MainWindow:
    def __init__(self, root: tk.Tk, cfg: config_mod.Config | None = None):
        self.root = root
        self.cfg = cfg or config_mod.load_config()
        set_language(self.cfg.language)
        self.paths: list[str] = []
        self._shown_paths: list[str] = []
        self._busy = False
        self._listed_depth: int | None = None
        self._refresh_gen = 0
        self._refresh_in_flight = False
        self._pending_add_baseline: tuple[int, str, tuple[str, ...]] | None = None
        self._build()
        self._setup_dnd()
        if debug_log.is_enabled():
            debug_log.event(
                "gui.app",
                f"MainWindow initialized: language={self.cfg.language!r} "
                f"path_type={self.cfg.path_type!r} expand_subdirs={self.cfg.expand_subdirs} "
                f"subdirs_depth={self.cfg.subdirs_depth} "
                f"skip_confirmation={self.cfg.skip_confirmation} "
                f"exit_after={self.cfg.exit_after}",
            )

    def _apply_window_icon(self, _event=None) -> None:
        self.root.iconphoto(True, self._icon_image)

    def _build(self) -> None:
        self.root.title(tr("Onomedit - 批量重命名"))
        icon_path = Path(__file__).with_name("assets") / "onomedit.png"
        self._icon_image = tk.PhotoImage(master=self.root, file=str(icon_path))
        self.root.iconphoto(True, self._icon_image)
        if os.name == "nt" and hasattr(self.root, "bind"):
            self.root.bind("<Map>", self._apply_window_icon)
        self.root.geometry("780x560")
        if hasattr(self.root, "protocol"):
            self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        main = ttk.Frame(self.root, padding=10)
        main.pack(fill="both", expand=True)

        list_frame = ttk.LabelFrame(
            main, text=tr("文件（将按此顺序写入临时文件）"), padding=6
        )
        list_frame.pack(fill="both", expand=True)

        self.listbox = tk.Listbox(list_frame, selectmode="extended")
        sb = ttk.Scrollbar(list_frame, orient="vertical", command=self.listbox.yview)
        self.listbox.configure(yscrollcommand=sb.set)
        self.listbox.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        btns = ttk.Frame(main)
        btns.pack(fill="x", pady=(8, 4))
        ttk.Button(btns, text=tr("添加文件…"), command=self._pick_files).pack(
            side="left", padx=2
        )
        ttk.Button(btns, text=tr("添加文件夹…"), command=self._pick_dir).pack(
            side="left", padx=2
        )
        ttk.Button(btns, text=tr("从剪贴板"), command=self._from_clipboard).pack(
            side="left", padx=2
        )
        ttk.Button(btns, text=tr("清空"), command=self._clear).pack(side="left", padx=2)
        ttk.Button(btns, text=tr("设置…"), command=self._open_settings).pack(
            side="right", padx=2
        )
        ttk.Button(btns, text=tr("恢复上次"), command=self._restore_last).pack(
            side="right", padx=2
        )
        ttk.Button(btns, text=tr("清除历史"), command=self._clear_history).pack(
            side="right", padx=2
        )

        opts = ttk.Frame(main)
        opts.pack(fill="x", pady=4)
        ttk.Label(opts, text=tr("路径类型:")).pack(side="left")
        self.path_type_var = tk.StringVar(value=self.cfg.path_type)
        path_type_combo = ttk.Combobox(
            opts,
            textvariable=self.path_type_var,
            values=list(config_mod.PATH_TYPES),
            state="readonly",
            width=10,
        )
        path_type_combo.pack(side="left", padx=4)
        if hasattr(path_type_combo, "bind"):
            path_type_combo.bind("<<ComboboxSelected>>", self._on_path_type_changed)
        self.subdirs_var = tk.BooleanVar(value=self.cfg.expand_subdirs)
        ttk.Checkbutton(
            opts,
            text=tr("展开子文件夹"),
            variable=self.subdirs_var,
            command=self._on_expand_changed,
        ).pack(side="left", padx=6)
        ttk.Label(opts, text=tr("层级:")).pack(side="left")
        self.depth_var = tk.StringVar(value=str(self.cfg.subdirs_depth))
        self.depth_spin = ttk.Spinbox(
            opts,
            from_=0,
            to=99,
            width=4,
            textvariable=self.depth_var,
            command=self._on_depth_changed,
        )
        self.depth_spin.pack(side="left")

        run_frame = ttk.Frame(main)
        run_frame.pack(fill="x", pady=(4, 0))
        ttk.Button(run_frame, text=tr("开始（打开编辑器）"), command=self._start).pack(
            side="left"
        )
        ttk.Button(
            run_frame,
            text=tr("直接应用规则（跳过编辑器）"),
            command=lambda: self._start(no_editor=True),
        ).pack(side="left", padx=6)
        ttk.Button(
            run_frame,
            text=tr("预览（进入重命名确认）"),
            command=lambda: self._start(dry_run=True),
        ).pack(side="left")

        self._status = ttk.Label(main, text=tr("就绪"), anchor="w")
        self._status.pack(fill="x", pady=(6, 0))

    def _setup_dnd(self) -> None:
        """可选拖拽：tkinterdnd2 就绪时启用，否则提示并回退按钮。

        root 由 ttkbootstrap 创建（非 TkinterDnD.Tk），须用官方公开 API
        ``TkinterDnD.require(root)`` 挂载 tkdnd。"""
        try:
            from tkinterdnd2 import TkinterDnD

            TkinterDnD.require(self.root)
            self.listbox.drop_target_register("DND_Files")
            self.listbox.dnd_bind("<<Drop>>", self._on_drop)
            if debug_log.is_enabled():
                debug_log.event(
                    "gui.dnd", "tkinterdnd2 initialized and bound to listbox"
                )
        except Exception as e:  # noqa: BLE001 - 可选能力
            if debug_log.is_enabled():
                debug_log.warn(
                    "gui.dnd", f"tkinterdnd2 unavailable, fallback to buttons: {e}"
                )
            self._status.configure(text=tr("就绪（拖拽不可用: {error}）", error=e))

    def _on_path_type_changed(self, _event=None) -> None:
        if debug_log.is_enabled():
            debug_log.event(
                "gui.app", f"action: path_type changed to {self.path_type_var.get()!r}"
            )

    def _on_expand_changed(self) -> None:
        if debug_log.is_enabled():
            debug_log.event(
                "gui.app", f"action: expand_subdirs changed to {self.subdirs_var.get()}"
            )
        self._refresh()

    def _on_depth_changed(self) -> None:
        if debug_log.is_enabled():
            debug_log.event(
                "gui.app", f"action: depth changed to {self.depth_var.get()!r}"
            )
        self._refresh()

    def _pick_files(self) -> None:
        chosen = filedialog.askopenfilenames(parent=self.root, title=tr("选择文件"))
        if debug_log.is_enabled():
            debug_log.event(
                "gui.app", f"action: pick_files count={len(chosen) if chosen else 0}"
            )
        if chosen:
            self._add_paths(list(chosen))

    def _pick_dir(self) -> None:
        chosen = filedialog.askdirectory(parent=self.root, title=tr("选择文件夹"))
        if debug_log.is_enabled():
            debug_log.event("gui.app", f"action: pick_dir selected={bool(chosen)}")
        if chosen:
            self._add_paths([chosen])

    def _from_clipboard(self) -> None:
        from onomedit.utils import clipboard

        paths = clipboard.get_paths()
        if not paths:
            if debug_log.is_enabled():
                debug_log.event(
                    "gui.app", "action: from_clipboard count=0 (empty or unreadable)"
                )
            self._pending_add_baseline = None
            self._status.configure(text=tr("剪贴板为空或不可读"))
            return
        if debug_log.is_enabled():
            debug_log.event("gui.app", f"action: from_clipboard count={len(paths)}")
        self._add_paths(paths)

    def _on_drop(self, event) -> None:
        files = self.root.tk.splitlist(event.data)
        if debug_log.is_enabled():
            debug_log.event("gui.dnd", f"action: drop count={len(files)}")
        if files:
            self._add_paths(list(files))

    def _current_shown_paths(self) -> list[str]:
        shown = getattr(self, "_shown_paths", None)
        if shown is not None:
            return list(shown)
        listbox = getattr(self, "listbox", None)
        if listbox is not None and hasattr(listbox, "get"):
            return list(listbox.get(0, "end"))
        if listbox is not None and hasattr(listbox, "items"):
            return list(listbox.items)
        return []

    @staticmethod
    def _count_added_paths(
        before: tuple[str, ...] | list[str], after: list[str]
    ) -> int:
        existing = set(before)
        return sum(1 for path in after if path not in existing)

    @staticmethod
    def _format_added_status(added: int, total: int) -> str:
        return tr("已添加 {added} 项，共 {total} 项", added=added, total=total)

    def _apply_added_status(self, before_shown: tuple[str, ...] | list[str]) -> None:
        if hasattr(self, "_status"):
            shown = self._current_shown_paths()
            added = self._count_added_paths(before_shown, shown)
            self._status.configure(text=self._format_added_status(added, len(shown)))

    def _finish_add_status(
        self, gen: int, computed_baseline: list[str] | None = None
    ) -> None:
        pending = getattr(self, "_pending_add_baseline", None)
        if pending is None or pending[0] != gen:
            return
        self._pending_add_baseline = None
        if computed_baseline is not None:
            before_shown: tuple[str, ...] | list[str] = computed_baseline
        elif pending[1] == "shown":
            before_shown = pending[2]
        else:
            before_shown = ()
        self._apply_added_status(before_shown)

    def _add_paths(self, paths: list[str]) -> None:
        pending = getattr(self, "_pending_add_baseline", None)
        if pending is not None:
            baseline = (pending[1], pending[2])
        elif getattr(self, "_refresh_in_flight", False):
            baseline = ("raw", tuple(self.paths))
        else:
            baseline = ("shown", tuple(self._current_shown_paths()))
        existing = set(self.paths)
        added_raw = 0
        for p in paths:
            if p and p not in existing and os.path.exists(p):
                self.paths.append(p)
                existing.add(p)
                added_raw += 1
        if debug_log.is_enabled():
            debug_log.event(
                "gui.app",
                f"add_paths: incoming={len(paths)} added_raw={added_raw} total_raw={len(self.paths)}",
            )
        self._refresh(add_baseline=baseline)

    def _on_close(self) -> None:
        if getattr(self, "_busy", False):
            if debug_log.is_enabled():
                debug_log.warn("gui.app", "action: close blocked while busy")
            self._status.configure(text=tr("操作进行中，请等待完成后再关闭窗口"))
            return
        if debug_log.is_enabled():
            debug_log.event("gui.app", "action: close window")
        self.root.destroy()

    def _clear(self) -> None:
        if debug_log.is_enabled():
            debug_log.event(
                "gui.app",
                f"action: clear paths={len(getattr(self, 'paths', ()))} "
                f"shown={len(getattr(self, '_shown_paths', ()))}",
            )
        self._refresh_gen = getattr(self, "_refresh_gen", 0) + 1
        self._refresh_in_flight = False
        self._pending_add_baseline = None
        self._listed_depth = None
        self.paths = []
        self._shown_paths = []
        self.listbox.delete(0, "end")
        self._status.configure(text=tr("已清空"))

    def _collect_display_items(
        self, paths: list[str], expand: bool, depth: int, *, cfg=None
    ) -> list[PathItem]:
        active_cfg = cfg if cfg is not None else self.cfg
        shown: list[str] = []
        for p in paths:
            if expand and os.path.isdir(p):
                items = collection.expand_subdirs([PathItem(p)], depth)
                shown.extend(it.full for it in items)
            else:
                shown.append(p)
        items = [PathItem(p) for p in shown]
        if active_cfg.respect_gitignore:
            items = collection.filter_gitignored(items)
        items = collection.apply_excludes(items, active_cfg.exclude)
        items = collection.filter_overlapping_directories(
            collection.dedupe_items(items)
        )
        return collection.sort_items(
            items, active_cfg.sort_by, reverse=active_cfg.sort_reverse
        )

    def _apply_display_items(self, items: list[PathItem], depth: int) -> None:
        shown = [it.full for it in items]
        self._shown_paths = shown
        self.listbox.delete(0, "end")
        for full in shown:
            self.listbox.insert("end", full)
        self._listed_depth = depth

    def _refresh(
        self,
        *,
        force: bool = True,
        async_mode: bool | None = None,
        add_baseline: tuple[str, tuple[str, ...]] | None = None,
    ) -> int | None:
        """按「展开子文件夹」勾选与层级刷新列表显示，并应用配置的排序。

        返回当前使用的层级。输入无效时保留列表并提示修正。
        """
        try:
            depth = int(self.depth_var.get())
            config_mod.validate_config_value("subdirs_depth", depth)
        except ValueError:
            if debug_log.is_enabled():
                debug_log.warn("gui.refresh", f"invalid depth={self.depth_var.get()!r}")
            self._refresh_gen = getattr(self, "_refresh_gen", 0) + 1
            self._refresh_in_flight = False
            self._pending_add_baseline = None
            self._listed_depth = None
            if hasattr(self, "_status"):
                self._status.configure(text=tr("展开层级必须是大于等于 0 的整数"))
            return None
        if (
            not force
            and depth == self._listed_depth
            and not getattr(self, "_refresh_in_flight", False)
        ):
            return depth

        gen = getattr(self, "_refresh_gen", 0) + 1
        self._refresh_gen = gen
        self._pending_add_baseline = None
        if async_mode is None:
            use_async = hasattr(self, "root") and hasattr(self.root, "after")
        else:
            use_async = async_mode

        paths_snapshot = list(self.paths)
        expand = self.subdirs_var.get()
        if not paths_snapshot:
            self._refresh_in_flight = False
            self._apply_display_items([], depth)
            if add_baseline is not None:
                before_shown = add_baseline[1] if add_baseline[0] == "shown" else ()
                self._apply_added_status(before_shown)
            if debug_log.is_enabled():
                debug_log.event("gui.refresh", f"gen={gen} empty paths (sync)")
            return depth
        if not use_async:
            t0 = time.monotonic() if debug_log.is_enabled() else 0.0
            self._refresh_in_flight = False
            items = self._collect_display_items(paths_snapshot, expand, depth)
            baseline_shown: tuple[str, ...] | list[str] | None = None
            if add_baseline is not None:
                if add_baseline[0] == "raw":
                    baseline_items = self._collect_display_items(
                        list(add_baseline[1]), expand, depth
                    )
                    baseline_shown = [it.full for it in baseline_items]
                else:
                    baseline_shown = add_baseline[1]
            self._apply_display_items(items, depth)
            if baseline_shown is not None:
                self._apply_added_status(baseline_shown)
            if debug_log.is_enabled():
                debug_log.event(
                    "gui.refresh",
                    f"gen={gen} finish (sync): raw={len(paths_snapshot)} "
                    f"shown={len(items)} expand={expand} depth={depth} "
                    f"elapsed_ms={debug_log.elapsed_ms(t0)}",
                )
            return depth

        self._listed_depth = None
        self._refresh_in_flight = True
        if add_baseline is not None:
            self._pending_add_baseline = (gen, add_baseline[0], add_baseline[1])
        cfg_snapshot = copy.deepcopy(self.cfg)
        baseline_raw = (
            list(add_baseline[1])
            if add_baseline is not None and add_baseline[0] == "raw"
            else None
        )
        if debug_log.is_enabled():
            debug_log.event(
                "gui.refresh",
                f"gen={gen} start (async): raw={len(paths_snapshot)} expand={expand} depth={depth}",
            )

        def worker() -> None:
            t0 = time.monotonic() if debug_log.is_enabled() else 0.0
            items: list[PathItem] | None = None
            computed_baseline: list[str] | None = None
            error: Exception | None = None
            try:
                items = self._collect_display_items(
                    paths_snapshot, expand, depth, cfg=cfg_snapshot
                )
                if baseline_raw is not None:
                    baseline_items = self._collect_display_items(
                        baseline_raw, expand, depth, cfg=cfg_snapshot
                    )
                    computed_baseline = [it.full for it in baseline_items]
            except Exception as exc:  # noqa: BLE001 - 避免后台线程异常导致刷新状态永久卡死
                error = exc
                if debug_log.is_enabled():
                    debug_log.warn(
                        "gui.refresh",
                        f"gen={gen} worker error ({type(exc).__name__}): {exc}",
                    )
            finally:
                elapsed = debug_log.elapsed_ms(t0) if debug_log.is_enabled() else 0

                def finish() -> None:
                    if getattr(self, "_refresh_gen", 0) != gen:
                        if debug_log.is_enabled():
                            debug_log.event(
                                "gui.refresh",
                                f"gen={gen} discarded (current_gen={getattr(self, '_refresh_gen', 0)})",
                            )
                        return
                    self._refresh_in_flight = False
                    if error is not None:
                        self._pending_add_baseline = None
                        if hasattr(self, "_status"):
                            self._status.configure(
                                text=tr("出错: {error}", error=error)
                            )
                        return
                    if items is not None:
                        self._apply_display_items(items, depth)
                        self._finish_add_status(gen, computed_baseline)
                        if debug_log.is_enabled():
                            debug_log.event(
                                "gui.refresh",
                                f"gen={gen} finish (async): shown={len(items)} elapsed_ms={elapsed}",
                            )

                try:
                    self._ui(finish)
                except Exception:  # noqa: BLE001 - 窗口可能已销毁
                    pass

        thread = threading.Thread(target=worker, daemon=True)
        thread.name = "gui-refresh"
        thread.start()
        return depth

    def _start(self, *, no_editor: bool = False, dry_run: bool = False) -> None:
        if self._busy:
            if debug_log.is_enabled():
                debug_log.event("gui.app", "action: start ignored while busy")
            return
        self._pending_add_baseline = None
        depth = self._refresh(force=False, async_mode=False)
        if depth is None:
            self.depth_spin.focus_set()
            return
        paths = list(self.listbox.get(0, "end"))
        if not paths:
            if debug_log.is_enabled():
                debug_log.event("gui.app", "action: start ignored (no paths)")
            self._status.configure(text=tr("请先添加文件"))
            return
        cfg = config_mod.load_config()
        cfg.path_type = self.path_type_var.get()
        cfg.expand_subdirs = False
        cfg.subdirs_depth = depth
        try:
            config_mod.validate_config(cfg)
        except ValueError as e:
            if debug_log.is_enabled():
                debug_log.warn("gui.app", f"start config validation failed: {e}")
            self._finish_with_error(e)
            return
        if no_editor and not cfg.apply_rules:
            if debug_log.is_enabled():
                debug_log.warn(
                    "gui.app", "action: direct-apply blocked because apply_rules=False"
                )
            message = tr(
                "当前已关闭“应用规则（模板与自动规则）”，无法直接应用规则；请在设置中开启后再试"
            )
            self._status.configure(text=message)
            messagebox.showwarning(tr("提示"), message, parent=self.root)
            return
        if no_editor:
            cfg.open_editor = False
        elif not dry_run:
            cfg.open_editor = True

        action_name = (
            "preview" if dry_run else ("direct-apply" if no_editor else "start")
        )
        if debug_log.is_enabled():
            debug_log.event(
                "gui.app",
                f"action: {action_name} paths={len(paths)} path_type={cfg.path_type!r} "
                f"depth={depth} open_editor={cfg.open_editor} dry_run={dry_run}",
            )

        self._busy = True
        self._status.configure(text=tr("后台线程：准备文件并等待编辑器…"))
        self.root.configure(cursor="watch")

        def worker() -> None:
            t0 = time.monotonic() if debug_log.is_enabled() else 0.0
            if debug_log.is_enabled():
                debug_log.event(
                    "gui.worker",
                    f"worker start: action={action_name} paths={len(paths)}",
                )
            try:
                pipeline = RenamePipeline(
                    cfg,
                    on_status=lambda m: self._ui(
                        lambda: self._status.configure(text=m)
                    ),
                )
                outcome = pipeline.plan_editor_mode(paths)
                pairs = outcome.pairs
                if not dry_run and not outcome.template_detected:
                    conflicts = find_duplicate_targets(pairs)
                    if conflicts:
                        raise DuplicateTargetError(conflicts)
                if debug_log.is_enabled():
                    debug_log.event(
                        "gui.worker",
                        f"worker plan ok: pairs={len(pairs)} "
                        f"template_detected={outcome.template_detected} "
                        f"elapsed_ms={debug_log.elapsed_ms(t0)}",
                    )
                base = display_base(self.paths)
                self._ui(
                    lambda: self._show_list(
                        pairs,
                        base,
                        dry_run=dry_run,
                        skip_confirmation=cfg.skip_confirmation,
                        pipeline=pipeline,
                        outcome=outcome,
                    )
                )
            except Exception as e:  # noqa: BLE001 - 流程错误统一提示并恢复可操作
                if debug_log.is_enabled():
                    debug_log.warn(
                        "gui.worker",
                        f"worker error ({type(e).__name__}) after {debug_log.elapsed_ms(t0)}ms: {e}",
                    )
                # except 变量会在块结束时释放，须绑定到延迟回调的默认参数。
                self._ui(lambda exc=e: self._finish_with_error(exc))

        thread = threading.Thread(target=worker, daemon=True)
        thread.name = "gui-worker"
        thread.start()

    def _finish_with_error(self, exc: Exception) -> None:
        """后台线程出错后的统一收尾：恢复可操作状态并提示。"""
        if debug_log.is_enabled():
            debug_log.warn("gui.app", f"finish_with_error: {type(exc).__name__}: {exc}")
        self._busy = False
        self._pending_add_baseline = None
        self.root.configure(cursor="")
        if isinstance(exc, DuplicateTargetError):
            self._warn_duplicate_targets(exc)
        else:
            self._status.configure(text=tr("出错: {error}", error=exc))
            messagebox.showerror(tr("操作已中止"), str(exc), parent=self.root)

    def _warn_duplicate_targets(self, exc: DuplicateTargetError) -> None:
        """目标重名警告：状态栏摘要 + 弹窗详情（路径分行展示，可读性好）。"""
        self._status.configure(text=exc.summary)
        messagebox.showwarning(tr("目标重名，已中止"), str(exc), parent=self.root)

    def _show_list(
        self,
        pairs,
        base: str,
        *,
        dry_run: bool,
        skip_confirmation: bool = False,
        pipeline=None,
        outcome=None,
    ) -> None:
        self._busy = False
        self.root.configure(cursor="")
        template_batch = bool(outcome and outcome.template_detected)
        if debug_log.is_enabled():
            debug_log.event(
                "gui.app",
                f"show_list: pairs={len(pairs)} dry_run={dry_run} "
                f"skip_confirmation={skip_confirmation} template_batch={template_batch}",
            )
        if dry_run:
            self._status.configure(
                text=tr("预览共 {count} 项（未执行）", count=len(pairs))
            )
        if not dry_run and skip_confirmation and not template_batch:
            # 跳过确认模式：编辑保存后直接执行
            log = RenameLogger(config_mod.log_dir())
            try:
                log.begin_session()
                result = Renamer(log=log).run(pairs)
            except DuplicateTargetError as e:
                if debug_log.is_enabled():
                    debug_log.warn(
                        "gui.app", f"skip_confirmation duplicate targets: {e}"
                    )
                # 防御性兜底：worker 已预检，此处再触发则警告并中止且不退出
                self._warn_duplicate_targets(e)
                return
            except (OSError, ValueError) as e:
                if debug_log.is_enabled():
                    debug_log.warn("gui.app", f"skip_confirmation log init failed: {e}")
                summary = (
                    tr("无法初始化恢复日志: {error}", error=e) + "\n" + tr("操作已中止")
                )
                self._status.configure(text=summary)
                messagebox.showerror(tr("操作已中止"), summary, parent=self.root)
                return
            self._show_result(result)
            self._maybe_exit_after()
            return
        ListWindow(
            self.root,
            pairs,
            cfg=self.cfg,
            base=base,
            on_done=lambda r: self._ui(lambda: self._on_rename_done(r)),
            on_cancel=lambda: self._ui(
                lambda: self._status.configure(text=tr("重命名确认已取消"))
            ),
            pipeline=pipeline if template_batch else None,
            outcome=outcome if template_batch else None,
            dry_run=dry_run,
        )

    def _on_rename_done(self, result) -> None:
        """确认窗口执行完成后的处理（状态栏 + 完成后退出）。"""
        self._show_result(result)
        self._maybe_exit_after()

    def _show_result(self, result) -> None:
        if debug_log.is_enabled():
            debug_log.event(
                "gui.app",
                f"rename done: success={len(result.success)} failed={len(result.failed)} "
                f"skipped={len(result.skipped)} log_errors={len(result.log_errors)}",
            )
        status = tr(
            "重命名完成: 成功 {success} / 失败 {failed} / 无变化 {skipped}",
            success=len(result.success),
            failed=len(result.failed),
            skipped=len(result.skipped),
        )
        if result.log_errors:
            status += tr("；恢复日志不完整: {count} 项", count=len(result.log_errors))
        self._status.configure(text=status)

    def _maybe_exit_after(self) -> None:
        """配置「完成后退出」开启时，短暂展示结果后关闭主窗口。"""
        if self.cfg.exit_after:
            if debug_log.is_enabled():
                debug_log.event(
                    "gui.app", "exit_after enabled: scheduling root.destroy in 600ms"
                )
            self.root.after(600, self.root.destroy)

    def _restore_last(self) -> None:
        if getattr(self, "_busy", False):
            if debug_log.is_enabled():
                debug_log.event("gui.app", "action: restore_last ignored while busy")
            return
        self._pending_add_baseline = None
        if debug_log.is_enabled():
            debug_log.event("gui.app", "action: restore_last")
        log = RenameLogger(config_mod.log_dir())
        try:
            snapshot = log.restore_snapshot()
            if not snapshot.entries:
                if debug_log.is_enabled():
                    debug_log.event("gui.app", "restore_last: no entries")
                self._status.configure(text=tr("没有可恢复的记录"))
                return
            if not messagebox.askyesno(
                tr("恢复上次"),
                tr(
                    "本次将恢复 {count} 条记录，确认执行恢复？",
                    count=len(snapshot.entries),
                ),
                parent=self.root,
            ):
                if debug_log.is_enabled():
                    debug_log.event(
                        "gui.app",
                        f"restore_last: cancelled by user (entries={len(snapshot.entries)})",
                    )
                self._status.configure(text=tr("已取消恢复"))
                return
            if debug_log.is_enabled():
                debug_log.event(
                    "gui.app",
                    f"restore_last: confirmed (entries={len(snapshot.entries)})",
                )
            result = restore(log, snapshot=snapshot)
        except DuplicateTargetError as e:
            if debug_log.is_enabled():
                debug_log.warn("gui.app", f"restore_last duplicate targets: {e}")
            self._warn_duplicate_targets(e)
            return
        except (PipelineError, OSError, ValueError) as e:
            if debug_log.is_enabled():
                debug_log.warn(
                    "gui.app", f"restore_last failed ({type(e).__name__}): {e}"
                )
            summary = (
                tr("错误: {error}", error=e) + "\n" + tr("恢复已中止，文件移动数: 0")
            )
            self._status.configure(text=summary)
            messagebox.showerror(tr("恢复操作详情"), summary, parent=self.root)
            return
        summary, details = restore_report(result)
        if debug_log.is_enabled():
            debug_log.event(
                "gui.app",
                f"restore_last done: success={len(result.success)} failed={len(result.failed)} "
                f"skipped={len(result.skipped)} log_errors={len(result.log_errors)} "
                f"state_errors={len(result.state_errors)}",
            )
        self._status.configure(text="\n".join([summary, *result.identity_warnings]))
        if result.failed or result.log_errors or result.state_errors:
            messagebox.showerror(
                tr("恢复操作详情"), "\n".join([summary, *details]), parent=self.root
            )

    def _clear_history(self) -> None:
        """Confirm and clear rename history and its restore state."""
        if getattr(self, "_busy", False):
            if debug_log.is_enabled():
                debug_log.event("gui.app", "action: clear_history ignored while busy")
            return
        self._pending_add_baseline = None
        if debug_log.is_enabled():
            debug_log.event("gui.app", "action: clear_history")
        if not messagebox.askyesno(
            tr("清除历史"),
            tr("确认清空历史记录及撤销数据？此操作无法撤销。"),
            parent=self.root,
        ):
            if debug_log.is_enabled():
                debug_log.event("gui.app", "clear_history: cancelled by user")
            self._status.configure(text=tr("已取消清空历史"))
            return

        try:
            RenameLogger(config_mod.log_dir()).clear_history()
        except OSError as exc:
            if debug_log.is_enabled():
                debug_log.warn("gui.app", f"clear_history failed: {exc}")
            self._status.configure(text=tr("出错: {error}", error=exc))
            messagebox.showerror(tr("清除历史失败"), str(exc), parent=self.root)
            return
        if debug_log.is_enabled():
            debug_log.event("gui.app", "clear_history: done")
        self._status.configure(text=tr("历史记录已清空"))

    def _open_settings(self) -> None:
        if debug_log.is_enabled():
            debug_log.event("gui.app", "action: open_settings")
        SettingsWindow(self.root, on_save=self._apply_settings)

    def _apply_settings(self, cfg: config_mod.Config) -> None:
        if debug_log.is_enabled():
            debug_log.event(
                "gui.app",
                f"apply_settings: language={cfg.language!r} path_type={cfg.path_type!r} "
                f"expand_subdirs={cfg.expand_subdirs} subdirs_depth={cfg.subdirs_depth} "
                f"apply_rules={cfg.apply_rules} skip_confirmation={cfg.skip_confirmation} "
                f"exit_after={cfg.exit_after}",
            )
        self.cfg = cfg
        self.path_type_var.set(cfg.path_type)
        self.subdirs_var.set(cfg.expand_subdirs)
        self.depth_var.set(cfg.subdirs_depth)
        self._refresh()
        self._status.configure(text=tr("设置已保存"))

    def _ui(self, fn) -> None:
        self.root.after(0, fn)


def _parse_gui_args(argv: list[str]) -> tuple[bool, list[str]]:
    debug = False
    unknown: list[str] = []
    for arg in argv:
        if arg == "--debug":
            debug = True
        else:
            unknown.append(arg)
    return debug, unknown


def _report_gui_arg_error(unknown: list[str]) -> None:
    set_language(config_mod.read_language())
    title = tr("参数错误")
    message = tr(
        "无法识别的参数: {args}\n仅支持 --debug 参数。",
        args=" ".join(unknown),
    )
    shown = False
    root: tk.Tk | None = None
    try:
        if getattr(messagebox.showerror, "__module__", "") == "tkinter.messagebox":
            root = tk.Tk()
            root.withdraw()
            messagebox.showerror(title, message, parent=root)
        else:
            messagebox.showerror(title, message)
        shown = True
    except Exception:  # noqa: BLE001 - Tk 无法初始化时回退 stderr
        shown = False
    finally:
        if root is not None:
            try:
                root.destroy()
            except Exception:  # noqa: BLE001
                pass
    if not shown and sys.stderr is not None:
        try:
            print(f"{title}: {message}", file=sys.stderr)
        except (OSError, ValueError):
            pass


def _run_gui_window() -> int:
    import ttkbootstrap as tb

    if debug_log.is_enabled():
        debug_log.event("gui.app", "creating ttkbootstrap Window (theme='flatly')")
    root = tb.Window(themename="flatly", iconphoto=None)
    if debug_log.is_enabled():
        debug_log.event("gui.app", "ttkbootstrap Window created")
    MainWindow(root)
    if debug_log.is_enabled():
        debug_log.event("gui.app", "entering root.mainloop()")
    root.mainloop()
    if debug_log.is_enabled():
        debug_log.event("gui.app", "root.mainloop() exited")
    return 0


def main(argv: list[str] | None = None, *, from_cli: bool = False) -> int:
    """GUI 入口（支持 CLI ``gui`` 子命令和独立 ``onomedit-gui`` 调用）。"""
    if from_cli:
        return _run_gui_window()

    args_list = list(argv) if argv is not None else []
    debug_enabled, unknown = _parse_gui_args(args_list)
    if unknown:
        _report_gui_arg_error(unknown)
        return 2

    if not debug_enabled:
        return _run_gui_window()

    with debug_log.debug_session(
        console_stderr=False,
        file_path=debug_log.default_debug_log_path(),
        binary="onomedit-gui",
        mode="gui",
        args=args_list,
    ) as session:
        try:
            code = _run_gui_window()
            session.exit_code = code
            return code
        except SystemExit as exc:
            session.exit_code = (
                exc.code
                if isinstance(exc.code, int)
                else (0 if exc.code is None else 1)
            )
            if debug_log.is_enabled():
                debug_log.event("gui.app", f"SystemExit code={session.exit_code}")
            raise
        except BaseException as exc:
            session.exit_code = 1
            if debug_log.is_enabled():
                debug_log.warn("gui.app", f"unhandled {type(exc).__name__}: {exc}")
            raise


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
