# Python 版开发与打包

[返回 README](../README.md)

本仓库仅维护 Python 版的安全修复。新功能开发和相关贡献请前往 [Onomedit 主仓库](https://github.com/RepentStar/Onomeditpp)。以下说明供维护和构建 Python 版使用

## 从源码运行

项目要求 Python 3.11 或更高版本，推荐使用 [uv](https://docs.astral.sh/uv/)。核心 CLI 只依赖 Python 标准库

```bash
git clone https://github.com/RepentStar/Onomedit.git
cd Onomedit

uv sync
uv run onomedit version

uv sync --extra gui --extra dnd --extra img
uv run onomedit gui
```

从源码运行时，用 `uv run onomedit` 运行文档中的命令。Windows 上需要读取 Shell 扩展属性时，把 `--extra win` 加到所用的 `uv sync` 命令中

## 可选依赖

| Extra | 依赖           | 用途                       |
| ----- | -------------- | -------------------------- |
| `gui` | `ttkbootstrap` | 图形界面                   |
| `dnd` | `tkinterdnd2`  | GUI 文件拖拽               |
| `img` | `Pillow`       | 可选图片信息能力           |
| `win` | `pywin32`      | Windows Shell 扩展属性读取 |

## 项目结构

| 目录                                         | 用途                         |
| -------------------------------------------- | ---------------------------- |
| [`src/onomedit/core`](../src/onomedit/core/) | 路径收集、规则、重命名与恢复 |
| [`src/onomedit/gui`](../src/onomedit/gui/)   | 图形界面、设置与确认窗口     |
| [`scripts`](../scripts/)                     | 打包脚本与冒烟检查           |
| [`tests`](../tests/)                         | 自动化测试                   |

## 代码风格

格式化工具为 [ruff](https://docs.astral.sh/ruff/)

```bash
uv run ruff check src tests scripts        # lint 检查
uv run ruff check --fix src tests scripts  # 自动修复
uv run ruff format src tests scripts       # 格式化
```

## 检查与测试

```bash
uv sync --extra gui --extra dnd
uv run pytest
uv run python scripts/smoke_test.py
pwsh scripts/e2e_cli.ps1
uv run python scripts/gui_smoke.py
uv run python scripts/clipboard_check.py
```

## Windows 发布构建

在 Windows 上使用 Nuitka 构建发布版，默认产出全部三个版本

```powershell
uv sync --extra gui --extra dnd --extra img
pwsh scripts/build_nuitka.ps1              # 全部： full + cli + gui
pwsh scripts/build_nuitka.ps1 -Target cli  # 只构建纯 cli 版
```

| 目标   | 入口                                                            | 产物                    | 控制台 |
| ------ | --------------------------------------------------------------- | ----------------------- | ------ |
| `full` | [`scripts/nuitka_entry.py`](../scripts/nuitka_entry.py)         | `dist\onomedit.exe`     | 有     |
| `cli`  | [`scripts/nuitka_entry.py`](../scripts/nuitka_entry.py)         | `dist\onomedit-cli.exe` | 有     |
| `gui`  | [`scripts/nuitka_entry_gui.py`](../scripts/nuitka_entry_gui.py) | `dist\onomedit-gui.exe` | 无     |
