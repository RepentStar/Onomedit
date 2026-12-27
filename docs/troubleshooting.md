# 常见问题

[返回 README](../README.md)

## 编辑器一闪而过，没有等待保存

```powershell
onomedit config set-editor code -w
onomedit config set multi_tab true
onomedit config set editor_timeout 600
```

## 提示编辑后的行数不一致

编辑器中新增或删除了行。确保每个原始项目仍有且只有一行；要跳过项目应在 GUI 确认窗口取消选择

## glob 没匹配到文件

检查当前目录、引号和模式。跨平台匹配多种扩展名可并列传入 `"*.jpg" "*.png"`。搜索多层目录时使用 `"**/*.jpg"` 或 `-r "*.jpg"`

## 管道输入无法解析

PowerShell 的 `Get-ChildItem` 默认输出对象，交给原生命令时可能变为含表头的文本。使用 `ForEach-Object FullName`，或先进入目标目录再用 `-Name`

## 想包含隐藏文件，但 `--exclude` 只能追加排除

```powershell
onomedit config set exclude.hidden false
# 完成后可恢复：onomedit config set exclude.hidden true
```

## GUI 无法启动或无法拖拽

发布版请使用完整版 `onomedit.exe` 或 `onomedit-gui.exe`。从源码运行时，安装 GUI 和拖拽依赖后再启动

```bash
uv sync --extra gui --extra dnd
uv run onomedit gui
```

只缺拖拽依赖时，仍可用按钮或剪贴板添加路径

## 收集调试日志（`--debug`）

遇到编辑器等待异常、文件过滤结果不符合预期、重命名或恢复失败等问题时，可在命令前或后加上 `--debug` 复现：

```powershell
# CLI：实时打印到 stderr 并追加写入配置目录 debug.log（stdout 保持纯净）
onomedit rename "*.jpg" --dry-run --debug

# 完整版 GUI（附带 stderr 与 debug.log）
onomedit --debug

# 纯 GUI 版（仅写入 debug.log，不弹控制台）
onomedit-gui.exe --debug
```

调试日志默认写入配置目录中的 `debug.log`（Windows 下为 `%APPDATA%\Onomedit\debug.log`，macOS 下为 `~/Library/Application Support/Onomedit/debug.log`，Linux 下为 `${XDG_CONFIG_HOME:-~/.config}/Onomedit/debug.log`），每次会话以 `=== session start:` / `=== session end:` 标记并实时刷盘。Windows 下可在另一终端实时查看：

```powershell
Get-Content "$env:APPDATA\Onomedit\debug.log" -Wait
```

未传 `--debug` 时不会创建 `debug.log`。日志仅记录路径、计数与状态等诊断信息，不会记录剪贴板原始文本内容
