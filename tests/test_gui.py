"""主界面回归测试：配置读取、专注模式、指标列、快照、状态灯、告警与泄漏提示。

所有用例使用隔离配置与空转线程：不访问 adb，也不读写用户的真实设置。
"""

import math

import pytest
from PyQt5 import QtCore, QtWidgets

import gui
from conftest import close_window, feed_sample, make_window, start_monitoring
from gui import _setting_bool


class FakeSettings:
    """只保存原始值的配置替身，用于覆盖各种后端可能返回的类型。"""

    def __init__(self, values):
        self._values = values

    def value(self, key, default=None):
        return self._values.get(key, default)


# ---------------- 配置读取 ----------------
@pytest.mark.parametrize("raw,expected", [
    (1, True), ("1", True), (True, True), ("true", True), ("True", True),
    (" yes ", True), ("on", True),
    (0, False), ("0", False), (False, False), ("false", False), ("no", False),
    ("", False),
])
def test_setting_bool_accepts_every_backend_type(raw, expected):
    # 注册表后端读回 int、ini 后端读回 str，两种形态都必须正确识别
    assert _setting_bool(FakeSettings({"k": raw}), "k") is expected


@pytest.mark.parametrize("default", [True, False])
def test_setting_bool_falls_back_to_default_when_missing(default):
    assert _setting_bool(FakeSettings({}), "k", default) is default


@pytest.mark.parametrize("stored", [1, "1"])
def test_panels_follow_saved_expand_state(qapp, settings, no_adb, stored):
    settings.setValue("stat_expanded", stored)
    settings.setValue("analysis_expanded", 0)
    w = make_window(settings)
    try:
        # 曾因拿读回的整数与字符串 "1" 比较而始终折叠，导致启动后看不到表格
        assert w.stat_toggle.isChecked() is True
        assert w.analysis_toggle.isChecked() is False
    finally:
        close_window(w)


# ---------------- 监控专注模式 ----------------
def test_monitoring_switches_to_focus_mode_and_restores(window):
    w, _settings, devices = window
    assert not w.device_group.isHidden()
    start_monitoring(w, devices)
    assert w.device_group.isHidden()
    assert w.analysis_group.isHidden()
    assert w.stat_group.isHidden()
    assert not w.marker_widget.isHidden()
    w.on_stop()
    assert not w.device_group.isHidden()
    assert not w.analysis_group.isHidden()
    assert not w.stat_group.isHidden()
    assert w.marker_widget.isHidden()


def test_readouts_show_only_current_session_values(window):
    w, _, devices = window
    assert w.readouts.isHidden()
    start_monitoring(w, devices)
    assert not w.readouts.isHidden()
    assert w.readouts.values["total_pss"].text() == "—"
    feed_sample(w, "SERIAL_A", 1, pss_kb=204800, cpu=132, temp=36.5)
    # 没有带回规范化 CPU 的一帧不能显示成 0
    assert [v.text() for v in w.readouts.values.values()] == ["200.0", "132.0", "—", "36.5"]
    feed_sample(w, "SERIAL_A", 2, pss_kb=204800, cpu=132, cpu_norm=61.3, temp=36.5)
    assert [v.text() for v in w.readouts.values.values()] == ["200.0", "132.0", "61.3", "36.5"]
    w.on_stop()
    assert w.readouts.isHidden()
    start_monitoring(w, devices, ("A", "B"))
    assert w.readouts.values["cpu_percent"].text() == "—"
    feed_sample(w, "A", 1, cpu=80)
    assert "1/2" in w.readouts.headings["cpu_percent"].text()
    feed_sample(w, "B", 1, cpu=12)
    feed_sample(w, "A", 2, cpu=20)
    assert w.readouts.values["cpu_percent"].text() == "12.0 – 20.0"
    assert "2/2" in w.readouts.headings["cpu_percent"].text()
    assert w.readouts.values["cpu_norm"].text() == "—"
    feed_sample(w, "A", 3, cpu=20, cpu_norm=9.5)
    feed_sample(w, "B", 2, cpu=12, cpu_norm=5.5)
    assert w.readouts.values["cpu_norm"].text() == "5.5 – 9.5"
    assert "2/2" in w.readouts.headings["cpu_norm"].text()


def test_workspace_menus_route_actions(qapp, settings, no_adb, monkeypatch):
    calls = []
    handlers = ("on_history", "on_compare", "refresh_devices", "on_wireless_connect",
                "on_restart_adb", "on_export_csv", "on_export_xlsx", "on_report_html")
    for handler in handlers:
        monkeypatch.setattr(gui.MainWindow, handler,
                            lambda self, *args, name=handler: calls.append(name))
    w = make_window(settings)
    try:
        for title in ("会话记录", "设备工具", "导出数据"):
            button = next(b for b in w.findChildren(QtWidgets.QPushButton) if b.text() == title)
            for action in button.menu().actions():
                if not action.isSeparator():
                    action.trigger()
        assert calls == list(handlers)
    finally:
        close_window(w)


@pytest.mark.parametrize("width", [1024, 1240])
def test_right_actions_share_alignment_in_idle_and_focus(window, width):
    import theme

    w, _, devices = window
    theme.apply(w)
    w.resize(width, 860)
    w.show()
    QtWidgets.QApplication.processEvents()
    buttons = {b.text(): b for b in w.findChildren(QtWidgets.QPushButton)}
    tools, export = buttons["设备工具"], buttons["导出数据"]

    def rect(widget):
        return QtCore.QRect(widget.mapTo(w, QtCore.QPoint()), widget.size())

    def check_header():
        items = [rect(widget) for widget in (w.connection_chip, w.monitor_chip, tools)]
        assert all(r.top() == items[0].top() and r.height() == items[0].height() for r in items)
        assert all(a.right() < b.left() for a, b in zip(items, items[1:]))
        assert rect(tools).right() == rect(w.stop_btn).right()
        assert w.width() == width

    check_header()
    assert not tools.icon().isNull()
    assert rect(export).right() == rect(w.stat_table).right() == rect(tools).right()
    start_monitoring(w, devices)
    QtWidgets.QApplication.processEvents()
    check_header()
    assert w.marker_widget.isVisible() and not export.isVisible()


def test_start_is_rejected_without_selected_devices(window):
    w, _settings, _devices = window
    w.pkg_combo.setCurrentText("com.example.app")
    w.on_start()
    assert not w.sessions
    assert not w.device_group.isHidden()


@pytest.mark.parametrize("count,curves", [(1, 10), (3, 6)])
def test_rebuilt_plot_has_one_legend_entry_per_curve(window, count, curves):
    w, _settings, devices = window
    start_monitoring(w, devices, tuple("SERIAL_%d" % i for i in range(count)))
    assert len(w.plot_panel.curves) == curves
    assert len(w.plot_panel.legend_entries) == curves
    assert w.stat_table.rowCount() == count


def test_rebuilt_plot_restores_curve_visibility_from_checkboxes(window):
    w, _settings, devices = window
    start_monitoring(w, devices)
    assert not w.plot_panel.curves["SERIAL_A:battery_temp"].isVisible()
    w.curve_checks["battery_temp"].setChecked(True)
    start_monitoring(w, devices)
    assert w.plot_panel.curves["SERIAL_A:battery_temp"].isVisible()


# ---------------- 指标列 ----------------
def test_metric_columns_add_remove_and_persist(window):
    w, settings, _devices = window
    assert w.stat_table.columnCount() == 7
    assert [w.stat_table.horizontalHeaderItem(c).text() for c in (2, 3, 6)] == [
        "CPU%", "CPU 规范化(%)", "采样"]
    w._add_metric_column("java_heap")
    w._add_metric_column("native_heap")
    w._add_metric_column("java_heap")  # 重复添加应被忽略
    assert w.stat_table.columnCount() == 9
    assert w.metric_col_btn.text() == "指标列(2)"
    assert "Java Heap" in w.metric_info_label.text()
    assert "Native Heap" in w.metric_info_label.text()
    assert settings.value("extra_metrics") == "java_heap,native_heap"

    w._remove_metric_column("java_heap")
    assert w.stat_table.columnCount() == 8
    assert w.metric_col_btn.text() == "指标列(1)"
    assert "Java Heap" not in w.metric_info_label.text()

    w2 = make_window(settings)
    try:
        assert w2._extra_metrics == ["native_heap"]
        assert w2.stat_table.horizontalHeaderItem(7).text() == "Native Heap(MB)"
    finally:
        close_window(w2)


def test_metric_column_values_match_fixed_column_format(window):
    w, _settings, devices = window
    w._add_metric_column("java_heap")
    start_monitoring(w, devices)
    feed_sample(w, "SERIAL_A", 1.0, java_heap=20480)
    assert w.stat_table.item(0, 1).text() == "100.0"  # 102400 KB -> MB
    # 动态列曾显示成 "20.0 MB"，与不带单位的固定列不一致
    assert w.stat_table.item(0, 7).text() == "20.0"
    assert w.stat_table.item(0, 6).text() == "1"
    # 规范化 CPU 与 CPU% 并列；该帧没有带回它时显示「—」而不是 0
    assert (w.stat_table.item(0, 2).text(), w.stat_table.item(0, 3).text()) == ("10.0", "—")
    feed_sample(w, "SERIAL_A", 2.0, cpu=140, cpu_norm=65.4)
    assert (w.stat_table.item(0, 2).text(), w.stat_table.item(0, 3).text()) == ("140.0", "65.4")


def test_normalized_cpu_curve_sits_beside_cpu_percent(window):
    w, _settings, devices = window
    start_monitoring(w, devices)
    curve = w.plot_panel.curves["SERIAL_A:cpu_norm"]
    assert curve.isVisible() and "SERIAL_A:cpu_norm" in w.plot_panel.legend_entries
    assert w.plot_panel._axis_map["SERIAL_A:cpu_norm"] is True  # 与 CPU% 同在右轴
    feed_sample(w, "SERIAL_A", 1.0, cpu=100, cpu_norm=47.5)
    feed_sample(w, "SERIAL_A", 2.0, cpu=120)
    ys = list(curve.yData)
    assert len(ys) == 2 and ys[0] == 47.5 and math.isnan(ys[1])
    w.curve_checks["cpu_norm"].setChecked(False)
    assert not curve.isVisible()
    w.curve_checks["cpu_norm"].setChecked(True)
    assert curve.isVisible()
    # 多设备对比模式只画各机 PSS 与 CPU%，不因新增指标而改变
    start_monitoring(w, devices, ("A", "B"))
    assert "A:cpu_norm" not in w.plot_panel.curves


def test_stopped_window_keeps_default_width_with_the_full_legend(window, qapp):
    """停止监控后设备列表与图例同行：新增曲线不能把默认窗口撑宽。

    字体较宽的环境里图例文字会以省略号收尾；真实显示环境下 10 条曲线完整显示，
    这一点按真实环境渲染核对过。
    """
    w, _settings, devices = window
    w.show()
    start_monitoring(w, devices)
    feed_sample(w, "SERIAL_A", 1.0, cpu=120, cpu_norm=56)
    w.on_stop()
    for _ in range(3):
        qapp.processEvents()
    assert len(w.plot_panel.legend_entries) == 10
    assert not w.device_group.isHidden() and not w.plot_panel.legend_bar.isHidden()
    assert w.minimumSizeHint().width() <= 1240
    assert w.width() == 1240


# ---------------- 开关是否真正起作用 ----------------
def test_curve_checkbox_hides_and_shows_matching_curves(window):
    w, _settings, devices = window
    w.show()
    start_monitoring(w, devices)
    curves = w.plot_panel.curves
    assert curves["SERIAL_A:java_heap"].isVisible()

    w.curve_checks["java_heap"].setChecked(False)
    assert not curves["SERIAL_A:java_heap"].isVisible()
    assert curves["SERIAL_A:native_heap"].isVisible()  # 只影响对应的那条曲线
    assert curves["SERIAL_A:cpu_percent"].isVisible()

    w.curve_checks["java_heap"].setChecked(True)
    assert curves["SERIAL_A:java_heap"].isVisible()


def test_curves_unchecked_before_monitoring_stay_hidden(window):
    w, _settings, devices = window
    w.show()
    w.curve_checks["java_heap"].setChecked(False)
    w.curve_checks["cpu_percent"].setChecked(False)
    start_monitoring(w, devices)
    assert not w.plot_panel.curves["SERIAL_A:java_heap"].isVisible()
    assert not w.plot_panel.curves["SERIAL_A:cpu_percent"].isVisible()
    assert w.plot_panel.curves["SERIAL_A:total_pss"].isVisible()


def test_group_title_checkbox_collapses_and_restores_contents(window):
    w, _settings, _devices = window
    w.show()
    QtWidgets.QApplication.processEvents()
    expanded_h = w.stat_group.height()
    assert w.stat_table.isVisibleTo(w)

    w.stat_toggle.setChecked(False)
    QtWidgets.QApplication.processEvents()
    # 必须真正收起；Qt 默认只是把内容变灰，卡片高度和内容都原样保留
    assert not w.stat_table.isVisibleTo(w)
    assert w.stat_group.height() < expanded_h

    w.stat_toggle.setChecked(True)
    QtWidgets.QApplication.processEvents()
    assert w.stat_table.isVisibleTo(w)
    assert w.stat_group.height() == expanded_h

    assert w.curve_checks["total_pss"].isVisibleTo(w)
    w.analysis_toggle.setChecked(False)
    QtWidgets.QApplication.processEvents()
    assert not w.curve_checks["total_pss"].isVisibleTo(w)
    w.analysis_toggle.setChecked(True)
    QtWidgets.QApplication.processEvents()
    assert w.curve_checks["total_pss"].isVisibleTo(w)
    # 重新展开后，里面的开关必须恢复为可以点击
    assert w.curve_checks["total_pss"].isEnabled()


@pytest.mark.parametrize("section", ["analysis", "stat"])
def test_section_header_keeps_space_and_is_clickable_across_its_width(window, section):
    from PyQt5.QtTest import QTest
    import theme

    w, settings, _devices = window
    theme.apply(w)  # 对本窗口应用实际主题，不影响其他用例的 QApplication
    w.show()
    if section == "analysis":
        card, button, other = w.analysis_group, w.analysis_toggle, w.stat_toggle
        contents = [w.curve_checks["cpu_percent"]]
    else:
        card, button, other = w.stat_group, w.stat_toggle, w.analysis_toggle
        contents = [w.stat_table] + [b for b in card.findChildren(QtWidgets.QPushButton) if b is not button]
        assert {b.text() for b in contents[1:]} == {"＋ 添加指标列", "导出数据"}
    hint = button.findChild(QtWidgets.QLabel, "sectionAction")
    button.setChecked(False)
    QtWidgets.QApplication.processEvents()
    assert button.height() == other.height() >= 36
    assert card.width() - button.width() <= 8
    assert hint.text().startswith("展开")
    for x in (button.width() - 12, button.width() // 2):
        pos = QtCore.QPoint(x, button.height() // 2)
        assert w.childAt(button.mapTo(w, pos)) is button
        QTest.mouseClick(button, QtCore.Qt.LeftButton, pos=pos)
        QtWidgets.QApplication.processEvents()
        assert all(control.isVisibleTo(w) == button.isChecked() for control in contents)
        assert int(settings.value(section + "_expanded")) == int(button.isChecked())
        assert other.isChecked()
    assert not button.isChecked()
    QTest.keyClick(button, QtCore.Qt.Key_Space)
    assert hint.text().startswith("收起")
    assert w.curve_checks["cpu_percent"].geometry().top() > w.curve_checks["stack"].geometry().bottom()


def test_stat_table_height_follows_row_count(window):
    w, _settings, devices = window
    empty_h = w.stat_table.height()
    start_monitoring(w, devices, ("SERIAL_A", "SERIAL_B"))
    two_h = w.stat_table.height()
    assert two_h > empty_h
    start_monitoring(w, devices, tuple("SERIAL_%d" % i for i in range(5)))
    # 行数更多时表格变高，但有上限，不会挤占图表
    assert two_h <= w.stat_table.height() <= 150


def test_collapsed_analysis_card_can_be_reopened_and_its_switches_work(
        qapp, settings, no_adb):
    # 用户的配置里「分析与标注」是未勾选状态：此前里面的曲线开关因此全部
    # 处于禁用的灰色状态，点击没有任何反应
    settings.setValue("analysis_expanded", 0)
    w = make_window(settings)
    try:
        w.show()
        QtWidgets.QApplication.processEvents()
        assert not w.curve_checks["java_heap"].isVisibleTo(w)

        w.analysis_toggle.setChecked(True)  # 用户点击卡片标题上的勾选框
        QtWidgets.QApplication.processEvents()
        assert w.curve_checks["java_heap"].isEnabled()

        start_monitoring(w, no_adb)
        w.curve_checks["java_heap"].setChecked(False)
        assert not w.plot_panel.curves["SERIAL_A:java_heap"].isVisible()
    finally:
        close_window(w)


def test_threshold_alert_switch_turns_alerts_on_and_off(window):
    w, _settings, devices = window
    start_monitoring(w, devices)
    w.alert_value.setText("100")
    w.alert_enable.setChecked(False)
    feed_sample(w, "SERIAL_A", 1.0, pss_kb=200 * 1024)
    assert w.alert_active == set()
    w.alert_enable.setChecked(True)
    feed_sample(w, "SERIAL_A", 2.0, pss_kb=200 * 1024)
    assert w.alert_active == {"SERIAL_A"}


def test_follow_checkbox_controls_plot_following(window):
    w, _settings, _devices = window
    assert w.plot_panel._follow is True
    w.follow_check.setChecked(False)
    assert w.plot_panel._follow is False
    w.follow_check.setChecked(True)
    assert w.plot_panel._follow is True


def test_metric_menu_without_anchor_is_a_no_op(window):
    w, _settings, _devices = window
    w._show_metric_menu(None)  # 不弹菜单，也不应抛异常


def test_stat_table_is_actually_shown_inside_the_window(window):
    # 表格曾因没有加入卡片布局而从未显示：数据在更新，界面上却看不到
    w, _settings, _devices = window
    w.show()
    QtWidgets.QApplication.processEvents()
    table = w.stat_table
    assert table.parentWidget() is not None
    assert w.stat_group.isAncestorOf(table)  # 必须挂在「设备指标」卡片之下
    assert table.isVisibleTo(w)              # 卡片展开时对用户可见
    assert table.height() >= table.minimumHeight() > 0

    top = table.mapTo(w.centralWidget(), QtCore.QPoint(0, 0))
    assert top.y() >= 0
    assert top.y() + table.height() <= w.centralWidget().height()  # 完整落在窗口内


def test_default_window_fits_every_panel_without_being_stretched(window):
    # 空闲状态下内容曾把窗口撑宽到 1354（设定 1220），需在默认尺寸下全部放得下
    w, _settings, _devices = window
    w.show()
    QtWidgets.QApplication.processEvents()
    default_w, default_h = 1240, 860
    assert w.minimumSizeHint().width() <= default_w
    assert w.minimumSizeHint().height() <= default_h
    assert w.width() == default_w and w.height() == default_h

    # 图表与表格同时可见，且都不是被压扁的
    assert w.plot_panel.height() >= 200
    assert w.stat_table.height() >= w.stat_table.minimumHeight()
    chart = w.plot_panel.mapTo(w.centralWidget(), QtCore.QPoint(0, 0))
    table = w.stat_table.mapTo(w.centralWidget(), QtCore.QPoint(0, 0))
    assert chart.y() < table.y()  # 图表在上，表格在下


# ---------------- 会话快照 ----------------
def test_snapshot_is_saved_on_stop_and_restored_in_a_new_window(window):
    w, settings, devices = window
    start_monitoring(w, devices)
    feed_sample(w, "SERIAL_A", 1.0, pss_kb=204800)
    feed_sample(w, "SERIAL_A", 2.0, pss_kb=204800)
    w.on_stop()
    w2 = make_window(settings)
    try:
        assert w2.stat_table.rowCount() == 1
        assert w2.stat_table.item(0, 0).text() == "SERIAL_A"
        # 恢复值曾被再次除以 1024，200 MB 显示成 0.2
        assert w2.stat_table.item(0, 1).text() == "200.0"
        assert w2.stat_table.item(0, 1).text() == w.stat_table.item(0, 1).text()
        assert w2.stat_table.item(0, 6).text() == "2"
        # 旧版快照与未测得的规范化 CPU 都显示「—」，与表格、读数的口径一致
        assert w2.stat_table.item(0, 3).text() == w.stat_table.item(0, 3).text() == "—"
    finally:
        close_window(w2)


@pytest.mark.parametrize("broken", ["not json", "[1, 2, 3]", '{"A": 5}'])
def test_damaged_snapshot_does_not_break_startup(qapp, settings, no_adb, broken):
    settings.setValue("session_snapshot", broken)
    w = make_window(settings)
    try:
        assert w.stat_table.rowCount() == 0
    finally:
        close_window(w)


def test_snapshot_with_unreadable_number_treats_it_as_zero(qapp, settings, no_adb):
    settings.setValue("session_snapshot",
                      '{"A": {"total_pss": "abc", "_samples": 4}}')
    w = make_window(settings)
    try:
        assert w.stat_table.rowCount() == 1
        assert w.stat_table.item(0, 1).text() == "0.0"
        assert w.stat_table.item(0, 6).text() == "4"
    finally:
        close_window(w)


def test_snapshot_with_one_damaged_entry_still_shows_the_others(qapp, settings, no_adb):
    settings.setValue("session_snapshot", '{"GOOD": {"total_pss": 200.0, "_samples": 3}, "BAD": 7}')
    w = make_window(settings)
    try:
        assert w.stat_table.rowCount() == 1
        assert w.stat_table.item(0, 0).text() == "GOOD"
        assert w.stat_table.item(0, 1).text() == "200.0"
        assert w.stat_table.item(0, 6).text() == "3"
    finally:
        close_window(w)


# ---------------- 状态灯与 ADB 重启 ----------------
def test_connection_chip_reflects_device_states(window):
    w, _settings, devices = window
    devices[:] = [("A", "device"), ("B", "device")]
    w.refresh_devices(auto_retry=False)
    assert w.connection_chip.property("state") == "connected"
    assert "2 台在线" in w.connection_chip.text()

    devices[:] = [("A", "device"), ("B", "offline")]
    w.refresh_devices(auto_retry=False)
    assert w.connection_chip.property("state") == "warning"
    assert "1 台异常" in w.connection_chip.text()

    devices[:] = [("B", "offline")]
    w.refresh_devices(auto_retry=False)
    assert w.connection_chip.property("state") == "disconnected"


def test_automatic_retry_uses_gentle_restart(window, monkeypatch):
    calls = []
    monkeypatch.setattr(gui.MemMonitor, "restart_adb",
                        staticmethod(lambda force=False: calls.append(force)))
    w, _settings, _devices = window
    w.refresh_devices(auto_retry=True)  # 没有任何设备
    # 自动路径不得强杀本机全部 adb 进程
    assert calls == [False]


def test_missing_adb_is_explained_instead_of_blaming_the_cable(window, monkeypatch):
    w, _settings, _devices = window
    hint = "未找到 adb.exe。请把发布包里的 adb.exe、AdbWinApi.dll、AdbWinUsbApi.dll 放到本程序的同一目录。"

    def missing():
        raise gui.AdbNotFoundError(hint)

    monkeypatch.setattr(w, "_list_devices", missing)
    monkeypatch.setattr(gui.MemMonitor, "restart_adb",
                        staticmethod(lambda force=False: pytest.fail("没有 adb 时重启服务没有意义")))
    w.refresh_devices(auto_retry=True)
    # 提示曾写成「请检查数据线与 USB 调试授权」，把缺少 adb 的人引向错误的方向
    assert w.connection_chip.property("state") == "disconnected"
    assert "未找到 ADB" in w.connection_chip.text()
    assert w.connection_chip.toolTip() == hint
    assert w.statusBar().currentMessage() == hint
    assert w.device_list.count() == 0


def test_manual_restart_needs_confirmation_then_forces(window, monkeypatch):
    calls = []
    monkeypatch.setattr(gui.MemMonitor, "restart_adb",
                        staticmethod(lambda force=False: calls.append(force)))
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", staticmethod(
        lambda *a, **k: QtWidgets.QMessageBox.Cancel))
    w, _settings, _devices = window
    w.on_restart_adb()
    assert calls == []  # 用户取消：什么都不做

    monkeypatch.setattr(QtWidgets.QMessageBox, "question", staticmethod(
        lambda *a, **k: QtWidgets.QMessageBox.Yes))
    w.on_restart_adb()
    assert calls == [True]


def test_monitor_chip_recovers_after_transient_error(window):
    w, _settings, devices = window
    start_monitoring(w, devices)
    assert w.monitor_chip.property("state") == "running"
    w.on_error("SERIAL_A", "设备连接中断")
    assert w.monitor_chip.property("state") == "warning"
    feed_sample(w, "SERIAL_A", 1.0)
    assert w.monitor_chip.property("state") == "running"


# ---------------- 告警 / 泄漏 / 状态栏 ----------------
def test_threshold_alert_shows_in_label_and_clears(window):
    w, _settings, devices = window
    start_monitoring(w, devices)
    w.alert_enable.setChecked(True)
    w.alert_value.setText("100")
    feed_sample(w, "SERIAL_A", 1.0, pss_kb=200 * 1024)
    # 告警文字曾只写进状态栏，并在同一帧末尾被采样计数覆盖
    assert "SERIAL_A" in w.alert_status.text()
    assert w.alert_active == {"SERIAL_A"}
    feed_sample(w, "SERIAL_A", 2.0, pss_kb=50 * 1024)
    assert w.alert_status.text() == ""
    assert w.alert_active == set()


def test_sample_counter_does_not_override_status_messages(window):
    w, _settings, devices = window
    start_monitoring(w, devices)
    w.statusBar().showMessage("已导出：result.csv")
    feed_sample(w, "SERIAL_A", 1.0)
    assert w.statusBar().currentMessage() == "已导出：result.csv"
    assert "采样 1 次" in w.sample_label.text()


def test_leak_hint_lists_every_leaking_device(window):
    w, _settings, devices = window
    start_monitoring(w, devices, ("SERIAL_A", "SERIAL_B"))
    for i in range(120):  # 每秒 +0.2 MB，约 12 MB/min
        feed_sample(w, "SERIAL_A", float(i), pss_kb=100000 + 200 * i)
    assert "SERIAL_A" in w.leak_status.text()

    for i in range(120):  # 另一台平稳，不应把前一台的提示清掉
        feed_sample(w, "SERIAL_B", float(i), pss_kb=100000)
    assert "SERIAL_A" in w.leak_status.text()
    assert "SERIAL_B" not in w.leak_status.text()

    plateau = 100000 + 200 * 119
    for i in range(120, 240):  # 内存走平后提示应消失
        feed_sample(w, "SERIAL_A", float(i), pss_kb=plateau)
    assert "SERIAL_A" not in w.leak_status.text()


def test_write_failure_stops_without_counting_missing_row(window, monkeypatch):
    w, _, devices = window
    start_monitoring(w, devices)
    feed_sample(w, "SERIAL_A", 1, pss_kb=4096)

    def disk_full(*args):
        raise OSError("磁盘已满")

    monkeypatch.setattr(w._archive, "append", disk_full)
    feed_sample(w, "SERIAL_A", 2)
    assert not w.sessions and w.start_btn.isEnabled()
    assert "仍可导出" in w.statusBar().currentMessage()
    assert w.sample_count == 1
    assert [values["total_pss"] for _, values in w._archive.iter_rows("SERIAL_A")] == [4.0]


def test_other_device_sample_does_not_hide_app_waiting(window):
    w, _, devices = window
    start_monitoring(w, devices, ("A", "B"))
    feed_sample(w, "A", 1, pss_kb=2048)
    w.sessions["A"]["thread"].app_waiting.emit("A", "目标应用未运行")
    feed_sample(w, "B", 2, pss_kb=4096)
    assert "等待应用" in w.monitor_chip.text()
    assert w.readouts.values["total_pss"].text() == "4.0"
    feed_sample(w, "A", 3, pss_kb=5120)
    assert w.monitor_chip.property("state") == "running"
    assert w.readouts.values["total_pss"].text() == "4.0 – 5.0"


def test_stale_finished_signal_does_not_stop_new_session(window):
    w, _settings, devices = window
    start_monitoring(w, devices)
    watcher = w.sessions["SERIAL_A"]["watcher"]
    thread = w.sessions["SERIAL_A"]["thread"]
    stale = gui.CollectorThread("SERIAL_A", None)  # 旧会话遗留的线程对象
    w.on_session_finished("SERIAL_A", stale)
    assert getattr(watcher, "stop_calls", 0) == 0
    w.on_session_finished("SERIAL_A", thread)
    assert watcher.stop_calls == 1
