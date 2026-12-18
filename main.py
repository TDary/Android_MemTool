"""MemTool 入口：Android 内存实时可视化工具（基于 adb dumpsys）。"""

import sys

import pyqtgraph as pg
from PyQt5 import QtCore, QtWidgets

from gui import MainWindow
import theme


def main():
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
