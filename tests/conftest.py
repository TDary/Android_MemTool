"""GUI 测试公共夹具：离屏渲染、隔离配置、不触碰真实 adb 与模态弹窗。"""

import os
import sys
import threading
from pathlib import Path

import pytest

# 界面测试必须离屏运行：否则 show() 会在用户屏幕上弹出窗口
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# 离屏平台默认没有字体，控件尺寸会退化、布局测量失真；
# 指定系统字体目录后，尺寸与真实屏幕上的效果一致
_WINDOWS_FONTS = r"C:\Windows\Fonts"
if sys.platform == "win32" and os.path.isdir(_WINDOWS_FONTS):
    os.environ.setdefault("QT_QPA_FONTDIR", _WINDOWS_FONTS)

# 让 tests/ 下的用例在任何工作目录下都能导入工程模块
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PyQt5 import QtCore, QtWidgets  # noqa: E402

import gui  # noqa: E402


@pytest.fixture(scope="session")
def qapp():
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    yield app


def _idle_run(self):
    """替代采集线程 / 事件监听的主循环：空转到被停止，不启动任何 adb 子进程。"""
    gate = getattr(self, "_idle_gate", None)
    if gate is None:
        gate = self._idle_gate = threading.Event()
    gate.wait(10)


def _idle_stop(self):
    gate = getattr(self, "_idle_gate", None)
    if gate is None:  # 线程尚未开始运行：先放好一个已打开的闸门
        gate = self._idle_gate = threading.Event()
    gate.set()
    self.stop_calls = getattr(self, "stop_calls", 0) + 1


@pytest.fixture
def no_adb(monkeypatch):
    """拦截 adb 访问与弹窗；返回可被测试改写的设备列表容器。

    采集线程与事件监听保留真实类（信号定义不变），只把主循环与停止
    换成不碰 adb 的空转实现。
    """
    devices = []
    for cls in (gui.CollectorThread, gui.EventWatcher):
        monkeypatch.setattr(cls, "run", _idle_run)
        monkeypatch.setattr(cls, "stop", _idle_stop)
    monkeypatch.setattr(gui.MainWindow, "_list_devices",
                        lambda self: list(devices))
    monkeypatch.setattr(gui.MemMonitor, "restart_adb",
                        staticmethod(lambda force=False: None))
    for name in ("information", "warning", "critical"):
        monkeypatch.setattr(QtWidgets.QMessageBox, name,
                            staticmethod(lambda *a, **k: QtWidgets.QMessageBox.Ok))
    monkeypatch.setattr(QtWidgets.QMessageBox, "question",
                        staticmethod(lambda *a, **k: QtWidgets.QMessageBox.Yes))
    return devices


@pytest.fixture
def settings(tmp_path):
    """每个用例独享的配置文件：绝不读写用户的真实设置。"""
    return QtCore.QSettings(str(tmp_path / "memtool_test.ini"),
                            QtCore.QSettings.IniFormat)


def make_window(settings):
    # 关闭启动时的自动检测：它由 250ms 定时器触发，会与用例自身的刷新竞态
    history_dir = Path(settings.fileName()).parent / "sessions"
    return gui.MainWindow(settings=settings, autodetect=False, history_dir=history_dir)


def close_window(w):
    w._really_quit = True
    w.on_stop()
    w.tray.hide()
    w.close()


@pytest.fixture
def window(qapp, settings, no_adb):
    """返回 (主窗口, 配置, 设备列表容器)。"""
    w = make_window(settings)
    yield w, settings, no_adb
    close_window(w)


def start_monitoring(w, devices, serials=("SERIAL_A",), package="com.example.app"):
    """勾选指定设备并开始监控（采集线程已被替换为空转线程）。"""
    devices[:] = [(s, "device") for s in serials]
    w.refresh_devices(auto_retry=False)
    for i in range(w.device_list.count()):
        w.device_list.item(i).setCheckState(QtCore.Qt.Checked)
    w.pkg_combo.setCurrentText(package)
    w.on_start()


def feed_sample(w, serial, t, pss_kb=102400.0, cpu=10.0, temp=25.0, level=80,
                **extra):
    """向主窗口注入一帧采集结果（时间 t 为相对监控开始的秒数）。"""
    data = {"time": w.start_time + t, "total_pss": pss_kb,
            "cpu_percent": cpu, "battery_temp": temp, "battery_level": level}
    data.update(extra)
    w.on_sample(serial, data)
