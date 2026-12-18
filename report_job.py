"""在工作线程读取独立的会话快照；仅在用户确认未取消时发布完整报告。"""

import csv
import math
import os
import tempfile
from array import array
from bisect import bisect_right
from contextlib import closing
from pathlib import Path
from threading import Event

from PyQt5 import QtCore, QtWidgets

from exporters import export_html, export_xlsx
from mem_monitor import ALL_KEYS, MEM_KEYS
from session_store import SessionStore


class _Cancelled(Exception):
    pass


def _rows(store, serial, label, progress, check_cancel):
    progress(label)
    check_cancel()
    for i, row in enumerate(store.iter_rows(serial)):
        if i % 256 == 0:
            check_cancel()
            if i and i % 4096 == 0:
                progress(f"{label}（已读取 {i:,} 点）")
        yield row


def _prepare_report(archive_path, path, kind, png_bytes, progress, check_cancel):
    with closing(SessionStore.open(archive_path)) as store:
        check_cancel()
        markers = store.markers()
        serials = store.serials
        if kind == "csv":
            marker_times = [t for t, _ in markers]
            with open(path, "w", newline="", encoding="utf-8-sig") as stream:
                writer = csv.writer(stream)
                writer.writerow(["device", "time_s", "场景"]
                                + [k + "_mb" if k in MEM_KEYS else k for k in ALL_KEYS])
                for n, serial in enumerate(serials, 1):
                    label = f"写入 CSV：{serial}（设备 {n}/{len(serials)}）"
                    for t, values in _rows(store, serial, label, progress, check_cancel):
                        i = bisect_right(marker_times, t) - 1
                        scene = markers[i][1] if i >= 0 else ""
                        writer.writerow([serial, f"{t:.2f}", scene] + [
                            f"{v:.2f}" if v is not None and math.isfinite(v) else ""
                            for v in (values.get(k) for k in ALL_KEYS)])
            return

        sessions = {}
        for n, serial in enumerate(serials, 1):
            times = array("d")
            columns = {key: array("d") for key in ALL_KEYS}
            label = f"读取会话：{serial}（设备 {n}/{len(serials)}）"
            for t, values in _rows(store, serial, label, progress, check_cancel):
                times.append(t)
                for key, column in columns.items():
                    v = values.get(key)
                    column.append(math.nan if v is None else v)
            sessions[serial] = {"times": times, "data": columns}
        check_cancel()
        progress(f"正在生成 {kind.upper()} 报告…")
        if kind == "xlsx":
            export_xlsx(path, store.package, sessions, markers, check_cancel=check_cancel)
        else:
            export_html(path, store.package, png_bytes, sessions, markers, store.events(),
                        check_cancel=check_cancel)


class _ReportThread(QtCore.QThread):
    progress = QtCore.pyqtSignal(str)

    def __init__(self, archive_path, path, kind, png_bytes):
        super().__init__()
        self.archive_path = archive_path
        self.path = path
        self.kind = kind
        self.png_bytes = png_bytes
        self.cancelled = Event()
        self.error = None

    def _check_cancel(self):
        if self.cancelled.is_set():
            raise _Cancelled()

    def run(self):
        try:
            _prepare_report(self.archive_path, self.path, self.kind, self.png_bytes,
                            self.progress.emit, self._check_cancel)
        except _Cancelled:
            pass
        except Exception as exc:
            # 不跨线程保留 traceback：导出器的栈帧可能仍持有大数组或文件句柄。
            self.error = str(exc) or type(exc).__name__


class _ProgressDialog(QtWidgets.QDialog):
    """取消后仍保持模态和事件循环，直到工作线程释放文件和 SQLite 连接。"""

    def __init__(self, parent, kind, cancelled):
        super().__init__(parent)
        self.cancelled = cancelled
        self.setWindowTitle(f"导出 {kind.upper()}")
        self.setMinimumWidth(320)
        layout = QtWidgets.QVBoxLayout(self)
        self.label = QtWidgets.QLabel("正在打开会话…")
        self.label.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        layout.addWidget(self.label)
        bar = QtWidgets.QProgressBar()
        bar.setRange(0, 0)
        layout.addWidget(bar)
        self.cancel_button = QtWidgets.QPushButton("取消")
        self.cancel_button.clicked.connect(self.reject)
        layout.addWidget(self.cancel_button, 0, QtCore.Qt.AlignmentFlag.AlignRight)

    @QtCore.pyqtSlot(str)
    def set_stage(self, text):
        if not self.cancelled.is_set():
            self.label.setText(text)

    def reject(self):
        self.cancelled.set()
        self.cancel_button.setEnabled(False)
        self.label.setText("正在取消，原文件不会被更改…")


def run_report(parent, archive_path, destination, kind, png_bytes=b''):
    """从 GUI 线程调用；成功返回 True，取消返回 False，出错抛 RuntimeError。"""
    if kind not in ("xlsx", "html", "csv"):
        raise ValueError(f"不支持的报告格式：{kind}")
    dest = Path(destination)
    stage = None
    try:
        source = Path(archive_path).resolve()
        if (dest.resolve() in (source, Path(f"{source}-wal"), Path(f"{source}-shm"))
                or (dest.exists() and source.samefile(dest))):
            raise ValueError("不能用报告覆盖源会话文件或其数据库日志")
        # 不能让导出器直接写目标；同一目录使发布只需要一次原子重命名。
        with tempfile.NamedTemporaryFile(dir=dest.parent, prefix=".memtool-report-",
                                         suffix="." + kind, delete=False) as temp:
            stage = Path(temp.name)
        worker = _ReportThread(archive_path, stage, kind, bytes(png_bytes))
        dialog = _ProgressDialog(parent, kind, worker.cancelled)
        worker.progress.connect(dialog.set_stage)
        worker.finished.connect(dialog.accept)
        worker.start()
        try:
            accepted = dialog.exec_() == QtWidgets.QDialog.Accepted
        finally:
            if dialog.result() != QtWidgets.QDialog.Accepted:
                worker.cancelled.set()
            worker.wait()
            dialog.deleteLater()
        if worker.error is not None:
            raise RuntimeError(worker.error)
        if not accepted or worker.cancelled.is_set():
            return False
        os.replace(stage, dest)
        return True
    except Exception as exc:
        raise RuntimeError(f"无法导出 {kind.upper()} 文件「{dest}」：{exc}") from exc
    finally:
        if stage is not None:
            stage.unlink(missing_ok=True)
