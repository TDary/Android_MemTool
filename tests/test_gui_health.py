"""离线验证：两台设备的健康状态、事件可观测性与会话边界。"""

from contextlib import closing

from PyQt5 import QtWidgets

import gui
from conftest import feed_sample, start_monitoring
from session_store import SessionStore


def test_only_the_affected_device_can_clear_a_communication_warning(window):
    w, _, devices = window
    start_monitoring(w, devices, ("device-a", "device-b"))
    a, b = (w.sessions[key]["thread"] for key in ("device-a", "device-b"))
    feed_sample(w, "device-a", 1, pss_kb=1024)
    a.error.emit("device-a", "连接超时")
    feed_sample(w, "device-b", 2, pss_kb=5120)
    assert "通信异常" in w.monitor_chip.text() and "采集中" in w.monitor_chip.text()
    assert "[device-a] 通信异常：连接超时" in w.monitor_chip.toolTip()
    assert "[device-b] 采集中" in w.monitor_chip.toolTip()
    assert w.connection_chip.property("state") == "warning"
    assert w.readouts.values["total_pss"].text() == "5.0"

    w.refresh_devices(auto_retry=False)  # 枚举成功不等于该机采样通道已经恢复
    assert w.connection_chip.property("state") == "warning"
    b.app_waiting.emit("device-b", "应用未启动")
    assert "通信异常" in w.monitor_chip.text() and "等待应用" in w.monitor_chip.text()
    assert w.readouts.values["total_pss"].text() == "—"
    feed_sample(w, "device-a", 3, pss_kb=2048)
    assert "等待应用" in w.monitor_chip.text() and "通信异常" not in w.monitor_chip.text()
    assert w.connection_chip.property("state") == "connected"
    feed_sample(w, "device-b", 4, pss_kb=5120)
    assert w.monitor_chip.property("state") == "running"
    assert w.readouts.values["total_pss"].text() == "2.0 – 5.0"


def test_permanent_collector_failure_survives_other_samples_and_auto_stop(window):
    w, _, devices = window
    start_monitoring(w, devices, ("A", "B"))
    a, b = (w.sessions[key]["thread"] for key in ("A", "B"))
    a.failed_limit.emit("A", "连续失败 5 次；请检查连接后重新开始采集")
    w.on_session_finished("A", a)
    feed_sample(w, "B", 1)
    a.app_waiting.emit("A", "滞后的通知")
    feed_sample(w, "A", 2)
    assert w.sample_count == 1
    assert "因连续失败已停" in w.monitor_chip.text()
    assert "[B] 采集中" in w.monitor_chip.toolTip()
    assert not w.start_btn.isEnabled() and w.stop_btn.isEnabled()
    assert not w._archive_finished
    b.error.emit("B", "启动流失败")
    w.on_session_finished("B", b)
    assert "[A] 因连续失败已停" in w.monitor_chip.toolTip()
    assert "[B] 采集已停：启动流失败" in w.monitor_chip.toolTip()
    assert w.start_btn.isEnabled() and not w.stop_btn.isEnabled()
    assert w._archive_finished


def test_watcher_failure_is_persistent_separate_and_saved_only_once(window, tmp_path, monkeypatch):
    w, _, devices = window
    w.show()
    a, b = "shared-prefix-device-A", "shared-prefix-device-B"
    start_monitoring(w, devices, (a, b))
    first, second = w.sessions[a]["watcher"], w.sessions[b]["watcher"]
    first.error.emit(a, "日志读取失败")
    first.error.emit(a, "重复报错")
    feed_sample(w, a, 1)
    second.event.emit(b, "gc", "已观察到 GC", w.start_time + 1)
    assert w.monitor_chip.property("state") == "running"
    assert w.connection_chip.property("state") == "connected"
    assert "仅已观测" in w.event_label.text() and "GC 1" in w.event_label.text()
    assert w.event_counts == {"gc": 1, "anr": 0, "crash": 0}
    w.statusBar().showMessage("其他通知")
    assert w.watcher_warning.isVisible() and a in w.watcher_warning.text()
    assert a in w.watcher_warning.toolTip() and b not in w.watcher_warning.toolTip()
    assert "重新开始" in w.watcher_warning.toolTip()
    second.error.emit(b, "另一台日志中断")
    assert a in w.watcher_warning.toolTip() and b in w.watcher_warning.toolTip()
    path = w._archive.path
    w.on_stop()
    assert w.watcher_warning.isVisible()
    with closing(SessionStore.open(path)) as archive:
        errors = [(s, msg) for s, kind, msg, _ in archive.events() if kind == "monitor_error"]
        assert errors == [(a, "事件监听中断：日志读取失败"), (b, "事件监听中断：另一台日志中断")]
    report = tmp_path / "events.html"
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", staticmethod(
        lambda *args: (str(report), "HTML")))
    w.on_report_html()
    html = report.read_text(encoding="utf-8")
    assert f"<td>{a}</td><td>事件监听中断</td>" in html and "事件监听中断：日志读取失败" in html
    assert f"<td>{b}</td><td>事件监听中断</td>" in html and "重复报错" not in html

    start_monitoring(w, devices, (a, b))
    first.error.emit(a, "旧会话迟到错误")
    assert not w.watcher_warning.isVisible() and not w.events
    assert "仅已观测" not in w.event_label.text()


def test_real_collector_loop_announces_terminal_failure_after_five_errors(qapp):
    class OfflineMonitor:
        restart_flag = running = False

        def start_stream(self):
            pass

        def stop_stream(self):
            pass

        def read_sample(self):
            raise OSError("设备已断开")

    thread = gui.CollectorThread("A", OfflineMonitor())
    transient, terminal = [], []
    thread.error.connect(lambda s, msg: transient.append((s, msg)))
    thread.failed_limit.connect(lambda s, msg: terminal.append((s, msg)))
    thread.run()
    assert transient == [("A", "设备已断开")] * 5
    assert len(terminal) == 1 and terminal[0][0] == "A"
    assert "5 次" in terminal[0][1] and "设备已断开" in terminal[0][1]
