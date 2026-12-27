"""设置窗口：编辑并保存配置。"""

from __future__ import annotations

import copy
import tkinter as tk
from collections.abc import Callable
from tkinter import messagebox, ttk

from onomedit.core import collection, debug_log
from onomedit.core import config as config_mod
from onomedit.core.pathitem import PATH_TYPES
from onomedit.i18n import LANGUAGE_NAMES, SUPPORTED_LANGUAGES, set_language, tr


_NUMERIC_FIELDS = {
    "editor_timeout": (float, "等待超时必须是数字"),
    "subdirs_depth": (int, "展开层级必须是整数"),
}


class SettingsWindow(tk.Toplevel):
    """配置编辑对话框（保存后写回配置文件）。"""

    def __init__(
        self,
        master=None,
        cfg: config_mod.Config | None = None,
        *,
        on_save: Callable[[config_mod.Config], None] | None = None,
    ):
        super().__init__(master)
        self.cfg = cfg or config_mod.load_config()
        self._on_save = on_save
        set_language(self.cfg.language)
        self.title(tr("Onomedit 设置"))
        # 设置项会随功能增加而变长。允许调整窗口，并由滚动区域保证在小屏幕
        # 或高 DPI 环境下底部按钮始终可达。
        self.resizable(True, True)
        self._vars: dict[str, tk.Variable] = {}
        self._checks: dict[str, ttk.Checkbutton] = {}
        self._build()
        self.transient(master)
        self.grab_set()
        if debug_log.is_enabled():
            debug_log.event("gui.settings", "SettingsWindow opened")

    def _build(self) -> None:
        pad = {"padx": 8, "pady": 4}
        viewport = ttk.Frame(self, padding=(10, 10, 10, 0))

        style = ttk.Style(self)
        self._canvas = tk.Canvas(
            viewport,
            borderwidth=0,
            highlightthickness=0,
            background=style.lookup("TFrame", "background"),
        )
        scrollbar = ttk.Scrollbar(
            viewport, orient="vertical", command=self._canvas.yview
        )
        self._canvas.configure(yscrollcommand=scrollbar.set)
        self._canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        body = ttk.Frame(self._canvas)
        self._body_window = self._canvas.create_window((0, 0), window=body, anchor="nw")
        body.bind("<Configure>", self._update_scroll_region)
        self._canvas.bind("<Configure>", self._resize_scroll_body)

        # 绑定在当前顶层窗口上，因此鼠标位于输入框、复选框等子控件时也能
        # 滚动；窗口销毁后绑定会一并清理，不会影响主窗口。
        self.bind("<MouseWheel>", self._on_mousewheel)
        self.bind("<Button-4>", self._on_mousewheel)
        self.bind("<Button-5>", self._on_mousewheel)

        locale_row = ttk.LabelFrame(body, text=tr("界面"), padding=8)
        locale_row.pack(fill="x", **pad)
        ttk.Label(locale_row, text=tr("语言（重启后生效）")).grid(
            row=0, column=0, sticky="w", pady=2
        )
        language_values = [
            f"{LANGUAGE_NAMES[tag]} ({tag})" for tag in SUPPORTED_LANGUAGES
        ]
        language_var = tk.StringVar(
            value=f"{LANGUAGE_NAMES[self.cfg.language]} ({self.cfg.language})"
        )
        ttk.Combobox(
            locale_row,
            textvariable=language_var,
            values=language_values,
            state="readonly",
            width=20,
        ).grid(row=0, column=1, sticky="w", pady=2)
        self._vars["language"] = language_var

        row = ttk.LabelFrame(body, text=tr("编辑器"), padding=8)
        row.pack(fill="x", **pad)
        self._entry("editor", tr("主编辑器命令"), row)
        self._entry("editor_alt", tr("备用编辑器命令"), row)
        self._entry("editor_timeout", tr("等待超时（秒）"), row)
        self._check("multi_tab", tr("多标签编辑器（直接轮询等待保存）"), row)

        row2 = ttk.LabelFrame(body, text=tr("重命名"), padding=8)
        row2.pack(fill="x", **pad)
        ttk.Label(row2, text=tr("路径类型:")).grid(row=0, column=0, sticky="w", pady=2)
        path_var = tk.StringVar(value=self.cfg.path_type)
        ttk.Combobox(
            row2,
            textvariable=path_var,
            values=list(PATH_TYPES),
            state="readonly",
            width=20,
        ).grid(row=0, column=1, sticky="w", pady=2)
        self._vars["path_type"] = path_var
        ttk.Label(row2, text=tr("排序依据:")).grid(row=1, column=0, sticky="w", pady=2)
        sort_var = tk.StringVar(value=self.cfg.sort_by)
        ttk.Combobox(
            row2,
            textvariable=sort_var,
            values=list(collection.SORT_BY_CHOICES),
            state="readonly",
            width=20,
        ).grid(row=1, column=1, sticky="w", pady=2)
        self._vars["sort_by"] = sort_var
        self._check("sort_reverse", tr("反转顺序（配合排序依据：降序/倒序）"), row2)
        self._check("expand_subdirs", tr("展开子文件夹"), row2)
        self._entry("subdirs_depth", tr("展开层级（1 = 直接子项）"), row2)

        row3 = ttk.LabelFrame(body, text=tr("行为"), padding=8)
        row3.pack(fill="x", **pad)
        self._check("open_editor", tr("打开编辑器"), row3)
        self._check(
            "apply_rules",
            tr("应用规则（模板与自动规则）"),
            row3,
            command=self._sync_rule_controls,
        )
        self._check("enable_auto_rules", tr("自动替换规则"), row3)
        self._check(
            "skip_confirmation", tr("跳过重命名确认（编辑保存后直接执行）"), row3
        )
        self._check("exit_after", tr("完成后退出"), row3)

        row4 = ttk.LabelFrame(body, text=tr("排除"), padding=8)
        row4.pack(fill="x", **pad)
        for key, label in (
            ("files", "文件"),
            ("dirs", "目录"),
            ("symlinks", "符号链接"),
            ("readonly", "只读"),
            ("hidden", "隐藏"),
            ("system", "系统"),
        ):
            self._check(f"exclude.{key}", tr("排除{label}", label=tr(label)), row4)

        row5 = ttk.LabelFrame(body, text=tr("预览与安全"), padding=8)
        row5.pack(fill="x", **pad)
        self._check("preview.diff", tr("显示差异"), row5)
        self._check("preview.distance", tr("显示距离"), row5)
        self._check("safety.sanitize", tr("安全命名（非法字符/保留名/序号）"), row5)

        # 先分配操作栏的空间，滚动区占用剩余高度。
        btns = ttk.Frame(self, padding=(10, 8, 10, 10))
        btns.pack(side="bottom", fill="x")
        ttk.Button(btns, text=tr("保存"), command=self._save).pack(side="right", padx=4)
        ttk.Button(btns, text=tr("重置默认"), command=self._reset).pack(
            side="right", padx=4
        )
        ttk.Button(btns, text=tr("取消"), command=self.destroy).pack(
            side="right", padx=4
        )
        viewport.pack(fill="both", expand=True)

        self._sync_rule_controls()
        self._fit_to_screen(body, btns, scrollbar)

    def _fit_to_screen(
        self, body: ttk.Frame, btns: ttk.Frame, scrollbar: ttk.Scrollbar
    ) -> None:
        """按内容设置初始大小，但为桌面边缘和窗口装饰预留空间。"""
        self.update_idletasks()
        max_width = max(360, self.winfo_screenwidth() - 80)
        max_height = max(320, self.winfo_screenheight() - 120)
        viewport_height = max(220, max_height - btns.winfo_reqheight() - 20)
        canvas_width = min(
            body.winfo_reqwidth(), max_width - scrollbar.winfo_reqwidth() - 20
        )
        canvas_height = min(body.winfo_reqheight(), viewport_height)
        self._canvas.configure(width=canvas_width, height=canvas_height)
        self.minsize(btns.winfo_reqwidth(), btns.winfo_reqheight())
        self.maxsize(max_width, max_height)

    def _update_scroll_region(self, _event=None) -> None:
        self._canvas.configure(scrollregion=self._canvas.bbox("all"))

    def _resize_scroll_body(self, event) -> None:
        # 内容区始终与可视区等宽，避免窗口放大后各分组只占左侧一小块。
        self._canvas.itemconfigure(self._body_window, width=event.width)

    def _on_mousewheel(self, event) -> str:
        if getattr(event, "num", None) == 4:
            units = -1
        elif getattr(event, "num", None) == 5:
            units = 1
        else:
            delta = getattr(event, "delta", 0)
            if not delta:
                return "break"
            units = (
                -max(1, abs(delta) // 120) if delta > 0 else max(1, abs(delta) // 120)
            )
        self._canvas.yview_scroll(units, "units")
        return "break"

    def _entry(self, key: str, label: str, parent: ttk.Frame) -> None:
        row = len(parent.grid_slaves()) // 2
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", pady=2)
        var = tk.StringVar(value=str(getattr(self.cfg, key)))
        ttk.Entry(parent, textvariable=var, width=40).grid(
            row=row, column=1, sticky="we", pady=2
        )
        self._vars[key] = var

    def _check(
        self,
        dotted: str,
        label: str,
        parent: ttk.Frame,
        *,
        command: Callable[[], None] | None = None,
    ) -> None:
        obj = self.cfg
        parts = dotted.split(".")
        for p in parts[:-1]:
            obj = getattr(obj, p)
        var = tk.BooleanVar(value=bool(getattr(obj, parts[-1])))
        kwargs: dict[str, object] = {"text": label, "variable": var}
        if command is not None:
            kwargs["command"] = command
        widget = ttk.Checkbutton(parent, **kwargs)
        widget.grid(
            row=len(parent.grid_slaves()), column=0, columnspan=2, sticky="w", pady=1
        )
        self._vars[dotted] = var
        self._checks[dotted] = widget

    def _sync_rule_controls(self) -> None:
        checks = getattr(self, "_checks", None)
        if not checks:
            return
        auto_rules_check = checks.get("enable_auto_rules")
        apply_rules_var = self._vars.get("apply_rules")
        if auto_rules_check is not None and apply_rules_var is not None:
            auto_rules_check.configure(
                state="normal" if apply_rules_var.get() else "disabled"
            )

    def _save(self) -> None:
        cfg = copy.deepcopy(self.cfg)
        for dotted, var in self._vars.items():
            obj = cfg
            parts = dotted.split(".")
            for p in parts[:-1]:
                obj = getattr(obj, p)
            raw = var.get()
            if dotted == "language":
                raw = str(raw).rsplit("(", 1)[-1].rstrip(")")
            elif dotted in _NUMERIC_FIELDS:
                parse, message = _NUMERIC_FIELDS[dotted]
                try:
                    raw = parse(raw)
                except ValueError:
                    messagebox.showerror(tr("配置无效"), tr(message), parent=self)
                    return
            setattr(obj, parts[-1], raw)
        try:
            config_mod.validate_config(cfg)
        except ValueError as e:
            if debug_log.is_enabled():
                debug_log.warn("gui.settings", f"settings validation failed: {e}")
            messagebox.showerror(
                tr("配置无效"), tr("错误: {error}", error=e), parent=self
            )
            return
        try:
            config_mod.save_config(cfg)
        except OSError as e:
            if debug_log.is_enabled():
                debug_log.warn("gui.settings", f"settings save failed: {e}")
            messagebox.showerror(tr("保存设置失败"), str(e), parent=self)
            return
        if debug_log.is_enabled():
            debug_log.event(
                "gui.settings",
                f"settings saved: language={cfg.language!r} path_type={cfg.path_type!r} "
                f"sort_by={cfg.sort_by!r} expand_subdirs={cfg.expand_subdirs} "
                f"subdirs_depth={cfg.subdirs_depth} apply_rules={cfg.apply_rules} "
                f"skip_confirmation={cfg.skip_confirmation} exit_after={cfg.exit_after}",
            )
        self.cfg = cfg
        self.destroy()
        if self._on_save is not None:
            self._on_save(cfg)

    def _reset(self) -> None:
        if debug_log.is_enabled():
            debug_log.event("gui.settings", "action: reset defaults in settings dialog")
        self.cfg = config_mod.default_config()
        config_mod.ensure_default_editor(self.cfg)
        for dotted, var in self._vars.items():
            group, _, key = dotted.rpartition(".")
            obj = getattr(self.cfg, group) if group else self.cfg
            value = getattr(obj, key)
            if dotted == "language":
                value = f"{LANGUAGE_NAMES[value]} ({value})"
            var.set(value)
        self._sync_rule_controls()
