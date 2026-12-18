"""独立的只读历史查看器。磁盘读取在工作线程中进行，不回放到实时采集窗口。"""

import math
from contextlib import closing
from datetime import datetime
from pathlib import Path
from threading import Event
from typing import NamedTuple

import pyqtgraph as pg
from PyQt5 import QtCore, QtWidgets

import theme
from plot_panel import PlotPanel
from session_store import SessionStore


class _Curve(NamedTuple):
    key: str
    label: str    # 图例名称
    short: str    # 峰值定位与状态提示里使用的简称
    unit: str
    color: str
    dashed: bool


_PSS, _CPU, _NORM = "total_pss", "cpu_percent", "cpu_norm"
# 依次绘制：左轴 PSS，右轴两种口径的 CPU
_SERIES = (
    _Curve(_PSS, "Total PSS · MB", "PSS", "MB", theme.ACCENT, False),
    _Curve(_CPU, "CPU · %", "CPU", "%", "#ffbd77", True),
    _Curve(_NORM, "规范化 CPU · %", "规范化 CPU", "%", "#ffd35c", True),
)
_METRICS = tuple(curve.key for curve in _SERIES)
_BINS = 400
_EXACT = 1600


class _Envelope:
    """每个时间桶保留首、尾、最小、最大；不同连续有效段之间绝不连线。"""

    def __init__(self):
        self.buckets = {}
        self.segment = 0
        self.peak = None

    def add(self, bucket, index, t, value):
        if not math.isfinite(value):
            self.segment += 1
            return
        if self.peak is None or value > self.peak[1]:
            self.peak = (t, value)
        p = (index, t, value, self.segment)
        group = self.buckets.get(bucket)
        if group is None:
            self.buckets[bucket] = [p, p, p, p]
        else:
            if value < group[1][2]:
                group[1] = p
            if value > group[2][2]:
                group[2] = p
            group[3] = p

    def series(self):
        xs, ys = [], []
        previous = None
        for group in self.buckets.values():
            for _, t, value, segment in sorted(set(group)):
                if previous is not None and segment != previous:
                    xs.append(t)
                    ys.append(math.nan)
                xs.append(t)
                ys.append(value)
                previous = segment
        return xs, ys


def _summarize(rows, start, end, cancel):
    """单遍统计原始峰值；即使有数百万点，内存和每次交给图表的数据量仍有上限。"""
    summaries = [_Envelope() for _ in _SERIES]
    raw = []
    count = 0
    scale = _BINS / (end - start) if end > start else 0
    for t, values in rows:
        if count % 256 == 0 and cancel.is_set():
            return None
        bucket = min(_BINS - 1, max(0, int((t - start) * scale)))
        pair = []
        for key, summary in zip(_METRICS, summaries):
            v = values.get(key)
            v = v if v is not None and math.isfinite(v) else math.nan
            pair.append(v)
            summary.add(bucket, count, t, v)
        count += 1
        if count <= _EXACT:
            raw.append((t, *pair))
        elif count == _EXACT + 1:
            raw.clear()
    if count <= _EXACT:
        xs = [p[0] for p in raw]
        series = [(xs, [p[i + 1] for p in raw]) for i in range(len(_SERIES))]
    else:
        series = [summary.series() for summary in summaries]
    return start, end, count, series, [s.peak for s in summaries]


def _list_sessions(directory):
    result = []
    for info in SessionStore.list_sessions(directory):
        try:
            stamp = datetime.fromtimestamp(info['started']).strftime('%Y-%m-%d %H:%M:%S')
        except (ValueError, OverflowError, OSError):
            stamp = '未知时间'
        state = '已结束' if info['state'] == 'finished' else '未标记结束'
        text = f"{stamp} · {info['package']} · {info['samples']} 点 · {state}"
        result.append((text, str(info['path'])))
    return result


def _read_meta(path):
    with closing(SessionStore.open(path)) as store:
        markers = [(t, "场景 · " + label) for t, label in store.markers()]
        events = {}
        labels = {"anr": "ANR", "crash": "CRASH", "monitor_error": "监听中断"}
        for serial, kind, message, t in store.events():
            if kind in labels:
                events.setdefault(serial, []).append((t, "%s · %s" % (labels[kind], message)))
        return store.serials, markers, events


def _read_view(path, serial, region, time_limits, cancel):
    with closing(SessionStore.open(path)) as store:
        if region is None:
            lo, hi = store.bounds(serial) or (0.0, 0.0)
            # 外扩到输入框精度，避免把最后一个高精度采样点舍入到区间外。
            start = math.floor(min(lo, time_limits[0]) * 1000) / 1000
            end = math.ceil(max(hi, time_limits[1]) * 1000) / 1000
        else:
            start, end = region
        return _summarize(store.iter_rows(serial, start, end), start, end, cancel)


class _Result(QtCore.QObject):
    ready = QtCore.pyqtSignal(object, str, object, str)


class _ReadJob(QtCore.QRunnable):
    def __init__(self, token, kind, function, args):
        super().__init__()
        self.token, self.kind = token, kind
        self.function, self.args = function, args
        self.result = _Result()

    def run(self):
        if self.token.is_set():
            return
        try:
            data, error = self.function(*self.args), ""
        except Exception as exc:  # SQLite、无效归档或 I/O 错误不可逃出 Qt 回调
            data, error = None, str(exc) or type(exc).__name__
        if not self.token.is_set():
            self.result.ready.emit(self.token, self.kind, data, error)


class HistoryDialog(QtWidgets.QDialog):
    """HistoryDialog(directory, parent).exec_()；只操作所选历史档的只读连接。"""

    def __init__(self, directory, parent=None):
        super().__init__(parent)
        self.directory = str(Path(directory).absolute())
        self._token = Event()
        self._extent = None
        self._landmarks = []
        self._markers, self._events = [], {}
        self.setWindowTitle("历史会话 · MemTool")
        self.setModal(True)
        self.resize(890, 590)
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 12)
        layout.setSpacing(9)
        title = QtWidgets.QLabel("历史会话")
        title.setObjectName("pageTitle")
        layout.addWidget(title)
        folder = QtWidgets.QLabel("保存目录：" + self.directory)
        folder.setObjectName("pageSubtitle")
        folder.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        folder.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        folder.setWordWrap(True)
        layout.addWidget(folder)

        row = QtWidgets.QHBoxLayout()
        self.sessions = self._combo()
        self.devices = self._combo()
        row.addWidget(QtWidgets.QLabel("会话"))
        row.addWidget(self.sessions, 3)
        row.addWidget(QtWidgets.QLabel("设备"))
        row.addWidget(self.devices, 1)
        refresh = QtWidgets.QPushButton("刷新")
        refresh.clicked.connect(self._refresh)
        row.addWidget(refresh)
        layout.addLayout(row)

        row = QtWidgets.QHBoxLayout()
        self.start_box, self.end_box = (QtWidgets.QDoubleSpinBox() for _ in range(2))
        for label, box in (("从", self.start_box), ("至", self.end_box)):
            row.addWidget(QtWidgets.QLabel(label))
            box.setDecimals(3)
            box.setSuffix(" s")
            box.setToolTip("从会话开始算起的秒数，可直接输入")
            box.setStyleSheet("QDoubleSpinBox { background: #101e2c; color: #deebf5; "
                              "border: 1px solid #395067; border-radius: 5px; padding: 4px; }")
            row.addWidget(box)
        self.apply_btn = QtWidgets.QPushButton("查看区间")
        self.apply_btn.clicked.connect(self._apply)
        self.full_btn = QtWidgets.QPushButton("全程")
        self.full_btn.clicked.connect(lambda: self._load_view(None))
        row.addWidget(self.apply_btn)
        row.addWidget(self.full_btn)
        row.addSpacing(8)
        self.jumps = self._combo()
        self.jumps.setToolTip("定位到当前设备的全程峰值、场景标记或异常事件")
        self.jumps.activated[int].connect(self._jump)
        row.addWidget(self.jumps, 1)
        layout.addLayout(row)

        self.stack = QtWidgets.QStackedWidget()
        self.empty = QtWidgets.QLabel()
        self.empty.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.empty.setWordWrap(True)
        self.empty.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.stack.addWidget(self.empty)
        self.panel = PlotPanel()
        self.panel.configure([(curve.key, curve.label, curve.color, curve.dashed, curve.key != _PSS)
                              for curve in _SERIES])
        self.panel.set_follow(False)
        assert self.panel.plot is not None
        chart = self.panel.plot.getPlotItem()
        assert chart is not None and chart.vb is not None
        self._viewbox = chart.vb
        chart.getAxis("right").setLabel("CPU", units="%")
        self.focus_line = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen("#c1adff", width=1))
        self._viewbox.addItem(self.focus_line, ignoreBounds=True)
        self.focus_line.hide()
        self.stack.addWidget(self.panel)
        layout.addWidget(self.stack, 1)

        row = QtWidgets.QHBoxLayout()
        self.status = QtWidgets.QLabel()
        self.status.setObjectName("secondaryText")
        self.status.setWordWrap(True)
        self.status.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        row.addWidget(self.status, 1)
        self.export_btn = QtWidgets.QPushButton("导出整个会话")
        menu = QtWidgets.QMenu(self.export_btn)
        for kind in ("csv", "xlsx"):
            menu.addAction("导出 " + kind.upper() + "…", lambda checked=False, k=kind: self._export(k))
        self.export_btn.setMenu(menu)
        self.export_btn.setToolTip("包含该会话的所有设备和全部时间，不受查看区间影响")
        row.addWidget(self.export_btn)
        close = QtWidgets.QPushButton("关闭")
        close.clicked.connect(self.reject)
        row.addWidget(close)
        layout.addLayout(row)
        self.sessions.currentIndexChanged.connect(self._session_changed)
        self.devices.currentIndexChanged.connect(self._device_changed)
        self._refresh()

    def done(self, result):
        self._token.set()
        if self.panel.plot is not None:
            self._viewbox.removeItem(self.focus_line)
            self.panel.dispose()
        super().done(result)

    @staticmethod
    def _combo():
        box = QtWidgets.QComboBox()
        box.setSizeAdjustPolicy(QtWidgets.QComboBox.AdjustToMinimumContentsLengthWithIcon)
        box.setMinimumContentsLength(6)
        return box

    def _start_job(self, kind, function, *args):
        self._token.set()
        self._token = Event()
        if kind == "view":
            args += (self._token,)
        job = _ReadJob(self._token, kind, function, args)
        job.result.ready.connect(self._received)
        pool = QtCore.QThreadPool.globalInstance()
        assert pool is not None
        pool.start(job)

    def _notice(self, text):
        self.empty.setText(text)
        self.stack.setCurrentWidget(self.empty)
        self.status.clear()

    def _reset_range(self):
        self._extent = None
        self._landmarks = []
        self.jumps.clear()
        self.jumps.addItem("定位峰值 / 场景 / 事件")
        for widget in (self.start_box, self.end_box, self.apply_btn, self.full_btn, self.jumps):
            widget.setEnabled(False)

    def _refresh(self):
        with QtCore.QSignalBlocker(self.sessions), QtCore.QSignalBlocker(self.devices):
            self.sessions.clear()
            self.devices.clear()
        self._reset_range()
        self.export_btn.setEnabled(False)
        self._notice("正在查找保存的会话…")
        self._start_job("list", _list_sessions, self.directory)

    def _session_changed(self):
        self._token.set()
        with QtCore.QSignalBlocker(self.devices):
            self.devices.clear()
        self._reset_range()
        self.export_btn.setEnabled(False)
        path = self.sessions.currentData()
        if path:
            self._notice("正在读取会话信息…")
            self._start_job("meta", _read_meta, path)

    def _device_changed(self):
        self._reset_range()
        serial = self.devices.currentText()
        self._landmarks = sorted(self._markers + self._events.get(serial, []))
        self._load_view(None)

    def _load_view(self, region, cursor=None):
        self._requested = region
        self._cursor_t = cursor
        self._notice("正在读取采样区间…")
        times = [0.0] + [t for t, _ in self._landmarks]
        self._start_job("view", _read_view, self.sessions.currentData(), self.devices.currentText(),
                        region, (min(times), max(times)))

    @QtCore.pyqtSlot(object, str, object, str)
    def _received(self, token, kind, data, error):
        if token is not self._token or token.is_set():
            return  # 旧设备/区间或已经关闭的窗口
        if error:
            self._notice("读取历史记录失败：" + error)
            return
        if kind == "list":
            with QtCore.QSignalBlocker(self.sessions):
                for text, path in data:
                    self.sessions.addItem(text, path)
                    self.sessions.setItemData(self.sessions.count() - 1, path, QtCore.Qt.ItemDataRole.ToolTipRole)
            if self.sessions.count():
                self._session_changed()
            else:
                self._notice("尚无已保存的会话。开始一次采集后，可在此浏览历史记录。")
        elif kind == "meta":
            serials, self._markers, self._events = data
            self.export_btn.setEnabled(True)
            with QtCore.QSignalBlocker(self.devices):
                self.devices.addItems(serials)
            if serials:
                self._device_changed()
            else:
                self._notice("此会话没有设备记录。")
        else:
            self._show_view(*data)

    def _show_view(self, start, end, count, series, peaks):
        if self._requested is None:
            self._extent = (start, end)
            for box in (self.start_box, self.end_box):
                box.setRange(start, end)
            self.jumps.clear()
            self.jumps.addItem("定位峰值 / 场景 / 事件")
            for curve, peak in zip(_SERIES, peaks):
                if peak is not None:
                    t, value = peak
                    self.jumps.addItem("%s 峰值 · %.2f %s @ %.3f s" % (curve.short, value, curve.unit, t), t)
            for t, text in self._landmarks:
                self.jumps.addItem("%.3f s · %s" % (t, text.replace('\n', ' ')[:90]), t)
                self.jumps.setItemData(self.jumps.count()-1, text, QtCore.Qt.ItemDataRole.ToolTipRole)
            for widget in (self.start_box, self.end_box, self.apply_btn, self.full_btn):
                widget.setEnabled(True)
            self.jumps.setEnabled(self.jumps.count() > 1)
        self.start_box.setValue(start)
        self.end_box.setValue(end)
        if not count:
            self._notice("所选设备在此区间没有采样点。")
            return
        self.stack.setCurrentWidget(self.panel)
        for curve, (xs, ys), peak in zip(_SERIES, series, peaks):
            if peak is None:
                self.panel.curves[curve.key].setData([], [])  # 全缺失没有任何可画的点
            else:
                self.panel.curves[curve.key].setData(xs, ys, connect="finite", symbol="o", symbolSize=3,
                                                     symbolPen=None, symbolBrush=curve.color)
        self._viewbox.setXRange(start, end if end > start else end + 0.1, padding=0)
        self._viewbox.enableAutoRange('y', True)
        if self.panel.right_vb is not None:
            self.panel.right_vb.enableAutoRange('y', True)
        self.focus_line.setVisible(self._cursor_t is not None)
        if self._cursor_t is not None:
            self.focus_line.setValue(self._cursor_t)
        extra = "".join(" · %s 无有效值" % curve.short
                        for curve, peak in zip(_SERIES, peaks) if peak is None)
        self.status.setText("%s · %.3f–%.3f s · %d 个原始点%s%s" % (
            self.devices.currentText(), start, end, count,
            " · 曲线已抽稀，缩小区间可看细节" if count > _EXACT else "", extra))

    def _apply(self):
        start, end = self.start_box.value(), self.end_box.value()
        if start > end:
            self.status.setText("开始时间不能晚于结束时间。")
            return
        self.jumps.setCurrentIndex(0)
        self._load_view((start, end))

    def _jump(self, index):
        t = self.jumps.itemData(index)
        if t is not None and self._extent is not None:
            lo, hi = self._extent
            self._load_view((max(lo, math.floor(t - 15)), min(hi, math.ceil(t + 15))), cursor=t)

    def _export(self, kind):
        path = self.sessions.currentData()
        if not path:
            return
        dest, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, "导出整个历史会话", "memtool_history." + kind, "%s (*.%s)" % (kind.upper(), kind))
        if not dest:
            return
        if not dest.lower().endswith("." + kind):
            dest += "." + kind
        try:
            from report_job import run_report
            if run_report(self, path, dest, kind):
                self.status.setText("已导出整个会话：" + dest)
        except Exception as exc:
            QtWidgets.QMessageBox.critical(self, "导出失败", str(exc))
