"""MemTool 深色工作台：Qt 控件、图表与状态色。"""

from pathlib import Path

from PyQt5 import QtGui

ASSET_DIR = Path(__file__).resolve().parent / "assets"

PLOT_BG = "#101b2a"
PLOT_FG = "#c8d7e8"
ACCENT = "#69e0d0"
UI_FONT_CANDIDATES = (
    "Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC", "Heiti SC",
    "Noto Sans CJK SC", "Source Han Sans SC", "WenQuanYi Micro Hei",
)


def pick_ui_font(database=None):
    """返回首个可用的中文界面字体，缺失时保留系统默认。"""
    if database is None:
        database = QtGui.QFontDatabase()
    available = set(database.families())
    return next((QtGui.QFont(name) for name in UI_FONT_CANDIDATES if name in available), None)


DARK_QSS = """
QWidget { color: #dfebf6; font-size: 13px; }
QMainWindow, QDialog, QMessageBox, QWidget#workspace { background: #0c1522; }
QLabel, QCheckBox, QWidget#legendBar, QWidget#legendEntry { background: transparent; }
QLabel#pageTitle { color: #f4f8ff; font-size: 24px; font-weight: 700; }
QLabel#brandMark { background: #1b454b; border: 1px solid #30696e; border-radius: 12px;
    color: {ACCENT}; font-size: 24px; font-weight: 700; }
QLabel#pageSubtitle, QLabel#secondaryText { color: #a5b9cc; font-size: 12px; }
QFrame#commandBar, QFrame#metricCard, QWidget#markerBar {
    background: #172739; border: 1px solid #30465d; border-radius: 10px; }
QFrame#metricCard { background: #132334; }
QLabel#metricValue { color: #f1f7ff; font-size: 22px; font-weight: 700; }
QLabel#statusChip { color: #bdcddd; background: #1c2b3c; border: 1px solid #324559;
    border-radius: 13px; padding: 2px 10px; font-size: 12px; font-weight: 600; }
QLabel#statusChip[state="connected"], QLabel#statusChip[state="running"] {
    background: #143632; border-color: #285951; color: #8be5c6; }
QLabel#statusChip[state="busy"] { background: #1c3550; color: #a6d3ff; border-color: #335474; }
QLabel#statusChip[state="warning"] { background: #3a3021; color: #f9d28a; border-color: #645036; }
QLabel#statusChip[state="error"], QLabel#statusChip[state="disconnected"] {
    background: #3a2833; color: #ffabb4; border-color: #63434d; }

QFrame#sectionCard { background: #132132; border: 1px solid #2b4054; border-radius: 10px; }
QPushButton#sectionToggle { background: #192c3e; border: 1px solid transparent;
    border-radius: 8px; padding: 0; min-height: 36px; }
QPushButton#sectionToggle:hover { background: #20384b; }
QPushButton#sectionToggle:focus { border-color: {ACCENT}; }
QLabel#sectionTitle { color: #dfebf6; font-weight: 600; }
QLabel#sectionAction { color: {ACCENT}; font-size: 12px; }
QGroupBox { background: #132132; border: 1px solid #2b4054; border-radius: 10px;
    margin-top: 10px; padding-top: 9px; }
QGroupBox::title { subcontrol-origin: margin; left: 12px; padding: 0 6px;
    color: #c9dbea; font-weight: 600; }
QGroupBox:unchecked { border: none; background: transparent; margin-top: 0px; padding: 5px 0; }
QGroupBox:unchecked::title { subcontrol-origin: padding; color: #b8cada; }
QGroupBox::indicator, QCheckBox::indicator, QListWidget::indicator {
    width: 14px; height: 14px; border: 1px solid #60748b; border-radius: 4px; background: #192a3b; }
QGroupBox::indicator:checked, QCheckBox::indicator:checked, QListWidget::indicator:checked {
    background: #14796f; border-color: #46b7a9; image: url({CHECK}); }
QCheckBox { spacing: 6px; }

QPushButton, QComboBox, QLineEdit { background: #1c3043; color: #deebf5; border: 1px solid #395067;
    border-radius: 6px; padding: 5px 10px; min-height: 18px; }
QPushButton:hover, QComboBox:hover { background: #253c50; border-color: #658094; }
QPushButton:pressed { background: #132331; }
QPushButton:focus, QComboBox:focus, QLineEdit:focus { border-color: {ACCENT}; }
QPushButton:disabled { background: #172534; color: #8494a5; border-color: #2b3a49; }
QPushButton#primaryButton { background: {ACCENT}; color: #0c302d; border-color: {ACCENT};
    padding: 5px 20px; font-weight: 700; }
QPushButton#primaryButton:hover { background: #94f3e5; }
QPushButton#primaryButton:pressed { background: #4bc6b5; }
QPushButton#primaryButton:disabled { background: #213d41; color: #91aaa9; border-color: #355256; }
QPushButton#dangerButton:enabled { color: #ffc0c8; background: #472d39; border-color: #77505e; }
QPushButton#dangerButton:enabled:hover { background: #593545; }
QPushButton#menuButton { background: #192d3d; color: #d5e6f1; border-color: #3a5265;
    border-radius: 7px; padding: 5px 21px 5px 10px; text-align: left; }
QPushButton#menuButton:hover, QPushButton#menuButton:open { background: #203b46; border-color: #588c8b; }
QPushButton#menuButton:focus { border-color: {ACCENT}; }
QPushButton#menuButton::menu-indicator { image: url({ARROW}); width: 10px; height: 10px;
    subcontrol-origin: padding; subcontrol-position: right center; right: 8px; }
QComboBox, QLineEdit { background: #101e2c; }
QComboBox { padding-right: 24px; }
QComboBox QLineEdit { background: transparent; border: none; padding: 0; min-height: 0; }
QComboBox::drop-down { border: none; width: 22px; }
QComboBox::down-arrow { image: url({ARROW}); width: 12px; height: 12px; }
QComboBox QAbstractItemView, QMenu { background: #192a3c; color: #e0ebf7; border: 1px solid #435b72;
    selection-background-color: #245046; selection-color: #f2fffc; }
QMenu { padding: 4px; }
QMenu::item { padding: 6px 22px; }
QMenu::item:selected { background: #244a48; }
QMenu::separator { height: 1px; background: #35475a; margin: 4px 6px; }
QTableWidget, QListWidget { background: #101d2b; alternate-background-color: #152636; color: #dfebf6;
    border: 1px solid #263c50; border-radius: 6px; selection-background-color: #244853; selection-color: #fff; }
QHeaderView::section, QTableCornerButton::section { background: #1c3043; color: #bdccda;
    border: none; padding: 5px 8px; font-weight: 600; }
QListWidget::item { padding: 7px 6px; border-radius: 4px; margin: 2px; }
QListWidget::item:hover { background: #203649; }
QListWidget::item:selected { background: #244853; }
QStatusBar { background: #101b29; color: #acbfd1; border-top: 1px solid #23354a; }
QStatusBar::item { border: none; }
QToolTip { background: #203447; color: #ebf4ff; border: 1px solid #4c6476; padding: 4px; }
QScrollBar:vertical { background: transparent; width: 10px; }
QScrollBar::handle:vertical { background: #40566d; border-radius: 4px; min-height: 28px; }
QScrollBar:horizontal { background: transparent; height: 10px; }
QScrollBar::handle:horizontal { background: #40566d; border-radius: 4px; min-width: 28px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
"""


def apply(app):
    font = pick_ui_font()
    if font is not None:
        font.setPointSizeF(9.0)
        app.setFont(font)
    qss = (DARK_QSS
           .replace("{ARROW}", '"%s"' % (ASSET_DIR / "chevron-down.svg").as_posix())
           .replace("{CHECK}", '"%s"' % (ASSET_DIR / "check.svg").as_posix())
           .replace("{ACCENT}", ACCENT))
    app.setStyleSheet(qss)
