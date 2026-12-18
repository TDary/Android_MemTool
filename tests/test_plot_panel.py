"""图表组件回归测试：图例、跟随、显隐、标注与右轴生命周期。"""

import pytest
from PyQt5 import QtCore, QtGui, QtWidgets

import theme
from plot_panel import ALERT_COLOR, _HIDDEN, LegendEntry, PlotPanel

WITH_RIGHT_AXIS = [
    ("D1:total_pss", "Total PSS", "#ff5252", False, False),
    ("D1:cpu_percent", "CPU%", "#e91e63", False, True),
]
LEFT_ONLY = [("D1:total_pss", "Total PSS", "#ff5252", False, False)]


@pytest.fixture
def panel(qapp):
    widget = PlotPanel()
    yield widget
    widget.dispose()
    widget.close()


def push(panel, defs, end, step=10):
    """分批灌入 0..end-1 的数据，模拟逐帧更新；最后一个采样点是 end-1。"""
    xs = list(range(end))
    keys = [d[0] for d in defs]
    for n in range(step, end + 1, step):
        chunk = xs[:n]
        panel.update_data({k: (chunk, chunk) for k in keys})


def x_range(panel):
    return panel.plot.getPlotItem().vb.viewRange()[0]


def report_image(panel):
    image = QtGui.QImage.fromData(panel.grab_png(), "PNG")
    assert not image.isNull()
    assert image.size() == panel.size() * panel.devicePixelRatioF()
    return image


def test_waiting_state_stays_centered_on_resize(panel):
    panel.show()
    for size in (QtCore.QSize(340, 190), QtCore.QSize(840, 380)):
        panel.resize(size)
        QtWidgets.QApplication.processEvents()
        assert panel.size() == size
        assert panel.placeholder.geometry() == panel.rect()
        assert panel.placeholder.isVisible() and panel.plot.isHidden()
        assert panel.legend_bar.isHidden() and not panel.curves

        title, hint = panel.placeholder.title, panel.placeholder.hint
        badge = panel.placeholder.badge
        assert title.text() == "等待采集" and "开始监控" in hint.text()
        assert badge.geometry().bottom() < title.y() < hint.y()
        group_center = (badge.y() + hint.geometry().bottom()) / 2
        assert group_center == pytest.approx(panel.rect().center().y(), abs=1)
        assert badge.geometry().center().x() == pytest.approx(panel.rect().center().x(), abs=1)

        # 空白区只有主题底色，没有轴线、刻度、框线或假数据。
        image = report_image(panel)
        bg = QtGui.QColor(theme.PLOT_BG)
        assert all(image.pixelColor(x, 4) == bg for x in range(image.width()))
        assert all(image.pixelColor(4, y) == bg for y in range(image.height()))


def test_report_switches_between_waiting_and_live_plot_with_legend(panel):
    panel.resize(600, 300)
    panel.show()
    QtWidgets.QApplication.processEvents()
    waiting = report_image(panel)

    panel.configure(WITH_RIGHT_AXIS)
    xs = [0, 1, 2]
    panel.update_data({"D1:total_pss": (xs, [180, 250, 200]),
                       "D1:cpu_percent": (xs, [32, 47, 36])})
    QtWidgets.QApplication.processEvents()
    assert panel.placeholder.isHidden() and panel.plot.isVisible()
    assert panel.legend_bar.isVisible() and panel.right_vb is not None
    for axis in ("bottom", "left", "right"):
        assert panel.plot.getPlotItem().getAxis(axis).isVisible()
    live = report_image(panel)
    assert live != waiting
    # 每个图例色标均随真实曲线一起进入报告，而非只截取坐标区。
    for key, _, color, _, _ in WITH_RIGHT_AXIS:
        swatch = panel.legend_entries[key].swatch
        point = swatch.mapTo(panel, swatch.rect().center()) * panel.devicePixelRatioF()
        assert live.pixelColor(point) == QtGui.QColor(color)

    panel.configure([])
    QtWidgets.QApplication.processEvents()
    assert not panel.curves and panel.right_vb is None
    assert panel.placeholder.isVisible() and panel.legend_bar.isHidden()
    assert report_image(panel) == waiting


def test_legend_lists_each_curve_exactly_once(panel):
    panel.configure(WITH_RIGHT_AXIS)
    assert len(panel.curves) == 2
    # 图例曾因图表库的自动图例与手动图例叠加而出现重复条目
    assert len(panel.legend_entries) == 2


def test_legend_shrinks_captions_instead_of_widening_the_window(panel):
    """图例条目再多，也只能压缩自己的文字，不能抬高窗口的最小宽度。"""
    defs = [(f"D{i}:cpu_percent", "CPU 规范化曲线 %d" % i, "#ffffff", True, True) for i in range(12)]
    panel.configure(defs)
    panel.resize(600, 300)
    panel.show()
    QtWidgets.QApplication.processEvents()
    entries = list(panel.legend_entries.values())
    natural = sum(entry.sizeHint().width() for entry in entries) + LegendEntry.ENTRY_SPACING * 11
    assert natural > panel.legend_bar.width() > 0  # 空间不足
    assert panel.minimumSizeHint().width() < 600
    assert all(entry.caption.minimumSizeHint().width() == 0 for entry in entries)
    # 空间充足时按内容完整显示，不出现省略号
    panel.resize(natural + 200, 300)
    QtWidgets.QApplication.processEvents()
    assert panel.legend_bar.width() >= natural


def test_legend_bar_sits_below_the_plot_and_tracks_visibility(panel):
    panel.resize(600, 300)
    panel.show()
    QtWidgets.QApplication.processEvents()
    panel.configure(WITH_RIGHT_AXIS)
    QtWidgets.QApplication.processEvents()
    assert set(panel.legend_entries) == set(panel.curves)
    # 图例位于图表下方，不与绘图区重叠（此前它悬浮在图内并遮挡曲线）
    assert panel.legend_bar.y() >= panel.plot.y() + panel.plot.height()

    entry = panel.legend_entries["D1:cpu_percent"]
    panel.set_metric_visible("cpu_percent", False)
    assert _HIDDEN in entry.caption.styleSheet()
    panel.set_metric_visible("cpu_percent", True)
    assert _HIDDEN not in entry.caption.styleSheet()


def settle(rounds=6):
    """让布局、绘制和延后的自动范围计算全部执行完，模拟持续运行的事件循环。"""
    for _ in range(rounds):
        QtWidgets.QApplication.processEvents()


def test_follow_is_a_sliding_window_that_survives_resize_and_markers(panel):
    panel.resize(800, 360)
    panel.show()
    settle()
    panel.configure(WITH_RIGHT_AXIS)
    settle()
    assert x_range(panel) == pytest.approx([0, 60], abs=0.01)
    # 数据尚未填满窗口：曲线从左侧铺开，窗口不动
    push(panel, WITH_RIGHT_AXIS, 30)
    settle()
    assert x_range(panel) == pytest.approx([0, 60], abs=0.01)
    # 填满后向右滑动，跨度不变。此前图表库会在事件循环中把横轴重新缩放到全部数据
    push(panel, WITH_RIGHT_AXIS, 200)
    settle()
    assert x_range(panel) == pytest.approx([139, 199], abs=0.01)
    panel.resize(520, 300)
    settle()
    panel.add_marker(150.0, "进入场景")
    settle()
    assert x_range(panel) == pytest.approx([139, 199], abs=0.01)


def test_follow_scales_both_y_axes_to_the_visible_window_only(panel):
    panel.resize(800, 360)
    panel.show()
    settle()
    panel.configure(WITH_RIGHT_AXIS)
    xs = list(range(260))
    memory = [1000.0 if i < 150 else 100.0 + i % 5 for i in xs]
    cpu = [90.0 if i < 150 else 8.0 + i % 3 for i in xs]
    for end in (60, 260):
        panel.update_data({"D1:total_pss": (xs[:end], memory[:end]),
                           "D1:cpu_percent": (xs[:end], cpu[:end])})
        settle()
        left = panel.plot.getPlotItem().vb.viewRange()[1]
        right = panel.right_vb.viewRange()[1]
        if end == 60:
            assert left[0] > 900 and right[0] > 80
        else:
            # 窗口已滑到 [199, 259]：早期的 1000 MB 和 90% 不在画面里，也不该再把纵轴撑开
            assert left[0] <= 100 and left[1] < 300
            assert right[0] <= 8 and right[1] < 40


def test_marker_labels_stay_on_top_while_following(panel):
    panel.resize(800, 360)
    panel.show()
    settle()
    panel.configure(LEFT_ONLY)
    settle()
    xs = list(range(130))
    panel.update_data({"D1:total_pss": (xs[:100], [100.0] * 100)})
    settle()
    panel.add_marker(95.0, "登录")
    panel.add_event(97.0, "crash")
    settle()
    plot = panel.plot.getPlotItem().vb.sceneBoundingRect()
    for _line, label in panel._annotation_items:
        assert label.y() == pytest.approx(panel.plot.getPlotItem().vb.viewRange()[1][1])
        # 文字必须画在绘图区之内。此前锚点取文字下沿，文字整体落在绘图区上边缘之外而不可见
        rect = label.mapRectToScene(label.boundingRect())
        assert rect.top() >= plot.top() - 0.5 and rect.bottom() <= plot.top() + 40
    _, label = panel._annotation_items[0]
    top = panel.plot.getPlotItem().vb.viewRange()[1][1]
    assert label.y() == pytest.approx(top)

    # 之后的数据明显变高，纵轴上限上移，文字仍贴着绘图区顶部
    panel.update_data({"D1:total_pss": (xs, [100.0] * 100 + [400.0] * 30)})
    settle()
    new_top = panel.plot.getPlotItem().vb.viewRange()[1][1]
    assert new_top > top and label.y() == pytest.approx(new_top)


def test_resuming_follow_uses_the_zoomed_span_within_limits(panel):
    panel.configure(WITH_RIGHT_AXIS)
    push(panel, WITH_RIGHT_AXIS, 30)
    panel.set_follow(False)
    panel.plot.setXRange(100, 160, padding=0)  # 用户缩放到 60 秒宽
    panel.set_follow(True)
    push(panel, WITH_RIGHT_AXIS, 200)
    assert x_range(panel) == pytest.approx([139, 199], abs=0.01)

    panel.set_follow(False)
    panel.plot.setXRange(10, 12, padding=0)  # 缩得太窄时按 10 秒下限处理
    panel.set_follow(True)
    push(panel, WITH_RIGHT_AXIS, 300)
    assert x_range(panel) == pytest.approx([289, 299], abs=0.01)


def test_without_follow_a_new_chart_still_scales_to_its_data(panel):
    panel.resize(800, 360)
    panel.show()
    settle()
    panel.set_follow(False)  # 开始监控之前就已取消勾选
    panel.configure(WITH_RIGHT_AXIS)
    push(panel, WITH_RIGHT_AXIS, 120)
    settle()
    x0, x1 = panel.plot.getPlotItem().vb.viewRange()[0]
    y0, y1 = panel.plot.getPlotItem().vb.viewRange()[1]
    assert x0 <= 0 and x1 >= 119  # 横轴完整显示数据
    assert y0 <= 0 and y1 >= 119  # 纵轴不再停在默认的 0~1


def test_disabling_follow_freezes_the_view(panel):
    panel.configure(WITH_RIGHT_AXIS)
    push(panel, WITH_RIGHT_AXIS, 100)
    panel.set_follow(False)
    frozen = x_range(panel)
    push(panel, WITH_RIGHT_AXIS, 160)
    assert x_range(panel) == pytest.approx(frozen)


def test_wheel_or_drag_cancels_follow_and_notifies(panel):
    panel.configure(WITH_RIGHT_AXIS)
    notified = []
    panel.follow_changed.connect(notified.append)
    viewport = panel.plot.viewport()

    panel.eventFilter(viewport, QtCore.QEvent(QtCore.QEvent.Wheel))
    assert panel._follow is False

    panel.set_follow(True)
    drag = QtGui.QMouseEvent(QtCore.QEvent.MouseMove, QtCore.QPointF(1, 1),
                             QtCore.Qt.LeftButton, QtCore.Qt.LeftButton,
                             QtCore.Qt.NoModifier)
    panel.eventFilter(viewport, drag)
    assert panel._follow is False
    assert notified == [False, False]


def test_right_axis_is_shown_when_curves_use_it(panel):
    panel.resize(600, 300)
    panel.show()
    QtWidgets.QApplication.processEvents()
    panel.configure(WITH_RIGHT_AXIS)
    QtWidgets.QApplication.processEvents()
    right = panel.plot.getPlotItem().getAxis("right")
    # 右轴曾一直处于隐藏状态：CPU 曲线照常绘制，却没有刻度可读
    assert right.isVisible()
    assert right.width() > 0
    assert "CPU" in right.labelString()


def test_restoring_curve_visibility_keeps_right_axis_autoscaled(panel):
    # 图表只有在实际显示后才会计算自动范围，所以先把它显示出来
    panel.resize(600, 300)
    panel.show()
    QtWidgets.QApplication.processEvents()
    panel.configure(WITH_RIGHT_AXIS)
    # 「开始监控」会按复选框恢复每条曲线的显隐，而此时还没有任何数据
    panel.set_metric_visible("cpu_percent", True)
    xs = list(range(60))
    panel.update_data({
        "D1:total_pss": (xs, [1500.0] * 60),
        "D1:cpu_percent": (xs, [40.0 + 20.0 * (i % 7) / 6.0 for i in xs]),
    })
    # 新图表要依次经历布局、尺寸变化、绘制，自动范围在绘制时才计算；
    # 真实程序的事件循环会持续运行，这里让事件循环多转几圈来模拟
    for _ in range(4):
        QtWidgets.QApplication.processEvents()
    y_min, y_max = panel.right_vb.viewRange()[1]
    # 右轴的范围曾被固定在 0~1 且不再跟随数据；现在必须完整包含 40~60 的数据
    assert y_min <= 40 and y_max >= 60
    assert panel.right_vb.state["autoRange"][1] is True


def test_right_axis_reference_is_cleared_when_no_right_curves(panel):
    panel.configure(WITH_RIGHT_AXIS)
    assert panel.right_vb is not None
    panel.configure(LEFT_ONLY)
    assert panel.right_vb is None
    # 不应再去访问已随旧图表销毁的右轴
    panel.set_metric_visible("total_pss", True)


def test_resuming_a_hidden_curve_replots_its_data(panel):
    panel.configure(WITH_RIGHT_AXIS)
    push(panel, WITH_RIGHT_AXIS, 50)
    cpu = panel.curves["D1:cpu_percent"]
    panel.set_metric_visible("cpu_percent", False)
    assert not cpu.isVisible()
    panel.set_metric_visible("cpu_percent", True)
    assert cpu.isVisible()
    assert len(cpu.getData()[0]) == 50


def test_annotations_accumulate_and_clear(panel):
    panel.configure(WITH_RIGHT_AXIS)
    panel.add_marker(5.0, "登录")
    panel.add_event(6.0, "crash")
    panel.add_event(7.0, "gc")  # GC 只计数，不在曲线上画线
    assert len(panel._annotation_items) == 2
    panel.clear_annotations()
    assert panel._annotation_items == []


def test_highlight_ignores_unknown_curve_and_resets(panel):
    panel.configure(WITH_RIGHT_AXIS)
    panel.highlight("D1:nope", True)  # 曲线不存在时静默忽略
    curve = panel.curves["D1:total_pss"]
    panel.highlight("D1:total_pss", True)
    assert curve.opts["pen"].color().name() == ALERT_COLOR
    panel.reset_highlight()
    assert curve.opts["pen"].color().name() != ALERT_COLOR
