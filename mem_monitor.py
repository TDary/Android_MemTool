"""基于 adb 的 Android 应用性能数据采集与解析模块（无 GUI 依赖，可单独测试）。

职责：
1. 列出已连接设备、列出应用包名、无线连接设备
2. 流式采集指定包名的内存（dumpsys meminfo）、CPU（/proc/<pid>/stat）、电池数据

内存指标取自 `dumpsys meminfo <package>` 的 App Summary 区块，主要字段（单位 KB）：
    total_pss / total_rss / total_swap
    java_heap / native_heap / code / stack / graphics / private_other / system
"""

import math
import re
import subprocess
import sys
import time

# Windows 下隐藏 subprocess 弹出的控制台窗口（每秒采样的黑框就是它）
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

# 内存指标字段（单位 KB）
MEM_KEYS = [
    "total_pss", "total_rss", "java_heap", "native_heap",
    "graphics", "code", "stack", "system", "private_other", "total_swap",
]

# 扩展指标字段（CPU/电池）
EXT_KEYS = ["cpu_percent", "battery_temp", "battery_level"]

# 全部采集字段（CSV/XLSX 导出用）
ALL_KEYS = MEM_KEYS + EXT_KEYS

# 解析结果里的数值字段（单位 KB）
_APP_SUMMARY_PATTERNS = {
    "java_heap":     r"Java Heap:\s+(\d+)",
    "native_heap":   r"Native Heap:\s+(\d+)",
    "code":          r"Code:\s+(\d+)",
    "stack":         r"Stack:\s+(\d+)",
    "graphics":      r"Graphics:\s+(\d+)",
    "private_other": r"Private Other:\s+(\d+)",
    "system":        r"System:\s+(\d+)",
    "total_pss":     r"TOTAL PSS:\s+(\d+)",
    "total_rss":     r"TOTAL RSS:\s+(\d+)",
    "total_swap":    r"TOTAL SWAP PSS:\s+(\d+)",
}

# 预编译正则，避免每次采样重复编译/查缓存
_COMPILED_PATTERNS = {key: re.compile(pat) for key, pat in _APP_SUMMARY_PATTERNS.items()}
_TOTAL_ROW_RE = re.compile(r"^\s*TOTAL\s+(\d+)", re.MULTILINE)


_PACKAGE_RE = re.compile(r"android|[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+")


class AppNotRunningError(RuntimeError):
    """设备明确报告本帧找不到目标进程；不表示设备断连。"""


def validate_package(package: str) -> str:
    """检查输入是否为 Android 包名；只放行原字符串，不进行 shell 转义或修剪。"""
    if not isinstance(package, str) or not _PACKAGE_RE.fullmatch(package):
        raise ValueError("无效的 Android 包名（示例：com.example.app 或 android）")
    return package


def validate_interval(interval) -> float:
    """返回可安全传给设备端 sleep 的有限正数。"""
    try:
        seconds = float(interval)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("采样间隔必须为有限正数（秒）") from None
    if isinstance(interval, bool) or not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("采样间隔必须为有限正数（秒）")
    return seconds


def parse_meminfo(output) -> dict[str, int]:
    """解析 `dumpsys meminfo <package>` 的文本输出，返回 dict（单位 KB）。

    字段缺失时置 0，不会抛异常。
    """
    data = {key: 0 for key in _APP_SUMMARY_PATTERNS}

    # 所有数值字段集中在 App Summary 段，只在该段内匹配，
    # 正则扫描量从全文几百行降到约 15 行
    idx = output.find("App Summary")
    scope = output[idx:] if idx >= 0 else output

    for key, regex in _COMPILED_PATTERNS.items():
        match = regex.search(scope)
        if match:
            data[key] = int(match.group(1))

    # 兼容旧版本：App Summary 里没有 "TOTAL PSS:" 时，回退到明细表 TOTAL 行的 Pss 列
    if not data["total_pss"]:
        match = _TOTAL_ROW_RE.search(output)
        if match:
            data["total_pss"] = int(match.group(1))

    return data


class MemMonitor:
    """通过 adb 采集指定包名的内存数据。"""

    def __init__(self, package, serial=None):
        self.package = validate_package(package)
        self.serial = serial          # None 表示使用默认设备（单设备场景）
        self.interval = 1.0           # 采样间隔（秒），运行期可改
        self.running = False
        self.restart_flag = False     # 运行期修改间隔后，通知采集线程重启采样流
        self._proc = None             # 长驻采样进程

        # CPU 增量计算状态
        self._last_cpu: tuple[dict[tuple[int, int], int], float] | None = None
        self._last_bat = (0.0, 0)     # (温度℃, 电量%)

    # ---------------- 静态工具方法 ----------------
    @staticmethod
    def list_devices():
        """返回可用设备列表 [(serial, state), ...]。"""
        out = subprocess.check_output(["adb", "devices"], timeout=10, creationflags=_NO_WINDOW).decode("utf-8", "ignore")
        devices = []
        for line in out.strip().splitlines()[1:]:
            line = line.strip()
            if not line:
                continue
            parts = line.split()
            if len(parts) >= 2:
                devices.append((parts[0], parts[1]))
        return devices

    @staticmethod
    def restart_adb(force=False):
        """重启 adb server。

        force=False（默认，温和）：`adb kill-server` + `adb start-server`。
            只影响 5037 端口上的 server，其他使用 adb 的程序会自动重连，
            适合程序内部自动重试。
        force=True（彻底）：先强杀本机全部 adb 进程再启动。用于清理设备掉线
            瞬间残留的卡死 adb 客户端——这类进程不受 kill-server 管理。
            会连带终止其他程序（如 Android Studio）正在使用的 adb，
            因此只在用户明确确认后调用。
        """
        if force:
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/F", "/IM", "adb.exe"],
                               timeout=15, creationflags=_NO_WINDOW,
                               capture_output=True)
            else:
                subprocess.run(["pkill", "-x", "adb"], timeout=15,
                               creationflags=_NO_WINDOW, capture_output=True)
        else:
            subprocess.run(["adb", "kill-server"], timeout=15,
                           creationflags=_NO_WINDOW, capture_output=True)
        time.sleep(1)
        subprocess.run(["adb", "start-server"], timeout=30,
                       creationflags=_NO_WINDOW, capture_output=True)

    @staticmethod
    def connect_wireless(addr):
        """无线连接设备（adb connect ip:port），需手机端已开启无线调试并完成配对。

        返回 (success, message)：message 为 adb 的原始输出，
        如 "connected to 192.168.1.5:5555" 或 "cannot connect to ..."。
        """
        r = subprocess.run(
            ["adb", "connect", addr], timeout=15,
            creationflags=_NO_WINDOW, capture_output=True,
        )
        msg = (r.stdout or b"").decode("utf-8", "ignore").strip()
        if not msg:
            msg = (r.stderr or b"").decode("utf-8", "ignore").strip()
        low = msg.lower()
        success = r.returncode == 0 and "connected" in low and "cannot" not in low
        return success, msg or ("adb connect 退出码 %d" % r.returncode)

    @staticmethod
    def list_packages(serial=None, third_party_only=True):
        """列出设备上的应用包名，按字母排序。"""
        cmd = ["adb"]
        if serial:
            cmd += ["-s", serial]
        cmd += ["shell", "pm", "list", "packages"]
        if third_party_only:
            cmd.append("-3")
        out = subprocess.check_output(cmd, timeout=20, creationflags=_NO_WINDOW).decode("utf-8", "ignore")
        packages = [line.strip()[len("package:"):]
                    for line in out.splitlines()
                    if line.strip().startswith("package:")]
        return sorted(packages)

    # ---------------- 实例方法 ----------------
    def _adb_cmd(self, *args):
        cmd = ["adb"]
        if self.serial:
            cmd += ["-s", self.serial]
        cmd += list(args)
        return cmd

    # ---------------- 长驻采样流（复用单个 adb 进程） ----------------
    @property
    def is_streaming(self):
        return self._proc is not None and self._proc.poll() is None

    def start_stream(self):
        """启动设备端循环采样：整个监控会话只占用一个 adb 进程。

        设备端每帧循环执行：dumpsys meminfo -> /proc/<pid>/stat + uptime -> 电池，
        各段以 __CPU_END__ / __BAT_END__ / __FRAME_END__ 标记行分隔，
        PC 端通过 read_sample 流式读取，避免每次采样都新建进程。
        """
        self.reset_deltas()
        package = validate_package(self.package)
        interval = validate_interval(self.interval)
        self.stop_stream()
        # pidof 的精确查找会漏掉 : 子进程。仅在启动时探测 ps 格式；旧版 toolbox
        # 的默认 ps 输出为 USER PID ... NAME。不为设备上每个进程再创建 cat/tr 进程。
        script = f'pkg="{package}"; interval={interval};\n' + r'''
modern=0
if ps -A -o PID,NAME 2>/dev/null | { read -r a b && [ "$a $b" = "PID NAME" ]; }; then
    list_procs() { ps -A -o PID,NAME; }
    modern=1
else
    list_procs() { ps; }
fi
while true; do
    dumpsys meminfo "$pkg"
    echo __DUMP_END__
    list_procs | while read -r first second rest; do
        if [ "$modern" = 1 ]; then pid=$first; name=$second
        else pid=$second; name=${rest##*[[:space:]]}; fi
        case "$pid" in ''|*[!0-9]*) continue;; esac
        case "$name" in "$pkg"|"$pkg":*)
            if IFS= read -r stat 2>/dev/null <"/proc/$pid/stat"; then
                printf '%s __STAT_END__\n' "$stat"
            fi;;
        esac
    done
    uptime=''; IFS= read -r uptime </proc/uptime
    printf '%s __CPU_END__\n' "$uptime"
    dumpsys battery 2>/dev/null | grep -E 'temperature|level' | tr '\n' ' '
    echo __BAT_END__; echo __FRAME_END__
    sleep "$interval"
done'''
        self._proc = subprocess.Popen(
            self._adb_cmd("shell", script),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            creationflags=_NO_WINDOW,
        )

    def read_sample(self):
        """读取一帧；目标进程缺席与数据格式/连接故障分别报告，均不跨故障计算 CPU。"""
        try:
            return self._read_frame()
        except (RuntimeError, OSError, ValueError):
            self.reset_deltas()
            raise

    def _read_frame(self):
        if not self.is_streaming:
            raise RuntimeError("采样进程未运行，设备可能已断开")

        proc = self._proc
        assert proc is not None and proc.stdout is not None  # is_streaming 已保证
        stdout = proc.stdout

        mem_lines = []
        stat_lines = []
        uptime_line = ""
        bat_line = ""

        while True:
            raw = stdout.readline()
            if not raw:  # 进程退出（EOF）
                raise RuntimeError("设备连接中断，采样流已结束")
            line = raw.decode("utf-8", "ignore").rstrip("\r\n")
            stripped = line.rstrip()
            if stripped.endswith("__STAT_END__"):
                stat_lines.append(stripped[: -len("__STAT_END__")])
            elif stripped.endswith("__CPU_END__"):
                uptime_line = stripped[: -len("__CPU_END__")]
            elif stripped.endswith("__BAT_END__"):
                bat_line = stripped[: -len("__BAT_END__")]
            elif stripped == "__DUMP_END__":
                continue
            elif stripped == "__FRAME_END__":
                break
            else:
                mem_lines.append(line)

        # 统一为浮点容器：内存字段来自解析（int），CPU/电池为 float
        data: dict[str, float] = {
            k: float(v) for k, v in parse_meminfo("\n".join(mem_lines)).items()}
        if data["total_pss"] == 0:
            if any(line.strip() == f"No process found for: {self.package}"
                   for line in mem_lines):
                raise AppNotRunningError(f"目标应用未运行：{self.package}")
            raise RuntimeError(f"未获取到有效内存数据（dumpsys meminfo）：{self.package}")

        data.update(self._parse_cpu(stat_lines, uptime_line))
        data.update(self._parse_bat(bat_line))
        return data

    def reset_deltas(self):
        """重启采样流后清空增量计算基线。"""
        self._last_cpu = None

    _CLK_TCK = 100.0  # Android 内核时钟频率（HZ）

    def _parse_cpu(self, stat_lines, uptime_line):
        """只对连续两帧中身份相同（PID、starttime）的进程分别取增量，再求和。"""
        try:
            uptime = float(uptime_line.split()[0])
        except (ValueError, IndexError):
            uptime = -1.0
        if not math.isfinite(uptime) or uptime < 0:
            self.reset_deltas()
            return {"cpu_percent": math.nan}

        ticks = {}
        for line in stat_lines:
            # /proc/<pid>/stat 字段 2 由括号包裹，comm 本身也可有空格或右括号。
            pid_text, opening, rest = line.partition("(")
            _, closing, fields = rest.rpartition(")")
            if not (opening and closing):
                continue
            tail = fields.split()  # 从字段 3 (state) 开始
            try:
                pid = int(pid_text)
                utime, stime, starttime = int(tail[11]), int(tail[12]), int(tail[19])
            except (ValueError, IndexError):
                continue
            if pid > 0 and min(utime, stime, starttime) >= 0:
                ticks[(pid, starttime)] = utime + stime
        if not ticks:
            self.reset_deltas()
            return {"cpu_percent": math.nan}

        percent = math.nan
        if self._last_cpu is not None:
            previous, last_uptime = self._last_cpu
            elapsed = uptime - last_uptime
            if elapsed > 0:
                # 新增、重用或计数回退的进程没有可比较的增量；零增量本身有效。
                deltas = [value - previous[key] for key, value in ticks.items()
                          if key in previous and value >= previous[key]]
                if deltas:
                    percent = (sum(deltas) / self._CLK_TCK) / elapsed * 100.0
        self._last_cpu = (ticks, uptime)
        return {"cpu_percent": round(percent, 1)}

    def _parse_bat(self, payload):
        """解析电池温度与电量（字段缺失时沿用上次值）。"""
        mt = re.search(r"temperature:\s*(\d+)", payload)
        ml = re.search(r"\blevel:\s*(\d+)", payload)
        if mt:
            self._last_bat = (int(mt.group(1)) / 10.0, self._last_bat[1])
        if ml:
            self._last_bat = (self._last_bat[0], int(ml.group(1)))
        return {"battery_temp": self._last_bat[0], "battery_level": self._last_bat[1]}

    def stop_stream(self):
        """终止采样进程（设备端 shell 会随连接断开而退出）。"""
        if self._proc is None:
            return
        try:
            self._proc.terminate()
            self._proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
            try:
                self._proc.kill()
            except Exception:  # noqa: BLE001
                pass
        self._proc = None
