"""主题模块测试：界面字体的选择与样式表的应用。"""

import theme


class FakeFontDatabase:
    """只报告给定字体族的字体库替身。"""

    def __init__(self, families):
        self._families = families

    def families(self):
        return list(self._families)


def test_ui_font_prefers_the_windows_ui_font_when_available():
    # Qt 在中文 Windows 上的默认字体是宋体，必须显式换成无衬线的界面字体
    font = theme.pick_ui_font(
        FakeFontDatabase(["SimSun", "Microsoft YaHei", "Microsoft YaHei UI"]))
    assert font is not None
    assert font.family() == "Microsoft YaHei UI"


def test_ui_font_falls_through_the_candidate_list():
    font = theme.pick_ui_font(
        FakeFontDatabase(["SimSun", "Noto Sans CJK SC", "PingFang SC"]))
    assert font is not None
    assert font.family() == "PingFang SC"


def test_ui_font_is_none_when_no_candidate_is_installed():
    assert theme.pick_ui_font(FakeFontDatabase(["SimSun", "Arial"])) is None


def test_apply_installs_ui_font_and_stylesheet(qapp):
    app = qapp
    theme.apply(app)
    if theme.pick_ui_font() is not None:
        assert app.font().family() in theme.UI_FONT_CANDIDATES
    style = app.styleSheet()
    assert style
    # 占位符必须全部被替换，否则图标与强调色不会生效
    assert "{ARROW}" not in style and "{CHECK}" not in style and "{ACCENT}" not in style


def test_check_mark_is_drawn_only_in_checked_state(qapp):
    from PyQt5 import QtCore, QtWidgets

    theme.apply(qapp)
    check = QtWidgets.QCheckBox()
    devices = QtWidgets.QListWidget()
    item = QtWidgets.QListWidgetItem(devices)
    item.setFlags(item.flags() | QtCore.Qt.ItemIsUserCheckable)
    for widget, set_checked in ((check, check.setChecked), (devices, lambda on: item.setCheckState(
            QtCore.Qt.Checked if on else QtCore.Qt.Unchecked))):
        widget.setFixedSize(68, 40)
        widget.show()
        try:
            for on in (False, True, False):
                set_checked(on)
                qapp.processEvents()
                image = widget.grab().toImage()
                # 仅白色勾号满足阈值，绿色填充或空框都不能代替已选标志。
                white = sum(min(image.pixelColor(x, y).getRgb()[:3]) > 235
                            for y in range(image.height()) for x in range(image.width()))
                assert (white >= 3) == on
        finally:
            widget.close()


def test_drop_arrows_render_in_combo_and_menu_button(qapp):
    from PyQt5 import QtWidgets

    theme.apply(qapp)
    combo = QtWidgets.QComboBox()
    button = QtWidgets.QPushButton()
    button.setObjectName("menuButton")
    button.setMenu(QtWidgets.QMenu(button))
    for widget in (combo, button):
        widget.setFixedSize(84, 36)
        widget.show()
        try:
            qapp.processEvents()
            pix = widget.grab()
            image = pix.toImage()
            # 空文本的控件右侧必须实际绘出浅色箭头，不能只有一个空按钮。
            ink = sum(min(image.pixelColor(x, y).getRgb()[:3]) > 150
                      for x in range(image.width() - round(24 * pix.devicePixelRatioF()), image.width())
                      for y in range(image.height() // 3, 2 * image.height() // 3))
            assert ink >= 3
        finally:
            widget.close()
