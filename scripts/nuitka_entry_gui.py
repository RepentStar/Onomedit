"""Nuitka 打包入口（GUI 版）：不经过 CLI，直接启动图形界面。

配合 ``--windows-console-mode=disable`` 使用，产物 ``onomedit-gui.exe`` 双击
运行时不会弹出控制台窗口。
"""

import sys

from onomedit.gui.app import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
