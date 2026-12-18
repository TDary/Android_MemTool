"""MemTool 主界面：多设备并行内存/CPU 监控、场景标记、事件标注。"""

import json
import math
import time
from collections import deque
from pathlib import Path

import numpy as np
from PyQt5 import QtCore, QtGui, QtWidgets

from events_watcher import EventWatcher
from exporters import LABELS, UNITS
from mem_monitor import (ALL_KEYS, CPU_KEYS, MEM_KEYS, AdbNotFoundError, AppNotRunningError,
                         MemMonitor, validate_package)
from plot_panel import ALERT_COLOR, PlotPanel
from session_health import SessionHealth
from session_store import SessionStore
from theme import ASSET_DIR

# 左轴指标（内存 MB）：key, 显示名, 颜色 —— 单设备模式显示全部
LEFT_METRICS = [
    ("total_pss", "Total PSS", "#65dec9"),
    ("total_rss", "Total RSS", "#ffb86a"),
    ("java_heap", "Java Heap", "#b6db76"),
    ("native_heap", "Native Heap", "#73b4ff"),
    ("graphics", "Graphics", "#c9a0ff"),
    ("code", "Code", "#ff93ae"),
    ("stack", "Stack", "#d4b298"),
]

# 右轴指标：CPU% 用白色，规范化 CPU 用金色虚线，温度用蓝灰色，与内存曲线区分。
RIGHT_METRICS = [
    ("cpu_percent", "CPU%", "#ffffff"),
    ("cpu_norm", "CPU 规范化", "#ffd35c"),
    ("battery_temp", "电池温度", "#607d8b"),
]

# 以虚线绘制的指标：同一张图里并列显示两种 CPU 口径时一眼可分
DASHED_METRICS = frozenset({"cpu_norm"})

CPU_TOOLTIPS = {
    "cpu_percent": "未规范化 CPU 利用率：进程（含同名子进程和全部线程）的 CPU 时间增量 ÷ 采样间隔，"
                   "单核 = 100%，多线程可超过 100%。\n与 top、dumpsys cpuinfo、Android Studio 的口径一致。",
    "cpu_norm": "规范化 CPU 利用率：CPU% ×（各核当前频率之和 ÷ 各核最高频率之和），"
                "每个采样间隔内多次读取频率并按 CPU 时间加权。\n"
                "与 PerfDog 的 CPU Usage (Normalized) 同口径，用来衡量降频时的性能消耗；"
                "设备不开放频率节点时显示「—」。",
}

# 设备指标表格的固定指标列，依次排在「设备」列之后；其后是「采样」列和用户添加的指标列
TABLE_METRICS = ("total_pss", "cpu_percent", "cpu_norm", "battery_temp", "battery_level")
TABLE_FIXED_COLUMNS = 2 + len(TABLE_METRICS)

METRICS = LEFT_METRICS + RIGHT_METRICS  # 曲线显隐复选框（指标级）

# 多设备对比模式下每台设备的曲线配色
DEVICE_COLORS = [color for _, _, color in LEFT_METRICS]

HISTORY_LEN = 3600  # 缓存的历史数据点数（1s 间隔约 1 小时）

APP_VERSION = "2.10.0"

# 卡片边框以内的水平留白；折叠卡片的外层布局占用其中 2px。
CARD_GUTTER = 14

# 泄漏启发式：120s 窗口内 PSS 线性增速超过 3 MB/min 视为疑似泄漏
LEAK_WINDOW_SEC = 120.0
LEAK_MIN_SAMPLES = 20  # 同时要求覆盖至少 96 秒；允许 3 秒采样及 dumpsys 耗时
LEAK_RATE_MB_MIN = 3.0


def _short(serial):
    return serial[:8] if len(serial) > 8 else serial


def _setting_bool(settings, key, default=True):
    """稳健读取布尔型配置。

    QSettings 在不同平台/后端返回的类型不一致：同一个值可能读回
    int(1)、bool(True) 或 str("1")，直接与字符串比较会全部判为 False。
    """
    value = settings.value(key, None)
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _as_number(value):
    """把配置里读到的值安全地转成浮点数；无法解析时返回 0。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _menu_action(menu, text, data=None, enabled=True):
    """向菜单追加一项并返回该动作；菜单里的分组说明以禁用项呈现。"""
    action = QtWidgets.QAction(text, menu)
    action.setData(data)
    action.setEnabled(enabled)
    menu.addAction(action)
    return action


def _collapsible_card(title, expanded):
    """创建整行可点击的折叠卡片，返回卡片、标题按钮和内容布局。"""
    card = QtWidgets.QFrame()
    card.setObjectName("sectionCard")
    section = QtWidgets.QVBoxLayout(card)
    section.setContentsMargins(2, 2, 2, 2)
    section.setSpacing(0)
    toggle = QtWidgets.QPushButton()
    toggle.setObjectName("sectionToggle")
    toggle.setCheckable(True)
    toggle.setAccessibleName(title)
    toggle.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
    toggle.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Minimum)
    title_row = QtWidgets.QHBoxLayout(toggle)
    inner_gutter = CARD_GUTTER - section.contentsMargins().right()
    title_row.setContentsMargins(inner_gutter, 6, inner_gutter, 6)
    heading = QtWidgets.QLabel(title)
    heading.setObjectName("sectionTitle")
    hint = QtWidgets.QLabel()
    hint.setObjectName("sectionAction")
    for label in (heading, hint):
        label.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    title_row.addWidget(heading)
    title_row.addStretch()
    title_row.addWidget(hint)
    toggle.setMinimumHeight(max(36, heading.sizeHint().height() + 14))
    section.addWidget(toggle)

    body = QtWidgets.QWidget()
    content = QtWidgets.QVBoxLayout(body)
    content.setContentsMargins(inner_gutter, 8, inner_gutter, 10)
    content.setSpacing(8)
    section.addWidget(body)

    def show_body(checked):
        body.setVisible(checked)
        hint.setText("收起  ▴" if checked else "展开  ▾")
        toggle.setAccessibleDescription("已展开" if checked else "已收起")

    toggle.setChecked(expanded)
    show_body(expanded)
    toggle.toggled.connect(show_body)
    return card, toggle, content


class StatusChip(QtWidgets.QLabel):
    """顶部状态灯：用动态属性驱动主题颜色。"""

    def __init__(self, text="", state="idle", parent=None):
        super().__init__(parent)
        self.setObjectName("statusChip")
        self.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.setSizePolicy(QtWidgets.QSizePolicy.Preferred, QtWidgets.QSizePolicy.Fixed)
        self.setMinimumHeight(30)
        self.set_status(state, text)

    def set_status(self, state, text, detail=""):
        self.setProperty("state", state)
        self.setText("●  " + text)
        self.setToolTip(detail or text)
        # 动态属性改变后主动刷新 QSS
        style = self.style()
        if style is not None:
            style.unpolish(self)
            style.polish(self)
        self.update()


class SessionReadouts(QtWidgets.QWidget):
    """单设备显示最新值，多设备显示各台最近一次采样的范围。"""

    FIELDS = (("total_pss", "Total PSS", "MB"), ("cpu_percent", "CPU 占用", "%"),
              ("cpu_norm", "CPU 规范化", "%"), ("battery_temp", "电池温度", "℃"))

    def __init__(self, parent=None):
        super().__init__(parent)
        row = QtWidgets.QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(10)
        self.values = {}
        self.headings = {}
        for key, label, unit in self.FIELDS:
            card = QtWidgets.QFrame()
            card.setObjectName("metricCard")
            card.setToolTip(CPU_TOOLTIPS.get(key, ""))
            layout = QtWidgets.QVBoxLayout(card)
            layout.setContentsMargins(14, 7, 14, 8)
            layout.setSpacing(0)
            heading = QtWidgets.QLabel(label)
            heading.setObjectName("secondaryText")
            value = QtWidgets.QLabel("—")
            value.setObjectName("metricValue")
            value.setAccessibleName("%s（%s）" % (label, unit))
            layout.addWidget(heading)
            layout.addWidget(value)
            row.addWidget(card, 1)
            self.headings[key], self.values[key] = heading, value

    def refresh(self, sessions, waiting=()):
        for key, label, unit in self.FIELDS:
            latest = [sd["data"][key][-1] for serial, sd in sessions.items()
                      if sd["samples"] and serial not in waiting and math.isfinite(sd["data"][key][-1])]
            scope = "最新值" if len(sessions) == 1 else "各机最新范围 · %d/%d 台" % (len(latest), len(sessions))
            self.headings[key].setText("%s  /  %s    ·    %s" % (label, unit, scope))
            if not latest:
                text = "—"
            elif len(latest) == 1:
                text = "%.1f" % latest[0]
            else:
                text = "%.1f – %.1f" % (min(latest), max(latest))
            self.values[key].setText(text)


class CollectorThread(QtCore.QThread):
    """单设备采集线程：一个会话一个实例，可多实例并行。"""

    sample_ready = QtCore.pyqtSignal(str, dict)  # (serial, data)
    error = QtCore.pyqtSignal(str, str)          # (serial, message)
    app_waiting = QtCore.pyqtSignal(str, str)
    failed_limit = QtCore.pyqtSignal(str, str)   # 达到重试上限，不再自动恢复

    def __init__(self, serial, monitor, parent=None):
        super().__init__(parent)
        self.serial = serial or ""
        self.monitor = monitor

    def run(self):
        m = self.monitor
        m.running = True
        consecutive_errors = 0
        try:
            m.start_stream()
        except Exception as exc:  # noqa: BLE001
            self.error.emit(self.serial, str(exc))
            m.stop_stream()
            m.running = False
            return
        while m.running:
            try:
                data = m.read_sample()
                data["time"] = time.monotonic()
                consecutive_errors = 0
                self.sample_ready.emit(self.serial, data)
            except AppNotRunningError as exc:
                consecutive_errors = 0
                if m.running:
                    self.app_waiting.emit(self.serial, str(exc))
            except Exception as exc:  # noqa: BLE001
                if not m.running:  # 主动停止造成的中断，不当作错误
                    break
                consecutive_errors += 1
                self.error.emit(self.serial, str(exc))
                if consecutive_errors >= 5:
                    self.failed_limit.emit(self.serial, "连续失败 5 次：%s；请检查连接后重新开始采集" % exc)
                    break
            # 运行中修改了采样间隔：重启采样流以应用新间隔
            if m.restart_flag:
                m.restart_flag = False
                m.stop_stream()
                try:
                    m.start_stream()
                except Exception as exc:  # noqa: BLE001
                    self.error.emit(self.serial, str(exc))
                    break
        m.stop_stream()
        m.running = False

    def stop(self):
        self.monitor.running = False
        # 立即断开采样流，让阻塞中的 readline 马上返回，无需等下一帧
        self.monitor.stop_stream()


class MainWindow(QtWidgets.QMainWindow):
    def __init__(self, settings=None, autodetect=True, history_dir=None):
        super().__init__()
        self.setWindowTitle("MemTool v%s - Android 内存/CPU 多设备监控" % APP_VERSION)
        # 默认尺寸需容纳空闲状态的全部区域（控制条、设备与图表、分析、指标表格）
        self.resize(1240, 860)

        # 可注入配置对象：测试用临时配置，避免读写用户的真实设置
        self.settings = settings or QtCore.QSettings("MemTool", "MemTool")
        self.history_dir = (Path(history_dir) if history_dir is not None else
                            Path(QtCore.QStandardPaths.writableLocation(
                                QtCore.QStandardPaths.GenericDataLocation)) / "MemTool" / "sessions")
        self._archive_finished = False

        self.sessions = {}      # serial -> {"monitor","thread","watcher"}
        self.session_data = {}  # serial -> {"times","data","pss_history","leak_warned","samples"}
        self.monitored = []     # 本次监控的设备序列号
        self.session_package = ""
        self._archive = None
        self._health = SessionHealth()
        self._listed_connection = ("idle", "ADB 未检测", "")
        self._table_row = {}    # serial -> 表格行号
        self.start_time = 0.0
        self.sample_count = 0

        self.alert_active = set()
        self.markers = []       # [(t, label)] 全局共享
        self.events = []        # [(serial, type, message, t)]
        self.event_counts = {"gc": 0, "anr": 0, "crash": 0}
        self._extra_metrics = []  # 设备指标表格的动态列（key 列表）

        self._really_quit = False
        self._build_ui()
        self._build_tray()
        # 窗口显示后自动检测设备，状态灯无需等待用户手动刷新
        if autodetect:
            QtCore.QTimer.singleShot(250, self.refresh_devices)

    # ---------------- UI 构建 ----------------
    def _build_ui(self):
        central = QtWidgets.QWidget()
        central.setObjectName("workspace")
        self.setCentralWidget(central)
        root = QtWidgets.QVBoxLayout(central)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(14)
        self.main_layout = root

        header = QtWidgets.QHBoxLayout()
        header.setSpacing(8)
        # 顶栏没有卡片边框，补上 1px，与下方操作栏和表格内容的右缘对齐。
        header.setContentsMargins(0, 0, CARD_GUTTER + 1, 0)
        mark = QtWidgets.QLabel("M")
        mark.setObjectName("brandMark")
        mark.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        mark.setFixedSize(44, 44)
        header.addWidget(mark)
        title_box = QtWidgets.QVBoxLayout()
        title_box.setSpacing(0)
        title = QtWidgets.QLabel("MemTool")
        title.setObjectName("pageTitle")
        subtitle = QtWidgets.QLabel("Android 性能工作台   /   内存与 CPU")
        subtitle.setObjectName("pageSubtitle")
        title_box.addWidget(title)
        title_box.addWidget(subtitle)
        header.addLayout(title_box)
        header.addStretch(1)
        history_btn = QtWidgets.QPushButton("会话记录")
        history_btn.setObjectName("menuButton")
        history_menu = QtWidgets.QMenu(history_btn)
        history_menu.addAction("历史回放…", self.on_history)
        history_menu.addAction("按场景对比两次会话…", self.on_compare)
        history_btn.setMenu(history_menu)
        header.addWidget(history_btn)
        self.connection_chip = StatusChip("ADB 未检测", "idle")
        self.monitor_chip = StatusChip("采集空闲", "idle")
        header.addWidget(self.connection_chip)
        header.addWidget(self.monitor_chip)
        tools_btn = QtWidgets.QPushButton("设备工具")
        tools_btn.setObjectName("menuButton")
        tools_btn.setIcon(QtGui.QIcon(str(ASSET_DIR / "device-tools.svg")))
        tools_btn.setIconSize(QtCore.QSize(16, 16))
        tools_btn.setToolTip("刷新设备、无线连接或重启 ADB")
        tools = QtWidgets.QMenu(tools_btn)
        tools.addAction("刷新设备", lambda: self.refresh_devices())
        tools.addAction("无线连接", self.on_wireless_connect)
        tools.addSeparator()
        tools.addAction("重启 ADB…", self.on_restart_adb)
        tools_btn.setMenu(tools)
        header.addWidget(tools_btn)
        root.addLayout(header)

        control_group = QtWidgets.QFrame()
        control_group.setObjectName("commandBar")
        control = QtWidgets.QHBoxLayout(control_group)
        control.addWidget(QtWidgets.QLabel("目标应用"))
        self.pkg_combo = QtWidgets.QComboBox()
        self.pkg_combo.setEditable(True)
        self.pkg_combo.setMinimumWidth(220)
        self.pkg_combo.setInsertPolicy(QtWidgets.QComboBox.NoInsert)
        editor = self.pkg_combo.lineEdit()
        if editor is not None:
            editor.setPlaceholderText("选择或输入应用包名")
        self.pkg_combo.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Fixed)
        control.addWidget(self.pkg_combo, 1)
        refresh_pkg_btn = QtWidgets.QPushButton("刷新应用")
        refresh_pkg_btn.clicked.connect(self.refresh_packages)
        control.addWidget(refresh_pkg_btn)

        control.addSpacing(16)
        control.addWidget(QtWidgets.QLabel("采样间隔:"))
        self.interval_combo = QtWidgets.QComboBox()
        self.interval_combo.addItems(["0.5", "1.0", "2.0", "3.0"])
        self.interval_combo.setCurrentText(self.settings.value("interval", "1.0"))
        self.interval_combo.currentTextChanged.connect(self._on_interval_changed)
        control.addWidget(self.interval_combo)
        control.addWidget(QtWidgets.QLabel("秒"))

        control.addSpacing(8)
        self.start_btn = QtWidgets.QPushButton("开始监控")
        self.start_btn.setObjectName("primaryButton")
        self.start_btn.clicked.connect(self.on_start)
        control.addWidget(self.start_btn)
        self.stop_btn = QtWidgets.QPushButton("停止")
        self.stop_btn.setObjectName("dangerButton")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self.on_stop)
        control.addWidget(self.stop_btn)
        control.setSpacing(10)
        control.setContentsMargins(CARD_GUTTER, 9, CARD_GUTTER, 9)
        root.addWidget(control_group)
        self.readouts = SessionReadouts()
        self.readouts.hide()
        root.addWidget(self.readouts)

        # 设备列表（多选）+ 图表：分为两个卡片区，视觉层次更清楚
        chart_row = QtWidgets.QHBoxLayout()
        self.device_group = QtWidgets.QGroupBox("在线设备")
        device_layout = QtWidgets.QVBoxLayout(self.device_group)
        device_layout.setContentsMargins(10, 6, 10, 10)
        device_layout.setSpacing(6)
        self.device_list = QtWidgets.QListWidget()
        # 宽度需容下复选框 + 16 位序列号或 20 位的无线地址
        self.device_list.setFixedWidth(216)
        self.device_list.setToolTip("勾选要并行监控的设备")
        hint = QtWidgets.QLabel("勾选设备可并行对比")
        hint.setObjectName("secondaryText")
        device_layout.addWidget(hint)
        device_layout.addWidget(self.device_list, 1)
        refresh_dev_btn = QtWidgets.QPushButton("刷新设备")
        refresh_dev_btn.clicked.connect(lambda: self.refresh_devices())
        device_layout.addWidget(refresh_dev_btn)
        chart_row.addWidget(self.device_group)

        plot_group = QtWidgets.QGroupBox("实时趋势")
        plot_layout = QtWidgets.QVBoxLayout(plot_group)
        plot_layout.setContentsMargins(8, 10, 8, 8)
        self.plot_panel = PlotPanel()
        plot_layout.addWidget(self.plot_panel)
        chart_row.addWidget(plot_group, stretch=1)
        root.addLayout(chart_row, stretch=1)

        # 曲线显隐选择（指标级，作用于所有设备）
        curves = QtWidgets.QGridLayout()
        curves.setHorizontalSpacing(14)
        curves.setVerticalSpacing(6)
        self.curve_checks = {}
        for row, (caption, metrics) in enumerate((("内存曲线", LEFT_METRICS),
                                                  ("系统曲线", RIGHT_METRICS))):
            label = QtWidgets.QLabel(caption)
            label.setObjectName("secondaryText")
            curves.addWidget(label, row, 0)
            for col, (key, name, _) in enumerate(metrics, 1):
                check = QtWidgets.QCheckBox(name)
                check.setChecked(key != "battery_temp")
                check.setToolTip(CPU_TOOLTIPS.get(key, ""))
                check.toggled.connect(
                    lambda checked, k=key: self.plot_panel.set_metric_visible(k, checked))
                self.curve_checks[key] = check
                curves.addWidget(check, row, col)
        curves.setColumnStretch(len(LEFT_METRICS) + 1, 1)
        self.follow_check = QtWidgets.QCheckBox("跟随最新")
        self.follow_check.setChecked(True)
        self.follow_check.setToolTip(
            "开启：图表以固定的时间窗口跟随最新数据，默认显示最近 60 秒；\n"
            "手动缩放/平移后会自动取消跟随，保留你的视图；\n"
            "重新勾选时沿用缩放后的时间跨度（不小于 10 秒）")
        self.follow_check.toggled.connect(
            lambda checked: self.plot_panel.set_follow(checked))
        self.plot_panel.follow_changed.connect(self._on_follow_changed)
        curves.addWidget(self.follow_check, 1, len(RIGHT_METRICS) + 1)

        # 阈值告警
        alert_row = QtWidgets.QHBoxLayout()
        self.alert_enable = QtWidgets.QCheckBox("阈值告警")
        self.alert_metric = QtWidgets.QComboBox()
        for key, label, _color in LEFT_METRICS:
            self.alert_metric.addItem(label, key)
        self.alert_value = QtWidgets.QLineEdit("0")
        self.alert_value.setPlaceholderText("阈值")
        self.alert_value.setMaximumWidth(90)
        self.alert_status = QtWidgets.QLabel("")
        alert_row.addWidget(self.alert_enable)
        alert_row.addWidget(self.alert_metric)
        alert_row.addWidget(self.alert_value)
        alert_row.addWidget(QtWidgets.QLabel("MB"))
        alert_row.addWidget(self.alert_status)
        alert_row.addStretch(1)

        self.alert_metric.currentIndexChanged.connect(self._reset_alert_style)
        self.alert_enable.toggled.connect(
            lambda checked: self._reset_alert_style() if not checked else None
        )

        # 场景标记 / 事件
        marker_row = QtWidgets.QHBoxLayout()
        marker_row.addWidget(QtWidgets.QLabel("场景标记:"))
        self.marker_edit = QtWidgets.QLineEdit()
        self.marker_edit.setPlaceholderText("输入标签（如：登录前），回车或点按钮打点（对所有设备生效）")
        self.marker_edit.returnPressed.connect(self.on_mark_scene)
        marker_row.addWidget(self.marker_edit, stretch=1)
        mark_btn = QtWidgets.QPushButton("打标记")
        mark_btn.clicked.connect(self.on_mark_scene)
        marker_row.addWidget(mark_btn)
        # 指标列管理入口：监控专注模式下表格隐藏，也可查看/添加指标列
        self.metric_col_btn = QtWidgets.QPushButton("指标列")
        self.metric_col_btn.setToolTip("添加 / 移除指标列（不依赖表格可见性）")
        self.metric_col_btn.clicked.connect(self.on_add_metric_column)
        marker_row.addWidget(self.metric_col_btn)
        self.event_label = QtWidgets.QLabel("GC 0 | ANR 0 | Crash 0")
        self.event_label.setStyleSheet("color: #9aa0a8;")
        marker_row.addWidget(self.event_label)
        self.leak_status = QtWidgets.QLabel("")
        self.leak_status.setStyleSheet("color: %s; font-weight: bold;" % ALERT_COLOR)
        marker_row.addWidget(self.leak_status)

        # 分析卡片（曲线显隐 / 阈值告警）—— 监控中隐藏，专注采集
        self.analysis_group, self.analysis_toggle, analysis_layout = _collapsible_card(
            "分析与标注", _setting_bool(self.settings, "analysis_expanded"))
        analysis_layout.addLayout(curves)
        analysis_layout.addLayout(alert_row)
        self.analysis_toggle.toggled.connect(self._persist_analysis_group)
        root.addWidget(self.analysis_group)

        # 场景标记（监控中显示，其余时间隐藏）
        self.marker_widget = QtWidgets.QFrame()
        self.marker_widget.setObjectName("markerBar")
        marker_row.setContentsMargins(CARD_GUTTER, 7, CARD_GUTTER, 7)
        self.marker_widget.setLayout(marker_row)
        self.marker_widget.setVisible(False)
        root.addWidget(self.marker_widget)

        # 设备指标表格（可通过「添加指标列」扩展显示的指标）—— 监控中隐藏
        self.stat_group, self.stat_toggle, stat_layout = _collapsible_card(
            "设备指标", _setting_bool(self.settings, "stat_expanded"))
        self.stat_toggle.toggled.connect(
            lambda checked: self.settings.setValue("stat_expanded", int(checked)))
        metric_bar = QtWidgets.QHBoxLayout()
        add_metric_btn = QtWidgets.QPushButton("＋ 添加指标列")
        add_metric_btn.clicked.connect(self.on_add_metric_column)
        metric_bar.addWidget(add_metric_btn)
        # 动态显示当前已添加的指标列（监控前即可见）
        self.metric_info_label = QtWidgets.QLabel("")
        self.metric_info_label.setStyleSheet("color: #9aa0a8;")
        metric_bar.addWidget(self.metric_info_label)
        metric_bar.addStretch(1)
        stat_layout.addLayout(metric_bar)

        self.stat_table = QtWidgets.QTableWidget(0, TABLE_FIXED_COLUMNS)
        self.stat_table.setHorizontalHeaderLabels(
            ["设备", "Total PSS(MB)", "CPU%", "CPU 规范化(%)", "温度(℃)", "电量(%)", "采样"])
        for col, key in enumerate(TABLE_METRICS, 1):
            item = self.stat_table.horizontalHeaderItem(col)
            assert item is not None  # 固定指标列与上方表头一一对应
            item.setToolTip(CPU_TOOLTIPS.get(key, ""))
        vertical_header = self.stat_table.verticalHeader()
        assert vertical_header is not None  # 表格自带行号表头
        vertical_header.setVisible(False)
        self.stat_table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        self.stat_table.setShowGrid(False)
        self.stat_table.setAlternatingRowColors(True)
        self.stat_table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        # 表格显示表头加几行数据即可，其余高度留给图表
        # 高度贴合实际行数（见 _fit_stat_table_height），避免只有一两行数据时留出大片空白
        self._fit_stat_table_height()
        # 列宽随内容自适应，避免序列号/数值/表头显示不完整；放不下时横向滚动
        header = self.stat_table.horizontalHeader()
        assert header is not None
        header.setSectionResizeMode(QtWidgets.QHeaderView.ResizeToContents)
        # 多余宽度交给「设备」列，指标列保持紧凑，避免最后一列被拉出一大片空白
        header.setSectionResizeMode(0, QtWidgets.QHeaderView.Stretch)
        # 表头与单元格内容同为左对齐（加宽后的「设备」列尤其明显）。
        # 类型声明把两个枚举的组合推成 int，运行时它是合法的对齐标志。
        header.setDefaultAlignment(
            QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter)  # pyright: ignore[reportArgumentType]
        self.stat_table.setHorizontalScrollMode(
            QtWidgets.QAbstractItemView.ScrollPerPixel)
        header.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        header.customContextMenuRequested.connect(self._on_header_menu)
        # 表格必须真正加入卡片布局：只有数据更新、控件不在界面上时用户看不到任何内容
        stat_layout.addWidget(self.stat_table)

        export_btn = QtWidgets.QPushButton("导出数据")
        export_btn.setObjectName("menuButton")
        export_menu = QtWidgets.QMenu(export_btn)
        export_menu.addAction("CSV · 原始采样", self.on_export_csv)
        export_menu.addAction("XLSX · 统计报表", self.on_export_xlsx)
        export_menu.addAction("HTML · 图文报告", self.on_report_html)
        export_btn.setMenu(export_menu)
        metric_bar.addWidget(export_btn)
        root.addWidget(self.stat_group)

        # 恢复上次添加的指标列（固定列里的指标不能再作为动态列添加）
        for key in filter(None, self.settings.value("extra_metrics", "").split(",")):
            if key in ALL_KEYS and key not in TABLE_METRICS:
                self._add_metric_column(key)
        self._sync_metric_ui()
        # 恢复上次会话的设备与最终指标（仅显示，便于对照）
        restored = self._restore_snapshot()

        # 采样计数常驻状态栏右侧：不占用瞬时消息通道，
        # 否则会每秒刷掉告警、打标、导出结果等提示
        self.watcher_warning = StatusChip("", "warning")
        self.watcher_warning.hide()
        bar = self.statusBar()
        assert bar is not None  # 主窗口总会创建状态栏
        bar.addPermanentWidget(self.watcher_warning)
        self.sample_label = QtWidgets.QLabel("")
        bar.addPermanentWidget(self.sample_label)

        tip = "请先刷新设备并勾选要监控的设备，再选择应用包名"
        if restored:
            tip = "已恢复上次会话快照（%d 台设备）；" % restored + tip
        self._show_status(tip)

    def _show_status(self, text, timeout=0):
        """在状态栏显示一条提示；timeout 毫秒后清除，0 表示保留到下一条。"""
        bar = self.statusBar()
        if bar is not None:
            bar.showMessage(text, timeout)

    # ---------------- 设备 / 应用列表 ----------------
    def _list_devices(self):
        """安全获取设备列表，异常时返回空列表；缺少 adb 时把原因交给调用方显示。"""
        try:
            return MemMonitor.list_devices()
        except AdbNotFoundError:
            raise
        except Exception:  # noqa: BLE001
            return []

    def refresh_devices(self, auto_retry=True):
        self.connection_chip.set_status("busy", "正在检测设备")
        QtWidgets.QApplication.processEvents()
        try:
            devices, adb_problem = self._list_devices(), ""
        except AdbNotFoundError as exc:
            devices, adb_problem = [], str(exc)
        # 没有 adb 时重启服务无济于事：只提示怎样补上
        if not adb_problem and auto_retry and not any(d[1] == "device" for d in devices):
            # 枚举不到设备时自动重启一次 adb server（长时间运行后 server 易僵死）
            self._show_status("未检测到在线设备，正在重启 ADB 服务后重试 ...")
            QtWidgets.QApplication.processEvents()
            try:
                MemMonitor.restart_adb()
            except Exception:  # noqa: BLE001
                pass
            devices = self._list_devices()

        self.device_list.clear()
        online = [d for d in devices if d[1] == "device"]
        offline = [d for d in devices if d[1] != "device"]
        if not online:
            msg = adb_problem or "未检测到在线设备，请检查数据线与 USB 调试授权"
            if offline:
                msg += "（有 %d 台处于 offline/未授权，请在手机上确认授权弹窗）" % len(offline)
            self._listed_connection = ("disconnected", "未找到 ADB" if adb_problem else "ADB 未连接", msg)
            self._refresh_connection_health()
            self._show_status(msg)
            return

        last = set(filter(None, self.settings.value("devices", "").split(",")))
        for serial, _state in online:
            item = QtWidgets.QListWidgetItem(serial)
            item.setData(QtCore.Qt.ItemDataRole.UserRole, serial)
            item.setFlags(item.flags() | QtCore.Qt.ItemFlag.ItemIsUserCheckable)
            # 有历史记录时只勾选记录中的设备，否则默认全选
            item.setCheckState(
                QtCore.Qt.CheckState.Checked if (not last or serial in last)
                else QtCore.Qt.CheckState.Unchecked)
            item.setForeground(QtGui.QColor("#66d9a3"))
            item.setToolTip("在线设备：%s" % serial)
            self.device_list.addItem(item)
        msg = "检测到 %d 台在线设备" % len(online)
        if offline:
            msg += "（%d 台 offline/未授权，需手机上确认授权）" % len(offline)
        state = "warning" if offline else "connected"
        label = "%d 台在线" % len(online)
        if offline:
            label += " · %d 台异常" % len(offline)
        self._listed_connection = (state, label, msg)
        self._refresh_connection_health()
        self._show_status(msg)

    def selected_serials(self):
        return [item.data(QtCore.Qt.ItemDataRole.UserRole) for item in self._device_items()
                if item.checkState() == QtCore.Qt.CheckState.Checked]

    def _device_items(self):
        return [item for i in range(self.device_list.count())
                if (item := self.device_list.item(i)) is not None]

    def refresh_packages(self):
        serial = next(iter(self.selected_serials()), None)
        try:
            packages = MemMonitor.list_packages(serial, third_party_only=True)
        except Exception as exc:  # noqa: BLE001
            QtWidgets.QMessageBox.warning(self, "错误", "无法获取应用列表：\n%s" % exc)
            return
        self.pkg_combo.clear()
        self.pkg_combo.addItems(packages)
        last = self.settings.value("package", "")
        if last:
            self.pkg_combo.setCurrentText(last)
        elif packages:
            self.pkg_combo.setCurrentIndex(0)
        self._show_status("已载入 %d 个第三方应用包名" % len(packages))

    def on_restart_adb(self):
        """手动彻底重启 adb：会终止本机全部 adb 进程，需用户确认。"""
        monitoring = not self._all_stopped()
        text = ("这将终止本机上全部 adb 进程并重新启动，用于清理僵死的 adb 服务"
                "和残留的卡死进程。\n\n"
                "其他正在使用 adb 的程序（如 Android Studio）会短暂断开并自动重连。")
        if monitoring:
            text = "正在监控中，重启 ADB 会中断所有设备的采集。\n\n" + text
        ret = QtWidgets.QMessageBox.question(self, "确认重启 ADB", text)
        if ret != QtWidgets.QMessageBox.Yes:
            return
        if monitoring:
            self._stop_sessions()

        self.connection_chip.set_status("busy", "正在重启 ADB")
        self._show_status("正在重启 ADB 服务 ...")
        QtWidgets.QApplication.processEvents()
        try:
            MemMonitor.restart_adb(force=True)
        except Exception as exc:  # noqa: BLE001
            self.connection_chip.set_status("error", "ADB 重启失败", str(exc))
            QtWidgets.QMessageBox.warning(self, "错误", "重启 ADB 失败：\n%s" % exc)
            return
        self.refresh_devices(auto_retry=False)
        self._show_status(
            "ADB 服务已重启，检测到 %d 台在线设备" % self.device_list.count())

    def on_wireless_connect(self):
        text, ok = QtWidgets.QInputDialog.getText(
            self, "无线连接设备",
            "输入设备 IP:端口\n（手机端 开发者选项 -> 无线调试 中查看；\n"
            "首次使用需先完成配对）",
        )
        if not ok or not text.strip():
            return
        addr = text.strip()
        self.connection_chip.set_status("busy", "正在无线连接", addr)
        self._show_status("正在无线连接 %s ..." % addr)
        QtWidgets.QApplication.processEvents()
        try:
            success, message = MemMonitor.connect_wireless(addr)
        except Exception as exc:  # noqa: BLE001
            self.connection_chip.set_status("error", "无线连接失败", str(exc))
            QtWidgets.QMessageBox.warning(self, "错误", "连接失败：\n%s" % exc)
            return

        if success:
            # 把新连接的设备加入记忆勾选列表
            last = set(filter(None, self.settings.value("devices", "").split(",")))
            last.add(addr)
            self.settings.setValue("devices", ",".join(last))
            self.refresh_devices()
            self._show_status("无线连接成功：%s" % message)
            QtWidgets.QMessageBox.information(
                self, "连接成功", "%s\n\n已刷新设备列表并自动勾选该设备。" % message)
        else:
            self.refresh_devices()
            QtWidgets.QMessageBox.warning(
                self, "连接失败",
                "%s\n\n排查建议：\n"
                "1. 手机与电脑需在同一网络\n"
                "2. 手机端「无线调试」需保持开启\n"
                "3. 端口以手机「无线调试」页面显示为准（每次可能变化）\n"
                "4. 首次连接需先完成配对（adb pair）" % message)

    def _on_interval_changed(self, text):
        for sess in self.sessions.values():
            try:
                sess["monitor"].interval = float(text)
            except ValueError:
                return
            sess["monitor"].restart_flag = True  # 通知各采集线程重启采样流

    # ---------------- 采集控制 ----------------
    def on_start(self):
        package = self.pkg_combo.currentText().strip()
        try:
            validate_package(package)
        except ValueError as exc:
            QtWidgets.QMessageBox.warning(self, "包名无效", str(exc))
            return
        serials = self.selected_serials()
        if not serials:
            QtWidgets.QMessageBox.warning(self, "提示", "请先刷新设备并勾选要监控的设备")
            return

        try:
            archive = SessionStore.create(self.history_dir, package, serials)
        except OSError as exc:
            QtWidgets.QMessageBox.warning(self, "无法开始采集",
                                          "不能创建会话记录，请检查目录和剩余空间：\n%s\n%s" % (self.history_dir, exc))
            return
        self._stop_sessions()
        if self._archive is not None:
            self._archive.close()
        self._archive = archive
        self._archive_finished = False
        self.session_package = package
        self._reset_alert_style()

        interval = float(self.interval_combo.currentText())

        self.sessions = {}
        self.session_data = {}
        self.monitored = serials
        self._reset_health(serials)
        for i, serial in enumerate(serials):
            monitor = MemMonitor(package, serial)
            monitor.interval = interval

            thread = CollectorThread(serial, monitor)
            thread.sample_ready.connect(self.on_sample)
            thread.error.connect(self.on_error)
            thread.failed_limit.connect(self.on_failed_limit)
            thread.app_waiting.connect(self.on_app_waiting)
            # 回调带上线程本身：旧会话排队中的 finished 信号晚到时，
            # 不能误把同一设备的新会话当成已结束
            thread.finished.connect(
                lambda s=serial, th=thread: self.on_session_finished(s, th))

            watcher = EventWatcher(serial, package=package)
            # 信号名 event 与 QObject.event() 同名，类型检查无法区分（见 EventWatcher）
            watcher.event.connect(self.on_event)  # pyright: ignore[reportAttributeAccessIssue]
            watcher.error.connect(self.on_error)

            self.sessions[serial] = {"monitor": monitor, "thread": thread,
                                     "watcher": watcher}
            self.session_data[serial] = {
                "times": deque(maxlen=HISTORY_LEN),
                "data": {key: deque(maxlen=HISTORY_LEN) for key in ALL_KEYS},
                "pss_history": deque(),  # 按实际经过的时间裁剪，不绑定采样频率
                "leak_warned": False,
                "samples": 0,
            }

        self.settings.setValue("devices", ",".join(serials))
        self.settings.setValue("package", package)
        self.settings.setValue("interval", self.interval_combo.currentText())

        # 指标表格：每设备一行
        self.stat_table.setRowCount(len(serials))
        self._table_row = {}
        for i, s in enumerate(serials):
            self._table_row[s] = i
            dev_item = QtWidgets.QTableWidgetItem(s)  # 完整序列号
            self.stat_table.setItem(i, 0, dev_item)
            for col in range(1, TABLE_FIXED_COLUMNS):
                self.stat_table.setItem(i, col, QtWidgets.QTableWidgetItem("--"))
        self._fit_stat_table_height()

        self.markers.clear()
        self.events.clear()
        self.event_counts = {"gc": 0, "anr": 0, "crash": 0}
        self._update_event_label()
        self.plot_panel.clear_annotations()
        self.leak_status.setText("")

        # 监控专注模式：隐藏设备列表、分析与指标区，显示打点标记
        self.device_group.setVisible(False)
        self.analysis_group.setVisible(False)
        self.stat_group.setVisible(False)
        # 先腾出设备列表的宽度再创建图例，避免切换时临时撑宽窗口。
        self._rebuild_plot(serials)
        self.marker_widget.setVisible(True)
        self.readouts.refresh(self.session_data, self._health.unavailable)
        self.readouts.show()
        self.sample_label.clear()

        self.start_time = time.monotonic()
        self.sample_count = 0
        self.alert_active = set()
        self.start_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self.monitor_chip.set_status(
            "busy", "正在启动 · %d 台" % len(serials), package)
        self._show_status(
            "正在并行监控 %s @ %d 台设备 ..." % (package, len(serials)))

        for sess in self.sessions.values():
            sess["thread"].start()
            sess["watcher"].start()
        self._refresh_health()

    def _rebuild_plot(self, serials):
        """按设备数量生成曲线定义：单设备显示全部指标，多设备对比 PSS+CPU。"""
        defs = []
        if len(serials) == 1:
            s = serials[0]
            for key, label, color in LEFT_METRICS:
                defs.append(("%s:%s" % (s, key), label, color, False, False))
            for key, label, color in RIGHT_METRICS:
                defs.append(("%s:%s" % (s, key), label, color, key in DASHED_METRICS, True))
        else:
            for i, s in enumerate(serials):
                color = DEVICE_COLORS[i % len(DEVICE_COLORS)]
                defs.append(("%s:total_pss" % s, "%s PSS" % _short(s),
                             color, False, False))
                defs.append(("%s:cpu_percent" % s, "%s CPU" % _short(s),
                             color, True, True))
        self.plot_panel.configure(defs)
        # 新建曲线默认可见，按复选框状态恢复显隐（如温度/电量默认隐藏）
        for key, check in self.curve_checks.items():
            self.plot_panel.set_metric_visible(key, check.isChecked())

    def on_stop(self):
        self.monitor_chip.set_status("busy", "正在停止")
        self._stop_sessions()
        self.start_btn.setEnabled(True)
        self.stop_btn.setEnabled(False)
        self.monitor_chip.set_status("idle", "采集空闲")
        self._restore_full_ui()
        self._show_status("已停止")

    def _restore_full_ui(self):
        """停止监控后恢复完整界面（设备列表、分析与指标区）。"""
        self.device_group.setVisible(True)
        self.analysis_group.setVisible(True)
        self.stat_group.setVisible(True)
        self.marker_widget.setVisible(False)
        self.readouts.hide()

    def _stop_sessions(self):
        for sess in self.sessions.values():
            sess["thread"].stop()
            sess["watcher"].stop()
        for sess in self.sessions.values():
            sess["thread"].wait(5000)
            sess["watcher"].wait(3000)
        if self.sessions:
            self._save_snapshot()
        self.sessions = {}
        self._finish_archive()

    def _finish_archive(self):
        if self._archive is not None and not self._archive_finished:
            try:
                self._archive.finish()
            except OSError as exc:
                QtWidgets.QMessageBox.warning(self, "会话未标记结束",
                                              "已提交的数据仍保留在会话记录中。\n%s" % exc)
            else:
                self._archive_finished = True

    def on_history(self):
        from history_dialog import HistoryDialog
        self._show_session_dialog(HistoryDialog)

    def on_compare(self):
        from comparison_dialog import ComparisonDialog
        self._show_session_dialog(ComparisonDialog)

    def _show_session_dialog(self, dialog_type):
        dialog = dialog_type(self.history_dir, self)
        try:
            dialog.exec_()
        finally:
            dialog.deleteLater()

    # ---------------- 会话快照（表格启动时显示上次数据） ----------------
    def _save_snapshot(self):
        """停止采集时，把各设备最终指标存入 QSettings。"""
        snap = {}
        for serial, sd in self.session_data.items():
            if sd.get("samples", 0) <= 0:
                continue
            entry = {"_samples": sd["samples"]}
            for key in ALL_KEYS:
                vals = sd["data"][key]  # deque 可 O(1) 取尾，无需整体拷贝
                entry[key] = vals[-1] if vals and math.isfinite(vals[-1]) else None
            snap[serial] = entry
        self.settings.setValue("session_snapshot", json.dumps(snap))

    def _fit_stat_table_height(self):
        """让表格高度贴合行数：只有一两台设备时不留大片空白，把空间让给图表。"""
        rows = self.stat_table.rowCount()
        needed = 44 + 31 * rows  # 表头约 44px，每行约 31px
        self.stat_table.setFixedHeight(max(76, min(150, needed)))

    def _restore_snapshot(self):
        """启动时恢复上次会话的设备行与最终值（仅显示，便于对照）。

        返回恢复的设备数量；快照缺失或损坏时返回 0 且不影响启动。
        """
        try:
            snap = json.loads(self.settings.value("session_snapshot", "{}") or "{}")
        except (ValueError, TypeError):
            return 0
        if not isinstance(snap, dict):
            return 0
        # 逐条校验：损坏的条目只被跳过，不影响启动
        rows = [(serial, entry) for serial, entry in snap.items()
                if isinstance(entry, dict)]
        if not rows:
            return 0
        self.stat_table.setRowCount(len(rows))
        self._table_row = {}
        for i, (serial, entry) in enumerate(rows):
            self._table_row[serial] = i
            self.stat_table.setItem(i, 0, QtWidgets.QTableWidgetItem(str(serial)))
            values = {key: math.nan if key in CPU_KEYS and entry.get(key) is None
                      else _as_number(entry.get(key)) for key in ALL_KEYS}
            cells = {col: self._fmt_final(key, values[key])
                     for col, key in enumerate(TABLE_METRICS, 1)}
            cells[TABLE_FIXED_COLUMNS - 1] = str(int(_as_number(entry.get("_samples"))))
            for col, text in cells.items():
                self.stat_table.setItem(i, col, QtWidgets.QTableWidgetItem(text))
            for j, key in enumerate(self._extra_metrics):
                self.stat_table.setItem(
                    i, TABLE_FIXED_COLUMNS + j,
                    QtWidgets.QTableWidgetItem(self._fmt_final(key, values[key])))
        self._fit_stat_table_height()
        return len(rows)

    def on_session_finished(self, serial, thread=None):
        # 会话可能已被同一设备的新会话替换：仅当该线程仍是当前会话的线程时才处理，
        # 否则旧会话晚到的 finished 会误停新会话的事件监听
        sess = self.sessions.get(serial)
        if sess is None or (thread is not None and sess["thread"] is not thread) or sess.get("finished"):
            return
        sess["finished"] = True
        state, reason = self._health.collectors[serial]
        self._set_collector_status(serial, "stopped", reason if state == "error" else "")
        sess["watcher"].stop()
        # 不按 isRunning() 判断：别台线程虽已退出，其最后的样本、错误信号可能还在队列中。
        if all(s.get("finished") for s in self.sessions.values()):
            self.start_btn.setEnabled(True)
            self.stop_btn.setEnabled(False)
            self._restore_full_ui()
            self._reset_alert_style()
            self._finish_archive()

    def _all_stopped(self):
        return all(not sess["thread"].isRunning()
                   for sess in self.sessions.values())

    # ---------------- 数据回调 ----------------
    def _current_source(self, serial, role):
        sess = self.sessions.get(serial)
        sender = self.sender()
        return sess is not None and (sender is None or sender is sess[role])

    def _reset_health(self, serials):
        self._health = SessionHealth(serials)
        self.watcher_warning.hide()

    def _refresh_connection_health(self):
        detail = self._health.details(("error", "failed", "stopped")) if self.sessions else ""
        if detail and self._listed_connection[0] != "disconnected":
            self.connection_chip.set_status("warning", "设备通信异常", detail)
        else:
            self.connection_chip.set_status(*self._listed_connection)

    def _refresh_health(self):
        self.monitor_chip.set_status(*self._health.summary())
        self._refresh_connection_health()

    def _set_collector_status(self, serial, state, reason=""):
        if not self._health.change(serial, state, reason):
            return False
        self._refresh_health()
        if state != "running":
            self.readouts.refresh(self.session_data, self._health.unavailable)
        return True

    def on_app_waiting(self, serial, message):
        reason = "%s；等待 %s 启动后自动继续" % (message, self.session_package)
        if not self._current_source(serial, "thread") or not self._set_collector_status(serial, "waiting", reason):
            return
        sd = self.session_data[serial]
        sd["pss_history"].clear()
        sd["leak_warned"] = False
        self._refresh_leak_status()
        self._show_status("[%s] %s；等待应用重新启动" % (serial, message), 5000)

    def on_failed_limit(self, serial, message):
        if self._current_source(serial, "thread") and self._set_collector_status(serial, "failed", message):
            self._show_status("[%s] %s" % (serial, message))

    def on_sample(self, serial, data):
        if not self._current_source(serial, "thread") or self._archive is None:
            return
        sd = self.session_data[serial]
        if self._health.collectors[serial][0] in SessionHealth.TERMINAL:
            return
        self._set_collector_status(serial, "running")
        t = data["time"] - self.start_time
        values = {key: data.get(key, 0) / 1024.0 if key in MEM_KEYS else
                  data.get(key, math.nan if key in CPU_KEYS else 0) for key in ALL_KEYS}
        try:
            self._archive.append(serial, t, values)
        except OSError as exc:
            self._archive_error(exc)
            return
        sd["times"].append(t)
        for key, value in values.items():
            sd["data"][key].append(value)
        sd["samples"] += 1
        self.readouts.refresh(self.session_data, self._health.unavailable)

        # 更新该设备的曲线
        series = {}
        for key in ALL_KEYS:
            ck = "%s:%s" % (serial, key)
            if ck in self.plot_panel.curves:
                series[ck] = (list(sd["times"]), list(sd["data"][key]))
        self.plot_panel.update_data(series)

        # 更新指标表格
        self._update_stat_row(serial, data)

        # 阈值告警 / 泄漏启发式
        self._check_alert(serial, data)
        sd["pss_history"].append((t, sd["data"]["total_pss"][-1]))
        self._check_leak(serial, t)

        self.sample_count += 1
        self.sample_label.setText(
            "采样 %d 次 | 最近 %.1f 秒 | %d 台设备并行" % (
                self.sample_count, t, len(self.monitored)))

    @staticmethod
    def _fmt_final(key, value):
        """已是最终单位（内存为 MB）的数值 -> 表格单元格文本。

        单位由列头说明，单元格只显示数值；固定列与动态列保持一致。
        """
        if not math.isfinite(value):
            return "—"
        if key == "battery_level":
            return "%d" % value
        return "%.1f" % value

    @classmethod
    def _fmt_raw(cls, key, raw):
        """采集原始值（内存字段为 KB）-> 表格单元格文本。"""
        return cls._fmt_final(key, raw / 1024.0 if key in MEM_KEYS else raw)

    def _update_stat_row(self, serial, data):
        row = self._table_row.get(serial)
        if row is None:
            return
        cells = [self._fmt_raw(key, data.get(key, math.nan if key in CPU_KEYS else 0))
                 for key in TABLE_METRICS]
        cells.append(str(self.session_data.get(serial, {}).get("samples", 0)))
        for col, text in enumerate(cells, start=1):
            self.stat_table.setItem(row, col, QtWidgets.QTableWidgetItem(text))
        # 动态指标列
        for i, key in enumerate(self._extra_metrics):
            self.stat_table.setItem(
                row, TABLE_FIXED_COLUMNS + i,
                QtWidgets.QTableWidgetItem(self._fmt_raw(key, data.get(key, 0))))

    # ---------------- 指标列增删 ----------------
    def _sync_metric_ui(self):
        """指标列增删后，同步按钮上的数量/名称与卡片内的已添加列表。"""
        names = [str(LABELS.get(k, k)) for k in self._extra_metrics]
        shown = "、".join(names)
        if hasattr(self, "metric_col_btn"):
            self.metric_col_btn.setText(
                "指标列(%d)" % len(names) if names else "指标列")
            self.metric_col_btn.setToolTip(
                "已添加指标列：%s\n点击添加或移除" % (shown or "无"))
        if hasattr(self, "metric_info_label"):
            if shown:
                self.metric_info_label.setText(
                    "已添加：%s（点「＋添加指标列」可移除）" % shown)
            else:
                self.metric_info_label.setText("暂无自定义指标列，点左侧按钮添加")

    def on_add_metric_column(self):
        """弹出指标列管理菜单：已添加的点击移除，其余点击添加。

        不依赖表格可见性——监控专注模式（表格隐藏）下同样可用。
        """
        self._show_metric_menu(self.sender())

    def _show_metric_menu(self, anchor):
        if anchor is None:  # 非信号触发且未指定锚点时无从定位菜单
            return
        menu = QtWidgets.QMenu(self)
        if self._extra_metrics:
            _menu_action(menu, "已添加（点击移除）", enabled=False)
            for key in self._extra_metrics:
                _menu_action(menu, "✕  移除「%s」" % LABELS.get(key, key), ("remove", key))
            menu.addSeparator()
        _menu_action(menu, "添加指标", enabled=False)
        addable = [k for k in ALL_KEYS
                   if k not in TABLE_METRICS and k not in self._extra_metrics]
        if addable:
            for key in addable:
                _menu_action(menu, "＋  %s(%s)" % (LABELS.get(key, key), UNITS.get(key, "")),
                             ("add", key))
        else:
            _menu_action(menu, "（可添加的指标均已添加）", enabled=False)

        chosen = menu.exec(anchor.mapToGlobal(QtCore.QPoint(0, anchor.height())))
        if chosen is None or not chosen.data():
            return
        op, key = chosen.data()
        if op == "add":
            self._add_metric_column(key)
        else:
            self._remove_metric_column(key)

    def _remove_metric_column(self, key):
        """移除一个动态指标列（表格列 + 配置 + 界面同步）。"""
        if key not in self._extra_metrics:
            return
        idx = TABLE_FIXED_COLUMNS + self._extra_metrics.index(key)
        self._extra_metrics.pop(idx - TABLE_FIXED_COLUMNS)
        self.stat_table.removeColumn(idx)
        self.settings.setValue("extra_metrics", ",".join(self._extra_metrics))
        self._sync_metric_ui()

    def _add_metric_column(self, key):
        """在表格末尾追加一个指标列并记忆选择（重复添加自动忽略）。"""
        if key in self._extra_metrics:
            return
        self._extra_metrics.append(key)
        col = self.stat_table.columnCount()
        self.stat_table.insertColumn(col)
        self.stat_table.setHorizontalHeaderItem(
            col, QtWidgets.QTableWidgetItem(
                "%s(%s)" % (LABELS.get(key, key), UNITS.get(key, ""))))
        for r in range(self.stat_table.rowCount()):
            self.stat_table.setItem(r, col, QtWidgets.QTableWidgetItem("--"))
        self.settings.setValue("extra_metrics", ",".join(self._extra_metrics))
        self._sync_metric_ui()

    def _on_header_menu(self, pos):
        """右键动态列的表头可移除该列（固定列不可移除）；需确认，防止误触。"""
        header = self.stat_table.horizontalHeader()
        assert header is not None
        col = header.logicalIndexAt(pos)
        if col < TABLE_FIXED_COLUMNS or col - TABLE_FIXED_COLUMNS >= len(self._extra_metrics):
            return
        key = self._extra_metrics[col - TABLE_FIXED_COLUMNS]
        menu = QtWidgets.QMenu(self)
        act = _menu_action(menu, "移除「%s」列" % LABELS.get(key, key))
        if menu.exec(header.mapToGlobal(pos)) is act:
            self._remove_metric_column(key)

    def on_error(self, serial, message):
        source = self.sender()
        sess = self.sessions.get(serial)
        if sess is None or (source is not None and source not in (sess["thread"], sess["watcher"])):
            return
        detail = "[%s] %s" % (serial, message)
        if source is sess["watcher"]:
            if serial in self._health.watcher_errors:
                return
            self._health.watcher_errors[serial] = message
            errors = self._health.watcher_errors
            details = "\n".join("[%s] %s" % item for item in errors.items())
            details += "\n受影响设备的事件统计不完整；检查连接和日志权限后，重新开始采集以恢复监听。"
            first = next(iter(errors))
            device = first if len(first) <= 24 else first[:10] + "…" + first[-10:]
            if len(errors) > 1:
                device += " 等 %d 台" % len(errors)
            self.watcher_warning.set_status("warning", "事件监听中断 · %s" % device, details)
            self.watcher_warning.show()
            self._show_status("事件监听异常：" + detail)
            self.on_event(serial, "monitor_error", "事件监听中断：" + message, time.monotonic())
            return
        if self._set_collector_status(serial, "error", message):
            self._show_status("错误: " + detail)

    # ---------------- 阈值告警 ----------------
    def _on_follow_changed(self, enabled):
        """用户手动缩放导致跟随取消时，同步复选框状态（避免信号循环）。"""
        self.follow_check.blockSignals(True)
        self.follow_check.setChecked(enabled)
        self.follow_check.blockSignals(False)

    def _persist_analysis_group(self, checked):
        """记忆「分析与标注」卡片的展开/收起状态。"""
        self.settings.setValue("analysis_expanded", int(checked))

    def _reset_alert_style(self):
        if hasattr(self, "plot_panel"):
            self.plot_panel.reset_highlight()
        self.alert_active = set()
        self._refresh_alert_status()

    def _refresh_alert_status(self):
        """把当前超限的设备汇总显示在告警行（曲线高亮由 highlight 单独控制）。"""
        if not hasattr(self, "alert_status"):
            return
        names = "、".join(_short(s) for s in sorted(self.alert_active))
        if names:
            self.alert_status.setText("超限：%s" % names)
            self.alert_status.setStyleSheet(
                "color: %s; font-weight: bold;" % ALERT_COLOR)
        else:
            self.alert_status.setText("")
            self.alert_status.setStyleSheet("")

    def _check_alert(self, serial, data):
        if not self.alert_enable.isChecked():
            return
        alert_key = self.alert_metric.currentData()
        if not alert_key:
            return
        try:
            threshold_mb = float(self.alert_value.text())
        except ValueError:
            threshold_mb = 0.0
        if threshold_mb <= 0:
            return

        val_mb = data.get(alert_key, 0) / 1024.0
        label = self.alert_metric.currentText()
        curve_key = "%s:%s" % (serial, alert_key)
        if val_mb > threshold_mb:
            self.plot_panel.highlight(curve_key, True)
            if serial not in self.alert_active:
                self.alert_active.add(serial)
                # 带超时的瞬时提示：采样计数已移到常驻区，不会再把它刷掉
                self._show_status(
                    "告警：[%s] %s 超过阈值 %.1f MB（当前 %.1f MB）" % (
                        _short(serial), label, threshold_mb, val_mb), 8000)
                self._refresh_alert_status()
        else:
            self.plot_panel.highlight(curve_key, False)
            if serial in self.alert_active:
                self.alert_active.discard(serial)
                self._refresh_alert_status()

    # ---------------- 内存泄漏启发式 ----------------
    def _check_leak(self, serial, t_now):
        sd = self.session_data.get(serial)
        if sd is None:
            return
        pts = sd["pss_history"]
        while pts and pts[0][0] < t_now - LEAK_WINDOW_SEC:
            pts.popleft()
        if len(pts) < LEAK_MIN_SAMPLES or pts[-1][0] - pts[0][0] < LEAK_WINDOW_SEC * 0.8:
            if sd["leak_warned"]:
                sd["leak_warned"] = False
                self._refresh_leak_status()
            return
        xs = np.array([p[0] for p in pts])
        ys = np.array([p[1] for p in pts])
        rate_mb_min = float(np.polyfit(xs, ys, 1)[0]) * 60.0
        sd["leak_rate"] = rate_mb_min
        sd["leak_warned"] = rate_mb_min > LEAK_RATE_MB_MIN
        self._refresh_leak_status()

    def _refresh_leak_status(self):
        """汇总所有设备当前的泄漏提示，避免多设备时后到的提示覆盖先到的。"""
        parts = ["[%s] %.1f MB/min" % (_short(s), sd.get("leak_rate", 0.0))
                 for s, sd in self.session_data.items() if sd.get("leak_warned")]
        if parts:
            self.leak_status.setText(
                "疑似内存泄漏：PSS 持续增长 " + "；".join(parts))
        else:
            self.leak_status.setText("")

    def _archive_error(self, exc):
        self.on_stop()
        msg = "写入会话记录失败，已停止采集。此前成功记录的样本仍可导出。\n%s" % exc
        self._show_status(msg.splitlines()[0])
        QtWidgets.QMessageBox.critical(self, "采集记录失败", msg)

    # ---------------- 场景标记 ----------------
    def on_mark_scene(self):
        if not self.sessions or self._archive is None or self._archive_finished:
            QtWidgets.QMessageBox.information(self, "提示", "请先开始监控再打标记")
            return
        label = self.marker_edit.text().strip() or "标记%d" % (len(self.markers) + 1)
        t = time.monotonic() - self.start_time
        try:
            self._archive.add_marker(t, label)
        except OSError as exc:
            self._archive_error(exc)
            return
        self.markers.append((t, label))
        self.markers.sort(key=lambda m: m[0])
        self.plot_panel.add_marker(t, label)
        self.marker_edit.clear()
        self._show_status("场景标记「%s」@ %.1fs（所有设备）" % (label, t))

    # ---------------- 事件标注 ----------------
    def on_event(self, serial, etype, message, timestamp):
        if not self._current_source(serial, "watcher") or self._archive is None or self._archive_finished:
            return
        t = max(timestamp - self.start_time, 0.0)
        try:
            self._archive.add_event(serial, etype, message, t)
        except OSError as exc:
            self._archive_error(exc)
            return
        self.events.append((serial, etype, message, t))
        if etype in self.event_counts:
            self.event_counts[etype] += 1
        self._update_event_label()

        if etype in ("anr", "crash"):
            self.plot_panel.add_event(t, etype)
            self._show_status(
                "[%s] %s 事件 @ %.1fs：%s" % (_short(serial), etype.upper(), t, message[:60]))

    def _update_event_label(self):
        observed = "GC %d | ANR %d | Crash %d" % (
            self.event_counts["gc"], self.event_counts["anr"], self.event_counts["crash"])
        self.event_label.setText(("仅已观测：" if self._health.watcher_errors else "") + observed)

    # ---------------- 会话导出 ----------------
    def on_export_csv(self):
        if not self._require_data():
            return
        self._export_report("csv", "导出 CSV", "CSV 文件 (*.csv)")

    # ---------------- XLSX / HTML 导出 ----------------
    def _require_data(self):
        if self._archive is None or not self.sample_count:
            QtWidgets.QMessageBox.information(self, "提示", "本次会话暂无有效采样")
            return False
        return True

    def _default_name(self, ext):
        pkg = self.session_package or "data"
        return "memtool_%s_%s.%s" % (
            pkg.replace(".", "_"), time.strftime("%Y%m%d_%H%M%S"), ext)

    def on_export_xlsx(self):
        if not self._require_data():
            return
        self._export_report("xlsx", "导出 XLSX 报表", "Excel 文件 (*.xlsx)")

    def on_report_html(self):
        if not self._require_data():
            return
        self._export_report("html", "生成 HTML 报告", "HTML 文件 (*.html)")

    def _export_report(self, kind, title, file_filter):
        from report_job import run_report
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, title, self._default_name(kind), file_filter)
        if not path or self._archive is None:
            return
        try:
            snapshot = self.plot_panel.grab_png() if kind == "html" else b""
            saved = run_report(self, self._archive.path, path, kind, snapshot)
            self._show_status("已导出：%s" % path if saved else "已取消导出")
        except Exception as exc:
            QtWidgets.QMessageBox.warning(self, "导出失败", str(exc))

    # ---------------- 系统托盘 ----------------
    def _build_tray(self):
        """点击窗口 X 后隐藏到托盘，后台采集继续运行。"""
        icon = self._make_icon()
        self.setWindowIcon(icon)

        self.tray = QtWidgets.QSystemTrayIcon(icon, self)
        self.tray.setToolTip("MemTool - Android 内存监控")

        menu = QtWidgets.QMenu()
        act_show = QtWidgets.QAction("显示主界面", self)
        act_show.triggered.connect(self.showNormal)
        act_stop = QtWidgets.QAction("停止采集", self)
        act_stop.triggered.connect(self.on_stop)
        act_quit = QtWidgets.QAction("退出", self)
        act_quit.triggered.connect(self.on_quit)
        menu.addAction(act_show)
        menu.addAction(act_stop)
        menu.addSeparator()
        menu.addAction(act_quit)
        self.tray.setContextMenu(menu)

        self.tray.activated.connect(self.on_tray_activated)
        self.tray.show()

    @staticmethod
    def _make_icon():
        """生成简单的红点图标（无需外部图标文件）。"""
        pixmap = QtGui.QPixmap(32, 32)
        pixmap.fill(QtCore.Qt.GlobalColor.transparent)
        painter = QtGui.QPainter(pixmap)
        painter.setRenderHint(QtGui.QPainter.Antialiasing)
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(QtGui.QColor("#ff5252"))
        painter.drawEllipse(3, 3, 26, 26)
        painter.setBrush(QtGui.QColor("white"))
        painter.drawEllipse(11, 11, 10, 10)
        painter.end()
        return QtGui.QIcon(pixmap)

    def on_tray_activated(self, reason):
        # 单击 / 双击托盘图标恢复窗口
        if reason in (QtWidgets.QSystemTrayIcon.ActivationReason.Trigger,
                      QtWidgets.QSystemTrayIcon.ActivationReason.DoubleClick):
            self.showNormal()
            self.raise_()
            self.activateWindow()

    def on_quit(self):
        self._really_quit = True
        self.on_stop()
        self.tray.hide()
        self.close()
        QtWidgets.QApplication.quit()

    def closeEvent(self, event):
        if self._really_quit or self._all_stopped():
            if self._archive is not None:
                self._stop_sessions()
                self._archive.close()
                self._archive = None
            self.plot_panel.dispose()
            event.accept()
            return
        # 监控进行中：隐藏到托盘，采集继续（真正退出走托盘右键 -> 退出）
        event.ignore()
        self.hide()
        self.tray.showMessage(
            "MemTool",
            "监控仍在进行，已最小化到托盘。双击图标恢复；"
            "需要结束请通过托盘右键 -> 退出。",
            QtWidgets.QSystemTrayIcon.MessageIcon.Information, 3000)
