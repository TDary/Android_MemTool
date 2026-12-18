"""图表面板组件：实时曲线（支持多设备动态曲线集）、场景标记与事件标注。

从 gui.py 拆出的纯图形组件，不包含业务逻辑——
MainWindow 负责数据与控制流，本组件只负责绘制与视觉状态。
"""

import pyqtgraph as pg
from PyQt5 import QtCore, QtGui, QtWidgets

import theme

ALERT_COLOR = "#e53935"   # 告警曲线颜色
MARKER_COLOR = "#7e57c2"  # 场景标记颜色
EVENT_COLORS = {"anr": "#ff9800", "crash": "#e53935"}

# 图例中被隐藏曲线使用的暗色
_HIDDEN = "#8293a8"
_AXIS_LINE = "#60768c"

# 「跟随最新」的时间窗口：新图表默认显示 60 秒；恢复跟随时沿用当前视图的跨度，但不小于 10 秒。
FOLLOW_WINDOW_SEC = 60.0
FOLLOW_MIN_SPAN_SEC = 10.0


class _WaveBadge(QtWidgets.QWidget):
    """待采集状态的静态图标，不代表任何实际采样。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(54, 54)

    def paintEvent(self, event):
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.Antialiasing)
        accent = QtGui.QColor(theme.ACCENT)
        fill = QtGui.QColor(accent)
        fill.setAlpha(16)
        border = QtGui.QColor(accent)
        border.setAlpha(64)
        painter.setPen(QtGui.QPen(border, 1))
        painter.setBrush(fill)
        painter.drawRoundedRect(QtCore.QRectF(1, 1, 52, 52), 15, 15)
        painter.setPen(QtGui.QPen(accent, 2, QtCore.Qt.PenStyle.SolidLine,
                                  QtCore.Qt.PenCapStyle.RoundCap, QtCore.Qt.PenJoinStyle.RoundJoin))
        points = [(10, 29), (18, 29), (23, 18), (29, 36), (34, 24), (37, 29), (44, 29)]
        painter.drawPolyline(QtGui.QPolygonF([QtCore.QPointF(x, y) for x, y in points]))


class _WaitingPage(QtWidgets.QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(0)
        layout.addStretch()
        self.badge = _WaveBadge()
        layout.addWidget(self.badge, 0, QtCore.Qt.AlignmentFlag.AlignHCenter)
        layout.addSpacing(10)
        self.title = QtWidgets.QLabel("等待采集")
        self.title.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.title.setStyleSheet("background: transparent; color: %s; font-size: 16px;"
                                 "font-weight: 600;" % theme.PLOT_FG)
        layout.addWidget(self.title)
        layout.addSpacing(4)
        self.hint = QtWidgets.QLabel("勾选设备并填写包名，然后点击「开始监控」。")
        self.hint.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.hint.setWordWrap(True)
        self.hint.setStyleSheet("background: transparent; color: #9daec1; font-size: 13px;")
        layout.addWidget(self.hint)
        layout.addStretch()


class _ElidedLabel(QtWidgets.QLabel):
    """放不下时以省略号收尾的文字标签：宽度可以压缩，不会把窗口撑宽。"""

    def minimumSizeHint(self):
        # 横向最小宽度为 0：空间不足时由布局压缩，paintEvent 负责截断
        return QtCore.QSize(0, super().minimumSizeHint().height())

    def paintEvent(self, event):
        style = self.style()
        if style is None:
            super().paintEvent(event)
            return
        painter = QtGui.QPainter(self)
        metrics = self.fontMetrics()
        text = metrics.elidedText(self.text(), QtCore.Qt.TextElideMode.ElideRight, self.width())
        style.drawItemText(painter, self.rect(), self.alignment(), self.palette(), True,
                           text, self.foregroundRole())


class LegendEntry(QtWidgets.QWidget):
    """图例条目：一小段与曲线同色、同线型的线段，加上曲线名称。"""

    # 单设备模式有 10 条曲线；停止监控后图例与设备列表同行，总宽度必须放得进默认窗口
    SWATCH_WIDTH = 16
    ENTRY_SPACING = 16

    def __init__(self, color, dashed, text, parent=None):
        super().__init__(parent)
        self.setObjectName("legendEntry")
        row = QtWidgets.QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(5)
        self._line_style = "background: transparent; border-top: %dpx %s %s;" % (
            2 if dashed else 3, "dashed" if dashed else "solid", color)

        self.swatch = QtWidgets.QLabel()
        self.swatch.setFixedSize(self.SWATCH_WIDTH, 3)
        # 空间充足时按内容宽度显示；窗口较窄时以省略号截断，避免图例把窗口撑宽
        self.caption = _ElidedLabel(text)
        self.setToolTip(text)
        row.addWidget(self.swatch)
        row.addWidget(self.caption)
        self.set_shown(True)

    def set_shown(self, shown):
        """对应曲线隐藏时，图例条目一并变暗。"""
        if shown:
            self.swatch.setStyleSheet(self._line_style)
            self.caption.setStyleSheet("color: %s;" % theme.PLOT_FG)
        else:
            self.swatch.setStyleSheet(
                "background: transparent; border-top: 3px dotted %s;" % _HIDDEN)
            self.caption.setStyleSheet("color: %s;" % _HIDDEN)


class PlotPanel(QtWidgets.QWidget):
    """实时曲线面板。

    信号：
        follow_changed(bool) —— 跟随状态变化（用户手动缩放/平移后自动取消跟随）



    用法：
        panel = PlotPanel()
        panel.configure(series_defs)           # 开始监控时定义曲线集
        panel.update_data(series)              # 每帧更新 {key: (xs, ys)}
        panel.set_metric_visible(metric, vis)  # 按指标显隐（作用于所有设备）
        panel.add_marker(t, label)             # 场景标记（紫色虚线）
        panel.add_event(t, "anr"/"crash")      # 事件竖线标注
        panel.highlight(key, True/False)       # 告警高亮/恢复
        panel.reset_highlight()                # 清除全部高亮
        panel.clear_annotations()              # 清除所有标注
        png = panel.grab_png()                 # 曲线截图（HTML 报告用）

    series_defs 元素：(key, label, color, dashed, on_right_axis)
    多设备时 key 形如 "<serial>:<metric>"。
    """

    follow_changed = QtCore.pyqtSignal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._annotation_items = []
        self.curves = {}
        self._pens = {}
        self._axis_map = {}     # 曲线键 -> 是否在右轴
        self._last_series = {}  # 最近一次数据，用于曲线重新显示时补画
        self._follow = True     # 自动跟随最新数据点
        self._follow_span = None  # 恢复跟随时沿用的窗口跨度；None 表示尚未确定
        self.right_vb = None    # 仅当存在右轴曲线时由 _build_right_axis 创建
        self.setObjectName("plotPanel")
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet("QWidget#plotPanel { background: %s; }" % theme.PLOT_BG)
        layout = self._layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.placeholder = _WaitingPage()
        layout.addWidget(self.placeholder, 1)
        # 图例条：固定位于图表下方，内容由 configure 按曲线定义填充
        self.legend_bar = QtWidgets.QWidget()
        self.legend_bar.setObjectName("legendBar")
        self.legend_layout = QtWidgets.QHBoxLayout(self.legend_bar)
        self.legend_layout.setContentsMargins(8, 0, 8, 0)
        self.legend_layout.setSpacing(LegendEntry.ENTRY_SPACING)
        self.legend_entries = {}  # 曲线键 -> 图例条目
        layout.addWidget(self.legend_bar)
        self.configure([])

    def dispose(self):
        """先从 scene 解开两轴与曲线，避免 Qt 再次访问已销毁的图元。"""
        plot = getattr(self, "plot", None)
        if plot is None:
            return
        self.plot = None
        viewport = plot.viewport()
        if viewport is not None:
            viewport.removeEventFilter(self)
        plot.hide()
        self._layout.removeWidget(plot)
        item = plot.getPlotItem()
        if item is not None:
            if self.right_vb is not None:
                item.vb.sigResized.disconnect(self._update_views)
                item.getAxis("right").unlinkFromView()
                self.right_vb.setXLink(None)
                self.right_vb.close()
                scene = item.scene()
                if scene is not None:
                    scene.removeItem(self.right_vb)
                self.right_vb = None
            item.clear()
        self.curves.clear()
        self._annotation_items.clear()
        self._last_series.clear()
        plot.close()
        plot.deleteLater()

    # ---------------- 曲线集配置 ----------------
    def configure(self, series_defs):
        """重建内部图表与曲线集合（开始新一轮监控时调用）。"""
        self.dispose()

        self._series_defs = series_defs
        self._annotation_items.clear()
        self.curves = {}
        self._pens = {}
        # 旧右轴随旧图表销毁，必须清空引用，避免后续访问已删除的对象
        self.right_vb = None

        self.plot = pg.PlotWidget(background=theme.PLOT_BG)
        self.plot.setLabel("left", "内存", units="MB")
        self.plot.setLabel("bottom", "时间", units="s")
        self.plot.showGrid(x=False, y=True, alpha=0.18)
        self._layout.insertWidget(0, self.plot, 1)  # 始终位于图例条上方
        self.plot.setVisible(bool(series_defs))
        self.placeholder.setVisible(not series_defs)

        item = self._chart()
        # 轴颜色适配深色主题
        for ax_key in ("bottom", "left"):
            ax = item.getAxis(ax_key)
            ax.setPen(pg.mkPen(_AXIS_LINE))
            ax.setTextPen(pg.mkPen(theme.PLOT_FG))
        # 渲染性能：只绘制可视区 + 按像素峰值抽稀
        item.setDownsampling(mode="peak")
        item.setClipToView(True)
        # 直接显示完整数值：默认的自动单位前缀会把 2000 MB 的刻度显示成 2.0，
        # 配上竖排的轴标题很容易被读成 2 MB
        item.getAxis("left").enableAutoSIPrefix(False)
        # 新图表先摆出默认的时间窗口；跟随最新以当前视图的跨度为窗口（见 set_follow）。
        vb = self._viewbox()
        vb.setRange(xRange=[0.0, self._follow_span or FOLLOW_WINDOW_SEC], padding=0,
                    disableAutoRange=False)
        vb.sigYRangeChanged.connect(self._pin_annotations)

        # 图例：图表下方的一行「色块 + 名称」，由普通控件组成，不会覆盖曲线
        self.set_legend_defs(series_defs)

        if any(d[4] for d in series_defs):
            self._build_right_axis(item)

        self._axis_map = {d[0]: d[4] for d in series_defs}
        self._last_series = {}
        for key, label, color, dashed, on_right in series_defs:
            style = QtCore.Qt.PenStyle.DashLine if dashed else QtCore.Qt.PenStyle.SolidLine
            pen = pg.mkPen(color, width=2, style=style)
            if on_right:
                assert self.right_vb is not None  # 右轴已在上方按需构建
                curve = pg.PlotDataItem([], [], pen=pen, connect="finite")
                self.right_vb.addItem(curve)
            else:
                # 注意：不传 name，否则 pyqtgraph 会自动加一次图例，
                # 与下面的 legend.addItem 重复导致图例出现两项
                curve = item.plot([], [], pen=pen)
            self.curves[key] = curve
            self._pens[key] = pen

        if series_defs:
            assert self.plot is not None
            viewport = self.plot.viewport()
            assert viewport is not None  # 视图总带有接收绘制事件的视口
            viewport.installEventFilter(self)
            self.set_follow(self._follow)

    def set_legend_defs(self, series_defs):
        """按曲线定义重建图例条：每条曲线一个「线段色块 + 名称」条目。"""
        while self.legend_layout.count():
            item = self.legend_layout.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.deleteLater()
        self.legend_entries = {}
        for key, label, color, dashed, _on_right in series_defs:
            entry = LegendEntry(color, dashed, label, self.legend_bar)
            self.legend_layout.addWidget(entry)
            self.legend_entries[key] = entry
        self.legend_layout.addStretch(1)
        self.legend_bar.setVisible(bool(series_defs))

    def _build_right_axis(self, item):
        # 右侧坐标轴默认是隐藏的，必须显式显示；
        # 否则右轴曲线仍然绘制，却没有刻度可读，看起来像左轴数值在剧烈波动
        item.showAxis("right")
        self.right_vb = pg.ViewBox()
        item.scene().addItem(self.right_vb)
        axis = item.getAxis("right")
        axis.linkToView(self.right_vb)
        axis.setLabel("CPU% / ℃")
        axis.setPen(pg.mkPen(_AXIS_LINE))
        axis.setTextPen(pg.mkPen(theme.PLOT_FG))
        axis.enableAutoSIPrefix(False)
        self.right_vb.setXLink(item.vb)
        item.vb.sigResized.connect(self._update_views)
        self._update_views()

    def _chart(self):
        """当前图表的 PlotItem；图表已释放（dispose）后不可再调用。"""
        assert self.plot is not None
        item = self.plot.getPlotItem()
        assert item is not None
        return item

    def _viewbox(self):
        """当前图表的主 ViewBox（左轴）；右轴曲线使用独立的 right_vb。"""
        vb = self._chart().vb
        assert vb is not None
        return vb

    def _update_views(self):
        if self.right_vb is not None:
            self.right_vb.setGeometry(self._viewbox().sceneBoundingRect())

    # ---------------- 跟随最新 ----------------
    def set_follow(self, enabled):
        """开启后以固定跨度的时间窗口跟随最新数据；关闭后不再改动视图。

        跟随期间必须关闭横轴的自动缩放：否则窗口大小变化、添加标注或数据更新时，
        图表库都会把横轴重新缩放到全部数据，时间窗口随之失效。
        """
        self._follow = enabled
        if self.plot is None:
            return
        vb = self._viewbox()
        if enabled:
            (x0, x1), _ = vb.viewRange()
            self._follow_span = max(x1 - x0, FOLLOW_MIN_SPAN_SEC)
            vb.enableAutoRange('x', False)
            for box in (vb, self.right_vb):
                if box is not None:
                    # 纵轴只按窗口内的数据自适应：早期的峰值不会把当前曲线压成贴边的一条线
                    box.setAutoVisible(x=False, y=True)
                    box.enableAutoRange('y', True)
        self._follow_latest()

    def _follow_latest(self):
        """让时间窗口向右滑动，跨度保持不变。

        数据尚未填满窗口时，窗口从 0 秒开始，曲线自左向右铺满后再滑动。
        不使用 pyqtgraph 的 X autorange：它与 setClipToView(True) 组合时边界会被
        裁剪后的数据卡住，也会在视图变化时把横轴重新缩放到全部数据。
        """
        if self.plot is None or not self._last_series:
            return
        ends = [pair[0][-1] for pair in self._last_series.values() if pair[0]]
        if not ends:
            return
        t_max = max(ends)
        vb = self._viewbox()
        (x0, x1), _ = vb.viewRange()
        span = max(x1 - x0, FOLLOW_MIN_SPAN_SEC)
        left = max(t_max - span, 0.0)
        vb.setRange(xRange=[left, left + span],
                    padding=0, disableAutoRange=False)
        # 图表库不会因为横轴变化而重算纵轴，这里主动按新窗口内的数据重算。
        for box in (vb, self.right_vb):
            if box is not None:
                box.updateAutoRange()

    def eventFilter(self, obj, event):
        """图表视口上的鼠标拖动/滚轮缩放 = 用户想保留自己的视图，自动取消跟随。

        不监听 pyqtgraph 的 sigRangeChangedManually——程序自身的跟随滚动
        和 Y 轴自适应也会触发它，会导致跟随被误关。
        """
        if (self._follow and self.plot is not None
                and obj is self.plot.viewport()):
            t = event.type()
            if t == QtCore.QEvent.Type.Wheel or (
                    t == QtCore.QEvent.Type.MouseMove
                    and event.buttons() != QtCore.Qt.MouseButton.NoButton):
                self._follow = False
                self.follow_changed.emit(False)
        return super().eventFilter(obj, event)

    # ---------------- 数据更新 ----------------
    def update_data(self, series):
        """按曲线键更新数据。series: {key: (xs, ys)}。"""
        self._last_series.update(series)
        for key, pair in series.items():
            if key in self.curves:
                self.curves[key].setData(pair[0], pair[1])
        if self._follow:
            self._follow_latest()

    def set_metric_visible(self, metric, visible):
        """按指标名显隐曲线（作用于所有设备，如 metric='total_pss'）。"""
        suffix = ":" + metric
        touched_right = False
        for key, curve in self.curves.items():
            if key.endswith(suffix):
                curve.setVisible(visible)
                entry = self.legend_entries.get(key)
                if entry is not None:
                    entry.set_shown(visible)
                # 重新显示时补一次数据，确保曲线被重新渲染
                if visible and key in self._last_series:
                    curve.setData(*self._last_series[key])
                if self._axis_map.get(key):
                    touched_right = True
        # 右轴曲线重新显示后需按数据自适应。这里必须保持自动范围「开启」，
        # 不能调用 autoRange()：它内部通过带 disableAutoRange 的 setRange 生效，
        # 在尚无数据时（例如刚开始监控）会把范围定在 0~1 并永久关闭右轴的自动缩放，
        # 此后 CPU%/温度数据全部落在视野之外
        if visible and touched_right and self.right_vb is not None:
            self.right_vb.enableAutoRange(pg.ViewBox.YAxis, True)

    # ---------------- 告警高亮 ----------------
    def highlight(self, key, on):
        if key not in self.curves:
            return
        self.curves[key].setPen(
            pg.mkPen(ALERT_COLOR, width=3) if on else self._pens[key])

    def reset_highlight(self):
        for key, pen in self._pens.items():
            self.curves[key].setPen(pen)

    # ---------------- 标注 ----------------
    def _top_y(self):
        """当前视图上边界，用作标注文字的锚点高度。"""
        return self._viewbox().viewRange()[1][1]

    def _add_annotation(self, t, text, color, style, anchor):
        line = pg.InfiniteLine(pos=t, angle=90, movable=False,
                               pen=pg.mkPen(color, width=1, style=style))
        text_item = pg.TextItem(text, color=color, anchor=anchor)
        text_item.setPos(t, self._top_y())
        item = self._chart()
        # 标注不参与自动范围计算：否则添加标记时图表会被它撑开或重新缩放。
        item.addItem(line, ignoreBounds=True)
        item.addItem(text_item, ignoreBounds=True)
        self._annotation_items.append((line, text_item))

    def _pin_annotations(self):
        """标注文字贴在绘图区顶部；纵轴范围变化时随之移动。"""
        if self.plot is None or not self._annotation_items:
            return
        top = self._top_y()
        for _line, text_item in self._annotation_items:
            text_item.setPos(text_item.x(), top)

    def add_marker(self, t, label):
        # 锚点取文字的上沿：文字位于竖线右侧、绘图区顶边之内（下沿会让文字落到绘图区外）。
        self._add_annotation(t, label, MARKER_COLOR,
                             QtCore.Qt.PenStyle.DashLine, anchor=(0, 0))

    def add_event(self, t, etype):
        """ANR / Crash 事件竖线；GC 只计数不画线。"""
        if etype not in EVENT_COLORS:
            return
        color = EVENT_COLORS[etype]
        self._add_annotation(t, etype.upper(), color,
                             QtCore.Qt.PenStyle.DotLine, anchor=(1, 0))

    def clear_annotations(self):
        item = self._chart()
        for line, text_item in self._annotation_items:
            item.removeItem(line)
            item.removeItem(text_item)
        self._annotation_items.clear()

    # ---------------- 截图 ----------------
    def grab_png(self):
        """渲染当前图表为 PNG 字节流（HTML 报告内嵌用）。"""
        # 截取整个面板，报告也能看到图例（空闲时则与界面一样仅显示引导）。
        image = self.grab().toImage()
        buf = QtCore.QBuffer()
        buf.open(QtCore.QIODevice.OpenModeFlag.ReadWrite)
        image.save(buf, "PNG")
        return bytes(buf.data())
