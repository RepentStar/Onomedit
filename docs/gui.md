# GUI 使用说明

[返回 README](../README.md)

```powershell
onomedit gui

# 双击完整版，或不带参数运行，也会打开 GUI
onomedit
```

## 主窗口

- 添加多个文件、文件夹、剪贴板路径和可选文件拖拽
- 设置路径类型、目录展开开关和 1–99 层深度
- 使用“开始（打开编辑器）”“直接应用规则（跳过编辑器）”或“预览（进入重命名确认）”
- 使用“恢复上次”和完整设置窗口

列表显示顺序就是写入编辑器的顺序。设置窗口改变排序后，主列表会刷新

默认启用 `respect_gitignore`。添加文件夹后，展开列表会过滤其所属 Git 仓库忽略的文件和目录；深度 `0` 时检查文件夹本身。通过 `onomedit config set respect_gitignore false` 可默认关闭，重启 GUI 后生效

## 预览与确认

“预览”显示只读计划。执行入口的确认项默认全选，支持全选、全不选、双击切换单行选择，并可按配置显示差异和编辑距离。窗口优先显示相对于公共目录的路径，执行时使用完整路径。全部成功后，确认窗口自动关闭

## 确认和退出设置

普通批次默认在编辑后直接执行，完成后退出。模板批次始终进入确认窗口。用下面的命令让普通批次也逐项确认，并在重命名后保持窗口打开

```powershell
onomedit config set skip_confirmation false
onomedit config set exit_after false
```
