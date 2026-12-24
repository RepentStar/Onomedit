"""Language normalization, catalogs, and persisted language selection."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from onomedit import i18n
from onomedit.core import config


@pytest.fixture(autouse=True)
def _restore_language():
    previous = i18n.get_language()
    yield
    i18n.set_language(previous)


def test_supported_language_aliases_and_fallback():
    assert i18n.normalize_language("zh_CN") == "zh-CN"
    assert i18n.normalize_language("en_US") == "en-US"
    assert i18n.normalize_language("en") == "en-US"
    assert i18n.normalize_language("unknown") == "zh-CN"


def test_english_catalog_formats_values():
    i18n.set_language("en-US")
    assert i18n.tr("已添加 {added} 项，共 {total} 项", added=2, total=5) == (
        "Added 2 items; 5 total"
    )
    assert i18n.tr("就绪") == "Ready"
    assert i18n.tr("跳过恢复确认") == "Skip restore confirmation"
    assert i18n.tr("本次将恢复 {count} 条记录", count=3) == "Entries to restore: 3"
    assert i18n.tr("确认执行恢复? [y/N] ") == "Proceed with restore? [y/N] "
    assert i18n.tr("已取消恢复") == "Restore cancelled"


def test_config_persists_language(isolated_config):
    settings = config.default_config()
    assert settings.language == "zh-CN"
    config.set_value(settings, "language", "en-US")
    config.save_config(settings)
    assert config.load_config().language == "en-US"
    assert config.to_dict(settings)["language"] == "en-US"


def test_config_rejects_unsupported_language():
    i18n.set_language("en-US")
    with pytest.raises(ValueError, match="unsupported language"):
        config.set_value(config.default_config(), "language", "fr-FR")


def test_english_cli_catalog_covers_parser_and_core_error_templates():
    required_messages = (
        "未知子命令: {topic}（可执行 onomedit help 查看全部）",
        "没有可处理的文件（路径不存在或剪贴板为空）",
        "应用排除规则后没有可处理的文件",
        "临时文件行数 {actual} 与文件数 {expected} 不一致，已中止（防止错位改名）",
        "检测到目标重名，已中止（未执行任何重命名）:",
        "  目标: {target}",
        "需要布尔值（true/false/1/0）: {value!r}",
        "日志写入失败，文件已移动: {error}",
        "无效的 Windows 路径段 {name!r}",
        "找不到可执行文件: {executable}，请检查 PATH 或配置编辑器完整路径",
        "--absolute 仅适用于 full 路径类型",
        "用法:",
        "错误:",
        "无效选项",
        "缺少必填参数: {arguments}",
        "无法识别的参数",
        "未知子命令",
        "检测到占位符，已生成 dry-run 计划，尚未修改任何文件。",
        "执行此计划？[y/N] ",
        "模板执行需要交互终端确认；请使用 --dry-run 预览",
        "已取消重命名",
    )
    missing = [message for message in required_messages if message not in i18n._EN_US]
    assert not missing, f"English CLI catalog is missing: {missing}"


def test_every_static_cli_tr_message_has_an_english_catalog_entry():
    root = Path(__file__).resolve().parents[1]
    modules = (
        "src/onomedit/cli.py",
        "src/onomedit/core/config.py",
        "src/onomedit/core/editor.py",
        "src/onomedit/core/logger.py",
        "src/onomedit/core/absolute_path.py",
        "src/onomedit/core/absolute_rename.py",
        "src/onomedit/core/pipeline.py",
        "src/onomedit/core/tempfile_mgr.py",
        "src/onomedit/core/restore_report.py",
        "src/onomedit/gui/app.py",
        "src/onomedit/gui/listview.py",
        "src/onomedit/gui/settings.py",
    )
    missing = []
    for module in modules:
        tree = ast.parse((root / module).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "tr"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
                and node.args[0].value not in i18n._EN_US
            ):
                missing.append(f"{module}:{node.lineno}: {node.args[0].value}")
    assert not missing, f"Static translation keys lack English entries: {missing}"


@pytest.mark.parametrize(
    "language, expected",
    [
        ("zh-CN", "无法解析日志行: 'bad-line'"),
        ("en-US", "Cannot parse log line: 'bad-line'"),
    ],
)
def test_logger_parse_line_error_is_localized(language, expected):
    from onomedit.core.logger import parse_line

    i18n.set_language(language)
    with pytest.raises(ValueError) as exc:
        parse_line("bad-line")
    assert str(exc.value) == expected
