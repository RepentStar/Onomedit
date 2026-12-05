# Nuitka 打包脚本（Windows）：产物 dist\onomedit-gui.exe / dist\onomedit.exe / dist\onomedit-cli.exe
# 在 uv 环境中打包：nuitka/zstandard 为 dev 依赖（uv sync 后即可用）
param(
    [ValidateSet("all", "gui", "full", "cli")]
    [string]$Target = "all"
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$commonArgs = @(
    "--onefile",
    "--assume-yes-for-downloads",
    "--windows-icon-from-ico=src/onomedit/gui/assets/onomedit.ico",
    "--output-dir=dist"
)

$guiArgs = @(
    "--enable-plugin=tk-inter",
    "--include-package=onomedit",
    "--include-data-files=src/onomedit/gui/assets/onomedit.png=onomedit/gui/assets/onomedit.png",
    "--include-package=ttkbootstrap",
    "--include-package-data=ttkbootstrap",
    "--include-package=tkinterdnd2",
    "--include-package-data=tkinterdnd2",
    "--include-package=PIL"
)

$targets = if ($Target -eq "all") { @("gui", "full", "cli") } else { @($Target) }

foreach ($name in $targets) {
    switch ($name) {
        "gui" {
            # 纯 GUI：禁用控制台，双击不弹终端窗口
            $nuitkaArgs = $commonArgs + $guiArgs + @(
                "--windows-console-mode=disable",
                "--output-filename=onomedit-gui.exe",
                "scripts/nuitka_entry_gui.py"
            )
            $output = "dist\onomedit-gui.exe"
        }
        "full" {
            $nuitkaArgs = $commonArgs + $guiArgs + @(
                "--windows-console-mode=force",
                "--output-filename=onomedit.exe",
                "scripts/nuitka_entry.py"
            )
            $output = "dist\onomedit.exe"
        }
        "cli" {
            # 最小版：纯 CLI（不含 GUI 依赖）
            $nuitkaArgs = $commonArgs + @(
                "--nofollow-import-to=onomedit.gui,ttkbootstrap,tkinterdnd2,PIL",
                "--windows-console-mode=force",
                "--output-filename=onomedit-cli.exe",
                "scripts/nuitka_entry.py"
            )
            $output = "dist\onomedit-cli.exe"
        }
    }

    Write-Host "== Nuitka 打包开始: $name =="
    uv run python -m nuitka @nuitkaArgs
    if ($LASTEXITCODE -ne 0) { throw "Nuitka 打包失败: $name" }

    Write-Host "打包完成: $output"
    Write-Host ""
}
