"""历史查看器离线回归：隔离的只读档案、范围/设备切换和有界绘制。"""

import math
import sys
from threading import Event, get_ident
from time import monotonic
from types import SimpleNamespace

import pytest
from PyQt5 import QtTest, QtWidgets

import history_dialog as history


def _row(t, pss: float = 100, cpu: float | None = 10):
    return t, {"total_pss": pss, "cpu_percent": cpu}


def _wait(qapp, condition):
    deadline = monotonic() + 5
    while not condition():
        if monotonic() > deadline:
            pytest.fail("未收到历史查看器的预期结果")
        qapp.processEvents()
        QtTest.QTest.qWait(2)


class _Archive:
    serials = ["A", "B"]

    def __init__(self, backend, path):
        self.backend = backend
        self.rows = backend.data[path]

    def bounds(self, serial):
        rows = self.rows[serial]
        return (rows[0][0], rows[-1][0]) if rows else None

    def markers(self):
        return [(40.0, "登录")]

    def events(self):
        return [("A", "crash", "FATAL", 75.0), ("B", "anr", "无响应", 25.0),
                ("A", "monitor_error", "logcat 已退出", 83.0), ("B", "gc", "常规日志", 5.0)]

    def iter_rows(self, serial, start=None, end=None):
        assert start is not None and end is not None
        self.backend.requests.append((serial, start, end, get_ident()))
        return (p for p in self.rows[serial] if start <= p[0] <= end)

    def close(self):
        self.backend.closed += 1


@pytest.fixture
def backend(monkeypatch, tmp_path):
    path = str(tmp_path / "first.sqlite")
    other = str(tmp_path / "second.sqlite")
    stub = SimpleNamespace(
        directory=str(tmp_path), path=path, other=other, requests=[], opened=0, closed=0,
        sessions=[dict(path=path, started=1_700_000_000.0, package="app.one", samples=102, state="active"),
                  dict(path=other, started=1_600_000_000.0, package="app.two", samples=0, state="finished")],
        data={path: {"A": [_row(float(i), 900 if i == 60 else 100,
                               math.nan if i == 0 else 50 if i == 92 else 5) for i in range(101)],
                     "B": [_row(100.0122, 120, None)]},
              other: {"A": [], "B": []}})

    def sessions(directory):
        assert directory == stub.directory
        return stub.sessions

    def open_archive(name):
        stub.opened += 1
        return _Archive(stub, name)

    stub.list_sessions = sessions
    stub.open = open_archive
    monkeypatch.setattr(history, "SessionStore", stub)
    return stub


def _ready(qapp, backend):
    dialog = history.HistoryDialog(backend.directory)
    dialog.show()
    _wait(qapp, lambda: dialog.panel.isVisible())
    return dialog


def test_session_device_range_and_export(qapp, backend, monkeypatch):
    dialog = _ready(qapp, backend)
    try:
        assert dialog.isModal()
        assert "未标记结束" in dialog.sessions.currentText()
        assert dialog.sessions.currentData() == backend.path
        assert dialog.start_box.value() == 0 and dialog.end_box.value() == 100
        assert dialog.panel.right_vb is not None
        assert "101 个原始点" in dialog.status.text()
        assert dialog.panel.curves[history._CPU].opts['connect'] == 'finite'
        assert math.isnan(dialog.panel.curves[history._CPU].yData[0])
        dialog.start_box.setValue(11)
        dialog.end_box.setValue(15)
        dialog.apply_btn.click()
        _wait(qapp, lambda: "5 个原始点" in dialog.status.text())
        assert list(dialog.panel.curves[history._PSS].xData) == [11, 12, 13, 14, 15]
        dialog.start_box.setValue(16)
        dialog.apply_btn.click()
        assert "不能晚于" in dialog.status.text()

        calls = []
        monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", lambda *args: ("chosen", ""))
        monkeypatch.setitem(sys.modules, "report_job", SimpleNamespace(run_report=lambda *a: calls.append(a) or True))
        dialog._export('xlsx')
        assert calls == [(dialog, backend.path, 'chosen.xlsx', 'xlsx')]
        assert "整个会话" in dialog.status.text()

        dialog.devices.setCurrentText("B")
        _wait(qapp, lambda: "CPU 无有效值" in dialog.status.text())
        assert dialog.end_box.value() == pytest.approx(100.013)
        assert list(dialog.panel.curves[history._PSS].xData) == [100.0122]
        names = [dialog.jumps.itemText(i) for i in range(dialog.jumps.count())]
        assert any('无响应' in n for n in names) and not any('FATAL' in n or '常规日志' in n for n in names)
        dialog.sessions.setCurrentIndex(1)
        _wait(qapp, lambda: '没有采样点' in dialog.empty.text())
        assert dialog.panel.isHidden() and dialog.export_btn.isEnabled()
        assert backend.opened == backend.closed
        assert all(worker != get_ident() for *_, worker in backend.requests)
    finally:
        dialog.close()


@pytest.mark.parametrize("label,t", [("PSS 峰值", 60), ("CPU 峰值", 92), ("场景", 40),
                                     ("CRASH", 75), ("监听中断 · logcat 已退出", 83)])
def test_jump_centers_selected_landmark_and_restores_full_range(qapp, backend, label, t):
    dialog = _ready(qapp, backend)
    try:
        idx = next(i for i in range(1, dialog.jumps.count()) if label in dialog.jumps.itemText(i))
        dialog.jumps.setCurrentIndex(idx)
        dialog.jumps.activated[int].emit(idx)
        _wait(qapp, lambda: dialog.panel.isVisible() and dialog.focus_line.isVisible())
        assert dialog.focus_line.value() == t
        assert backend.requests[-1][0:3] == ("A", max(0, t - 15), min(100, t + 15))
        dialog.full_btn.click()
        _wait(qapp, lambda: dialog.panel.isVisible() and not dialog.focus_line.isVisible())
        assert dialog.start_box.value() == 0 and dialog.end_box.value() == 100
    finally:
        dialog.close()


def test_decimation_is_bounded_preserves_extrema_and_never_bridges_missing_cpu():
    count = 30_000
    rows = (_row(t, 5000 if t == 1701 else 100, None if t % 13 == 0 else 99 if t == 1501 else 4)
            for t in range(count))
    result = history._summarize(rows, 0, count, Event())
    assert result is not None
    _, _, n, series, peaks = result
    (px, py), (cx, cy), normalized = series
    assert n == count and peaks[:2] == [(1701, 5000), (1501, 99)]
    # 这批数据没有规范化 CPU：不能把它画成 0，也不提供峰值定位
    assert peaks[2] is None and all(math.isnan(y) for y in normalized[1])
    assert (px[0], px[-1]) == (0, count-1)
    assert (1701, 5000) in zip(px, py) and (1501, 99) in zip(cx, cy)
    assert max(len(px), len(cx)) <= history._BINS * 8
    previous = None
    for x, y in zip(cx, cy):
        if math.isnan(y):
            previous = None
        else:
            if previous is not None:
                assert previous // 13 == x // 13
            previous = x


def test_empty_archive_list_and_failed_read_allow_refresh(qapp, backend):
    original = backend.list_sessions
    backend.list_sessions = lambda directory: []
    dialog = history.HistoryDialog(backend.directory)
    dialog.show()
    try:
        _wait(qapp, lambda: '尚无已保存' in dialog.empty.text())
        assert not dialog.export_btn.isEnabled() and not dialog.apply_btn.isEnabled()
        backend.list_sessions = original
        backend.open = lambda path: (_ for _ in ()).throw(OSError('磁盘读取失败'))
        dialog._refresh()
        _wait(qapp, lambda: '磁盘读取失败' in dialog.empty.text())
        assert not dialog.apply_btn.isEnabled() and not dialog.export_btn.isEnabled()
    finally:
        dialog.close()


def test_real_archive_reopens_in_history_without_changing_it(qapp, tmp_path):
    from mem_monitor import ALL_KEYS
    from session_store import SessionStore

    store = SessionStore.create(tmp_path, 'com.demo.reader', ['emulator-5554'])
    try:
        values = dict.fromkeys(ALL_KEYS, 0.0)
        for i in range(6):
            store.append('emulator-5554', i / 3, dict(values, total_pss=i, cpu_percent=math.nan if not i else i))
        store.add_marker(0.5, '结算')
        store.add_event('emulator-5554', 'crash', '测试事件', 1.8)
        store.finish()
    finally:
        store.close()
    before = SessionStore.list_sessions(tmp_path)
    dialog = history.HistoryDialog(tmp_path)
    dialog.show()
    try:
        _wait(qapp, lambda: dialog.panel.isVisible())
        assert '已结束' in dialog.sessions.currentText()
        assert dialog.devices.currentText() == 'emulator-5554'
        assert list(dialog.panel.curves[history._PSS].yData) == list(range(6))
        assert dialog.end_box.value() == pytest.approx(1.8)
        # 占位项 + PSS / CPU / 规范化 CPU 三个峰值 + 场景 + 崩溃事件
        assert dialog.jumps.count() == 6
        assert any("规范化 CPU 峰值" in dialog.jumps.itemText(i) for i in range(dialog.jumps.count()))
        assert list(dialog.panel.curves[history._NORM].yData) == [0.0] * 6
    finally:
        dialog.close()
    assert SessionStore.list_sessions(tmp_path) == before


def test_changed_selection_discards_late_result(qapp, backend):
    started, release, finished = Event(), Event(), Event()
    original = backend.open

    def open_archive(path):
        result = original(path)
        if path == backend.path:
            def markers():
                started.set()
                release.wait(4)
                finished.set()
                return []
            result.markers = markers
        return result

    backend.open = open_archive
    dialog = history.HistoryDialog(backend.directory)
    dialog.show()
    try:
        _wait(qapp, started.is_set)
        dialog.sessions.setCurrentIndex(1)
        release.set()
        _wait(qapp, lambda: '没有采样点' in dialog.empty.text() and finished.is_set())
        assert dialog.sessions.currentData() == backend.other
        assert dialog.panel.isHidden() and backend.opened == backend.closed
    finally:
        release.set()
        dialog.close()
