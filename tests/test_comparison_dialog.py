"""离屏验证真实的持久会话、设备过滤、后台计算与表格显示，不连接 adb。"""

from contextlib import closing
from pathlib import Path
from threading import Event

import pytest
from PyQt5 import QtCore

import comparison_dialog as comparison
from mem_monitor import ALL_KEYS
from session_store import SessionStore


def _record(directory, package, serials, rows=(), markers=(), finished=True):
    with closing(SessionStore.create(directory, package, serials)) as store:
        for serial, t, pss in rows:
            store.append(serial, t, {**dict.fromkeys(ALL_KEYS, 0.0), 'total_pss': pss})
        for t, label in markers:
            store.add_marker(t, label)
        if finished:
            store.finish()
        assert store.path is not None
        return store.path


def _choose(combo, data):
    index = combo.findData(data)
    assert index >= 0
    combo.setCurrentIndex(index)


def _cells(dialog):
    model = dialog.table.model()
    return [[model.index(row, col).data() for col in range(model.columnCount())]
            for row in range(model.rowCount())]


def _run(dialog):
    # 等待真实的线程→界面信号，仅用计时器设置失败上限；不等待其他 Qt 全局任务。
    loop = QtCore.QEventLoop()
    timer = QtCore.QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    dialog.compare_button.click()
    assert dialog._job is not None
    dialog.model.modelReset.connect(loop.quit)  # 完成槽在 GUI 线程重置模型，尚未进入事件循环
    timer.start(3000)
    loop.exec_()
    assert timer.isActive() and dialog._job is None
    timer.stop()


def test_recent_marker_and_nearest_rank():
    # 逆序写入、边界等于打点、重复标签、同刻重复打点、非有限 PSS。
    markers = [(30, '加载'), (1, '加载'), (27, '暂停'), (27, '完成'), (50, '收尾')]
    rows = [(t, {'total_pss': value}) for t, value in (
        [(0, 0), (31, 82), (30, 80), (31, 81), (49, float('nan'))]
        + [(i, i) for i in range(20, 0, -1)] + [(27, float('inf'))])]
    result = comparison._summarize(rows, markers, Event())
    assert result[comparison._BEFORE].metrics == (0, None, 0, None)
    assert result['加载', 1].metrics == (20, 19, 20, 0)
    assert result['加载', 2].metrics == (82, 82, 81, 1)
    assert result['加载', 2].count == 3
    assert result['完成', 1].count == result['暂停', 1].count == result['收尾', 1].count == 0
    assert result[comparison._ALL].count == 24
    assert result[comparison._ALL].metrics == (82, 81, 81, 1)


def test_real_sessions_filter_and_table(qapp, tmp_path):
    pkg = 'com.example.test'
    a = _record(tmp_path, pkg, ['D', 'A'], [('A', 0, 999), ('D', 0, 10), ('D', 1, 30), ('D', 2, 25)],
                [(1, '登录'), (2, '登录'), (20, '退出')])
    b = _record(tmp_path, pkg, ['B', 'D'], [('B', 0, 888), ('D', 0, 12), ('D', 1, 35), ('D', 2, 27)],
                [(1, '登录')], finished=False)
    foreign = _record(tmp_path, 'different.app', ['D'], [('D', 0, 777)])
    dialog = comparison.ComparisonDialog(tmp_path)
    try:
        _choose(dialog.baseline, a)
        assert dialog.candidate.count() == 1 and dialog.candidate.currentData() == b
        assert dialog.candidate.findData(foreign) == dialog.candidate.findData(a) == -1
        assert pkg in dialog.baseline.currentText() and '进行中或中断' in dialog.candidate.currentText()
        assert dialog.device.count() == 1 and dialog.device.currentText() == 'D'
        assert dialog.compare_button.isEnabled() and not _cells(dialog)
        _run(dialog)
        assert '对比完成' in dialog.status.text()
        cells = _cells(dialog)
        assert cells[0][2:] == ['30.00', '35.00', '+5.00', '3 / 3']
        assert cells[2][2:5] == ['25.00', '27.00', '+2.00']
        assert cells[3][1:5] == ['段内回落', '5.00', '8.00', '+3.00']
        login = next(i for i, r in enumerate(cells) if r[0] == '登录 · 第 1 次')
        assert cells[login][2:] == ['30.00', '35.00', '+5.00', '1 / 2']
        assert cells[login + 1][2:5] == ['样本不足', '35.00', '—']
        assert cells[login + 2][2:5] == ['30.00', '27.00', '-3.00']
        assert cells[login + 3][1:5] == ['段内回落', '样本不足', '8.00', '—']
        assert next(r for r in cells if r[0] == '登录 · 第 2 次')[2:5] == ['25.00', '无此场景', '—']
        assert next(r for r in cells if r[0] == '退出 · 第 1 次')[2:5] == ['无有效样本', '无此场景', '—']
        _choose(dialog.baseline, foreign)
        assert not _cells(dialog) and not dialog.compare_button.isEnabled()
        assert '相同包名' in dialog.status.text()
    finally:
        dialog.close()
    with closing(SessionStore.open(b)) as unchanged:
        assert unchanged.state == 'active' and unchanged.samples == 4


def test_no_markers_and_corrupt_file_after_selection(qapp, tmp_path):
    a = _record(tmp_path, 'pkg', ['X'], [('X', 0, 1), ('X', 1, 9)])
    b = _record(tmp_path, 'pkg', ['X'], [('X', 0, 4), ('X', 1, 6)])
    dialog = comparison.ComparisonDialog(tmp_path)
    try:
        _choose(dialog.baseline, a)
        _run(dialog)
        cells = _cells(dialog)
        assert len(cells) == 4 and '全程' in cells[0][0]
        assert cells[0][2:] == ['9.00', '6.00', '-3.00', '2 / 2']
        Path(b).write_bytes(b'no database here')
        _run(dialog)
        assert not _cells(dialog) and '无法读取会话' in dialog.status.text()
    finally:
        dialog.close()


def test_common_device_has_no_samples(qapp, tmp_path):
    a = _record(tmp_path, 'pkg', ['D', 'X'], [('X', 0, 500)])
    _record(tmp_path, 'pkg', ['D'], [('D', 0, 4)])
    dialog = comparison.ComparisonDialog(tmp_path)
    try:
        _choose(dialog.baseline, a)
        _run(dialog)
        assert '没有有效 PSS 样本' in dialog.status.text()
        assert _cells(dialog)[0][2:] == ['无有效样本', '4.00', '—', '0 / 1']
    finally:
        dialog.close()


@pytest.mark.parametrize('case,reason', [('none', '至少需要两场'), ('one', '至少需要两场'),
                                         ('empty', '为空'), ('disjoint', '没有共同设备')])
def test_unavailable_selection(qapp, tmp_path, case, reason):
    if case != 'none':
        _record(tmp_path, 'pkg', ['D'], [('D', 0, 1)])
    if case == 'empty':
        _record(tmp_path, 'pkg', ['D'])
    elif case == 'disjoint':
        _record(tmp_path, 'pkg', ['E'], [('E', 0, 1)])
    dialog = comparison.ComparisonDialog(tmp_path)
    try:
        assert reason in dialog.status.text()
        assert not dialog.compare_button.isEnabled() and not _cells(dialog)
    finally:
        dialog.close()
