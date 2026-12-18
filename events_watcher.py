"""只标注当前会话、当前目标包的 logcat 事件。"""

from collections import OrderedDict
import re
import shlex
import subprocess
import sys
import threading
import time

from PyQt5 import QtCore

from mem_monitor import find_adb, validate_package

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
# threadtime + epoch：设备时间只用于筛旧日志/关联相邻记录，不用作图表时间。
_LINE = re.compile(r"\s*(\d{1,12}\.\d{1,9})\s+(\d+)\s+(\d+)\s+([VDIWEF])\s+(\S+?)\s*:\s+(.*)")
_EPOCH = re.compile(r"\d{1,12}\.\d{1,9}")
_PROCESS = re.compile(r"Process:\s*([^,\s]+),\s*PID:\s*(\d+)\s*$")
_TOMBSTONE = re.compile(r"pid:\s*(\d+),\s*tid:\s*\d+,.*?>>>\s*(\S+)\s*<<<\s*$")
_LIBC_PID = re.compile(r"\bpid\s+(\d+)\s+\(([^()\s]+)\)\s*$")
_ANR = re.compile(r"ANR in\s+([^\s(]+)(?=\s|\(|$)")
_AM_FIELDS = re.compile(r"\[\s*\d+,\s*(\d+),\s*([^,\]\s]+)\s*[,\]]")
_GC = re.compile(r"\bGC (?:freed|pause)|\bGC_(?:CONCURRENT|FOR_ALLOC|EXPLICIT|EXTERNAL_ALLOC)\b")


def _device_ns(stamp):
    seconds, fraction = stamp.split(".")
    return int(seconds) * 1_000_000_000 + int(fraction.ljust(9, "0"))


class EventWatcher(QtCore.QThread):
    """每个设备、目标包、会话单独创建。无可信进程名的日志不做推断。"""

    # 信号名 event 是既定接口，与 QObject.event() 同名；类型检查无法区分两者。
    event = QtCore.pyqtSignal(str, str, str, float)  # (serial, type, message, 主机单调时间)  # pyright: ignore[reportAssignmentType]
    error = QtCore.pyqtSignal(str, str)

    def __init__(self, serial=None, parent=None, *, package=""):
        super().__init__(parent)
        self.serial = serial or ""
        self.package = package
        self._name = re.compile(re.escape(package) + r"(?::[A-Za-z0-9_.]+)?")
        self._fatal = OrderedDict()   # 同一 PID/TID 的 Java FATAL 头，等待 Process 行
        self._recent = OrderedDict()  # 同一事件的多种日志来源；空间有上界
        self._since = None
        self._proc = None
        self._stopped = threading.Event()

    def _command(self):
        # 在设备上取游标并启动同一条流：不依赖电脑与手机时钟同步，也不清空 logcat。
        # -T 1 仍会回放最后一条历史日志，不能作为新会话的边界。
        # -e 在设备上先过滤正文，既保留以包名/子进程名作 tag 的 ART 日志，也避免
        # 将全设备的普通日志传回主机。am_crash/am_anr 的第三个字段是进程名。
        candidates = (r"FATAL EXCEPTION|Process:|Fatal signal|>>>|ANR in |GC[ _]|"
                      r"\[ *[0-9]+, *[0-9]+, *" + re.escape(self.package) + r"[:,]")
        options = ["-b", "main", "-b", "system", "-b", "crash", "-b", "events",
                   "-v", "threadtime", "-v", "epoch", "-v", "usec", "-e", candidates, "*:I"]
        script = ('since=$(date +%s.%N) || exit 1; printf "MEMTOOL_SINCE=%s\\n" "$since"; '
                  'exec logcat -T "$since" ' + " ".join(shlex.quote(s) for s in options))
        return [find_adb()] + (["-s", self.serial] if self.serial else []) + ["shell", script]

    def run(self):
        if self._stopped.is_set():
            return
        try:
            validate_package(self.package)
            proc = self._proc = subprocess.Popen(
                self._command(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
            assert proc.stdout is not None
            with proc.stdout as stdout:
                if self._stopped.is_set():
                    return
                first = stdout.readline().decode("utf-8", "replace").strip()
                prefix = "MEMTOOL_SINCE="
                if not first.startswith(prefix) or not _EPOCH.fullmatch(first[len(prefix):]):
                    raise ValueError("无法取得设备日志起点：%s" % first[:120])
                self._since = _device_ns(first[len(prefix):])
                for raw in stdout:
                    if self._stopped.is_set():
                        break
                    line = raw.decode("utf-8", "replace").rstrip("\r\n")
                    if line.startswith(("logcat:", "adb:")):
                        raise ValueError(line[:160])
                    self._dispatch(line)
                if not self._stopped.is_set():
                    raise OSError("logcat 输出中断（请检查设备连接和 logcat 选项支持）")
        except (OSError, ValueError) as exc:
            if not self._stopped.is_set():
                self.error.emit(self.serial, "事件监听失败：%s" % exc)
        finally:
            self.stop()

    @staticmethod
    def _remember(mapping, key, value):
        mapping[key] = value
        mapping.move_to_end(key)
        if len(mapping) > 128:
            mapping.popitem(last=False)

    def _report(self, kind, name, pid, message, stamp):
        if not self._name.fullmatch(name):
            return
        # 常见组合：libc + tombstone + am_crash；ActivityManager + am_anr。
        # 同名子进程/重启后的不同 PID 不能相互吞掉。ANR 文本常不含 PID，
        # 仅在其中一方缺 PID 时按完整进程名归并。
        if kind != "gc":
            key = (kind, name, pid)
            duplicate = next((old for old, t in reversed(self._recent.items())
                              if old[:2] == key[:2] and (old[2] in (None, pid) or pid is None)
                              and abs(stamp - t) <= 5_000_000_000), None)
            if duplicate is not None:
                if duplicate[2] is None and pid is not None:
                    self._remember(self._recent, key, self._recent.pop(duplicate))
                return
            self._remember(self._recent, key, stamp)
        self.event.emit(self.serial, kind, message[:160], time.monotonic())  # pyright: ignore[reportAttributeAccessIssue]

    def _dispatch(self, line):
        match = _LINE.fullmatch(line)
        if not match or self._since is None:
            return
        epoch, pid, tid, level, tag, msg = match.groups()
        stamp = _device_ns(epoch)
        if stamp <= self._since:
            return  # -T 是包含边界的，且部分日志实现会多返回旧记录
        if tag in ("am_crash", "am_anr"):
            fields = _AM_FIELDS.match(msg)
            if fields:
                victim, name = fields.groups()
                self._report("crash" if tag == "am_crash" else "anr", name, victim, msg, stamp)
        elif tag == "AndroidRuntime" and level in "EF":
            key = (pid, tid)
            if msg.startswith("FATAL EXCEPTION:"):
                self._remember(self._fatal, key, stamp)
            elif msg.startswith("Process:"):
                start = self._fatal.pop(key, None)
                process = _PROCESS.fullmatch(msg)
                if (process and process[2] == pid and start is not None
                        and 0 <= stamp - start <= 3_000_000_000):
                    self._report("crash", process[1], pid, "FATAL EXCEPTION · " + msg, stamp)
        elif tag == "DEBUG" and level == "F":
            tomb = _TOMBSTONE.fullmatch(msg)
            if tomb:
                self._report("crash", tomb[2], tomb[1], msg, stamp)
        elif tag == "libc" and level in "EF" and msg.startswith("Fatal signal "):
            victim = _LIBC_PID.search(msg)
            # libc 的括号有时来自 task comm（最多 15 字节），满长时不能
            # 证明是完整包名，改等 tombstone / am_crash。tid 后面是线程名，不能用。
            if victim and victim[1] == pid and len(victim[2]) != 15:
                self._report("crash", victim[2], pid, msg, stamp)
        elif tag in ("ActivityManager", "ActivityTaskManager", "ANRManager"):
            anr = _ANR.match(msg)
            if anr:
                self._report("anr", anr[1], None, msg, stamp)
        elif self._name.fullmatch(tag) and _GC.search(msg):
            # 只认明确写出进程名的 ART tag，不把 art/dalvikvm 的匿名 GC 或
            # 日志正文中偶然提到目标包的 GC 算进去，也不缓存可能复用的 PID。
            self._report("gc", tag, pid, "%s: %s" % (tag, msg), stamp)

    def stop(self):
        """打断阻塞的读取并回收 adb；在启动前停止也不会留下子进程。"""
        self._stopped.set()
        proc, self._proc = self._proc, None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    pass
