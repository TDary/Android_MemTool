"""后台报告的离线集成测试：真实只读会话、模态事件循环、原子发布。"""

import base64
import codecs
import csv
import math
import threading
from pathlib import Path

import pytest
from openpyxl import load_workbook
from PyQt5 import QtCore, QtWidgets

import report_job
from mem_monitor import ALL_KEYS, MEM_KEYS
from session_store import SessionStore


@pytest.fixture
def archive(tmp_path):
    store = SessionStore.create(tmp_path, "com.example.archive", ["设备A", "设备B"])
    try:
        store.add_marker(1.5, "启动, 完成")
        store.add_event("设备B", "anr", "归档事件<&>", 2.5)
        for serial, t, pss, cpu in [("设备A", 1, 3.5, math.nan), ("设备B", 3, 4.5, 9.5),
                                    ("设备A", 2, 5.5, 0)]:
            values = dict.fromkeys(ALL_KEYS, 0.0)
            values.update(total_pss=pss, cpu_percent=cpu)
            store.append(serial, t, values)
        store.finish()
        assert store.path is not None
        return Path(store.path)
    finally:
        store.close()


@pytest.fixture
def output_dir(tmp_path):
    directory = tmp_path / "导出目录"
    directory.mkdir()
    return directory


@pytest.mark.parametrize("kind", ["csv", "xlsx", "html"])
def test_real_report(qapp, archive, output_dir, kind):
    path = output_dir / ("原有报告." + kind)
    path.write_bytes(b"ORIGINAL")
    # 图片是 GUI 线程准备的快照；工作线程不得访问界面。
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR4"
                           "2mP8/x8AAwMCAO+aHioAAAAASUVORK5CYII=")
    assert report_job.run_report(None, archive, path, kind, png) is True
    assert list(output_dir.iterdir()) == [path]
    if kind == "csv":
        assert path.read_bytes().startswith(codecs.BOM_UTF8)
        with path.open(encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            assert reader.fieldnames == ["device", "time_s", "场景"] + [
                k + "_mb" if k in MEM_KEYS else k for k in ALL_KEYS]
            assert [(r["device"], r["time_s"], r["场景"], r["total_pss_mb"], r["cpu_percent"])
                    for r in reader] == [
                ("设备A", "1.00", "", "3.50", ""), ("设备A", "2.00", "启动, 完成", "5.50", "0.00"),
                ("设备B", "3.00", "启动, 完成", "4.50", "9.50")]
    elif kind == "xlsx":
        wb = load_workbook(path, data_only=True, read_only=True)
        try:
            summary = [r[:2] for r in wb["汇总"].values]
            assert ("应用包名", "com.example.archive") in summary
            assert ("总采样点数", 3) in summary
            assert ("启动, 完成", 1.5) in summary
            header, first, second = wb["设备01"].values
            i = header.index("CPU(%)")
            assert first[i] is None and second[i] == 0
            assert first[header.index("设备")] == "设备A"
            header, row = wb["设备02"].values
            assert row[header.index("设备")] == "设备B" and row[header.index("CPU(%)")] == 9.5
        finally:
            wb.close()
    else:
        report = path.read_text(encoding="utf-8")
        for text in ("com.example.archive", "总采样点数：3", "设备A", "设备B", "启动, 完成",
                     "归档事件&lt;&amp;&gt;", base64.b64encode(png).decode()):
            assert text in report
        assert ">nan<" not in report.lower()


class _CancelFromGui(QtCore.QObject):
    ready = QtCore.pyqtSignal()

    def __init__(self):
        super().__init__()
        self.release = threading.Event()
        self.clicked = False
        self.ready.connect(self.cancel, QtCore.Qt.QueuedConnection)

    @QtCore.pyqtSlot()
    def cancel(self):
        try:
            dialog = QtWidgets.QApplication.activeModalWidget()
            if dialog is not None:
                button = dialog.findChild(QtWidgets.QPushButton)
                if button is not None:
                    button.click()
                    self.clicked = True
        finally:
            self.release.set()


@pytest.mark.parametrize("kind", ["csv", "xlsx", "html"])
def test_cancel_during_read_keeps_original(qapp, archive, output_dir, kind, monkeypatch):
    dest = output_dir / ("existing." + kind)
    dest.write_bytes(b"previous report")
    trigger = _CancelFromGui()
    gui_thread = threading.get_ident()
    opens = []
    original_open = SessionStore.open
    original_rows = SessionStore.iter_rows

    def track_open(path):
        opens.append(threading.get_ident())
        return original_open(path)

    def pause_once(store, serial):
        for row in original_rows(store, serial):
            if not trigger.release.is_set():
                trigger.ready.emit()
                assert trigger.release.wait(5), "导出时 GUI 未处理取消事件"
            yield row

    monkeypatch.setattr(SessionStore, "open", staticmethod(track_open))
    monkeypatch.setattr(SessionStore, "iter_rows", pause_once)
    assert report_job.run_report(None, archive, dest, kind) is False
    assert trigger.clicked and len(opens) == 1 and opens[0] != gui_thread
    assert dest.read_bytes() == b"previous report" and list(output_dir.iterdir()) == [dest]


def test_cancel_after_writing_stage_never_publishes(qapp, archive, output_dir, monkeypatch):
    dest = output_dir / "new.html"
    trigger = _CancelFromGui()
    original_html = report_job.export_html

    def pause_after_export(stage, *args, **kwargs):
        original_html(stage, *args, **kwargs)
        assert Path(stage).stat().st_size > 0
        assert not dest.exists()
        trigger.ready.emit()
        assert trigger.release.wait(5), "导出时 GUI 未处理取消事件"

    monkeypatch.setattr(report_job, "export_html", pause_after_export)
    assert report_job.run_report(None, archive, dest, "html") is False
    assert trigger.clicked and list(output_dir.iterdir()) == []


def test_write_error_keeps_original_and_cleans_stage(qapp, archive, output_dir, monkeypatch):
    path = output_dir / "report.xlsx"
    path.write_bytes(b"keep")

    def fail(stage, *args, **kwargs):
        Path(stage).write_bytes(b"incomplete workbook")
        raise OSError("磁盘已满")

    monkeypatch.setattr(report_job, "export_xlsx", fail)
    with pytest.raises(RuntimeError, match="XLSX.*磁盘已满"):
        report_job.run_report(None, archive, path, "xlsx")
    assert list(output_dir.iterdir()) == [path] and path.read_bytes() == b"keep"


def test_failed_publish_preserves_old_file(qapp, archive, output_dir, monkeypatch):
    path = output_dir / "unavailable.csv"
    path.write_bytes(b"previous content")

    def fail_replace(stage, dest):
        assert dest == path and Path(stage).parent == path.parent
        assert Path(stage).read_bytes().startswith(codecs.BOM_UTF8)
        assert path.read_bytes() == b"previous content"
        raise PermissionError("目标文件被占用")

    monkeypatch.setattr(report_job.os, "replace", fail_replace)
    with pytest.raises(RuntimeError, match="CSV.*目标文件被占用"):
        report_job.run_report(None, archive, path, "csv")
    assert list(output_dir.iterdir()) == [path] and path.read_bytes() == b"previous content"


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm"])
def test_refuse_to_overwrite_archive(qapp, archive, suffix):
    with pytest.raises(RuntimeError, match="覆盖源会话"):
        report_job.run_report(None, archive, str(archive) + suffix, "csv")
    store = SessionStore.open(archive)
    try:
        assert len(list(store.iter_rows("设备A"))) == 2
    finally:
        store.close()
