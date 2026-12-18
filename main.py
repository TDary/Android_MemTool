"""MemTool 入口：Android 内存实时可视化工具（基于 adb dumpsys）。"""

import sys

import pyqtgraph as pg
from PyQt5 import QtCore, QtWidgets

from gui import MainWindow
from mem_monitor import adb_version, find_adb
import theme


def check_adb(report_path=None):
    """自检 adb：确认能找到并运行，返回退出码（0 表示通过），不创建任何窗口。

    打包后的程序没有控制台，可以把结果写入 report_path 指定的文件。
    """
    try:
        adb = find_adb()
        ok, output = adb_version()
        detail = "adb 路径：%s\nadb version：%s" % (adb, output)
    except Exception as exc:  # noqa: BLE001
        ok, detail = False, str(exc)
    report = "MemTool adb 自检：%s\n%s\n" % ("通过" if ok else "未通过", detail)
    if report_path:
        with open(report_path, "w", encoding="utf-8") as stream:
            stream.write(report)
    print(report, end="")
    return 0 if ok else 1


def main():
    argv = sys.argv[1:]
    if "--check-adb" in argv:
        index = argv.index("--check-adb")
        report = argv[index + 1] if index + 1 < len(argv) else None
        sys.exit(check_adb(report))

    QtWidgets.QApplication.setAttribute(QtCore.Qt.ApplicationAttribute.AA_EnableHighDpiScaling, True)
    QtWidgets.QApplication.setAttribute(QtCore.Qt.ApplicationAttribute.AA_UseHighDpiPixmaps, True)

    app = QtWidgets.QApplication(sys.argv)
    app.setApplicationName("MemTool")
    theme.apply(app)
    # foreground 决定图例文字默认颜色；图表背景由 PlotPanel 自行指定
    pg.setConfigOptions(foreground=theme.PLOT_FG, antialias=True)

    window = MainWindow()
    window.show()
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
