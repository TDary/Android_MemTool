"""离线会话回归：图表有界，报告保留全程；区分等待应用与设备掉线。"""

import csv
import re
from pathlib import Path

import pytest
from openpyxl import load_workbook
from PyQt5 import QtWidgets

import gui
from conftest import feed_sample, start_monitoring


def _save(handler, path, monkeypatch):
    """仅代选保存路径；实际渲染、写入和随后读回都走真实格式。"""
    suggestions = []

    def choose(_parent, _title, default, file_filter):
        suggestions.append(Path(default).name)
        return str(path), file_filter

    with monkeypatch.context() as patch:
        patch.setattr(QtWidgets.QFileDialog, "getSaveFileName", staticmethod(choose))
        patch.setattr(QtWidgets.QMessageBox, "warning", staticmethod(
            lambda _parent, title, text: pytest.fail(f"{title}: {text}")))
        handler()
    assert path.is_file()
    return suggestions[0]


def _csv_rows(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def test_full_session_exports_outlive_plot_and_package_editor(window, tmp_path, monkeypatch):
    w, _, devices = window
    monkeypatch.setattr(gui, "HISTORY_LEN", 3)
    package = "com.example.original"
    start_monitoring(w, devices, ("A", "B"), package)
    # 两台设备分开计数，且各自的峰值都在滚动窗口之外。
    series = {"A": [41.5, 410.5, 21, 22, 23], "B": [208.25, 30, 31, 32]}
    for i in range(5):
        for serial, values in series.items():
            if i < len(values):
                feed_sample(w, serial, i + 1, pss_kb=1024 * values[i], cpu=11.5 + i)
        if i == 0:
            with monkeypatch.context() as patch:
                patch.setattr(gui.time, "monotonic", lambda: w.start_time + 1.5)
                w.marker_edit.setText("进入场景")
                w.on_mark_scene()
            w.on_event("A", "gc", "首段回收", w.start_time + 1.75)
    for serial, values in series.items():
        _, y = w.plot_panel.curves[f"{serial}:total_pss"].getData()
        assert list(y) == values[-3:]

    w.on_stop()
    w.pkg_combo.setCurrentText("com.example.edited")
    csv_path, xlsx_path, html_path = (tmp_path / f"first.{ext}" for ext in ("csv", "xlsx", "html"))
    for handler, path in [(w.on_export_csv, csv_path), (w.on_export_xlsx, xlsx_path),
                          (w.on_report_html, html_path)]:
        name = _save(handler, path, monkeypatch)
        assert "com_example_original" in name and "edited" not in name

    rows = _csv_rows(csv_path)
    assert len(rows) == 9
    for serial, values in series.items():
        device_rows = [r for r in rows if r["device"] == serial]
        assert [(float(r["time_s"]), float(r["total_pss_mb"]), float(r["cpu_percent"]), r["场景"])
                for r in device_rows] == [
            (i + 1, v, 11.5 + i, "" if i == 0 else "进入场景") for i, v in enumerate(values)]

    wb = load_workbook(xlsx_path, read_only=True, data_only=True)
    try:
        summary = list(wb["汇总"].values)
        assert ("应用包名", package) in [r[:2] for r in summary]
        assert ("总采样点数", 9) in [r[:2] for r in summary]
        assert ("进入场景", 1.5) in [r[:2] for r in summary]
        assert {(r[3], r[6], r[7]) for r in summary if r[0] == "Total PSS"} == {
            (max(values), values[0], values[-1]) for values in series.values()}
        for number, (serial, values) in enumerate(series.items(), start=1):
            header, *raw = wb[f"设备{number:02d}"].values
            assert all(row[header.index("设备")] == serial for row in raw)
            assert [r[header.index("Total PSS(MB)")] for r in raw] == values
            assert [(r[0], r[1]) for r in raw] == [
                (i + 1, None if i == 0 else "进入场景") for i in range(len(values))]
    finally:
        wb.close()

    html = html_path.read_text(encoding="utf-8")
    assert package in html and "com.example.edited" not in html
    assert "总采样点数：9" in html and "进入场景" in html and "首段回收" in html
    assert "当前视图" in html and "采集全程" in html
    assert "data:image/png;base64,iVBOR" in html
    for serial, values in series.items():
        section = html.split(f"<h3>设备 {serial}（{len(values)} 点", 1)[1].split("</table>", 1)[0]
        row = section.split("<td>Total PSS</td><td>MB</td>", 1)[1].split("</tr>", 1)[0]
        stats = [float(x) for x in re.findall(r"<td>([^<]+)</td>", row)]
        assert (stats[1], stats[4], stats[5]) == (max(values), values[0], values[-1])

    start_monitoring(w, devices, ("A",), "com.example.second")
    feed_sample(w, "A", 1, pss_kb=2048)
    w.on_stop()
    second_csv, second_html = tmp_path / "second.csv", tmp_path / "second.html"
    assert "com_example_second" in _save(w.on_export_csv, second_csv, monkeypatch)
    new_rows = _csv_rows(second_csv)
    assert [(r["device"], float(r["total_pss_mb"]), r["场景"]) for r in new_rows] == [("A", 2, "")]
    _save(w.on_report_html, second_html, monkeypatch)
    report = second_html.read_text(encoding="utf-8")
    assert "com.example.second" in report and "总采样点数：1" in report
    assert not any(old in report for old in (package, "进入场景", "首段回收", "设备 B（"))


@pytest.mark.parametrize("interval", [0.5, 1.0, 2.0, 3.0])
def test_realtime_leak_uses_elapsed_time_at_every_interval(window, interval):
    w, _, devices = window
    w.interval_combo.setCurrentText(str(interval))
    start_monitoring(w, devices, ("A",))
    t, mb, n = 0.0, 100.0, 0
    # 每帧还会花不固定的时间采集，不可把设置的 sleep 间隔当作实际周期。
    for rate in (0.0, 6.0, 0.0):
        phase_end = t + 140
        while t < phase_end:
            dt = interval + (0.2 if n % 2 else 0.5)
            t += dt
            mb += rate * dt / 60
            if t < phase_end:
                # 中间帧只补入检测历史，最后一帧通过 GUI 真实数据入口触发拟合。
                w.session_data["A"]["pss_history"].append((t, mb))
            else:
                feed_sample(w, "A", t, pss_kb=mb * 1024)
            n += 1
        if rate:
            assert "[A]" in w.leak_status.text()
            assert "6.0 MB/min" in w.leak_status.text()
        else:
            assert w.leak_status.text() == ""


def test_collector_waits_through_six_absent_frames_then_delivers_sample(qapp):
    from mem_monitor import AppNotRunningError

    class SimulatedMonitor:
        running = restart_flag = False
        reads = 0

        def start_stream(self):
            pass

        def stop_stream(self):
            pass

        def read_sample(self):
            self.reads += 1
            if self.reads <= 6:
                raise AppNotRunningError("目标应用未运行")
            self.running = False
            return {"total_pss": 2048}

    monitor = SimulatedMonitor()
    thread = gui.CollectorThread("A", monitor)
    waiting, errors, samples = [], [], []
    thread.app_waiting.connect(lambda s, msg: waiting.append((s, msg)))
    thread.error.connect(lambda s, msg: errors.append((s, msg)))
    thread.sample_ready.connect(lambda s, data: samples.append((s, data["total_pss"])))
    thread.run()  # 同步执行真实采集循环，只有 monitor 是替身。
    assert monitor.reads == 7 and waiting and all(s == "A" for s, _ in waiting)
    assert not errors and samples == [("A", 2048)]


def test_waiting_signal_preserves_device_connection_and_recovers(window):
    w, _, devices = window
    start_monitoring(w, devices, ("A",))
    thread = w.sessions["A"]["thread"]
    thread.app_waiting.emit("A", "目标应用未运行")
    assert "等待" in w.monitor_chip.text() or "未运行" in w.monitor_chip.text()
    assert w.connection_chip.property("state") == "connected"
    assert w.sample_count == 0
    thread.sample_ready.emit("A", {"total_pss": 2048, "time": w.start_time + 1})
    assert w.monitor_chip.property("state") == "running"
    assert w.connection_chip.property("state") == "connected" and w.sample_count == 1


def test_gui_history_and_missing_cpu_survive_restart(window, tmp_path, monkeypatch):
    import math
    from conftest import make_window, close_window
    from session_store import SessionStore

    w, settings, devices = window
    start_monitoring(w, devices, ("A", "B"))
    feed_sample(w, "A", 1, cpu=float("nan"))
    feed_sample(w, "B", 1, cpu=0)
    assert w.stat_table.item(0, 2).text() == "—"
    assert w.readouts.values["cpu_percent"].text() == "0.0"
    assert "1/2" in w.readouts.headings["cpu_percent"].text()
    w.marker_edit.setText("结算")
    w.on_mark_scene()
    w.on_event("A", "crash", "目标应用崩溃", w.start_time + 2)
    w.on_stop()
    csv_path = tmp_path / "missing.csv"
    _save(w.on_export_csv, csv_path, monkeypatch)
    assert [r["cpu_percent"] for r in _csv_rows(csv_path)] == ["", "0.00"]
    w.close()
    fresh = make_window(settings)
    try:
        assert fresh.stat_table.item(0, 2).text() == "—"
        record, = SessionStore.list_sessions(fresh.history_dir)
        assert record["samples"] == 2 and record["state"] == "finished"
        store = SessionStore.open(record["path"])
        try:
            assert store.markers()[0][1] == "结算"
            assert store.events() == [("A", "crash", "目标应用崩溃", 2.0)]
            assert math.isnan(next(store.iter_rows("A"))[1]["cpu_percent"])
        finally:
            store.close()
    finally:
        close_window(fresh)


def test_unwritable_history_keeps_previous_archive(window, tmp_path, monkeypatch):
    w, _, devices = window
    start_monitoring(w, devices, ("A",))
    feed_sample(w, "A", 1, pss_kb=3072)
    w.on_stop()
    old_path = w._archive.path
    w.history_dir = tmp_path / "not-a-directory"
    w.history_dir.write_text("reserved", encoding="utf-8")
    warnings = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", staticmethod(
        lambda _w, title, text: warnings.append(text)))
    w.on_start()
    assert warnings and not w.sessions and w._archive.path == old_path
    assert next(w._archive.iter_rows("A"))[1]["total_pss"] == 3.0


def test_invalid_package_keeps_previous_session_exportable(window, tmp_path, monkeypatch):
    w, settings, devices = window
    start_monitoring(w, devices, ("A",), "com.example.valid")
    feed_sample(w, "A", 1.0, pss_kb=5120)
    w.on_stop()
    w.pkg_combo.setCurrentText("not a package")
    warnings = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", staticmethod(
        lambda _parent, title, text: warnings.append(f"{title}：{text}")))
    w.on_start()
    assert warnings and "包名" in warnings[0]
    assert not w.sessions and w.sample_count == 1
    assert settings.value("package") == "com.example.valid"
    path = tmp_path / "unchanged.csv"
    assert "com_example_valid" in _save(w.on_export_csv, path, monkeypatch)
    rows = _csv_rows(path)
    assert [(r["device"], float(r["total_pss_mb"])) for r in rows] == [("A", 5.0)]
