"""CLI：子命令分发（先于位置参数解析）+ 各子命令实现。

子命令：config / rename / restore / history / gui / version / help / completion。"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
from collections import Counter

from onomedit import __version__
from onomedit.core import collection, completion, debug_log, editor, tempfile_mgr
from onomedit.core import config as config_mod
from onomedit.core.logger import SEPARATOR, RenameLogger
from onomedit.core.pipeline import PipelineError, RenamePipeline, restore
from onomedit.core.restore_report import restore_report
from onomedit.i18n import choose, get_language, set_language, tr


def _ensure_utf8() -> None:
    """Windows 控制台中文输出依赖 UTF-8（历史教训：GBK 解码中文会崩溃）。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - 尽力而为
            pass


class _LocalizedHelpFormatter(argparse.HelpFormatter):
    def start_section(self, heading: str) -> None:
        headings = {
            "positional arguments": "位置参数",
            "options": "选项",
            "optional arguments": "选项",
            "required arguments": "必需参数",
        }
        super().start_section(tr(headings.get(heading, heading)))

    def _format_usage(self, usage, actions, groups, prefix):
        result = super()._format_usage(usage, actions, groups, prefix)
        if get_language() != "en-US":
            result = re.sub(r"^usage:", tr("用法:"), result)
        return result


class _LocalizedRawDescriptionHelpFormatter(
    _LocalizedHelpFormatter, argparse.RawDescriptionHelpFormatter
):
    pass


class _LocalizedArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("formatter_class", _LocalizedHelpFormatter)
        super().__init__(*args, **kwargs)

    def error(self, message: str) -> None:
        if get_language() != "en-US":
            message = _localize_argparse_message(message)
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: {tr('错误:')} {message}\n")


def _localize_argparse_message(message: str) -> str:
    subcommand_error = "argument <子命令>: invalid choice:"
    if message.startswith(subcommand_error):
        detail = message[len(subcommand_error) :]
        return f"{tr('未知子命令')}:{_localize_choice_suffix(detail)}"

    argument_error = re.match(r"^argument ([^:]+): (.*)$", message)
    if argument_error:
        argument, detail = argument_error.groups()
        detail_labels = (
            ("invalid choice:", "无效选项"),
            ("invalid int value:", "无效整数值"),
            ("invalid float value:", "无效数值"),
            ("expected at least one argument", "至少需要一个参数"),
            ("expected one argument", "需要一个参数"),
        )
        for source, target in detail_labels:
            if detail.startswith(source):
                separator = ":" if source.endswith(":") else ""
                detail = tr(target) + separator + detail[len(source) :]
                if source == "invalid choice:":
                    detail = _localize_choice_suffix(detail)
                break
        if detail.startswith("ambiguous option:") and " could match " in detail:
            detail = detail.replace(" could match ", f" {tr('可能匹配')} ", 1)
        return f"{tr('参数')} {argument}: {detail}"

    if message.startswith("the following arguments are required: "):
        return message.replace(
            "the following arguments are required: ",
            tr("缺少必填参数") + ": ",
            1,
        )
    if message.startswith("unrecognized arguments"):
        return message.replace("unrecognized arguments", tr("无法识别的参数"), 1)
    if message.startswith("ambiguous option:"):
        return message.replace("ambiguous option", tr("选项不明确"), 1)
    return message


def _localize_choice_suffix(detail: str) -> str:
    choice_list = detail.rfind(" (choose from ")
    if choice_list < 0:
        return detail
    choices = detail[choice_list + len(" (choose from ") :]
    if choices.endswith(")"):
        choices = choices[:-1]
    return detail[:choice_list] + f"（{tr('可选')}: {choices}）"


def _add_debug_argument(
    parser: argparse.ArgumentParser, *, is_root: bool = False
) -> None:
    parser.add_argument(
        "--debug",
        action="store_true",
        default=False if is_root else argparse.SUPPRESS,
        help=tr("启用调试日志（CLI 输出到 stderr，并追加写入配置目录 debug.log）"),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = _LocalizedArgumentParser(
        prog="onomedit",
        description=tr("结合外部编辑器进行批量文件重命名的工具"),
        epilog=choose(
            "示例:\n"
            "  onomedit help                     查看本帮助\n"
            "  onomedit help rename              查看 rename 子命令帮助\n"
            "  onomedit config set-editor notepad  配置编辑器后即可开始\n"
            "  onomedit rename *.jpg --dry-run   预览（差异/距离），不执行\n"
            "  onomedit restore                  恢复上一次重命名",
            "Examples:\n"
            "  onomedit help                     Show this help\n"
            "  onomedit help rename              Show help for rename\n"
            "  onomedit config set-editor notepad  Configure an editor\n"
            "  onomedit rename *.jpg --dry-run   Preview without applying\n"
            "  onomedit restore                  Restore the latest rename",
        ),
        formatter_class=_LocalizedRawDescriptionHelpFormatter,
        add_help=False,
    )
    _add_debug_argument(parser, is_root=True)
    sub = parser.add_subparsers(dest="command", metavar=tr("<子命令>"))
    sub.required = True
    _register_help_parser(sub)
    _register_config_parsers(sub)
    _register_rename_parser(sub)
    _register_restore_history_parsers(sub)
    _register_utility_parsers(sub)
    return parser


def _register_help_parser(sub) -> None:
    p_help = sub.add_parser(
        "help", help=tr("显示帮助信息（可指定子命令）"), add_help=False
    )
    _add_debug_argument(p_help)
    p_help.add_argument("topic", nargs="?", help=tr("子命令名（如 rename / restore）"))
    p_help.set_defaults(handler=_cmd_help)


def _register_config_parsers(sub) -> None:
    # config（默认查看；子操作：set / set-editor / reset）
    p_config = sub.add_parser(
        "config",
        help=tr("查看/设置配置"),
        description=tr("查看配置、按 KEY 设置任意项、设置编辑器、重置默认。"),
        epilog=choose(
            "示例:\n  onomedit config\n  onomedit config set path_type name\n  onomedit config set exclude.hidden false\n  onomedit config set-editor notepad\n  onomedit config reset",
            "Examples:\n  onomedit config\n  onomedit config set path_type name\n  onomedit config set exclude.hidden false\n  onomedit config set-editor notepad\n  onomedit config reset",
        ),
        formatter_class=_LocalizedRawDescriptionHelpFormatter,
        add_help=False,
    )
    _add_debug_argument(p_config)
    p_config.set_defaults(handler=_cmd_config)
    cfg_sub = p_config.add_subparsers(dest="config_command", metavar=tr("<操作>"))

    p_set = cfg_sub.add_parser(
        "set",
        help=tr("按 KEY 设置配置项（config set KEY VALUE）"),
        description=tr(
            "按 KEY 设置配置项，支持点路径（如 exclude.hidden），值按类型推断。"
        ),
        epilog=choose(
            '示例:\n  onomedit config set editor_timeout 60\n  onomedit config set exclude.hidden false\n  onomedit config set auto_rules \'[{"scope":"stem","kind":"replace","find":"a","replace":"b"}]\'',
            'Examples:\n  onomedit config set editor_timeout 60\n  onomedit config set exclude.hidden false\n  onomedit config set auto_rules \'[{"scope":"stem","kind":"replace","find":"a","replace":"b"}]\'',
        ),
        formatter_class=_LocalizedRawDescriptionHelpFormatter,
        add_help=False,
    )
    _add_debug_argument(p_set)
    p_set.add_argument("key", help=tr("配置键，支持点路径（如 exclude.hidden）"))
    p_set.add_argument(
        "value", help=tr("值（按类型推断：true/false、数字、文本、JSON）")
    )
    p_set.set_defaults(handler=_cmd_config_set)

    p_set_editor = cfg_sub.add_parser(
        "set-editor",
        help=tr("设置编辑器命令"),
        description=tr(
            "设置外部编辑器命令（可含参数）。多标签编辑器（如 VSCode）可再配合 config set multi_tab true。"
        ),
        epilog=choose(
            '示例:\n  onomedit config set-editor notepad\n  onomedit config set-editor code -w\n  onomedit config set-editor "C:\\Program Files\\Notepad++\\notepad++.exe"',
            'Examples:\n  onomedit config set-editor notepad\n  onomedit config set-editor code -w\n  onomedit config set-editor "C:\\Program Files\\Notepad++\\notepad++.exe"',
        ),
        formatter_class=_LocalizedRawDescriptionHelpFormatter,
        add_help=False,
    )
    p_set_editor.add_argument("command", nargs="+", help=tr("编辑器命令（可含参数）"))
    p_set_editor.set_defaults(handler=_cmd_set_editor)

    p_reset = cfg_sub.add_parser(
        "reset",
        help=tr("重置默认配置"),
        description=tr("把配置恢复为默认值。"),
        epilog=choose(
            "示例:\n  onomedit config reset", "Examples:\n  onomedit config reset"
        ),
        formatter_class=_LocalizedRawDescriptionHelpFormatter,
        add_help=False,
    )
    _add_debug_argument(p_reset)
    p_reset.set_defaults(handler=_cmd_config_reset)


def _register_rename_parser(sub) -> None:
    p_rename = sub.add_parser(
        "rename",
        help=tr("编辑器模式批量重命名"),
        description=choose(
            "把文件名列表写入临时文件并拉起编辑器；用户修改保存后读回并批量重命名。\n"
            "通配符 * 匹配单个路径段内的名称，独立的 ** 匹配零层或任意多层目录。\n"
            "省略路径时从剪贴板或 stdin 管道读取。",
            "Write names to an edit file, open it in your editor, then apply the saved names.\n"
            "In globs, * matches within one path segment and a standalone ** matches zero or more directory levels.\n"
            "Input defaults to the clipboard or piped stdin.",
        ),
        epilog=choose(
            "示例:\n"
            "  onomedit rename a.txt b.txt\n"
            "  onomedit rename *.jpg --dry-run\n"
            "  onomedit rename --path-type full --absolute --dry-run *.jpg\n"
            '  onomedit rename "照片/**/*.jpg" --dry-run  递归匹配各层目录\n'
            "  onomedit rename --no-editor --path-type name  仅应用规则不拉起编辑器\n"
            "  onomedit rename *.txt --exclude h d --dry-run  临时排除隐藏文件与目录\n"
            "  dir /b *.jpg | onomedit rename  从管道读入路径（编辑模式下重命名）",
            "Examples:\n"
            "  onomedit rename a.txt b.txt\n"
            "  onomedit rename *.jpg --dry-run\n"
            "  onomedit rename --path-type full --absolute --dry-run *.jpg\n"
            '  onomedit rename "photos/**/*.jpg" --dry-run  Search all directory levels\n'
            "  onomedit rename --no-editor --path-type name  Apply rules without an editor\n"
            "  onomedit rename *.txt --exclude h d --dry-run  Exclude hidden files and folders\n"
            "  dir /b *.jpg | onomedit rename  Read paths from stdin",
        ),
        formatter_class=_LocalizedRawDescriptionHelpFormatter,
        add_help=False,
    )
    p_rename.add_argument(
        "--help", action="help", help=choose("显示 rename 帮助", "Show rename help")
    )
    _add_debug_argument(p_rename)
    p_rename.add_argument(
        "paths",
        nargs="*",
        help=tr("文件/目录路径（可含通配符）；缺省读剪贴板或 stdin 管道"),
    )
    p_rename.add_argument(
        "--dry-run", action="store_true", help=tr("仅预览（差异/距离），不执行")
    )
    p_rename.add_argument(
        "--no-editor", action="store_true", help=tr("跳过编辑器（直接应用规则）")
    )
    p_rename.add_argument(
        "--no-gitignore",
        action="store_true",
        help=choose(
            "本次不按 Git 忽略规则过滤路径",
            "Disable Git ignore filtering for this run",
        ),
    )
    p_rename.add_argument(
        "--path-type", choices=config_mod.PATH_TYPES, help=tr("覆盖路径类型")
    )
    p_rename.add_argument(
        "--absolute",
        action="store_true",
        help=tr("本次使用绝对路径编辑（仅适用于 full）"),
    )
    p_rename.add_argument(
        "--multi-tab", action="store_true", help=tr("多标签编辑器：直接轮询等保存")
    )
    p_rename.add_argument(
        "--timeout", type=float, help=tr("编辑器等待超时（秒），超时中止")
    )
    p_rename.add_argument(
        "--sort-by",
        choices=collection.SORT_BY_CHOICES,
        metavar="KEY",
        help=choose(
            "临时重命名顺序："
            "default 原顺序、name 名称、path 路径、mtime 修改时间、ctime 创建时间、size 大小",
            "Temporary rename order: default (input order), name, path, mtime (modification time), ctime (creation time), size",
        ),
    )
    p_rename.add_argument(
        "--reverse",
        action="store_true",
        help=choose(
            "临时反转重命名顺序：与 --sort-by 组合时按排序键降序，否则反转原顺序",
            "Reverse the input order, or sort descending when used with --sort-by",
        ),
    )
    p_rename.add_argument(
        "-r",
        "--recursive",
        action="store_true",
        help=choose(
            "在通配符模式的最后一个路径段前插入 **（已有独立 ** 时沿用原模式）",
            "Insert ** before the final segment of globs without a standalone **",
        ),
    )
    p_rename.add_argument(
        "--depth",
        type=int,
        metavar="N",
        help=choose(
            "覆盖配置并开启匹配后的目录展开。内建默认值 0 保留目录本身，"
            "N 用第 1 到第 N 层的子项替换目录",
            "Override the configured depth and expand matched directories. "
            "The built-in default of 0 keeps the directory itself. "
            "Depth N replaces it with entries at levels 1 through N",
        ),
    )
    p_rename.add_argument(
        "--exclude",
        nargs="+",
        action="append",
        choices=config_mod.EXCLUDE_TAGS,
        metavar="TYPE",
        help=choose(
            "临时排除路径类型（可多次/多值）：f/file 文件、d/dir 目录、l/link 符号链接、"
            "r/readonly 只读、h/hidden 隐藏、s/system 系统；在现有配置 exclude.* 基础上追加",
            "Temporarily exclude types (repeatable): f/file, d/dir, l/link, r/readonly, h/hidden, s/system; add to existing exclude.* settings",
        ),
    )
    p_rename.set_defaults(handler=_cmd_rename)


def _register_restore_history_parsers(sub) -> None:
    p_restore = sub.add_parser(
        "restore",
        help=tr("恢复重命名"),
        description=choose(
            "按会话逐级恢复：默认恢复当前会话；--all 恢复全部剩余会话；--partial 筛选当前会话。\n"
            "无参数和 --all 在执行前显示条数并请求 [y/N] 确认；--yes 跳过确认。",
            "Restore one session at a time. Use --all for all remaining sessions or --partial to filter the current session.\n"
            "Default and --all modes show the entry count and ask for [y/N] confirmation; --yes skips confirmation.",
        ),
        epilog=choose(
            "示例:\n  onomedit restore\n  onomedit restore --all\n  onomedit restore --partial\n  onomedit restore --all --yes",
            "Examples:\n  onomedit restore\n  onomedit restore --all\n  onomedit restore --partial\n  onomedit restore --all --yes",
        ),
        formatter_class=_LocalizedRawDescriptionHelpFormatter,
        add_help=False,
    )
    p_restore.add_argument(
        "--all", action="store_true", help=tr("恢复全部剩余撤销记录")
    )
    p_restore.add_argument(
        "--partial", action="store_true", help=tr("恢复部分（编辑器筛选日志行）")
    )
    p_restore.add_argument("--yes", action="store_true", help=tr("跳过恢复确认"))
    _add_debug_argument(p_restore)
    p_restore.set_defaults(handler=_cmd_restore)

    p_history = sub.add_parser(
        "history",
        help=tr("查看重命名日志（最近一次）"),
        description=choose(
            "显示重命名记录（旧路径<-->新路径）；--all 显示全部历史；clear 清空历史。",
            "Show rename records (old path <--> new path); --all shows all history; clear removes history.",
        ),
        epilog=choose(
            "示例:\n  onomedit history\n  onomedit history --all\n  onomedit history clear\n  onomedit history clear --yes",
            "Examples:\n  onomedit history\n  onomedit history --all\n  onomedit history clear\n  onomedit history clear --yes",
        ),
        formatter_class=_LocalizedRawDescriptionHelpFormatter,
        add_help=False,
    )
    p_history.add_argument("--all", action="store_true", help=tr("查看全部历史"))
    _add_debug_argument(p_history)
    p_history.set_defaults(handler=_cmd_history)
    history_sub = p_history.add_subparsers(dest="history_action", metavar=tr("<操作>"))
    p_clear = history_sub.add_parser(
        "clear",
        help=tr("清空历史"),
        description=choose("清空重命名历史。", "Clear rename history."),
        add_help=False,
    )
    p_clear.add_argument("--yes", action="store_true", help=tr("跳过清空确认"))
    _add_debug_argument(p_clear)
    p_clear.set_defaults(handler=_cmd_history_clear)


def _register_utility_parsers(sub) -> None:
    p_gui = sub.add_parser(
        "gui",
        help=tr("启动图形界面"),
        description=tr("启动图形界面（依赖 ttkbootstrap；未安装时给出提示）。"),
        epilog=choose("示例:\n  onomedit gui", "Examples:\n  onomedit gui"),
        formatter_class=_LocalizedRawDescriptionHelpFormatter,
        add_help=False,
    )
    _add_debug_argument(p_gui)
    p_gui.set_defaults(handler=_cmd_gui)

    p_version = sub.add_parser(
        "version",
        help=tr("版本信息"),
        description=tr("显示版本号。"),
        epilog=choose("示例:\n  onomedit version", "Examples:\n  onomedit version"),
        formatter_class=_LocalizedRawDescriptionHelpFormatter,
        add_help=False,
    )
    _add_debug_argument(p_version)
    p_version.set_defaults(handler=_cmd_version)

    p_comp = sub.add_parser(
        "completion",
        help=tr("生成 shell 补全脚本（pipe 到文件后配置）"),
        description=choose(
            "输出指定 shell 的补全脚本到 stdout；把 stdout 重定向到文件后配置到 shell。\n"
            f"支持: {', '.join(completion.supported_shells())}。",
            "Write a completion script to stdout and redirect it to your shell's completion directory.\n"
            f"Supported shells: {', '.join(completion.supported_shells())}.",
        ),
        epilog=completion.completion_usage(),
        formatter_class=_LocalizedRawDescriptionHelpFormatter,
        add_help=False,
    )
    _add_debug_argument(p_comp)
    p_comp.add_argument(
        "shell",
        choices=completion.supported_shells(),
        help=tr("目标 shell（bash / zsh / pwsh / fish / psc）"),
    )
    p_comp.set_defaults(handler=_cmd_completion)


def _cmd_help(args) -> int:
    """显示帮助；可指定子命令（``onomedit help rename``）。"""
    if debug_log.is_enabled():
        debug_log.event("cli", f"help: topic={args.topic!r}")
    parser = build_parser()
    if args.topic:
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                sub = action.choices.get(args.topic)
                if sub is None:
                    if debug_log.is_enabled():
                        debug_log.warn("cli", f"help: unknown topic={args.topic!r}")
                    print(
                        tr(
                            "未知子命令: {topic}（可执行 onomedit help 查看全部）",
                            topic=args.topic,
                        ),
                        file=sys.stderr,
                    )
                    return 2
                sub.print_help()
                return 0
    parser.print_help()
    return 0


def _cmd_config(args) -> int:
    cfg = config_mod.load_config()
    if debug_log.is_enabled():
        debug_log.event("cli", f"config view: path={config_mod.config_path()}")
    print(json.dumps(config_mod.to_dict(cfg), ensure_ascii=False, indent=2))
    print("\n" + tr("配置文件: {path}", path=config_mod.config_path()))
    return 0


def _cmd_config_set(args) -> int:
    cfg = config_mod.load_config()
    if debug_log.is_enabled():
        debug_log.event("cli", f"config set: key={args.key!r}")
    try:
        desc = config_mod.set_value(cfg, args.key, args.value)
    except KeyError:
        if debug_log.is_enabled():
            debug_log.warn("cli", f"config set: unknown key={args.key!r}")
        print(tr("错误: 未知配置键 {key}", key=repr(args.key)), file=sys.stderr)
        return 1
    except ValueError as e:
        if debug_log.is_enabled():
            debug_log.warn(
                "cli", f"config set: invalid value for key={args.key!r}: {e}"
            )
        print(tr("错误: {error}", error=e), file=sys.stderr)
        return 1
    try:
        config_mod.save_config(cfg)
    except OSError as e:
        if debug_log.is_enabled():
            debug_log.warn("cli", f"config set: save failed: {e}")
        print(
            tr("错误: {error}", error=tr("保存配置失败: {error}", error=e)),
            file=sys.stderr,
        )
        return 1
    if args.key == "language":
        set_language(cfg.language)
    if debug_log.is_enabled():
        debug_log.event("cli", f"config set ok: {desc}")
    print(desc)
    return 0


def _quote_windows_editor_arg(arg: str) -> str:
    if not arg:
        return '""'
    if not (any(ch.isspace() for ch in arg) or '"' in arg or arg.startswith("'")):
        return arg
    out = ['"']
    backslashes = 0
    for ch in arg:
        if ch == "\\":
            backslashes += 1
        elif ch == '"':
            out.append("\\" * (backslashes * 2 + 1))
            out.append('"')
            backslashes = 0
        else:
            if backslashes:
                out.append("\\" * backslashes)
                backslashes = 0
            out.append(ch)
    if backslashes:
        out.append("\\" * (backslashes * 2))
    out.append('"')
    return "".join(out)


def _format_editor_command(parts: list[str]) -> str:
    if os.name == "nt":
        return " ".join(_quote_windows_editor_arg(part) for part in parts)
    return " ".join(shlex.quote(part) for part in parts)


def _cmd_set_editor(args) -> int:
    cfg = config_mod.load_config()
    cfg.editor = _format_editor_command(args.command)
    if debug_log.is_enabled():
        debug_log.event("cli", f"config set-editor: editor={cfg.editor!r}")
    try:
        config_mod.save_config(cfg)
    except OSError as e:
        if debug_log.is_enabled():
            debug_log.warn("cli", f"config set-editor: save failed: {e}")
        print(
            tr("错误: {error}", error=tr("保存配置失败: {error}", error=e)),
            file=sys.stderr,
        )
        return 1
    print(tr("编辑器已设置为: {editor}", editor=cfg.editor))
    return 0


def _cmd_config_reset(args) -> int:
    cfg = config_mod.default_config()
    if debug_log.is_enabled():
        debug_log.event("cli", "config reset: restoring defaults")
    try:
        config_mod.save_config(cfg)
    except OSError as e:
        if debug_log.is_enabled():
            debug_log.warn("cli", f"config reset: save failed: {e}")
        print(
            tr("错误: {error}", error=tr("保存配置失败: {error}", error=e)),
            file=sys.stderr,
        )
        return 1
    print(tr("配置已重置为默认值"))
    return 0


def _pipe_hint() -> str:
    """管道场景路径解析失败时的跨平台提示（Windows vs POSIX 语法各异）。

    根因跨 shell 一致：管道里的相对路径按当前工作目录查找，程序无法从裸文件名
    推断其所在目录。POSIX 的 `ls` 管道输出本就干净（每行一个裸名），无表格问题；
    Windows PowerShell 直接传文件对象会被渲染成带表头的表格，额外提醒。
    """
    if os.name == "nt":
        return choose(
            "\n提示: 管道里的路径解析失败——相对路径会按当前目录查找。\n"
            "  · 提供完整路径：Get-ChildItem C:\\dir | ForEach-Object FullName | onomedit rename …\n"
            "  · 或先 cd 到目标目录：cd C:\\dir; Get-ChildItem -Name | onomedit rename …\n"
            "  · 直接用 Get-ChildItem C:\\dir | onomedit（不加参数）会把文件对象渲染成带表头表格，无法解析",
            "\nTip: piped relative paths are resolved from the current directory.\n"
            "  · Pipe full paths: Get-ChildItem C:\\dir | ForEach-Object FullName | onomedit rename …\n"
            "  · Or change directory first: cd C:\\dir; Get-ChildItem -Name | onomedit rename …\n"
            "  · Do not pipe PowerShell file objects directly; their table formatting cannot be parsed",
        )
    return choose(
        "\n提示: 管道里的路径解析失败——相对路径会按当前目录查找，程序无法从裸文件名推断其目录。\n"
        "  · 提供完整路径(逐行进管道)：find /some/dir -maxdepth 1 | onomedit rename …\n"
        "    (需要仅文件可加 -type f；find 输出以 /some/dir 开头的完整路径，可直接解析)\n"
        "  · 或先 cd 到目标目录：cd /some/dir; ls | onomedit rename …",
        "\nTip: piped relative paths are resolved from the current directory.\n"
        "  · Pipe full paths: find /some/dir -maxdepth 1 | onomedit rename …\n"
        "  · Or change directory first: cd /some/dir; ls | onomedit rename …",
    )


def _apply_rename_overrides(cfg, args):
    overrides = {
        "path_type": args.path_type,
        "multi_tab": True if args.multi_tab else None,
        "editor_timeout": args.timeout,
        "open_editor": False if args.no_editor else None,
        "respect_gitignore": False if args.no_gitignore else None,
        "sort_by": args.sort_by,
        "sort_reverse": True if args.reverse else None,
    }
    for name, value in overrides.items():
        if value is not None:
            setattr(cfg, name, value)
    if args.depth is not None:
        cfg.subdirs_depth = args.depth
        cfg.expand_subdirs = True
    if args.exclude:
        tags = [tag for group in args.exclude for tag in group]
        cfg.exclude = config_mod.merge_exclude_tags(cfg.exclude, tags)
    return cfg


def _rename_input(args):
    if args.paths:
        if debug_log.is_enabled():
            debug_log.event("cli", f"rename input: source=args count={len(args.paths)}")
        return args.paths, False
    if sys.stdin.isatty():
        if debug_log.is_enabled():
            debug_log.event("cli", "rename input: source=clipboard")
        return args.paths, False
    paths = collection.read_stream_paths()
    if not paths:
        if debug_log.is_enabled():
            debug_log.warn("cli", "rename input: source=pipe count=0 (empty)")
        print(tr("错误: 管道未提供任何路径"), file=sys.stderr)
        return None, True
    if debug_log.is_enabled():
        debug_log.event("cli", f"rename input: source=pipe count={len(paths)}")
    return paths, True


def _print_rename_result(result) -> int:
    print(
        tr(
            "重命名完成: 成功 {success} / 失败 {failed} / 无变化 {skipped} / 总计 {total}",
            success=len(result.success),
            failed=len(result.failed),
            skipped=len(result.skipped),
            total=result.total,
        )
    )
    for old, new, err in result.failed:
        print(
            tr("失败: {old} -> {new}: {error}", old=old, new=new, error=err),
            file=sys.stderr,
        )
    for error in getattr(result, "log_errors", ()):
        print(tr("日志写入失败，文件已移动: {error}", error=error), file=sys.stderr)
    for warning in getattr(result, "identity_warnings", ()):
        print(tr("提示: {warning}", warning=warning), file=sys.stderr)
    return 0 if not result.failed and not getattr(result, "log_errors", ()) else 1


def _cmd_rename(args) -> int:
    cfg = config_mod.load_config()
    _apply_rename_overrides(cfg, args)
    if debug_log.is_enabled():
        debug_log.event(
            "cli",
            f"rename start: dry_run={args.dry_run} no_editor={args.no_editor} "
            f"no_gitignore={args.no_gitignore} path_type={cfg.path_type!r} "
            f"absolute={args.absolute} recursive={args.recursive} "
            f"expand_subdirs={cfg.expand_subdirs} depth={cfg.subdirs_depth} "
            f"sort_by={cfg.sort_by!r} reverse={cfg.sort_reverse}",
        )
    if args.absolute and cfg.path_type != config_mod.PATH_TYPE_FULL:
        if debug_log.is_enabled():
            debug_log.warn(
                "cli", f"rename rejected: --absolute with path_type={cfg.path_type!r}"
            )
        print(
            tr("错误: {error}", error=tr("--absolute 仅适用于 full 路径类型")),
            file=sys.stderr,
        )
        return 2
    try:
        config_mod.validate_config(cfg)
    except ValueError as e:
        if debug_log.is_enabled():
            debug_log.warn("cli", f"rename config validation failed: {e}")
        print(tr("错误: {error}", error=e), file=sys.stderr)
        return 2
    pipeline = RenamePipeline(
        cfg,
        on_status=lambda msg: print(msg, flush=True),
        recursive=args.recursive,
        absolute=args.absolute,
        confirm_template=lambda plan, dry_run: _confirm_template_plan(
            plan, dry_run, from_pipe
        ),
    )

    # 未提供路径且 stdin 来自管道时，把管道输出当作路径列表（优先于剪贴板）
    raw_paths, from_pipe = _rename_input(args)
    if raw_paths is None:
        return 1
    try:
        outcome = pipeline.run_editor_mode(raw_paths, dry_run=args.dry_run)
    except PipelineError as e:
        if debug_log.is_enabled():
            debug_log.warn("cli", f"rename failed (PipelineError): {e}")
        print(tr("错误: {error}", error=e), file=sys.stderr)
        if from_pipe:
            # 管道路径解析失败：补一道管场景特有的可操作提示（按平台给出语法）
            print(_pipe_hint(), file=sys.stderr)
        return 1
    except tempfile_mgr.LineCountError as e:
        if debug_log.is_enabled():
            debug_log.warn("cli", f"rename failed (LineCountError): {e}")
        print(tr("错误: {error}", error=e), file=sys.stderr)
        return 1
    except editor.EditorError as e:
        if debug_log.is_enabled():
            debug_log.warn("cli", f"rename failed (EditorError): {e}")
        print(tr("错误: {error}", error=e), file=sys.stderr)
        return 1

    if getattr(outcome, "template_detected", False):
        if outcome.dry_run or outcome.result.total == 0:
            if debug_log.is_enabled():
                debug_log.event(
                    "cli",
                    f"rename template finished without execution: dry_run={outcome.dry_run} total={outcome.result.total}",
                )
            return 0
        return _print_rename_result(outcome.result)

    if outcome.dry_run:
        if debug_log.is_enabled():
            debug_log.event(
                "cli", f"rename dry-run preview: pairs={len(outcome.pairs)}"
            )
        if outcome.preview is not None:
            for row in outcome.preview:
                extra = ""
                if row.diff:
                    extra += tr("  差异: {diff}", diff=row.diff)
                if row.distance:
                    extra += tr("  距离: {distance}", distance=row.distance)
                print(f"{row.old}  →  {row.new}{extra}")
        else:
            for old, new in outcome.pairs:
                print(f"{old}  →  {new}")
        print(tr("（dry-run 预览，共 {count} 项，未执行）", count=len(outcome.pairs)))
        return 0

    return _print_rename_result(outcome.result)


def _confirm_template_plan(outcome, dry_run: bool, from_pipe: bool) -> bool:
    plan = outcome.template_plan
    print(tr("检测到占位符，已生成 dry-run 计划，尚未修改任何文件。"))
    for (old, actual), edited, requested, status in zip(
        plan.execution_pairs, plan.editable_lines, plan.requested_targets, plan.statuses
    ):
        print(f"{old}\n  {edited}\n  → {requested}")
        if actual != requested:
            print(f"  → {actual}")
        print(f"  [{status}]")
    if dry_run:
        if debug_log.is_enabled():
            debug_log.event(
                "cli",
                f"template confirm: dry_run=True items={len(plan.execution_pairs)} confirmed=False",
            )
        print(
            tr(
                "（dry-run 预览，共 {count} 项，未执行）",
                count=len(plan.execution_pairs),
            )
        )
        return False
    if from_pipe or not sys.stdin.isatty():
        if debug_log.is_enabled():
            debug_log.warn(
                "cli",
                f"template confirm: rejected (from_pipe={from_pipe} isatty={sys.stdin.isatty()})",
            )
        raise PipelineError(tr("模板执行需要交互终端确认；请使用 --dry-run 预览"))
    print(tr("执行此计划？[y/N] "), end="", flush=True)
    try:
        response = input()
    except EOFError:
        response = ""
    except OSError as exc:
        raise PipelineError(str(exc)) from exc
    confirmed = response.strip().lower() in {"y", "yes"}
    if debug_log.is_enabled():
        debug_log.event(
            "cli",
            f"template confirm: items={len(plan.execution_pairs)} confirmed={confirmed}",
        )
    if confirmed:
        return True
    print(tr("已取消重命名"))
    return False


def _cmd_restore(args) -> int:
    cfg = config_mod.load_config()
    log = RenameLogger(config_mod.log_dir())
    all_history = args.all and not args.partial
    if debug_log.is_enabled():
        debug_log.event(
            "cli",
            f"restore start: all={args.all} partial={args.partial} yes={args.yes}",
        )
    try:
        snapshot = log.restore_snapshot(all_history=all_history)
    except (OSError, ValueError) as e:
        if debug_log.is_enabled():
            debug_log.warn("cli", f"restore snapshot failed: {e}")
        print(tr("错误: {error}", error=e), file=sys.stderr)
        print(tr("恢复已中止，文件移动数: 0"), file=sys.stderr)
        return 1
    if not snapshot.entries:
        if debug_log.is_enabled():
            debug_log.event("cli", "restore: no entries to restore")
        print(tr("没有可恢复的记录"))
        return 0
    if debug_log.is_enabled():
        debug_log.event("cli", f"restore snapshot: entries={len(snapshot.entries)}")
    if args.partial:
        return _restore_partial(log, cfg, snapshot)
    if not args.yes:
        status = _confirm_restore(snapshot)
        if status is not None:
            return status
    elif debug_log.is_enabled():
        debug_log.event("cli", "restore confirm: skipped via --yes")
    return _restore_and_report(log, snapshot=snapshot)


def _restore_partial(log: RenameLogger, cfg: config_mod.Config, snapshot) -> int:
    try:
        config_mod.validate_config_value("editor_timeout", cfg.editor_timeout)
    except ValueError as e:
        if debug_log.is_enabled():
            debug_log.warn("cli", f"restore partial: invalid editor_timeout: {e}")
        print(tr("错误: {error}", error=e), file=sys.stderr)
        return 1
    lines = [f"{old}{SEPARATOR}{new}" for old, new in snapshot.pairs]
    temp_dir = cfg.temp_dir or None
    import tempfile as _tempfile

    fd, path = _tempfile.mkstemp(
        prefix="onomedit_restore_", suffix=".txt", dir=temp_dir, text=True
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            for line in lines:
                f.write(line + "\n")
        if debug_log.is_enabled():
            debug_log.event("cli", f"restore partial: temp={path} lines={len(lines)}")
        if not cfg.editor.strip():
            if debug_log.is_enabled():
                debug_log.warn("cli", "restore partial: editor not configured")
            print(
                tr("未配置编辑器，无法进行部分恢复（先 config set-editor）"),
                file=sys.stderr,
            )
            return 1
        sig = tempfile_mgr.signature(path)
        print(tr("请在编辑器中删去不想恢复的行，保存后退出…（{path}）", path=path))
        try:
            editor.launch_and_wait(
                cfg.editor,
                path,
                sig,
                multi_tab=cfg.multi_tab,
                timeout=cfg.editor_timeout,
            )
        except editor.EditorTimeoutError as e:
            if debug_log.is_enabled():
                debug_log.warn("cli", f"restore partial: editor timeout: {e}")
            print(tr("错误: {error}", error=e), file=sys.stderr)
            return 1
        try:
            kept = tempfile_mgr.read_filtered_lines(path, len(lines))
            available = Counter(lines)
            for line in kept:
                if not line or available[line] == 0:
                    raise ValueError(
                        tr("筛选文件包含新增或修改的恢复记录: {line}", line=line)
                    )
                available[line] -= 1
        except (OSError, UnicodeDecodeError, ValueError) as e:
            if debug_log.is_enabled():
                debug_log.warn("cli", f"restore partial: filter validation failed: {e}")
            print(tr("错误: {error}", error=e), file=sys.stderr)
            return 1
        if debug_log.is_enabled():
            debug_log.event(
                "cli",
                f"restore partial: kept={len(kept)} of total={len(lines)}",
            )
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    return _restore_and_report(log, snapshot=snapshot, partial_lines=kept)


def _confirm_restore(snapshot) -> int | None:
    print(tr("本次将恢复 {count} 条记录", count=len(snapshot.entries)))
    try:
        print(tr("确认执行恢复? [y/N] "), end="", flush=True)
        response = input()
    except EOFError:
        response = ""
    except OSError as e:
        if debug_log.is_enabled():
            debug_log.warn("cli", f"restore confirm read failed: {e}")
        print(tr("错误: {error}", error=e), file=sys.stderr)
        return 1
    confirmed = response.strip().lower() in {"y", "yes"}
    if debug_log.is_enabled():
        debug_log.event(
            "cli",
            f"restore confirm: entries={len(snapshot.entries)} confirmed={confirmed}",
        )
    if not confirmed:
        print(tr("已取消恢复"))
        return 0
    return None


def _restore_and_report(log: RenameLogger, **options) -> int:
    try:
        result = restore(log, **options)
    except (PipelineError, OSError, ValueError) as e:
        if debug_log.is_enabled():
            debug_log.warn("cli", f"restore execution failed: {e}")
        print(tr("错误: {error}", error=e), file=sys.stderr)
        print(tr("恢复已中止，文件移动数: 0"), file=sys.stderr)
        return 1
    summary, details = restore_report(result)
    print(summary)
    for detail in details:
        print(detail, file=sys.stderr)
    return 0 if not (result.failed or result.log_errors or result.state_errors) else 1


def _cmd_history(args) -> int:
    log = RenameLogger(config_mod.log_dir())
    pairs = log.read_history() if args.all else log.read_last()
    if debug_log.is_enabled():
        debug_log.event("cli", f"history: all={args.all} entries={len(pairs)}")
    if not pairs:
        print(tr("（空）"))
        return 0
    for old, new in pairs:
        print(f"{old}{SEPARATOR}{new}")
    return 0


def _cmd_history_clear(args) -> int:
    if not args.yes:
        print(
            tr(
                "将清除当前及轮转历史日志、错误日志、身份侧车和撤销/恢复数据。确认继续? [y/N] "
            ),
            end="",
            flush=True,
        )
        try:
            response = input()
        except EOFError:
            response = ""
        except OSError as exc:
            if debug_log.is_enabled():
                debug_log.warn("cli", f"history clear confirm read failed: {exc}")
            print(tr("错误: {error}", error=exc), file=sys.stderr)
            return 1
        confirmed = response.strip().lower() in {"y", "yes"}
        if debug_log.is_enabled():
            debug_log.event("cli", f"history clear confirm: confirmed={confirmed}")
        if not confirmed:
            print(tr("已取消清空历史"))
            return 0
    elif debug_log.is_enabled():
        debug_log.event("cli", "history clear confirm: skipped via --yes")
    try:
        RenameLogger(config_mod.log_dir()).clear_history()
    except OSError as exc:
        if debug_log.is_enabled():
            debug_log.warn("cli", f"history clear failed: {exc}")
        print(tr("错误: {error}", error=exc), file=sys.stderr)
        return 1
    if debug_log.is_enabled():
        debug_log.event("cli", "history clear: done")
    print(tr("历史记录已清空"))
    return 0


def _cmd_gui(args) -> int:
    try:
        from onomedit.gui.app import main as gui_main
    except ImportError as e:
        if debug_log.is_enabled():
            debug_log.warn("cli", f"gui import failed: {e}")
        print(
            tr(
                "错误: GUI 依赖 ttkbootstrap 未安装。请安装: uv pip install ttkbootstrap （{error}）",
                error=e,
            ),
            file=sys.stderr,
        )
        return 1
    if debug_log.is_enabled():
        debug_log.event("cli", "launching gui via cli (from_cli=True)")
    rc = gui_main(from_cli=True)
    return rc if isinstance(rc, int) else 0


def _cmd_version(args) -> int:
    if debug_log.is_enabled():
        debug_log.event("cli", f"version={__version__}")
    print(f"onomedit {__version__}")
    return 0


def _cmd_completion(args) -> int:
    """把指定 shell 的补全脚本写到 stdout，供用户重定向到文件。

    用 buffer 二进制写以保证行尾恒为 LF：Windows 文本模式下 \n 会被转成
    CRLF，破坏 bash/zsh 脚本解析。
    """
    data = completion.completion_for(args.shell).encode("utf-8")
    if debug_log.is_enabled():
        debug_log.event("cli", f"completion: shell={args.shell!r} bytes={len(data)}")
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()
    return 0


def _detect_debug_flag(args_list: list[str]) -> bool:
    """在 argparse 之前预扫描 ``--debug``。

    遇到 ``--`` 或 ``config`` 的 ``set-editor`` 子操作即停止扫描，避免将
    ``--`` 后的字面量文件名或编辑器命令参数误判为 Onomedit 调试开关。
    """
    subcommand: str | None = None
    config_action: str | None = None
    for token in args_list:
        if token == "--":
            break
        if token == "--debug":
            return True
        if subcommand is None:
            if not token.startswith("-"):
                subcommand = token
        elif subcommand == "config" and config_action is None:
            if not token.startswith("-"):
                config_action = token
                if config_action == "set-editor":
                    break
    return False


def _cli_binary_name() -> str:
    argv0 = sys.argv[0] if sys.argv else ""
    stem = os.path.splitext(os.path.basename(argv0))[0] if argv0 else ""
    return stem if stem.lower().startswith("onomedit") else "onomedit"


def _run_without_subcommand() -> int:
    # 无参数（或仅 --debug）：默认启动 GUI，控制台提示 CLI 用法
    print(tr("启动 Onomedit 图形界面…"))
    print(
        tr(
            "提示: 输入 onomedit help 查看全部子命令与用法；也可直接使用 CLI（如 onomedit rename *.txt --dry-run）"
        )
    )
    return _cmd_gui(None)


def _run_cli(args_list: list[str], *, no_subcommand: bool) -> int:
    if no_subcommand:
        if debug_log.is_enabled():
            debug_log.event("cli", "dispatch: default gui (no subcommand)")
        return _run_without_subcommand()
    parser = build_parser()
    args = parser.parse_args(args_list)
    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_help()
        return 0
    if debug_log.is_enabled():
        debug_log.event(
            "cli",
            f"dispatch: command={getattr(args, 'command', None)!r} handler={handler.__name__}",
        )
    try:
        return handler(args) or 0
    except KeyboardInterrupt:
        if debug_log.is_enabled():
            debug_log.warn("cli", "interrupted by KeyboardInterrupt (exit_code=130)")
        print("\n" + tr("已取消"), file=sys.stderr)
        return 130


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8()
    args_list = list(sys.argv[1:] if argv is None else argv)
    debug_enabled = _detect_debug_flag(args_list)
    no_subcommand = not [arg for arg in args_list if arg != "--debug"]

    if not debug_enabled:
        set_language(config_mod.read_language())
        return _run_cli(args_list, no_subcommand=no_subcommand)

    first_cmd = next(
        (tok for tok in args_list if tok != "--debug" and not tok.startswith("-")),
        None,
    )
    mode = "gui" if (no_subcommand or first_cmd == "gui") else "cli"
    with debug_log.debug_session(
        console_stderr=True,
        file_path=debug_log.default_debug_log_path(),
        binary=_cli_binary_name(),
        mode=mode,
        args=args_list,
    ) as session:
        lang = config_mod.read_language()
        set_language(lang)
        if debug_log.is_enabled():
            debug_log.event("cli", f"language={lang!r} mode={mode}")
        try:
            code = _run_cli(args_list, no_subcommand=no_subcommand)
            session.exit_code = code
            return code
        except SystemExit as exc:
            if exc.code is None:
                session.exit_code = 0
            elif isinstance(exc.code, int):
                session.exit_code = exc.code
            else:
                session.exit_code = 1
            if debug_log.is_enabled():
                debug_log.event("cli", f"SystemExit code={session.exit_code}")
            raise
        except KeyboardInterrupt:
            session.exit_code = 130
            if debug_log.is_enabled():
                debug_log.warn(
                    "cli", "interrupted by KeyboardInterrupt (exit_code=130)"
                )
            print("\n" + tr("已取消"), file=sys.stderr)
            return 130
        except BaseException as exc:
            session.exit_code = 1
            if debug_log.is_enabled():
                debug_log.warn("cli", f"unhandled {type(exc).__name__}: {exc}")
            raise
