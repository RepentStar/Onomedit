"""列表窗口：编辑后确认（原文件名 / 新文件名 / 差异 / 距离，勾选执行）。

默认全选；路径相对基准目录显示，执行仍用完整路径；全部成功后自动关闭。"""

from __future__ import annotations

import os
import tkinter as tk
from tkinter import messagebox, ttk

from onomedit.core import config as config_mod
from onomedit.core import debug_log
from onomedit.core.logger import RenameLogger
from onomedit.core.pipeline import (
    DuplicateTargetError,
    PipelineError,
    Renamer,
    diff_text,
    levenshtein,
)
from onomedit.i18n import set_language, tr

_TEMPLATE_STATUS_LABELS = {
    "ready": "就绪",
    "unchanged": "无变化",
    "conflict-resolved": "已处理冲突",
}


def _localize_template_status(status: str) -> str:
    return tr(_TEMPLATE_STATUS_LABELS.get(status, status))


class ListWindow(tk.Toplevel):
    """展示重命名计划，用户勾选后执行。

    承担"编辑后确认"角色：取消勾选的项目不执行。
    """

    def __init__(
        self,
        master,
        pairs: list[tuple[str, str]],
        cfg=None,
        on_done=None,
        on_cancel=None,
        base: str = "",
        *,
        pipeline=None,
        outcome=None,
        dry_run: bool = False,
    ):
        super().__init__(master)
        self.geometry("900x560")
        self.pairs = pairs
        self.cfg = cfg or config_mod.load_config()
        set_language(self.cfg.language)
        self.title(tr("Onomedit - 重命名确认"))
        self.on_done = on_done
        self.on_cancel = on_cancel
        self.base = base  # 显示基准目录（空 = 显示完整路径）
        self.pipeline = pipeline
        self.outcome = outcome
        self.dry_run = dry_run
        self._executed = False  # 是否已执行过（防止执行后关闭再触发取消提示）
        self._build()
        self.transient(master)
        # 强制关闭（点 X）与取消按钮一致：刷新主窗口状态栏
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        # 默认全选
        self.tree.selection_set(self.tree.get_children())
        if debug_log.is_enabled():
            debug_log.event(
                "gui.listview",
                f"ListWindow opened: pairs={len(self.pairs)} "
                f"template={bool(getattr(self.outcome, 'template_plan', None))} "
                f"dry_run={self.dry_run}",
            )

    def _build(self) -> None:
        # Template plans need extra context. Compact columns plus a horizontal
        # scrollbar keep every field reachable without widening the existing window.
        template_plan = getattr(self.outcome, "template_plan", None)
        if template_plan:
            cols = ["old", "template", "requested", "actual", "status"]
            headers = [
                tr("原文件名"),
                tr("编辑后的模板"),
                tr("请求目标"),
                tr("实际目标"),
                tr("状态"),
            ]
        else:
            # 列按配置动态生成：差异/距离关闭时直接不显示该列
            cols = ["old", "new"]
            headers = [tr("原文件名"), tr("新文件名")]
        if self.cfg.preview.diff:
            cols.append("diff")
            headers.append(tr("差异"))
        if self.cfg.preview.distance:
            cols.append("distance")
            headers.append(tr("距离"))

        self.tree = ttk.Treeview(
            self, columns=cols, show="headings", selectmode="extended"
        )
        tree = self.tree
        for col, head in zip(cols, headers):
            tree.heading(col, text=head)
            if col in ("old", "new"):
                width = 130
            elif col == "status":
                width = 120
            else:
                width = 240
            if col in ("diff", "distance"):
                width = 220
            tree.column(col, width=width, anchor="center")

        vsb = ttk.Scrollbar(self, orient="vertical", command=tree.yview)
        hsb = ttk.Scrollbar(self, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="left", fill="y")
        hsb.pack(side="bottom", fill="x")

        if template_plan:
            requested_targets = template_plan.requested_targets
            for i, (old, _actual) in enumerate(self.pairs):
                requested = requested_targets[i]
                actual = template_plan.actual_targets[i]
                values = [
                    self._display(old),
                    template_plan.editable_lines[i],
                    self._display(requested) if requested != actual else "",
                    self._display(actual),
                    _localize_template_status(template_plan.statuses[i]),
                ]
                if self.cfg.preview.diff:
                    values.append(diff_text(self._display(old), self._display(actual)))
                if self.cfg.preview.distance:
                    values.append(
                        levenshtein(self._display(old), self._display(actual))
                    )
                tree.insert("", "end", iid=str(i), values=values)
        else:
            for i, (old, new) in enumerate(self.pairs):
                d_old, d_new = self._display(old), self._display(new)
                values = [d_old, d_new]
                if self.cfg.preview.diff:
                    values.append(diff_text(d_old, d_new))
                if self.cfg.preview.distance:
                    values.append(levenshtein(d_old, d_new))
                tree.insert("", "end", iid=str(i), values=values)

        btns = ttk.Frame(self)
        btns.pack(side="bottom", fill="x", pady=6)
        ttk.Button(btns, text=tr("全选"), command=lambda: self._select_all(True)).pack(
            side="left", padx=4
        )
        ttk.Button(
            btns, text=tr("全不选"), command=lambda: self._select_all(False)
        ).pack(side="left", padx=4)
        self.execute_button = ttk.Button(
            btns,
            text=tr("执行重命名"),
            command=self._execute,
            state="disabled" if self.dry_run else "normal",
        )
        self.execute_button.pack(
            side="right", padx=4
        )
        ttk.Button(btns, text=tr("取消"), command=self._on_close).pack(
            side="right", padx=4
        )

        self._status = ttk.Label(
            self, text=tr("共 {count} 项（已全选）", count=len(self.pairs))
        )
        self._status.pack(side="bottom", fill="x", padx=8)

        # 双击行切换选中（勾选语义）
        tree.bind("<Double-1>", lambda e: self._toggle(e))

    def _display(self, path: str) -> str:
        """相对基准目录显示；不在基准下或跨盘时原样显示。"""
        if not self.base:
            return path
        try:
            rel = os.path.relpath(path, self.base)
        except ValueError:
            return path
        if rel.startswith(".."):
            return path
        return rel

    def _on_close(self) -> None:
        """取消 / 强制关闭（点 X）：通知主窗口刷新状态栏后销毁。

        已执行过重命名时不再触发取消提示（结果提示已由 on_done 更新）。
        """
        if debug_log.is_enabled():
            debug_log.event(
                "gui.listview",
                f"action: close/cancel executed={self._executed}",
            )
        if self.on_cancel and not self._executed:
            self.on_cancel()
        self.destroy()

    # 勾选逻辑：Treeview 无勾选控件，以选中态表示勾选
    def _selected(self) -> list[int]:
        return [int(iid) for iid in self.tree.selection()]

    def _toggle(self, event) -> None:
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        if iid in self.tree.selection():
            self.tree.selection_remove(iid)
        else:
            self.tree.selection_add(iid)

    def _select_all(self, flag: bool) -> None:
        if flag:
            self.tree.selection_set(self.tree.get_children())
        else:
            self.tree.selection_remove(*self.tree.get_children())

    def _execute(self) -> None:
        if getattr(self, "dry_run", False):
            if debug_log.is_enabled():
                debug_log.event("gui.listview", "action: execute ignored in dry_run")
            self._status.configure(
                text=tr("预览共 {count} 项（未执行）", count=len(self.pairs))
            )
            return
        indexes = self._selected()
        if not indexes:
            if debug_log.is_enabled():
                debug_log.event("gui.listview", "action: execute ignored (selected=0)")
            self._status.configure(text=tr("未勾选任何项目"))
            return
        pipeline = getattr(self, "pipeline", None)
        outcome = getattr(self, "outcome", None)
        if debug_log.is_enabled():
            debug_log.event(
                "gui.listview",
                f"action: confirm execute selected={len(indexes)} total={len(self.pairs)} "
                f"template={pipeline is not None and outcome is not None}",
            )
        if pipeline is not None and outcome is not None:
            try:
                result = pipeline.execute_plan(
                    outcome, confirmed=True, selected_indexes=indexes
                )
            except (DuplicateTargetError, PipelineError, OSError, ValueError) as e:
                if debug_log.is_enabled():
                    debug_log.warn(
                        "gui.listview",
                        f"template execute failed ({type(e).__name__}): {e}",
                    )
                self._status.configure(text=getattr(e, "summary", str(e)))
                messagebox.showerror(tr("操作已中止"), str(e), parent=self)
                return
            self._finish_execution(result)
            return
        pairs = [self.pairs[i] for i in indexes]
        log = RenameLogger(config_mod.log_dir())
        try:
            log.begin_session()
            result = Renamer(log=log).run(pairs)
        except DuplicateTargetError as e:
            if debug_log.is_enabled():
                debug_log.warn("gui.listview", f"execute duplicate targets: {e}")
            # 勾选的项目中出现目标重名 → 警告并中止，不执行
            self._status.configure(text=e.summary)
            messagebox.showwarning(tr("目标重名，已中止"), str(e), parent=self)
            return
        except (OSError, ValueError) as e:
            if debug_log.is_enabled():
                debug_log.warn("gui.listview", f"execute log init failed: {e}")
            summary = (
                tr("无法初始化恢复日志: {error}", error=e) + "\n" + tr("操作已中止")
            )
            self._status.configure(text=summary)
            messagebox.showerror(tr("操作已中止"), summary, parent=self)
            return
        self._finish_execution(result)

    def _finish_execution(self, result) -> None:
        self._executed = True
        if debug_log.is_enabled():
            debug_log.event(
                "gui.listview",
                f"execute done: success={len(result.success)} failed={len(result.failed)} "
                f"skipped={len(result.skipped)} log_errors={len(result.log_errors)}",
            )
        text = tr(
            "完成: 成功 {success} / 失败 {failed} / 无变化 {skipped}",
            success=len(result.success),
            failed=len(result.failed),
            skipped=len(result.skipped),
        )
        if result.log_errors:
            text += tr("；恢复日志不完整: {count} 项", count=len(result.log_errors))
        self._status.configure(text=text)
        if self.on_done:
            self.on_done(result)
        if not result.failed and not result.log_errors:
            self.after(800, self.destroy)
