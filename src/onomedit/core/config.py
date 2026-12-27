"""配置管理：JSON 读写、默认值填充、损坏回退、按 KEY 设置（点路径 + 类型推断）。"""

from __future__ import annotations

import json
import os
import shutil
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field, fields
from pathlib import Path

from onomedit.core import debug_log
from onomedit.core.pathitem import PATH_TYPE_EXT as PATH_TYPE_EXT
from onomedit.core.pathitem import PATH_TYPE_FULL as PATH_TYPE_FULL
from onomedit.core.pathitem import PATH_TYPE_NAME as PATH_TYPE_NAME
from onomedit.core.pathitem import PATH_TYPE_STEM as PATH_TYPE_STEM
from onomedit.core.pathitem import PATH_TYPES as PATH_TYPES
from onomedit.core.rules import rule_from_dict, rule_to_dict
from onomedit.i18n import SUPPORTED_LANGUAGES, ZH_CN, normalize_language, tr

CONFIG_VERSION = 1


@dataclass
class ExcludeOptions:
    files: bool = False
    dirs: bool = False
    symlinks: bool = True
    readonly: bool = False
    hidden: bool = True
    system: bool = True


EXCLUDE_TAG_MAP: dict[str, str] = {
    "f": "files",
    "file": "files",
    "d": "dirs",
    "dir": "dirs",
    "l": "symlinks",
    "link": "symlinks",
    "r": "readonly",
    "readonly": "readonly",
    "h": "hidden",
    "hidden": "hidden",
    "s": "system",
    "system": "system",
}
EXCLUDE_TAGS: tuple[str, ...] = tuple(EXCLUDE_TAG_MAP)


def merge_exclude_tags(base: ExcludeOptions, tags: Iterable[str]) -> ExcludeOptions:
    """把 ``--exclude`` 的 tag 合并进排除配置：在 base 基础上打开对应位。

    返回新的 ExcludeOptions，不改动 base（保证"临时排除"不影响持久化配置）；
    未列出的排除位沿用 base 的当前值。
    """
    merged = ExcludeOptions(**vars(base))
    for tag in tags:
        setattr(merged, EXCLUDE_TAG_MAP[tag], True)
    return merged


@dataclass
class PreviewOptions:
    diff: bool = False
    distance: bool = False


@dataclass
class SafetyOptions:
    sanitize: bool = True


@dataclass
class Config:
    version: int = CONFIG_VERSION
    language: str = ZH_CN
    editor: str = ""
    editor_alt: str = ""
    editor_timeout: float = 120.0
    multi_tab: bool = False
    open_editor: bool = True
    apply_rules: bool = True
    path_type: str = PATH_TYPE_STEM
    sort_by: str = "default"
    sort_reverse: bool = False
    enable_envvars: bool = True
    enable_auto_rules: bool = True
    expand_subdirs: bool = True
    subdirs_depth: int = 0
    respect_gitignore: bool = True
    exclude: ExcludeOptions = field(default_factory=ExcludeOptions)
    preview: PreviewOptions = field(default_factory=PreviewOptions)
    safety: SafetyOptions = field(default_factory=SafetyOptions)
    exit_after: bool = True
    skip_confirmation: bool = True
    shell_props: list = field(default_factory=list)
    auto_rules: list = field(default_factory=list)
    temp_dir: str = ""


def config_dir() -> Path:
    """跨平台配置目录：Windows %APPDATA%，macOS Application Support，其他 XDG。"""
    if os.name == "nt":
        base = os.environ.get("APPDATA")
        if not base:
            base = str(Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        base = str(Path.home() / "Library" / "Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))
    return Path(base) / "Onomedit"


def config_path() -> Path:
    return config_dir() / "config.json"


def log_dir() -> Path:
    return config_dir() / "log"


def default_config() -> Config:
    return Config()


def detect_default_editor() -> str:
    """探测默认编辑器命令，优先使用 ``$EDITOR``。"""
    editor_from_env = os.environ.get("EDITOR", "").strip()
    if editor_from_env:
        if debug_log.is_enabled():
            debug_log.event(
                "config",
                f"detect_default_editor source=EDITOR editor={editor_from_env!r}",
            )
        return editor_from_env
    if os.name == "nt":
        detected = _detect_win_editor()
        source = "windows"
    elif sys.platform == "darwin":
        detected = _detect_macos_editor()
        source = "darwin"
    else:
        detected = _detect_linux_editor()
        source = "linux"
    if debug_log.is_enabled():
        debug_log.event(
            "config", f"detect_default_editor source={source} editor={detected!r}"
        )
    return detected


def _detect_win_editor() -> str:
    if shutil.which("notepad"):
        return "notepad"
    if shutil.which("code"):
        return "code -w"
    return ""


def _detect_macos_editor() -> str:
    if os.path.exists("/System/Applications/TextEdit.app"):
        return "open -W -a TextEdit"
    for name in ("subl", "code"):
        if shutil.which(name):
            return f"{name} -w"
    return shutil.which("vim") or ""


def _detect_linux_editor() -> str:
    for name in ("nano", "vi", "kate"):
        if shutil.which(name):
            return name
    return ""


def ensure_default_editor(cfg: Config) -> None:
    """editor 为空时探测系统默认编辑器并填入（探测失败保持空）。"""
    if not cfg.editor.strip():
        detected = detect_default_editor()
        if detected:
            cfg.editor = detected


def _ensure_default_editor(cfg: Config) -> None:
    ensure_default_editor(cfg)


def read_language() -> str:
    """只读读取配置中的语言，不创建也不修改 config.json。"""
    path = config_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, json.JSONDecodeError):
        return ZH_CN
    if not isinstance(raw, dict):
        return ZH_CN
    return normalize_language(raw.get("language"))


def to_dict(cfg: Config) -> dict:
    """Config → 可 JSON 序列化的 dict。"""
    data = {}
    for config_field in fields(cfg):
        name = config_field.name
        value = getattr(cfg, name)
        if isinstance(value, (ExcludeOptions, PreviewOptions, SafetyOptions)):
            data[name] = value.__dict__.copy()
        elif name == "auto_rules":
            data[name] = [rule_to_dict(r) for r in value]
        else:
            data[name] = value
    return data


def from_dict(data: dict) -> Config:
    """dict → Config，缺失键用默认值填充；未知键忽略。"""
    base = default_config()
    flat = {
        config_field.name: getattr(base, config_field.name)
        for config_field in fields(base)
    }
    flat.update({k: v for k, v in data.items() if k in flat})
    for key in ("exclude", "preview", "safety"):
        sub = flat.get(key)
        if isinstance(sub, dict):
            cls = {
                "exclude": ExcludeOptions,
                "preview": PreviewOptions,
                "safety": SafetyOptions,
            }[key]
            defaults = cls()
            merged = {f: sub.get(f, getattr(defaults, f)) for f in defaults.__dict__}
            flat[key] = cls(**merged)
    rules = []
    for item in flat.get("auto_rules") or []:
        try:
            rules.append(rule_from_dict(item))
        except (KeyError, ValueError, TypeError):
            continue
    flat["auto_rules"] = rules
    flat["language"] = normalize_language(flat.get("language"))
    return Config(**flat)


def load_config() -> Config:
    """读取配置；缺失/损坏时回退默认值（损坏时先备份原文件）并写回。

    首次启动（缺失/损坏/editor 为空）时自动探测系统默认编辑器，
    避免 editor 为空导致重命名流程报错。
    """
    path = config_path()
    if not path.exists():
        cfg = default_config()
        _ensure_default_editor(cfg)
        if debug_log.is_enabled():
            debug_log.event(
                "config",
                f"load_config status=created_default path={path} editor={cfg.editor!r}",
            )
        save_config(cfg)
        return cfg
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            raise ValueError("config root is not an object")
        cfg = from_dict(raw)
        cfg = migrate(cfg)
        auto_detected = False
        if not cfg.editor.strip():
            before = cfg.editor
            _ensure_default_editor(cfg)
            if cfg.editor != before:
                auto_detected = True
                save_config(cfg)
        if debug_log.is_enabled():
            debug_log.event(
                "config",
                f"load_config status=loaded path={path} version={cfg.version} "
                f"editor={cfg.editor!r} auto_detected_editor={auto_detected}",
            )
        return cfg
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        backup = path.with_suffix(".json.bak")
        backed_up = False
        try:
            os.replace(path, backup)
            backed_up = True
        except OSError:
            pass
        cfg = default_config()
        _ensure_default_editor(cfg)
        if debug_log.is_enabled():
            debug_log.warn(
                "config",
                f"load_config status=corrupt_fallback path={path} backup={backup} "
                f"backed_up={backed_up} error={exc} editor={cfg.editor!r}",
            )
        save_config(cfg)
        return cfg


def save_config(cfg: Config) -> None:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps(to_dict(cfg), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    os.replace(tmp, path)
    if debug_log.is_enabled():
        debug_log.event("config", f"save_config path={path} version={cfg.version}")


def migrate(cfg: Config) -> Config:
    """配置版本迁移；当前仅版本 1。"""
    if cfg.version < CONFIG_VERSION:
        cfg.version = CONFIG_VERSION
        save_config(cfg)
    return cfg


def _coerce(raw: str, current, dotted_path: str = "") -> object:
    """按目标字段当前值类型推断输入。"""
    if isinstance(current, bool):
        low = raw.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
        raise ValueError(tr("需要布尔值（true/false/1/0）: {value!r}", value=raw))
    if isinstance(current, int):
        try:
            return int(raw.strip())
        except ValueError as exc:
            raise ValueError(
                tr("配置项 {key} 需要整数值: {value!r}", key=dotted_path, value=raw)
            ) from exc
    if isinstance(current, float):
        try:
            return float(raw.strip())
        except ValueError as exc:
            raise ValueError(
                tr("配置项 {key} 需要数值: {value!r}", key=dotted_path, value=raw)
            ) from exc
    if isinstance(current, (list, dict)):
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(
                tr("配置项 {key} 需要有效 JSON: {value!r}", key=dotted_path, value=raw)
            ) from exc
    return raw


def validate_config_value(dotted_path: str, value: object) -> None:
    """Validate semantic constraints for values being updated by the user."""
    if dotted_path == "path_type" and value not in PATH_TYPES:
        raise ValueError(
            tr(
                "path_type {value!r} 不受支持；可选值: {choices}",
                value=value,
                choices=", ".join(PATH_TYPES),
            )
        )
    if dotted_path == "sort_by":
        from onomedit.core.collection import SORT_BY_CHOICES

        if value not in SORT_BY_CHOICES:
            raise ValueError(
                tr(
                    "sort_by {value!r} 不受支持；可选值: {choices}",
                    value=value,
                    choices=", ".join(SORT_BY_CHOICES),
                )
            )
    if dotted_path == "subdirs_depth" and (
        isinstance(value, bool) or not isinstance(value, int) or value < 0
    ):
        raise ValueError(
            tr("subdirs_depth {value} 必须是大于等于 0 的整数", value=repr(value))
        )
    if dotted_path == "editor_timeout" and (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not 0 < value <= sys.float_info.max
    ):
        raise ValueError(
            tr("editor_timeout {value} 必须是大于 0 的有限数", value=repr(value))
        )


def validate_config(cfg: Config) -> None:
    """Validate all user-editable semantic constraints on a configuration."""
    for key in ("path_type", "sort_by", "subdirs_depth", "editor_timeout"):
        validate_config_value(key, getattr(cfg, key))


def set_value(cfg: Config, dotted_path: str, raw: str) -> str:
    """按点路径设置配置项（如 ``exclude.hidden``），返回描述信息。

    类型按当前值推断（bool/int/float/str/list/dict）。找不到路径抛 KeyError。
    """
    parts = dotted_path.split(".")
    obj: object = cfg
    for part in parts[:-1]:
        if isinstance(obj, (Config, ExcludeOptions, PreviewOptions, SafetyOptions)):
            try:
                obj = getattr(obj, part)
            except AttributeError:
                raise KeyError(dotted_path) from None
        elif isinstance(obj, dict):
            if part not in obj:
                raise KeyError(dotted_path)
            obj = obj[part]
        else:
            raise KeyError(dotted_path)
    try:
        current = (
            getattr(obj, parts[-1])
            if isinstance(obj, (Config, ExcludeOptions, PreviewOptions, SafetyOptions))
            else obj[parts[-1]]
        )
    except (AttributeError, KeyError):
        raise KeyError(dotted_path) from None
    value = _coerce(raw, current, dotted_path)
    if dotted_path == "language":
        normalized = normalize_language(str(value))
        accepted = {"zh", "zh-cn", "zh-hans", "en", "en-us"}
        if str(value).strip().replace("_", "-").lower() not in accepted:
            raise ValueError(
                tr(
                    "不支持的语言 {value!r}；可选值: {choices}",
                    value=value,
                    choices=", ".join(SUPPORTED_LANGUAGES),
                )
            )
        value = normalized
    # auto_rules 走规则反序列化
    if dotted_path == "auto_rules" and isinstance(value, list):
        try:
            value = [rule_from_dict(item) for item in value]
        except (TypeError, ValueError) as exc:
            raise ValueError(
                tr(
                    "auto_rules 包含无效规则: {error}; 原始 JSON: {raw_json}",
                    error=exc,
                    raw_json=raw,
                )
            ) from exc
    validate_config_value(dotted_path, value)
    if isinstance(obj, (Config, ExcludeOptions, PreviewOptions, SafetyOptions)):
        setattr(obj, parts[-1], value)
    else:
        obj[parts[-1]] = value
    result = f"{dotted_path} = {json.dumps(value, ensure_ascii=False, default=str)}"
    if debug_log.is_enabled():
        debug_log.event("config", f"set_value {result}")
    return result
