"""exporters 工具函数单元测试。"""

import math
from array import array

import pytest
from openpyxl import load_workbook

from exporters import analyze_leak, compute_stats, export_html, export_xlsx, marker_label_at


class TestComputeStats:
    def test_basic(self):
        s = compute_stats([1, 2, 3, 4, 5, 6, 7, 8, 9, 10])
        assert s[0] == 5.5        # 均值
        assert s[1] == 10         # 最大
        assert s[2] == 1          # 最小
        assert s[3] == 10         # P95（n*0.95=9.5 -> idx 9）
        assert s[4] == 1          # 起点
        assert s[5] == 10         # 终点

    def test_p95_nearest_rank_at_exact_percentile(self):
        assert compute_stats([100] * 19 + [1000])[3] == 100

    def test_rank_and_endpoints_ignore_non_finite_without_dropping_zero(self):
        values = array("d", [math.nan, 8, math.inf, 0, 1, -math.inf])
        assert compute_stats(values) == [3, 8, 0, 8, 8, 1]
        assert compute_stats([None, math.nan, math.inf]) == [None] * 6

    def test_empty(self):
        assert compute_stats([]) == [None] * 6


class TestMarkerLabelAt:
    def test_before_first_marker(self):
        assert marker_label_at([(10, "登录后"), (20, "战斗中")], 5) == ""

    def test_inside_scene(self):
        markers = [(10, "登录后"), (20, "战斗中")]
        assert marker_label_at(markers, 15) == "登录后"
        assert marker_label_at(markers, 25) == "战斗中"
        assert marker_label_at(markers, 20) == "战斗中"

    def test_same_timestamp_uses_last_marker(self):
        assert marker_label_at([(10, "准备"), (10, "进入场景"), (11, "结束")], 10) == "进入场景"

    def test_empty_markers(self):
        # 契约：markers 必须按时间有序（调用方 on_mark_scene 已排序）
        assert marker_label_at([], 15) == ""


class TestAnalyzeLeak:
    def test_insufficient_short_data(self):
        r = analyze_leak([1.0, 2.0, 3.0], [1.0, 2.0, 3.0])
        assert r["level"] == "insufficient"

    def test_leak_persistent_growth(self):
        """300 秒每秒 +0.1MB（6 MB/min），三段均在涨 → 疑似泄漏。"""
        xs = [float(i) for i in range(300)]
        ys = [100.0 + 0.1 * i for i in range(300)]
        r = analyze_leak(xs, ys)
        assert r["level"] == "leak"
        assert abs(r["slope_mb_min"] - 6.0) < 0.5
        assert abs(r["growth_mb"] - 29.9) < 1.0

    def test_invalid_pairs_do_not_drive_the_leak_conclusion(self):
        xs = [float(i) for i in range(300)]
        ys = [100 + 0.1 * i if i % 3 else math.nan for i in xs]
        xs[-1] = math.inf
        assert analyze_leak(xs, ys)["slope_mb_min"] == 6.0
        assert analyze_leak(xs, [math.nan] * 300)["level"] == "insufficient"

    def test_normal_stable(self):
        """平稳波动 → 正常。"""
        xs = [float(i) for i in range(300)]
        ys = [100.0 + (5.0 if i % 2 == 0 else -5.0) for i in range(300)]
        r = analyze_leak(xs, ys)
        assert r["level"] == "normal"

    def test_suspect_growth_but_not_persistent(self):
        """整体增速超阈值，但末段回落（非持续上涨）→ 增长趋势而非泄漏。"""
        xs = [float(i) for i in range(300)]
        ys = [100.0 + 0.2 * i if i < 150 else 145.0 - 0.05 * (i - 150)
              for i in range(300)]
        r = analyze_leak(xs, ys)
        assert r["level"] == "suspect"


# 无线 IPv4 地址相同前缀，以及含 Excel 禁用工作表字符的 IPv6 地址。
SERIALS = ["192.0.2.10:37001", "192.0.2.10:37002", "[2001:db8::1]:5555"]


def multi_device_data():
    sessions = {}
    for i in reversed(range(len(SERIALS))):
        sessions[SERIALS[i]] = {
            "times": array("d", [1, 2, 3, 4]),
            "data": {"total_pss": array("d", [1024 + i] * 4),
                     "cpu_percent": array("d", [math.nan, 0, 8, math.inf] if i == 0
                                          else [math.nan] * 4),
                     "cpu_norm": array("d", [math.nan, 0, 4, math.inf] if i == 0
                                       else [math.nan] * 4)},
        }
    return sessions


def test_xlsx_device_mapping_is_stable_and_missing_cells_are_blank(tmp_path):
    path = tmp_path / "metrics.xlsx"
    sessions = multi_device_data()
    sessions["lab-adb._adb-tls-connect._tcp"] = {"times": [], "data": {}}
    export_xlsx(path, "com.example.app", sessions, [(2, "=2+2")])
    wb = load_workbook(path, read_only=True, data_only=False)
    try:
        assert wb.sheetnames == ["汇总", "设备01", "设备02", "设备03", "设备04"]
        summary = list(wb["汇总"].values)
        assert [tuple(r[:2]) for r in summary if r[0] in wb.sheetnames[1:]] == list(
            zip(wb.sheetnames[1:], sorted(sessions)))
        assert [r[2:8] for r in summary if r[0] == "CPU"] == [
            (4, 8, 0, 8, 0, 8), (None,) * 6, (None,) * 6, (None,) * 6]
        assert [r[2:8] for r in summary if r[0] == "CPU 规范化"] == [
            (2, 4, 0, 4, 0, 4), (None,) * 6, (None,) * 6, (None,) * 6]
        for name, serial in zip(wb.sheetnames[1:4], SERIALS):
            header, *raw = list(wb[name].values)
            assert header[:2] == ("time_s", "场景") and header[-1] == "设备"
            assert [r[0] for r in raw] == [1, 2, 3, 4]
            assert [r[-1] for r in raw] == [serial] * 4
            assert [r[header.index("CPU(%)")] for r in raw] == (
                [None, 0, 8, None] if name == "设备01" else [None] * 4)
            assert [r[header.index("CPU 规范化(%)")] for r in raw] == (
                [None, 0, 4, None] if name == "设备01" else [None] * 4)
            assert wb[name]["B3"].data_type == "s" and wb[name]["B3"].value == "=2+2"
        only_header, = wb["设备04"].values
        assert "lab-adb._adb-tls-connect._tcp" in only_header
    finally:
        wb.close()


def test_html_preserves_complete_event_devices_and_omits_unknown_stats(tmp_path):
    path = tmp_path / "report.html"
    export_html(path, "com.example.app", b"", multi_device_data(), [], [
        (SERIALS[0], "monitor_error", "logcat EOF", 1), (SERIALS[1], "crash", "crash", 2)])
    doc = path.read_text(encoding="utf-8")
    assert f"<td>{SERIALS[0]}</td><td>事件监听中断</td>" in doc
    assert f"<td>{SERIALS[1]}</td><td>崩溃</td>" in doc
    assert "<td>CPU</td><td>%</td>" + "<td></td>" * 6 in doc
    assert "<td>CPU</td><td>%</td><td>4.0</td><td>8.0</td><td>0.0</td>" in doc
    assert "<td>CPU 规范化</td><td>%</td><td>2.0</td><td>4.0</td><td>0.0</td>" in doc
    assert "nan" not in doc.lower() and "inf" not in doc.lower()


def test_xlsx_cancel_mid_raw_rows_cleans_up_writer_xml(tmp_path, monkeypatch):
    import tempfile

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    path = tmp_path / "cancel.xlsx"
    sessions = {SERIALS[0]: {"times": range(512), "data": {}}}

    class Cancelled(Exception):
        pass

    def cancel_after_raw_rows():
        if any(p.stat().st_size > 0 for p in tmp_path.glob("openpyxl.*")):
            raise Cancelled()

    with pytest.raises(Cancelled):
        export_xlsx(path, "com.example.app", sessions, [], check_cancel=cancel_after_raw_rows)
    assert not list(tmp_path.iterdir())
