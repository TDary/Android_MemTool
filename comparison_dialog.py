"""只读比较两次保存的会话；统计来自同一设备的原始 Total PSS（MB）。"""

from array import array
from bisect import bisect_right
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from math import isfinite
from threading import Event

import numpy as np
from PyQt5 import QtCore, QtWidgets

from session_store import SessionStore


# 用不同于真实标记的键表示全程/首标记前，用户可以自由使用这些中文名称。
_ALL = (None, 0)
_BEFORE = (None, 1)
_METRICS = ("峰值", "P95", "末值", "段内回落")


@dataclass(frozen=True)
class _Stats:
    count: int
    metrics: tuple[float | None, float | None, float | None, float | None]  # 峰值、P95、末值、段内回落


class _Samples:
    def __init__(self):
        self.values = array('d')
        self.last_time = float('-inf')
        self.last = None

    def add(self, t, pss):
        self.values.append(pss)
        if t >= self.last_time:  # 写入次序未必是时间次序；同一时刻取后写入的值。
            self.last_time, self.last = t, pss

    def finish(self):
        n = len(self.values)
        if not n or self.last is None:
            return _Stats(0, (None, None, None, None))
        values = np.frombuffer(self.values, dtype=np.float64)
        peak = float(values.max())
        p95 = None
        if n >= 2:
            k = (95 * n + 99) // 100 - 1  # 最近秩 ceil(0.95 * n)，转为零起始下标
            values.partition(k)
            p95 = float(values[k])
        drop = peak - self.last if n >= 2 else None
        return _Stats(n, (peak, p95, self.last, drop))


def _summarize(rows, markers, cancelled):
    """按 t 之前（含 t）最近一次标记归组；重复标签用各自的发生序次对齐。"""
    times, keys, occurrences = [], [], Counter()
    groups: dict[tuple[str | None, int], _Samples] = {_ALL: _Samples()}
    markers = sorted(markers, key=lambda item: item[0])  # 保持同一时刻标记的写入顺序
    if markers:
        groups[_BEFORE] = _Samples()
    for t, label in markers:
        if not isfinite(t):
            raise ValueError("场景标记时间无效")
        occurrences[label] += 1
        key = (label, occurrences[label])
        times.append(t)
        keys.append(key)
        groups[key] = _Samples()  # 即使该次打点之后没有采样，也不能与「没有打点」混为一谈。
    for t, values in rows:
        if cancelled.is_set():
            raise InterruptedError()
        pss = values.get('total_pss')
        if pss is None or not isfinite(pss) or pss < 0 or not isfinite(t):
            continue
        groups[_ALL].add(t, pss)
        if keys:
            i = bisect_right(times, t) - 1
            groups[keys[i] if i >= 0 else _BEFORE].add(t, pss)
    return {key: group.finish() for key, group in groups.items()}


def _compare(paths, serial, cancelled):
    summaries = []
    for path in paths:
        if cancelled.is_set():
            raise InterruptedError()
        with closing(SessionStore.open(path)) as store:
            if serial not in store.serials:
                raise ValueError("所选设备不在两场会话的共同设备中")
            summaries.append(_summarize(store.iter_rows(serial), store.markers(), cancelled))
    a, b = summaries
    return [(key, a.get(key), b.get(key)) for key in dict.fromkeys((*a, *b))]


class _Signals(QtCore.QObject):
    finished = QtCore.pyqtSignal(object, object, str)


class _CompareJob(QtCore.QRunnable):
    def __init__(self, paths, serial):
        super().__init__()
        self.paths, self.serial = paths, serial
        self.cancelled, self.signals = Event(), _Signals()

    def run(self):
        rows, error = [], ""
        try:
            rows = _compare(self.paths, self.serial, self.cancelled)
        except InterruptedError:
            pass
        except Exception as exc:  # 读取失败不影响正在进行的采集，错误只出现在本对话框。
            error = f"无法读取会话：{exc}"
        self.signals.finished.emit(self.cancelled, rows, error)


class _ComparisonTable(QtCore.QAbstractTableModel):
    """每个指标单独一行，不随指标数量增加表格宽度。"""

    HEADERS = ("场景 / 次序", "Total PSS", "A（MB）", "B（MB）", "B − A（MB）", "有效样本 A / B")

    def __init__(self, parent=None):
        super().__init__(parent)
        self.scenes = []

    def replace(self, scenes):
        self.beginResetModel()
        self.scenes = scenes
        self.endResetModel()

    def rowCount(self, parent=QtCore.QModelIndex()):
        return 0 if parent.isValid() else len(self.scenes) * len(_METRICS)

    def columnCount(self, parent=QtCore.QModelIndex()):
        return 0 if parent.isValid() else len(self.HEADERS)

    def headerData(self, section, orientation, role=QtCore.Qt.ItemDataRole.DisplayRole):
        if (role == QtCore.Qt.ItemDataRole.DisplayRole and orientation == QtCore.Qt.Orientation.Horizontal
                and 0 <= section < len(self.HEADERS)):
            return self.HEADERS[section]
        return None

    def data(self, index, role=QtCore.Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or role != QtCore.Qt.ItemDataRole.DisplayRole:
            return None
        row, metric = divmod(index.row(), len(_METRICS))
        key, a, b = self.scenes[row]
        col = index.column()
        if col == 0:
            if metric:
                return ""
            if key == _ALL:
                return "全程（全部样本）"
            if key == _BEFORE:
                return "首个标记前"
            return f"{key[0]} · 第 {key[1]} 次"
        if col == 1:
            return _METRICS[metric]
        if col in (2, 3):
            stat = a if col == 2 else b
            if stat is None:
                return "无此场景"
            if not stat.count:
                return "无有效样本"
            v = stat.metrics[metric]
            return "样本不足" if v is None else f"{v:.2f}"
        if col == 4:
            x, y = (s.metrics[metric] if s else None for s in (a, b))
            return "—" if x is None or y is None else f"{y - x:+.2f}"
        return f"{a.count if a else '—'} / {b.count if b else '—'}" if not metric else ""


def _caption(record):
    started = datetime.fromtimestamp(record['started']).strftime('%Y-%m-%d %H:%M:%S')
    state = "已结束" if record['state'] == 'finished' else "进行中或中断"
    return f"{started}  ·  {record['package']}  ·  {record['samples']} 点  ·  {state}"


class ComparisonDialog(QtWidgets.QDialog):
    def __init__(self, directory, parent=None):
        super().__init__(parent)
        self.setWindowTitle("历史会话对比")
        self.resize(790, 500)
        self._job = None
        self._records = {}
        layout = QtWidgets.QVBoxLayout(self)
        form = QtWidgets.QFormLayout()
        self.baseline, self.candidate, self.device = [QtWidgets.QComboBox() for _ in range(3)]
        for title, combo in (("基线会话 A", self.baseline), ("对比会话 B", self.candidate),
                             ("共同设备", self.device)):
            form.addRow(title, combo)
        layout.addLayout(form)
        note = QtWidgets.QLabel("按包名和采集时间选择两场会话，只比较同一设备。样本归入该时刻最近的标记，"
                                "同名标记按出现次序配对。末值为该段最后一个有效 PSS。\n"
                                "段内回落 = 峰值 − 末值，不代表退出场景后的释放量。P95（最近秩）和段内回落至少需 2 个有效样本。")
        note.setWordWrap(True)
        layout.addWidget(note)
        self.table = QtWidgets.QTableView()
        self.model = _ComparisonTable(self.table)
        self.table.setModel(self.model)
        vertical_header = self.table.verticalHeader()
        assert vertical_header is not None  # 视图自带表头
        vertical_header.hide()
        header = self.table.horizontalHeader()
        assert header is not None
        header.setSectionResizeMode(QtWidgets.QHeaderView.Stretch)
        self.table.setAlternatingRowColors(True)
        layout.addWidget(self.table, 1)
        footer = QtWidgets.QHBoxLayout()
        self.status = QtWidgets.QLabel()
        self.status.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        footer.addWidget(self.status, 1)
        self.compare_button = QtWidgets.QPushButton("开始对比")
        self.compare_button.setEnabled(False)
        self.compare_button.clicked.connect(self._start)
        footer.addWidget(self.compare_button)
        close = QtWidgets.QPushButton("关闭")
        close.clicked.connect(self.reject)
        footer.addWidget(close)
        layout.addLayout(footer)
        self.baseline.currentIndexChanged.connect(self._choose_baseline)
        self.candidate.currentIndexChanged.connect(self._choose_pair)
        self.device.currentIndexChanged.connect(self._selection_changed)
        try:
            records = SessionStore.list_sessions(directory)
            with QtCore.QSignalBlocker(self.baseline):
                # 通常 A 是较旧的一场、B 是较新的一场；用户仍可自行反向选择。
                seen, initial = set(), None
                for record in records:
                    try:
                        path = str(record['path'])
                        caption = _caption(record)
                    except (KeyError, ValueError, TypeError, OSError, OverflowError):
                        continue  # 单份档案元数据损坏不应妨碍比较其他记录。
                    if not record['package'] or path in self._records:
                        continue
                    self._records[path] = record
                    self.baseline.addItem(caption, path)
                    self.baseline.setItemData(self.baseline.count()-1, path, QtCore.Qt.ItemDataRole.ToolTipRole)
                    if initial is None and record['package'] in seen:
                        initial = self.baseline.count() - 1
                    seen.add(record['package'])
                if initial is not None:
                    self.baseline.setCurrentIndex(initial)
        except Exception as exc:
            self.status.setText(f"无法列出历史会话：{exc}")
            return
        self._choose_baseline()

    def _choose_baseline(self):
        path = self.baseline.currentData()
        with QtCore.QSignalBlocker(self.candidate):
            self.candidate.clear()
            if path is not None:
                package = self._records[path]['package']
                for other, record in self._records.items():
                    if other != path and record['package'] == package:
                        self.candidate.addItem(_caption(record), other)
                        self.candidate.setItemData(self.candidate.count()-1, other, QtCore.Qt.ItemDataRole.ToolTipRole)
        self._choose_pair()

    def _serials(self, path):
        serials = self._records[path].get('serials')
        if serials is None:
            with closing(SessionStore.open(path)) as store:
                serials = list(store.serials)
        return set(serials)

    def _choose_pair(self):
        a, b = self.baseline.currentData(), self.candidate.currentData()
        reason = ""
        with QtCore.QSignalBlocker(self.device):
            self.device.clear()
            if len(self._records) < 2:
                reason = "至少需要两场已保存的会话。"
            elif not a or not b:
                reason = "没有相同包名的另一场会话。"
            elif not self._records[a]['samples'] or not self._records[b]['samples']:
                reason = "所选会话为空，没有可比较的采样。"
            else:
                try:
                    self.device.addItems(sorted(self._serials(a) & self._serials(b)))
                    if not self.device.count():
                        reason = "这两场会话没有共同设备。"
                except Exception as exc:
                    reason = f"无法读取设备信息：{exc}"
        self._selection_changed()
        if reason:
            self.status.setText(reason)

    def _selection_changed(self):
        self.model.replace([])
        self.compare_button.setEnabled(bool(self.device.currentText()))
        self.status.setText("选择完成后点击“开始对比”。")

    def _busy(self, busy):
        for combo in (self.baseline, self.candidate, self.device):
            combo.setEnabled(not busy)
        self.compare_button.setEnabled(not busy and bool(self.device.currentText()))

    def _start(self):
        if self._job is not None or not self.device.currentText():
            return
        paths = (self.baseline.currentData(), self.candidate.currentData())
        self._job = _CompareJob(paths, self.device.currentText())
        self._job.signals.finished.connect(self._finished)
        self.model.replace([])
        self._busy(True)
        self.status.setText("正在读取所选设备的已保存样本…")
        pool = QtCore.QThreadPool.globalInstance()
        assert pool is not None  # Qt 始终提供全局线程池
        pool.start(self._job)

    @QtCore.pyqtSlot(object, object, str)
    def _finished(self, token, rows, error):
        if self._job is None or token is not self._job.cancelled:
            return
        self._job = None
        self._busy(False)
        self.model.replace(rows)
        if not error and rows:
            _, a, b = rows[0]  # 第一项固定为全程，即使所选设备从未产生有效样本。
            if not a.count or not b.count:
                self.status.setText("所选设备在至少一场会话中没有有效 PSS 样本，无法计算差值。")
                return
        self.status.setText(error or "对比完成。差值为 B 减 A；— 表示无法计算。")

    def done(self, result):
        if self._job is not None:
            self._job.cancelled.set()
            self._job = None
            self._busy(False)
            self.status.setText("已取消对比。")
        super().done(result)
