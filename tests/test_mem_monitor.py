"""mem_monitor 解析逻辑单元测试。"""

import csv
import io
import math
import shutil
import sys
from unittest.mock import Mock

import pytest

import mem_monitor
import memtool_cli
from mem_monitor import AppNotRunningError, MemMonitor, parse_meminfo, validate_package

SAMPLE_OUTPUT = """
Applications Memory Usage (in Kilobytes):

** MEMINFO in pid 12345 [com.example.app] **
                   Pss  Private  Private  SwapPss
                 Total    Dirty    Clean    Dirty
  Native Heap    12345    12345        0        0
  Dalvik Heap     6789     6789        0        0
        TOTAL    34567    34567     9876        0

 App Summary
                       Pss(KB)
           Java Heap:     6789
         Native Heap:    12345
                Code:     9876
               Stack:      567
            Graphics:      890
       Private Other:     1234
              System:     3456
               TOTAL PSS:    34567
               TOTAL RSS:    45678
         TOTAL SWAP PSS:       10
"""


def make_stat(pid=1, comm="(com.test)", utime=500, stime=300, starttime=123):
    """按 Linux 字段编号构造：utime=14、stime=15、starttime=22。"""
    return " ".join([str(pid), comm, "S"] + ["0"] * 10 + [str(utime), str(stime)]
                    + ["0"] * 6 + [str(starttime), "0"])


class TestParseMeminfo:
    def test_standard_fields(self):
        d = parse_meminfo(SAMPLE_OUTPUT)
        assert d["java_heap"] == 6789
        assert d["native_heap"] == 12345
        assert d["code"] == 9876
        assert d["stack"] == 567
        assert d["graphics"] == 890
        assert d["private_other"] == 1234
        assert d["system"] == 3456
        assert d["total_pss"] == 34567
        assert d["total_rss"] == 45678
        assert d["total_swap"] == 10

    def test_legacy_fallback_total_row(self):
        """旧版本无 App Summary 时回退到明细 TOTAL 行。"""
        legacy = "  Native Heap 100 100 0 0\n        TOTAL    22222    0 0 0\n"
        d = parse_meminfo(legacy)
        assert d["total_pss"] == 22222
        assert d["java_heap"] == 0

    def test_garbage_all_zero(self):
        d = parse_meminfo("can't find service: meminfo")
        assert all(v == 0 for v in d.values())

    def test_returns_all_keys(self):
        d = parse_meminfo(SAMPLE_OUTPUT)
        assert set(d) >= {"total_pss", "total_rss", "java_heap", "native_heap"}


class TestParseCpu:
    def test_baseline_missing_then_idle_is_true_zero(self):
        m = MemMonitor("com.test")
        r = m._parse_cpu([make_stat()], "100.00 50.00")
        assert math.isnan(r["cpu_percent"])
        assert m._parse_cpu([make_stat()], "101.00 51.00")["cpu_percent"] == 0.0

    def test_incremental_percent(self):
        """ticks +500、uptime +10s、HZ=100 -> (500/100)/10*100 = 50%。"""
        m = MemMonitor("com.test")
        m._parse_cpu([make_stat(utime=500, stime=300)], "100.00 50.00")
        r = m._parse_cpu([make_stat(utime=1000, stime=300)], "110.00 50.00")
        assert r["cpu_percent"] == 50.0

    def test_multiprocess_sum(self):
        """多个进程的 CPU 应求和（进程树口径）。"""
        m = MemMonitor("com.test")
        m._parse_cpu([make_stat(pid=1), make_stat(pid=2)], "100.00 50.00")
        r = m._parse_cpu(
            [make_stat(pid=1, utime=1000), make_stat(pid=2, utime=1000)],
            "110.00 50.00")
        # 两个进程各 +500 ticks -> 合计 +1000 ticks / 100 / 10s * 100 = 100%
        assert r["cpu_percent"] == 100.0

    def test_invalid_stat_line_skipped(self):
        """单个进程 stat 异常不影响其余进程。"""
        m = MemMonitor("com.test")
        m._parse_cpu([make_stat()], "100.00 50.00")
        r = m._parse_cpu(
            ["garbage line with spaces only", make_stat(utime=1000)],
            "110.00 50.00")
        # 好数据 +500 ticks -> 50%
        assert r["cpu_percent"] == 50.0

    def test_spaces_and_parentheses_in_comm(self):
        m = MemMonitor("com.test")
        m._parse_cpu([make_stat(comm="(first ) name)", stime=100)], "100.0 20.0")
        result = m._parse_cpu([make_stat(comm="(another (name))", stime=450)], "102.0 21.0")
        assert result["cpu_percent"] == 175.0

    def test_process_exit_birth_and_pid_reuse_do_not_distort_survivor(self):
        m = MemMonitor("com.test")
        m._parse_cpu([make_stat(1), make_stat(2, utime=8000), make_stat(3)], "100 1")
        new = [make_stat(1, utime=620), make_stat(3, utime=3000, starttime=999),
               make_stat(4, utime=12000)]
        assert m._parse_cpu(new, "102 1")["cpu_percent"] == 60.0
        later = [make_stat(3, utime=3200, starttime=999), make_stat(4, utime=12100)]
        assert m._parse_cpu(later, "104 1")["cpu_percent"] == 150.0

    @pytest.mark.parametrize("stats, uptime", [([], "101 5"), ([make_stat()], "nan 5"),
                                               ([make_stat()], "inf 5"), (["bad"], "101 5")])
    def test_invalid_cpu_sample_clears_baseline(self, stats, uptime):
        m = MemMonitor("com.test")
        m._parse_cpu([make_stat()], "100 5")
        assert math.isnan(m._parse_cpu(stats, uptime)["cpu_percent"])
        assert math.isnan(m._parse_cpu([make_stat(utime=1000)], "102 5")["cpu_percent"])

    @pytest.mark.parametrize("stat, uptime", [
        (make_stat(pid=2), "101 5"), (make_stat(starttime=124), "101 5"),
        (make_stat(utime=490), "101 5"), (make_stat(), "100 5"), (make_stat(), "99 5"),
    ])
    def test_no_comparable_process_or_elapsed_time(self, stat, uptime):
        m = MemMonitor("com.test")
        m._parse_cpu([make_stat()], "100 5")
        assert math.isnan(m._parse_cpu([stat], uptime)["cpu_percent"])
        assert m._parse_cpu([stat], "102 5")["cpu_percent"] == 0.0

    def test_normalized_cpu_multiplies_by_frequency_ratio(self):
        """PerfDog 规范化口径：CPU% ×（各核当前频率之和 / 最高频率之和）。"""
        m = MemMonitor("com.test")
        m._parse_cpu([make_stat(utime=500)], "100.0 5", "30000000 30000000")
        r = m._parse_cpu([make_stat(utime=1000)], "110.0 5", "15000000 30000000")
        assert r == {"cpu_percent": 50.0, "cpu_norm": 25.0}

    @pytest.mark.parametrize("freq", ["30000000 30000000", "45000000 30000000"])
    def test_frequency_ratio_never_exceeds_one(self, freq):
        m = MemMonitor("com.test")
        m._parse_cpu([make_stat(utime=500)], "100 5")
        r = m._parse_cpu([make_stat(utime=1000)], "110 5", freq)
        assert r["cpu_norm"] == 50.0

    @pytest.mark.parametrize("freq", ["", "abc 30000000", "15000000 0", "-5 30000000", "15000000",
                                      "0 30000000"])
    def test_unreadable_frequency_leaves_normalized_unmeasured(self, freq):
        """读不到频率时规范化 CPU 是「未测得」，不能当成 0；CPU% 不受影响。"""
        m = MemMonitor("com.test")
        m._parse_cpu([make_stat(utime=500)], "100 5")
        r = m._parse_cpu([make_stat(utime=1000)], "110 5", freq)
        assert r["cpu_percent"] == 50.0 and math.isnan(r["cpu_norm"])

    def test_no_baseline_means_both_unmeasured(self):
        m = MemMonitor("com.test")
        r = m._parse_cpu([make_stat()], "100.0 5", "15000000 30000000")
        assert math.isnan(r["cpu_percent"]) and math.isnan(r["cpu_norm"])

    def test_zero_cpu_is_zero_regardless_of_frequency(self):
        m = MemMonitor("com.test")
        m._parse_cpu([make_stat()], "100 5", "15000000 30000000")
        assert m._parse_cpu([make_stat()], "102 5", "15000000 30000000")["cpu_norm"] == 0.0


def segment(utime, uptime, freq=None, starttime=123):
    """一段 CPU 样本：进程 stat、uptime、可选的各核频率快照。"""
    text = f"{make_stat(utime=utime, starttime=starttime)} __STAT_END__\n{uptime} 50 __CPU_END__\n"
    return text + (f"{freq} __FREQ_END__\n" if freq else "")


def absent(uptime):
    """目标进程不在时的一段样本：只有 uptime，没有 stat 行。"""
    return f"{uptime} 50 __CPU_END__\n"


def frame_with(slices, final, mem=SAMPLE_OUTPUT):
    """与设备端顺序一致的一帧：间隔内的分片 -> dumpsys -> 帧末样本 -> 电池。"""
    return ("".join(slices) + mem + "\n__DUMP_END__\n" + final
            + "temperature: 280 level: 90 __BAT_END__\n__FRAME_END__\n").encode()


def read_frames(m, *frames):
    feed(m, b"".join(frames))
    return [m.read_sample() for _ in frames]


def test_frame_normalization_weights_each_slice_by_its_cpu_time():
    """间隔内各分片分别乘以当时的频率比，再按 CPU 时间加权；CPU% 仍是整帧平均。"""
    m = MemMonitor("com.test")
    first, second = read_frames(
        m,
        frame_with([], segment(500, "100.00", "30000000 30000000")),
        frame_with([segment(530, "100.25", "6000000 30000000"),      # +30 ticks @ 0.2
                    segment(540, "100.50", "24000000 30000000")],    # +10 ticks @ 0.8
                   segment(580, "101.00", "15000000 30000000")))     # +40 ticks @ 0.5
    assert math.isnan(first["cpu_norm"])
    # 整帧 +80 ticks / 100 Hz / 1 s = 80%；(30×0.2 + 10×0.8 + 40×0.5) / 80 = 0.425
    assert second["cpu_percent"] == 80.0
    assert second["cpu_norm"] == 34.0


def test_slice_without_frequency_uses_the_remaining_slices():
    m = MemMonitor("com.test")
    read_frames(m, frame_with([], segment(500, "100.00")))
    second = read_frames(
        m, frame_with([segment(550, "100.50"), segment(550, "100.75", "30000000 30000000")],
                      segment(550, "101.00", "30000000 30000000")))[0]
    # 唯一有 CPU 时间的分片没有频率快照：退化为其余各段频率比的算术平均 1.0
    assert second["cpu_percent"] == 50.0 and second["cpu_norm"] == 50.0


def test_frame_starting_without_process_stays_unmeasured_until_next_frame():
    """应用在帧中途才出现：整帧没有完整的起止点，不能拿半帧的增量冒充整帧。"""
    m = MemMonitor("com.test")
    rows = read_frames(
        m,
        frame_with([], absent("100.00")),
        frame_with([absent("100.25"), segment(900, "100.50", "30000000 30000000")],
                   segment(950, "101.00", "30000000 30000000")),
        frame_with([], segment(1000, "102.00", "30000000 30000000")))
    assert math.isnan(rows[1]["cpu_percent"]) and math.isnan(rows[1]["cpu_norm"])
    assert rows[2]["cpu_percent"] == 50.0 and rows[2]["cpu_norm"] == 50.0


def test_invalid_slice_breaks_the_whole_frame():
    m = MemMonitor("com.test")
    rows = read_frames(
        m,
        frame_with([], segment(500, "100.00", "30000000 30000000")),
        frame_with([segment(800, "100.25", "30000000 30000000"),
                    "100.50 50 __CPU_END__\n30000000 30000000 __FREQ_END__\n"],
                   segment(900, "101.00", "30000000 30000000")))
    assert math.isnan(rows[-1]["cpu_percent"]) and math.isnan(rows[-1]["cpu_norm"])
    # 基线从坏样本之后重新建立，下一帧恢复正常
    following = read_frames(m, frame_with([], segment(1000, "102.00", "30000000 30000000")))[0]
    assert following["cpu_percent"] == 100.0 and following["cpu_norm"] == 100.0


def test_process_restart_inside_frame_is_not_compared_across_processes():
    m = MemMonitor("com.test")
    rows = read_frames(
        m,
        frame_with([], segment(500, "100.00", "30000000 30000000")),
        frame_with([segment(700, "100.25", "30000000 30000000", starttime=999)],
                   segment(800, "101.00", "30000000 30000000", starttime=999)),
        frame_with([], segment(850, "102.00", "30000000 30000000", starttime=999)))
    assert math.isnan(rows[1]["cpu_percent"]) and math.isnan(rows[1]["cpu_norm"])
    assert rows[2]["cpu_percent"] == 50.0 and rows[2]["cpu_norm"] == 50.0


@pytest.mark.parametrize("interval, header", [
    (1.0, 'pkg="com.test"; total=100; step=25;'), (0.5, 'pkg="com.test"; total=50; step=25;'),
    (3.0, 'pkg="com.test"; total=300; step=25;'), (6.0, 'pkg="com.test"; total=600; step=50;'),
    (0.01, 'pkg="com.test"; total=1; step=25;'),
])
def test_stream_script_slices_interval_and_reads_frequencies(monkeypatch, interval, header):
    """间隔以整百分秒按截止时间切片；频率来自各核 cpufreq 节点，随每段样本输出。"""
    popen = Mock(return_value=Mock(poll=lambda: None))
    monkeypatch.setattr("mem_monitor.subprocess.Popen", popen)
    monkeypatch.setattr(mem_monitor, "find_adb", lambda: "adb")  # 用例不依赖本机是否安装了 adb
    m = MemMonitor("com.test")
    m.interval = interval
    m.start_stream()
    script = popen.call_args.args[0][-1]
    assert script.splitlines()[0] == header
    for expected in ("__FREQ_END__", "scaling_cur_freq", "cpuinfo_max_freq",
                     'print -r -- "$1"', 'sleep "$whole.$frac"'):
        assert expected in script
    assert "sleep \"$interval\"" not in script


@pytest.mark.skipif(sys.platform != "win32", reason="发布包只在 Windows 上随程序附带 adb")
class TestFindAdb:
    """查找顺序：PATH 优先，其次程序所在目录，再次工程目录；都没有时说明怎样补上。"""

    @staticmethod
    def no_adb_on_path(monkeypatch):
        monkeypatch.setattr(shutil, "which", lambda name: None)

    @staticmethod
    def put_adb(folder, names=mem_monitor.ADB_FILES):
        folder.mkdir(parents=True)
        for name in names:
            (folder / name).write_bytes(b"")

    @staticmethod
    def nowhere_else(monkeypatch, tmp_path):
        monkeypatch.setattr(sys, "executable", str(tmp_path / "python" / "python.exe"))
        monkeypatch.setattr(mem_monitor, "__file__", str(tmp_path / "src" / "mem_monitor.py"))

    def test_adb_on_path_wins_over_the_copy_beside_the_program(self, monkeypatch, tmp_path):
        self.put_adb(tmp_path / "app")
        monkeypatch.setattr(sys, "executable", str(tmp_path / "app" / "MemTool.exe"))
        monkeypatch.setattr(shutil, "which", lambda name: str(tmp_path / "sdk" / "adb.exe"))
        assert mem_monitor.find_adb() == str(tmp_path / "sdk" / "adb.exe")

    def test_falls_back_to_the_directory_of_the_program(self, monkeypatch, tmp_path):
        self.no_adb_on_path(monkeypatch)
        self.put_adb(tmp_path / "app")
        monkeypatch.setattr(sys, "executable", str(tmp_path / "app" / "MemTool.exe"))
        monkeypatch.setattr(mem_monitor, "__file__", str(tmp_path / "src" / "mem_monitor.py"))
        assert mem_monitor.find_adb() == str(tmp_path / "app" / "adb.exe")

    def test_falls_back_to_the_project_directory_when_run_from_source(self, monkeypatch, tmp_path):
        self.no_adb_on_path(monkeypatch)
        self.nowhere_else(monkeypatch, tmp_path)
        self.put_adb(tmp_path / "src")
        assert mem_monitor.find_adb() == str(tmp_path / "src" / "adb.exe")

    def test_copy_beside_the_program_needs_both_dlls(self, monkeypatch, tmp_path):
        self.no_adb_on_path(monkeypatch)
        self.put_adb(tmp_path / "app", ("adb.exe", "AdbWinApi.dll"))
        monkeypatch.setattr(sys, "executable", str(tmp_path / "app" / "MemTool.exe"))
        monkeypatch.setattr(mem_monitor, "__file__", str(tmp_path / "src" / "mem_monitor.py"))
        with pytest.raises(mem_monitor.AdbNotFoundError, match="AdbWinUsbApi.dll"):
            mem_monitor.find_adb()

    def test_missing_everywhere_explains_how_to_fix_it(self, monkeypatch, tmp_path):
        self.no_adb_on_path(monkeypatch)
        self.nowhere_else(monkeypatch, tmp_path)
        with pytest.raises(mem_monitor.AdbNotFoundError, match="同一目录"):
            mem_monitor.find_adb()


def test_adb_commands_use_the_resolved_executable(monkeypatch):
    resolved = str("C:/tools/platform-tools/adb.exe")
    monkeypatch.setattr(mem_monitor, "find_adb", lambda: resolved)
    check_output = Mock(return_value=b"List of devices attached\n")
    monkeypatch.setattr(mem_monitor.subprocess, "check_output", check_output)
    assert MemMonitor.list_devices() == []
    assert check_output.call_args.args[0][0] == resolved
    assert MemMonitor("com.test", "SERIAL")._adb_cmd("shell", "x") == [
        resolved, "-s", "SERIAL", "shell", "x"]


def test_missing_adb_is_reported_by_every_adb_command(monkeypatch):
    def missing():
        raise mem_monitor.AdbNotFoundError("未找到 adb.exe")

    monkeypatch.setattr(mem_monitor, "find_adb", missing)
    for call in (MemMonitor.list_devices, MemMonitor.restart_adb,
                 lambda: MemMonitor.connect_wireless("192.168.1.5:5555"),
                 lambda: MemMonitor.list_packages("SERIAL"),
                 lambda: MemMonitor("com.test", "SERIAL").start_stream()):
        with pytest.raises(mem_monitor.AdbNotFoundError, match="未找到 adb.exe"):
            call()


def test_adb_version_reports_whether_adb_runs(monkeypatch):
    resolved = str("C:/release/adb.exe")
    monkeypatch.setattr(mem_monitor, "find_adb", lambda: resolved)
    run = Mock(return_value=Mock(returncode=0, stdout="Android Debug Bridge version 1.0.41\n",
                                 stderr=""))
    monkeypatch.setattr(mem_monitor.subprocess, "run", run)
    ok, output = mem_monitor.adb_version()
    assert ok and "Android Debug Bridge" in output
    assert run.call_args.args[0][0] == resolved
    run.return_value = Mock(returncode=1, stdout="", stderr="error: unknown host device")
    assert mem_monitor.adb_version() == (False, "error: unknown host device")


def test_check_adb_writes_a_report_and_returns_an_exit_code(monkeypatch, tmp_path):
    import main as entry

    report = tmp_path / "check.txt"
    resolved = str("C:/release/adb.exe")
    monkeypatch.setattr(entry, "find_adb", lambda: resolved)
    monkeypatch.setattr(entry, "adb_version", lambda: (True, "Android Debug Bridge version 1.0.41"))
    assert entry.check_adb(str(report)) == 0
    text = report.read_text(encoding="utf-8")
    assert "通过" in text and resolved in text

    def missing():
        raise mem_monitor.AdbNotFoundError("未找到 adb.exe")

    monkeypatch.setattr(entry, "find_adb", missing)
    assert entry.check_adb(str(report)) == 1
    text = report.read_text(encoding="utf-8")
    assert "未通过" in text and "未找到 adb.exe" in text


class TestParseBat:
    def test_parse_and_persist(self):
        m = MemMonitor("com.test")
        r = m._parse_bat("temperature: 285 level: 89")
        assert r["battery_temp"] == 28.5
        assert r["battery_level"] == 89
        # 只有温度时电量沿用上次值
        r = m._parse_bat("temperature: 300")
        assert r["battery_temp"] == 30.0
        assert r["battery_level"] == 89


@pytest.mark.parametrize("name", ["android", "com.test", "Com.example_2.app42"])
def test_valid_package(name):
    assert validate_package(name) == name
    assert MemMonitor(name).package == name


@pytest.mark.parametrize("name", [None, "", "com..test", "com.test.", "com.2bad",
                                  "com.bad-name", "com.test:remote", "com.test; echo x",
                                  "com.a$(id)", "com.test\n", " com.test", "com.测试"])
def test_invalid_package(name):
    with pytest.raises(ValueError, match="包名"):
        validate_package(name)
    with pytest.raises(ValueError, match="包名"):
        MemMonitor(name)


@pytest.mark.parametrize("field, value", [("package", "com.app; id"), ("interval", 0),
                                         ("interval", -1), ("interval", "1; id"),
                                         ("interval", float("inf")), ("interval", float("nan"))])
def test_mutated_stream_arguments_never_launch_shell(monkeypatch, field, value):
    popen = Mock(side_effect=AssertionError("不应启动 adb"))
    monkeypatch.setattr("mem_monitor.subprocess.Popen", popen)
    m = MemMonitor("com.test")
    setattr(m, field, value)
    with pytest.raises(ValueError):
        m.start_stream()
    popen.assert_not_called()


def frame(mem, ticks=500, uptime=100):
    return (f"{mem}\n__DUMP_END__\n{make_stat(utime=ticks)} __STAT_END__\n"
            f"{uptime} 50 __CPU_END__\ntemperature: 280 level: 90 __BAT_END__\n"
            "__FRAME_END__\n").encode()


def feed(monitor, payload):
    proc = Mock(stdout=io.BytesIO(payload))
    proc.poll.return_value = None
    monitor._proc = proc


@pytest.mark.parametrize("bad, expected", [
    ("No process found for: com.test", AppNotRunningError),
    ("No process found for: com.test.extra", RuntimeError),
    ("Can't find service: meminfo", RuntimeError),
    ("permission denied", RuntimeError),
    ("unknown meminfo format", RuntimeError),
])
def test_failed_frame_classification_and_cpu_reset(bad, expected):
    m = MemMonitor("com.test")
    feed(m, frame(SAMPLE_OUTPUT) + frame(bad) + frame(SAMPLE_OUTPUT, 1000, 105))
    assert m.read_sample()["total_pss"] == 34567
    with pytest.raises(expected) as exc:
        m.read_sample()
    assert type(exc.value) is expected
    assert math.isnan(m.read_sample()["cpu_percent"])


def test_android_frame_with_proc_access_gap_then_idle():
    # 与设备流相同的 CRLF、完整 /proc/stat 字段、双列 App Summary 和多行电池输出。
    stat = ("28341 (ample.app:sync) S 612 612 0 0 -1 4194560 1336 0 2 0 730 244 "
            "0 0 20 0 34 0 893211 7915528192 10821 0 0 0 0 0 0 0 0 0 0 0 0 0 0 "
            "17 4 0 0 0 0 0")
    mem = ("Applications Memory Usage (in Kilobytes):\n"
           "Uptime: 20883342 Realtime: 21084000\n"
           "** MEMINFO in pid 28341 [com.example.app:sync] **\n"
           " App Summary\n                         Pss(KB)                        Rss(KB)\n"
           "           Java Heap:     6948                           11360\n"
           "          TOTAL PSS:    52695            TOTAL RSS:   108220       TOTAL SWAP PSS:       48\n")

    def sample(uptime, proc_stat):
        return (mem + "__DUMP_END__\n" + (proc_stat + " __STAT_END__\n" if proc_stat else "")
                + f"{uptime:.2f} 21700.33 __CPU_END__\n  level: 82   temperature: 305 __BAT_END__\n"
                + "__FRAME_END__\n").replace("\n", "\r\n").encode()

    m = MemMonitor("com.example.app")
    feed(m, b"".join(sample(20883 + i, s) for i, s in enumerate((stat, None, stat, stat))))
    rows = [m.read_sample() for _ in range(4)]
    assert all(math.isnan(row["cpu_percent"]) for row in rows[:3])
    assert rows[-1]["cpu_percent"] == 0.0
    assert all((r["total_pss"], r["total_rss"], r["battery_temp"]) == (52695, 108220, 30.5)
               for r in rows)


def test_truncated_frame_is_connection_error_and_resets_cpu():
    m = MemMonitor("com.test")
    feed(m, frame(SAMPLE_OUTPUT) + b"No process found for: com.test\n__DUMP_END__\n")
    m.read_sample()
    with pytest.raises(RuntimeError, match="连接中断") as exc:
        m.read_sample()
    assert not isinstance(exc.value, AppNotRunningError)
    feed(m, frame(SAMPLE_OUTPUT, 1000, 105))
    assert math.isnan(m.read_sample()["cpu_percent"])


@pytest.mark.parametrize("args, error", [(["-p", "com.bad name"], "包名"),
                                         (["-p", "com.test", "-i", "nan"], "采样间隔"),
                                         (["-p", "com.test", "-d", "-1"], "采集时长")])
def test_cli_argument_errors_do_not_touch_adb_or_output(monkeypatch, tmp_path, capsys, args, error):
    out = tmp_path / "invalid.csv"
    monkeypatch.setattr(sys, "argv", ["memtool_cli.py", "-o", str(out), *args])
    monkeypatch.setattr("mem_monitor.subprocess.Popen", Mock(side_effect=AssertionError("禁用 adb")))
    with pytest.raises(SystemExit) as exc:
        memtool_cli.main()
    assert exc.value.code == 2
    assert error in capsys.readouterr().err
    assert not out.exists()


def test_cli_waits_for_target_and_writes_only_real_samples(monkeypatch, tmp_path, capsys):
    out = tmp_path / "samples.csv"
    monkeypatch.setattr(sys, "argv", ["memtool_cli.py", "-o", str(out), "-p", "com.test"])
    monitor = Mock()
    missing = AppNotRunningError("目标应用未运行：com.test")
    monitor.read_sample.side_effect = [missing, missing, {"total_pss": 2048, "cpu_percent": math.nan},
                                       {"cpu_percent": 0.0}, KeyboardInterrupt()]
    monkeypatch.setattr(memtool_cli, "MemMonitor", lambda *a: monitor)
    memtool_cli.main()
    monitor.stop_stream.assert_called_once()
    assert capsys.readouterr().err.count("等待应用启动") == 1
    with out.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 2
    assert rows[0]["total_pss_mb"] == "2.0"
    assert [row["cpu_percent"] for row in rows] == ["", "0.0"]
    assert "cpu_norm" in rows[0] and [row["cpu_norm"] for row in rows] == ["", ""]
    assert rows[1]["total_pss_mb"] == ""


def test_cli_connection_failure_reports_nonzero_exit_and_stops(monkeypatch, tmp_path, capsys):
    out = tmp_path / "broken.csv"
    monkeypatch.setattr(sys, "argv", ["memtool_cli.py", "-o", str(out), "-p", "com.test"])
    monitor = Mock()
    monitor.read_sample.side_effect = RuntimeError("连接中断")
    monkeypatch.setattr(memtool_cli, "MemMonitor", lambda *a: monitor)
    with pytest.raises(SystemExit) as exc:
        memtool_cli.main()
    monitor.stop_stream.assert_called_once()
    assert exc.value.code == 1
    assert "连接中断" in capsys.readouterr().err
