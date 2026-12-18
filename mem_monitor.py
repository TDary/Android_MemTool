"""基于 adb 的 Android 应用性能数据采集与解析模块（无 GUI 依赖，可单独测试）。

职责：
1. 列出已连接设备、列出应用包名、无线连接设备
2. 流式采集指定包名的内存（dumpsys meminfo）、CPU（/proc/<pid>/stat）、电池数据

内存指标取自 `dumpsys meminfo <package>` 的 App Summary 区块，主要字段（单位 KB）：
    total_pss / total_rss / total_swap
    java_heap / native_heap / code / stack / graphics / private_other / system

CPU 指标（单核 = 100%，多线程可超过 100%）：
    cpu_percent  未规范化 CPU 利用率 = 进程（含同名子进程、全部线程）的 CPU 时间增量 / 采样间隔，
                 与 top、dumpsys cpuinfo、Android Studio 的口径一致
    cpu_norm     规范化 CPU 利用率 = cpu_percent ×（各核当前频率之和 / 各核最高频率之和），
                 与 PerfDog 的 CPU Usage (Normalized) 同口径；采样间隔内分片读取频率并按 CPU 时间加权。
                 设备不开放频率节点时为 NaN（未测得）
"""

import math
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

# Windows 下隐藏 subprocess 弹出的控制台窗口（每秒采样的黑框就是它）
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

# 发布包随 MemTool.exe 一起提供的 adb 文件（取自 Android SDK Platform-Tools for Windows）
ADB_FILES = ("adb.exe", "AdbWinApi.dll", "AdbWinUsbApi.dll")


class AdbNotFoundError(RuntimeError):
    """电脑上找不到可用的 adb；提示里说明怎样补上。"""


def _adb_missing_hint(detail=""):
    if sys.platform == "win32":
        tail = ("请把发布包里的 adb.exe、AdbWinApi.dll、AdbWinUsbApi.dll 放到本程序的同一目录，"
                "或安装 Android SDK Platform-Tools 并加入 PATH。")
    else:
        tail = "请安装 Android 平台工具（adb）并加入 PATH。"
    return detail + tail


def find_adb():
    """返回可用的 adb 可执行文件路径；找不到时抛出 AdbNotFoundError。

    先用 PATH 里的 adb：与这台电脑上其他工具（如 Android Studio）共用同一个版本，
    避免不同版本的 adb 客户端反复重启 adb server。
    其次查找程序所在目录和工程目录：发布包把 adb 放在 MemTool.exe 旁边，
    没有安装 adb 的电脑解压后即可使用。
    """
    found = shutil.which("adb")
    if found:
        return found
    # Windows 的 adb 还依赖同目录下的两个 DLL；其他平台只需 adb 本身
    required = ADB_FILES if sys.platform == "win32" else ("adb",)
    for folder in (Path(sys.executable).resolve().parent, Path(__file__).resolve().parent):
        if not (folder / required[0]).is_file():
            continue
        missing = [name for name in required[1:] if not (folder / name).is_file()]
        if missing:
            raise AdbNotFoundError(_adb_missing_hint(
                "目录 %s 下的 adb 缺少 %s，无法运行。\n" % (folder, "、".join(missing))))
        return str(folder / required[0])
    raise AdbNotFoundError(_adb_missing_hint())


def adb_version():
    """运行 `adb version`，返回 (是否可用, 输出文本)；用于自检发布包里的 adb 能否运行。"""
    result = subprocess.run([find_adb(), "version"], capture_output=True, text=True, timeout=20,
                            encoding="utf-8", errors="replace", creationflags=_NO_WINDOW)
    output = (result.stdout or result.stderr).strip()
    return result.returncode == 0 and "Android Debug Bridge" in output, output


# 内存指标字段（单位 KB）
MEM_KEYS = [
    "total_pss", "total_rss", "java_heap", "native_heap",
    "graphics", "code", "stack", "system", "private_other", "total_swap",
]

# 扩展指标字段（CPU/电池）
EXT_KEYS = ["cpu_percent", "cpu_norm", "battery_temp", "battery_level"]

# 全部采集字段（CSV/XLSX 导出用）
ALL_KEYS = MEM_KEYS + EXT_KEYS

# 缺失即代表「未测得」的指标：不能像内存字段那样补成 0
CPU_KEYS = frozenset({"cpu_percent", "cpu_norm"})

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
        out = subprocess.check_output([find_adb(), "devices"], timeout=10, creationflags=_NO_WINDOW).decode("utf-8", "ignore")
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
            adb = find_adb()
            subprocess.run([adb, "kill-server"], timeout=15,
                           creationflags=_NO_WINDOW, capture_output=True)
        time.sleep(1)
        subprocess.run([find_adb(), "start-server"], timeout=30,
                       creationflags=_NO_WINDOW, capture_output=True)

    @staticmethod
    def connect_wireless(addr):
        """无线连接设备（adb connect ip:port），需手机端已开启无线调试并完成配对。

        返回 (success, message)：message 为 adb 的原始输出，
        如 "connected to 192.168.1.5:5555" 或 "cannot connect to ..."。
        """
        r = subprocess.run(
            [find_adb(), "connect", addr], timeout=15,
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
        cmd = [find_adb()]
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
        cmd = [find_adb()]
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

        设备端每帧循环执行：[按截止时间切片读取 CPU 与各核频率] -> dumpsys meminfo
        -> /proc/<pid>/stat + uptime + 频率 -> 电池。每段 CPU 样本以 __CPU_END__ 结束，
        其后的 __FREQ_END__ 行是各核频率快照；帧以 __BAT_END__ / __FRAME_END__ 结束。
        PC 端通过 read_sample 流式读取，避免每次采样都新建进程。
        """
        self.reset_deltas()
        package = validate_package(self.package)
        interval = validate_interval(self.interval)
        self.stop_stream()
        # 采样间隔以整百分秒交给设备端：按截止时间切片，分片自身的开销不会拉长帧时长。
        # 每片约 0.25 秒；间隔较长时放宽片长，保证每帧至多 12 片。
        total = max(1, round(interval * 100))
        step = max(25, -(-total // 12))
        # pidof 的精确查找会漏掉 : 子进程。仅在每帧探测一次 ps 格式；旧版 toolbox
        # 的默认 ps 输出为 USER PID ... NAME。不为设备上每个进程再创建 cat/tr 进程。
        script = f'pkg="{package}"; total={total}; step={step};\n' + r'''
modern=0
if ps -A -o PID,NAME 2>/dev/null | { read -r a b && [ "$a $b" = "PID NAME" ]; }; then
    list_procs() { ps -A -o PID,NAME; }
    modern=1
else
    list_procs() { ps; }
fi
# 每段样本有多行输出：优先用 shell 内建的 print，不为每一行派生 printf 进程
if type print >/dev/null 2>&1; then
    emit() { print -r -- "$1"; }
else
    emit() { printf '%s\n' "$1"; }
fi
# 与目标包名同名的全部进程（主进程与 : 子进程），每帧刷新一次
match_pids() {
    list_procs | while read -r first second rest; do
        if [ "$modern" = 1 ]; then pid=$first; name=$second
        else pid=$second; name=${rest##*[[:space:]]}; fi
        case "$pid" in ''|*[!0-9]*) continue;; esac
        case "$name" in "$pkg"|"$pkg":*) echo "$pid";; esac
    done
}
# /proc/uptime 第一个字段换算为整百分秒；去掉前导零，避免 08、09 被当成八进制数
read_clock() {
    IFS= read -r up </proc/uptime
    up=${up%% *}
    case "$up" in [0-9]*.[0-9][0-9]) ;; *) up=0.00;; esac
    frac=${up#*.}; frac=${frac#0}
    clock=$(( ${up%.*} * 100 + frac ))
}
# 各核当前频率之和与最高频率之和。离线核心按 0 计；一个核心都读不到、或读到的
# 当前频率全为 0（个别内核在空闲时如此上报）时不输出，PC 端据此把规范化 CPU
# 记为未测得，而不是 0
emit_freq() {
    cur=0; top=0; seen=0
    for dir in /sys/devices/system/cpu/cpu[0-9]*; do
        IFS= read -r f <"$dir/cpufreq/scaling_cur_freq" 2>/dev/null || f=
        IFS= read -r m <"$dir/cpufreq/cpuinfo_max_freq" 2>/dev/null || m=
        case "$f" in ''|*[!0-9]*) continue;; esac
        case "$m" in ''|*[!0-9]*) continue;; esac
        cur=$((cur + f)); top=$((top + m)); seen=$((seen + 1))
    done
    if [ "$seen" -gt 0 ] && [ "$cur" -gt 0 ] && [ "$top" -gt 0 ]; then
        emit "$cur $top __FREQ_END__"
    fi
}
# 一段 CPU 样本：各进程的 stat、设备开机时间、各核频率快照
sample_cpu() {
    for pid in $pids; do
        if IFS= read -r stat <"/proc/$pid/stat" 2>/dev/null; then emit "$stat __STAT_END__"; fi
    done
    IFS= read -r up </proc/uptime
    emit "$up __CPU_END__"
    emit_freq
}
pids=
first=1
while true; do
    # 第一帧立即采样；此后在两帧之间切片读取 CPU 与频率，直到到达本帧的截止时间
    if [ "$first" = 1 ]; then first=0
    else
        read_clock; end=$((clock + total))
        while read_clock && [ $((end - clock)) -gt 0 ]; do
            left=$((end - clock))
            [ "$left" -gt "$step" ] && left=$step
            whole=$((left / 100)); frac=$((left % 100))
            [ "$frac" -lt 10 ] && frac="0$frac"
            sleep "$whole.$frac"
            sample_cpu
        done
    fi
    dumpsys meminfo "$pkg"
    echo __DUMP_END__
    pids=$(match_pids)
    sample_cpu
    dumpsys battery 2>/dev/null | grep -E 'temperature|level' | tr '\n' ' '
    echo __BAT_END__; echo __FRAME_END__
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
        # 一帧内的各段 CPU 样本，按时间先后：(stat 行, uptime 行, 频率快照行)
        stat_lines: list[str] = []
        segments: list[tuple[list[str], str, str]] = []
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
                segments.append((stat_lines, stripped[: -len("__CPU_END__")], ""))
                stat_lines = []
            elif stripped.endswith("__FREQ_END__"):
                # 频率快照紧跟所属样本的 __CPU_END__ 行
                if segments:
                    segments[-1] = (*segments[-1][:2], stripped[: -len("__FREQ_END__")])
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

        data.update(self._parse_cpu_segments(segments))
        data.update(self._parse_bat(bat_line))
        return data

    def reset_deltas(self):
        """重启采样流后清空增量计算基线。"""
        self._last_cpu = None

    _CLK_TCK = 100.0  # Android 内核时钟频率（HZ）

    def _parse_cpu_segments(self, segments):
        """逐段推进基线，返回整帧的 cpu_percent 与 cpu_norm。

        segments 是本帧按时间先后排列的样本，每项为 (stat 行, uptime 行, 频率快照行)：
        - cpu_percent：帧首基线（上一帧最后一段）到本帧最后一段有效样本之间的平均值，
          与每帧只取一次样本时的口径一致；
        - cpu_norm：各段的 CPU 时间分别乘以该段结束时各核「当前频率之和 / 最高频率之和」，
          再按 CPU 时间加权；整帧没有 CPU 时间时取各段频率比的算术平均。
        任一项没有可靠依据即为 NaN（未测得），不会补成 0。
        """
        percent = math.nan
        weighted = weight = ratio_sum = 0.0
        ratios = 0
        base = last = None
        opening = True  # 本帧首段样本自带的基线决定整帧 CPU% 的起点
        for stat_lines, uptime_line, freq_line in segments:
            sample = self._read_cpu_sample(stat_lines, uptime_line)
            if sample is None:
                base = last = None  # 基线已清除：本帧不再有完整的起点和终点
                continue
            previous, ticks, uptime = sample
            used = None if previous is None else self._cpu_seconds(previous, ticks, uptime)
            if used is not None:
                ratio = self._freq_ratio(freq_line)
                if ratio is not None:
                    weighted += used * ratio
                    weight += used
                    ratio_sum += ratio
                    ratios += 1
                if opening:
                    base = previous
                last = (ticks, uptime)
            opening = False
        norm = math.nan
        if base is not None and last is not None:
            seconds = self._cpu_seconds(base, *last)
            elapsed = last[1] - base[1]
            if seconds is not None and elapsed > 0:
                percent = seconds / elapsed * 100.0
                if weight > 0.0:
                    norm = percent * weighted / weight
                elif ratios:
                    norm = percent * ratio_sum / ratios
        return {"cpu_percent": round(percent, 1), "cpu_norm": round(norm, 1)}

    def _parse_cpu(self, stat_lines, uptime_line, freq_line=""):
        """单段样本：以上一段为基线，返回该段窗口内的 CPU% 与规范化 CPU%。"""
        return self._parse_cpu_segments([(stat_lines, uptime_line, freq_line)])

    def _read_cpu_sample(self, stat_lines, uptime_line):
        """解析一段样本并把它设为新的段间基线。

        返回 (上一段样本或 None, ticks, uptime)；时间或进程数据无效时
        清除全部基线并返回 None。
        """
        try:
            uptime = float(uptime_line.split()[0])
        except (ValueError, IndexError):
            uptime = -1.0
        if not math.isfinite(uptime) or uptime < 0:
            self.reset_deltas()
            return None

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
            return None
        previous, self._last_cpu = self._last_cpu, (ticks, uptime)
        return previous, ticks, uptime

    def _cpu_seconds(self, previous, ticks, uptime):
        """两次样本之间可比较进程的 CPU 时间增量（秒）。

        新增、重用或计数回退的进程没有可比较的增量，不计入；零增量本身有效。
        时间没有前进或没有任何可比较进程时返回 None。
        """
        elapsed = uptime - previous[1]
        if elapsed <= 0:
            return None
        # 新增、重用或计数回退的进程没有可比较的增量；零增量本身有效。
        deltas = [value - previous[0][key] for key, value in ticks.items()
                  if key in previous[0] and value >= previous[0][key]]
        return sum(deltas) / self._CLK_TCK if deltas else None

    @staticmethod
    def _freq_ratio(freq_line):
        """频率快照行「当前频率之和 最高频率之和」-> 比值，上限为 1；无法识别时返回 None。"""
        fields = freq_line.split()
        try:
            current, maximum = int(fields[0]), int(fields[1])
        except (ValueError, IndexError):
            return None
        if maximum <= 0 or current <= 0:  # 当前频率为 0 表示内核没有上报有效值
            return None
        return min(current / maximum, 1.0)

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
