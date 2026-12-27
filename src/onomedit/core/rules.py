"""编辑规则：替换（三种）/ 转换 / 插入 / 环境变量，作用于指定字段，可带条件。"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from onomedit.core.pathitem import PATH_TYPES
from onomedit.i18n import tr
from onomedit.utils import transforms

KIND_REPLACE = "replace"  # 普通（区分大小写）
KIND_REPLACE_ICASE = "replace_icase"  # 普通（不区分大小写）
KIND_REGEX = "regex"
KIND_CONVERT = "convert"
KIND_INSERT = "insert"
KIND_ENV = "env"  # 仅标记：字段在环境变量阶段统一展开

RULE_KINDS = (
    KIND_REPLACE,
    KIND_REPLACE_ICASE,
    KIND_REGEX,
    KIND_CONVERT,
    KIND_INSERT,
    KIND_ENV,
)

INSERT_START = "start"
INSERT_END = "end"


@dataclass
class Rule:
    scope: str = "name"  # 作用字段：full | name | stem | ext
    kind: str = KIND_REPLACE
    find: str = ""  # replace / regex 的查找串
    replace: str = ""  # 替换为（可含环境变量占位符，最后统一展开）
    convert: str = (
        ""  # convert 种类：upper/lower/capitalize/title/fullwidth/halfwidth/urldecode
    )
    insert: str = ""  # insert 文本
    insert_at: str = INSERT_START  # start | end
    condition: str = ""  # 可选正则；字段值不匹配时规则跳过
    enabled: bool = True

    def __post_init__(self) -> None:
        if self.scope not in PATH_TYPES:
            raise ValueError(tr("未知作用字段: {value}", value=self.scope))
        if self.kind not in RULE_KINDS:
            raise ValueError(tr("未知规则种类: {value}", value=self.kind))
        if self.insert_at not in (INSERT_START, INSERT_END):
            raise ValueError(tr("未知插入位置: {value}", value=self.insert_at))


@dataclass(frozen=True)
class CompiledRule:
    rule: Rule
    condition_re: re.Pattern[str] | None = None
    find_re: re.Pattern[str] | None = None
    invalid: bool = False


def compile_rule(rule: Rule) -> CompiledRule:
    """Pre-compile condition and search regex patterns for a single rule."""
    if not rule.enabled:
        return CompiledRule(rule=rule, invalid=True)
    condition_re = None
    if rule.condition:
        try:
            condition_re = re.compile(rule.condition)
        except re.error:
            return CompiledRule(rule=rule, invalid=True)
    find_re = None
    if rule.kind == KIND_REPLACE_ICASE and rule.find:
        find_re = re.compile(re.escape(rule.find), flags=re.IGNORECASE)
    elif rule.kind == KIND_REGEX and rule.find:
        try:
            find_re = re.compile(rule.find)
        except re.error:
            return CompiledRule(rule=rule, condition_re=condition_re, invalid=True)
    return CompiledRule(rule=rule, condition_re=condition_re, find_re=find_re)


def compile_rules(rule_list: Iterable[Rule]) -> list[CompiledRule]:
    """Pre-compile all enabled rules once per batch."""
    return [compile_rule(rule) for rule in rule_list if rule.enabled]


def apply_compiled_rule(value: str, compiled: CompiledRule) -> str:
    """Apply a pre-compiled rule to ``value``."""
    rule = compiled.rule
    if compiled.invalid or not rule.enabled:
        return value
    if (
        compiled.condition_re is not None
        and compiled.condition_re.search(value) is None
    ):
        return value
    if rule.kind == KIND_REPLACE:
        if not rule.find:
            return value
        return value.replace(rule.find, rule.replace)
    if rule.kind == KIND_REPLACE_ICASE:
        if compiled.find_re is None:
            return value
        return compiled.find_re.sub(lambda _: rule.replace, value)
    if rule.kind == KIND_REGEX:
        if compiled.find_re is None:
            return value
        try:
            return compiled.find_re.sub(rule.replace, value)
        except re.error:
            return value
    if rule.kind == KIND_CONVERT:
        fn = transforms.CONVERSIONS.get(rule.convert)
        if fn is None:
            return value
        return fn(value)
    if rule.kind == KIND_INSERT:
        if not rule.insert:
            return value
        return (
            value + rule.insert if rule.insert_at == INSERT_END else rule.insert + value
        )
    if rule.kind == KIND_ENV:
        # 环境变量展开由主流程统一执行（保持顺序固定：最后展开）
        return value
    return value


def apply_rule(value: str, rule: Rule) -> str:
    """对字段值应用单条规则；条件不满足或规则禁用时原样返回。"""
    return apply_compiled_rule(value, compile_rule(rule))


def rule_to_dict(rule: Rule) -> dict:
    return {
        "scope": rule.scope,
        "kind": rule.kind,
        "find": rule.find,
        "replace": rule.replace,
        "convert": rule.convert,
        "insert": rule.insert,
        "insert_at": rule.insert_at,
        "condition": rule.condition,
        "enabled": rule.enabled,
    }


def rule_from_dict(data: dict) -> Rule:
    return Rule(
        scope=data.get("scope", "name"),
        kind=data.get("kind", KIND_REPLACE),
        find=data.get("find", ""),
        replace=data.get("replace", ""),
        convert=data.get("convert", ""),
        insert=data.get("insert", ""),
        insert_at=data.get("insert_at", INSERT_START),
        condition=data.get("condition", ""),
        enabled=data.get("enabled", True),
    )


def field_names() -> tuple[str, ...]:
    return PATH_TYPES
