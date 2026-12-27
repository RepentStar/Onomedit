"""环境变量引擎：``<n>`` ``<d>`` 等占位符替换。

- ``<n>`` 计数跨文件延续，按 (起始, 位数, 步长) 整组共享计数。
- 日期格式直接 token 替换，不经过二次格式化。
- ``<r>`` / ``<rg>`` 每处独立；``<clip>`` 仅单行剪贴板替换，多行跳过。
"""

from __future__ import annotations

import datetime
import os
import random
import uuid

# 变量名 → 参数个数（n=3：起始/位数/步长；d/t/tc=1：格式；其余 0）
VAR_ARITY = {
    "n": 3,
    "d": 1,
    "t": 1,
    "tc": 1,
    "f": 0,
    "p": 0,
    "r": 0,
    "rg": 0,
    "clip": 0,
}

DEFAULT_DATE_FORMAT = "yyyy-MM-dd HH:mm:ss"


class EnvContext:
    """展开上下文：当前文件路径、剪贴板文本。"""

    __slots__ = ("clip_text", "file")

    def __init__(self, file: str = "", clip_text: str | None = None):
        self.file = file
        self.clip_text = clip_text


class EnvVars:
    """批次级环境变量引擎：计数状态跨文件延续（同批共享一个实例）。"""

    def __init__(self) -> None:
        self._counters: dict[tuple[int, int, int], int] = {}

    def expand(self, text: str, *, context: EnvContext | None = None) -> str:
        if "<" not in text:
            return text
        out: list[str] = []
        i = 0
        n = len(text)
        while i < n:
            ch = text[i]
            if ch != "<":
                out.append(ch)
                i += 1
                continue
            close = text.find(">", i + 1)
            if close == -1:
                out.append(text[i:])
                break
            name = text[i + 1 : close]
            arity = VAR_ARITY.get(name)
            if arity is None:
                # 不是已知变量：原样保留 `<`，继续扫描
                out.append("<")
                i += 1
                continue
            args: list[str] = []
            pos = close + 1
            ok = True
            for k in range(arity):
                semi = text.find(";", pos)
                if semi == -1:
                    if k == arity - 1:
                        args.append(text[pos:])
                        pos = len(text)
                    else:
                        ok = False
                        break
                else:
                    args.append(text[pos:semi])
                    pos = semi + 1
            if not ok:
                out.append("<")
                i += 1
                continue
            replacement = self._build(name, args, context)
            if replacement is None:
                # 无法解析/不适用（如多行剪贴板）：原样保留
                out.append("<")
                i += 1
                continue
            out.append(replacement)
            i = pos
        return "".join(out)

    def _build(self, name: str, args: list[str], ctx: EnvContext | None) -> str | None:
        if name == "n":
            return self._build_number(args)
        if name == "d":
            return self._build_date(args)
        if name in ("t", "tc"):
            return self._build_file_date(name, args, ctx)
        if name == "f":
            return self._file_parent(ctx)
        if name == "p":
            return self._package_parent(ctx)
        if name == "r":
            return f"{random.randint(0, 99999999):08d}"
        if name == "rg":
            return str(uuid.uuid4())
        if name == "clip":
            return self._clipboard(ctx)
        return None

    def _build_number(self, args: list[str]) -> str | None:
        try:
            start, width, step = (int(value.strip()) for value in args[:3])
        except (ValueError, IndexError):
            return None
        width, step = max(width, 1), max(step, 1)
        key = (start, width, step)
        current = self._counters.get(key)
        current = start if current is None else current + step
        self._counters[key] = current
        return f"{current:0{width}d}"

    @staticmethod
    def _pattern(args: list[str]) -> str:
        return args[0] if args and args[0] else DEFAULT_DATE_FORMAT

    def _build_date(self, args: list[str]) -> str:
        return format_date(self._pattern(args), datetime.datetime.now())

    def _build_file_date(
        self, name: str, args: list[str], ctx: EnvContext | None
    ) -> str:
        if not ctx or not ctx.file:
            return ""
        try:
            st = os.stat(ctx.file)
        except OSError:
            return ""
        timestamp = st.st_mtime if name == "t" else st.st_ctime
        return format_date(
            self._pattern(args), datetime.datetime.fromtimestamp(timestamp)
        )

    @staticmethod
    def _file_parent(ctx: EnvContext | None) -> str:
        if not ctx or not ctx.file:
            return ""
        return os.path.basename(os.path.dirname(ctx.file))

    @staticmethod
    def _package_parent(ctx: EnvContext | None) -> str:
        if not ctx or not ctx.file:
            return ""
        directory = os.path.dirname(ctx.file)
        while directory:
            base = os.path.basename(directory)
            if base and not base.startswith("."):
                return base
            parent = os.path.dirname(directory)
            if parent == directory:
                break
            directory = parent
        return ""

    @staticmethod
    def _clipboard(ctx: EnvContext | None) -> str | None:
        clip = ctx.clip_text if ctx else None
        if clip is None or "\n" in clip or "\r" in clip:
            return None
        return clip


def format_date(pattern: str, dt: datetime.datetime) -> str:
    """按原版语法（yyyy/MM/dd/HH/mm/ss 等）一次到位格式化。"""
    if not pattern:
        pattern = DEFAULT_DATE_FORMAT
    # 长 token 在前，避免子串误替换（yyyy 先于 yy、MM 先于 M …）
    repls = [
        ("yyyy", f"{dt.year:04d}"),
        ("yy", f"{dt.year % 100:02d}"),
        ("MM", f"{dt.month:02d}"),
        ("M", str(dt.month)),
        ("dd", f"{dt.day:02d}"),
        ("d", str(dt.day)),
        ("HH", f"{dt.hour:02d}"),
        ("H", str(dt.hour)),
        ("hh", f"{dt.hour % 12 or 12:02d}"),
        ("h", str(dt.hour % 12 or 12)),
        ("mm", f"{dt.minute:02d}"),
        ("m", str(dt.minute)),
        ("ss", f"{dt.second:02d}"),
        ("s", str(dt.second)),
        ("fff", f"{dt.microsecond // 1000:03d}"),
    ]
    out = pattern
    for tok, val in repls:
        out = out.replace(tok, val)
    return out
