"""数据导出：xlsx 汇总报表与 HTML 测试报告。"""

import base64
import html as html_mod
import math
from array import array
from bisect import bisect_right
from datetime import datetime
from operator import itemgetter

from mem_monitor import ALL_KEYS, MEM_KEYS

# 指标显示名与单位（内存字段在传入前已换算为 MB）
LABELS = {
    "total_pss": "Total PSS",
    "total_rss": "Total RSS",
    "java_heap": "Java Heap",
    "native_heap": "Native Heap",
    "graphics": "Graphics",
    "code": "Code",
    "stack": "Stack",
    "system": "System",
    "private_other": "Private Other",
    "total_swap": "Swap PSS",
    "cpu_percent": "CPU",
    "cpu_norm": "CPU 规范化",
    "battery_temp": "电池温度",
    "battery_level": "电量",
}

UNITS = dict.fromkeys(MEM_KEYS, "MB")
UNITS.update({"cpu_percent": "%", "cpu_norm": "%", "battery_temp": "℃", "battery_level": "%"})


def compute_stats(values):
    """返回 [均值, 最大, 最小, P95, 首个有效值, 末个有效值]，无观测返回空位。"""
    s = [v for v in values if v is not None and math.isfinite(v)]
    if not s:
        return [None] * 6
    first, last = s[0], s[-1]
    s.sort()
    n = len(s)
    return [
        round(sum(s) / n, 2),
        round(s[-1], 2),
        round(s[0], 2),
        round(s[(95 * n - 1) // 100], 2),  # 最近秩：第 ceil(0.95 * n) 小的值
        round(first, 2),
        round(last, 2),
    ]


# 泄漏分析结论等级 -> (中文, 颜色)
LEAK_LEVEL = {
    "leak": ("疑似泄漏", "#e53935"),
    "suspect": ("增长趋势", "#ff9800"),
    "normal": ("正常", "#2e7d32"),
    "insufficient": ("数据不足", "#9e9e9e"),
}


def _slope(xs, ys):
    """普通最小二乘线性拟合斜率（纯 Python，无 numpy 依赖）。"""
    n = len(xs)
    if n < 2:
        return 0.0
    mx = sum(xs) / n
    my = sum(ys) / n
    denom = sum((x - mx) ** 2 for x in xs)
    if denom == 0:
        return 0.0
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / denom


def analyze_leak(times, pss_mb, min_samples=30, min_duration=120.0):
    """对整段采集数据做泄漏分析，返回结构化结论。

    判定逻辑（比实时提示更严谨）：
    1. 全程线性拟合增速 slope（MB/min）；
    2. 将数据三等分，各段分别拟合——真实泄漏应"每一段都在涨"，
       仅整体涨但中途回落属于业务波动；
    3. 阈值：增速 > 3 MB/min 且三段均 > 1 MB/min 判为疑似泄漏。

    times: 秒；pss_mb: 每采样点的 Total PSS（MB）。
    返回 {"level", "slope_mb_min", "growth_mb", "detail"}，
    level ∈ leak / suspect / normal / insufficient。
    """
    result = {"level": "insufficient", "slope_mb_min": None,
              "growth_mb": None, "detail": ""}
    xs, ys = array("d"), array("d")
    for t, value in zip(times, pss_mb):
        if (t is not None and math.isfinite(t) and
                value is not None and math.isfinite(value)):
            xs.append(t)
            ys.append(value)
    if len(xs) < min_samples or not xs or xs[-1] - xs[0] < min_duration:
        result["detail"] = "采集时长或样本不足（建议至少 2 分钟），无法给出泄漏结论"
        return result

    slope_min = _slope(xs, ys) * 60.0
    growth = ys[-1] - ys[0]

    n = len(xs)
    k = n // 3
    seg_min = [_slope(xs[a:b], ys[a:b]) * 60.0
               for a, b in ((0, k), (k, 2 * k), (2 * k, n))]
    persistent = all(s > 1.0 for s in seg_min)

    if slope_min > 3.0 and persistent:
        result["level"] = "leak"
        result["detail"] = ("PSS 全程以 %.1f MB/min 持续增长，且各阶段均呈上涨趋势，"
                            "建议结合场景标记排查" % slope_min)
    elif slope_min > 3.0:
        result["level"] = "suspect"
        result["detail"] = ("PSS 整体增速 %.1f MB/min，但各阶段趋势不一致，"
                            "更可能是业务负载波动而非泄漏" % slope_min)
    elif growth > 50:
        result["level"] = "suspect"
        result["detail"] = "结束时较开始增长 %.1f MB，但增速不高，建议复测确认" % growth
    else:
        result["level"] = "normal"
        result["detail"] = "未见明显泄漏趋势（整体增速 %.1f MB/min）" % slope_min

    result["slope_mb_min"] = round(slope_min, 2)
    result["growth_mb"] = round(growth, 1)
    return result


def marker_label_at(markers, t):
    """返回时刻 t 所属的场景标记（最近一个已打点的标签）。"""
    # 多小时会话可能包含大量打点，原始数据导出不应逐行扫描完整的标记列表。
    pos = bisect_right(markers, t, key=itemgetter(0))
    return markers[pos - 1][1] if pos else ""


def export_xlsx(path, package, sessions, markers, *, check_cancel=None):
    """逐行写入工作簿；序列号仅作文本，按其排序分配稳定、合法的数据页名。"""
    from contextlib import suppress

    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font

    def text(sheet, value, font=None):
        cell = WriteOnlyCell(sheet, value=value)
        cell.data_type = "s"  # 标记、标识即使以 = 开头也只是原始文本。
        if font is not None:
            cell.font = font
        return cell

    checkpoint = check_cancel if check_cancel is not None else lambda: None
    wb = Workbook(write_only=True)
    ws = wb.create_sheet("汇总")
    bold = Font(bold=True)
    try:
        checkpoint()
        ws.append([text(ws, "MemTool 采集汇总", Font(bold=True, size=14))])
        ws.append(["应用包名", text(ws, package)])
        ws.append(["设备数", len(sessions)])
        ws.append(["总采样点数", sum(len(s["times"]) for s in sessions.values())])
        ws.append(["导出时间", datetime.now().strftime("%Y-%m-%d %H:%M:%S")])

        for number, serial in enumerate(sorted(sessions), 1):
            checkpoint()
            sess = sessions[serial]
            times, data = sess["times"], sess["data"]
            name = f"设备{number:02d}"
            ws.append([""])
            ws.append([text(ws, name, bold), text(ws, serial),
                       f"{len(times)} 点", "时长 %.1fs" % (times[-1] if len(times) else 0)])
            leak = analyze_leak(times, data.get("total_pss", ()))
            lvl_text, _ = LEAK_LEVEL[leak["level"]]
            slope_txt = "--" if leak["slope_mb_min"] is None else "%.2f" % leak["slope_mb_min"]
            ws.append(["泄漏结论", lvl_text, "增速 %s MB/min" % slope_txt, leak["detail"]])
            ws.append([text(ws, h, bold) for h in ("指标", "单位", "均值", "最大", "最小", "P95", "起点", "终点")])
            for key in ALL_KEYS:
                checkpoint()
                stats = compute_stats(data.get(key, ()))
                # 显式空单元格保留统计表宽度，即使整行六项均未测得。
                ws.append([LABELS[key], UNITS[key], *(v if v is not None else "" for v in stats)])

            raw = wb.create_sheet(name)
            header: list = ["time_s", "场景", *(f"{LABELS[k]}({UNITS[k]})" for k in ALL_KEYS), "设备"]
            if not len(times):  # 没有采样时照样保留完整标识，不添加伪造的数据行。
                header.append(text(raw, serial))
            raw.append(header)
            serial_cell = text(raw, serial)
            columns = [data.get(k, ()) for k in ALL_KEYS]
            for i, t in enumerate(times):
                if i % 256 == 0:
                    checkpoint()
                row = [round(t, 2), text(raw, marker_label_at(markers, t))]
                for col in columns:
                    v = col[i] if i < len(col) else None
                    row.append(round(v, 2) if v is not None and math.isfinite(v) else None)
                raw.append([*row, serial_cell])
            raw.close()

        ws.append([""])
        ws.append([text(ws, h, bold) for h in ("场景标记", "时间(s)")])
        for i, (t, label) in enumerate(markers):
            if i % 256 == 0:
                checkpoint()
            ws.append([text(ws, label), round(t, 2)])
        checkpoint()
        wb.save(path)
    except BaseException:
        # openpyxl 的 write_only 工作表使用独立临时 XML；取消/写入失败时 save 不会回收它们。
        for sheet in wb.worksheets:
            writer = getattr(sheet, "_writer", None)
            if writer is not None:
                if not sheet.closed:
                    with suppress(Exception):
                        sheet.close()
                with suppress(FileNotFoundError):  # save 中断时部分工作表可能已被封装并删除。
                    writer.cleanup()
        raise


def export_html(path, package, png_bytes, sessions, markers, events, *, check_cancel=None):
    """导出 HTML 测试报告：曲线截图 + 按设备统计 + 场景标记 + 事件列表。

    events: [(serial, type, message, t)]
    """
    img_b64 = base64.b64encode(png_bytes).decode("ascii") if png_bytes else ""

    stat_blocks = []
    leak_rows = []
    for serial, sess in sessions.items():
        if check_cancel is not None:
            check_cancel()
        rows = []
        for key in ALL_KEYS:
            if check_cancel is not None:
                check_cancel()
            stats = compute_stats(sess["data"].get(key, ()))
            rows.append(
                "<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td>"
                "<td>%s</td><td>%s</td><td>%s</td></tr>" % (
                    html_mod.escape(LABELS.get(key, key)), UNITS.get(key, ""),
                    *["" if v is None else v for v in stats])
            )
        times = sess["times"]
        # 泄漏结论
        leak = analyze_leak(times, sess["data"].get("total_pss", ()))
        lvl_text, lvl_color = LEAK_LEVEL[leak["level"]]
        slope_txt = "--" if leak["slope_mb_min"] is None else "%.2f" % leak["slope_mb_min"]
        growth_txt = "--" if leak["growth_mb"] is None else "%.1f" % leak["growth_mb"]
        leak_rows.append(
            '<tr><td>%s</td><td><b style="color:%s">%s</b></td>'
            '<td>%s MB/min</td><td>%s MB</td><td>%s</td></tr>' % (
                html_mod.escape(serial), lvl_color, lvl_text,
                slope_txt, growth_txt, html_mod.escape(leak["detail"])))
        stat_blocks.append(
            "<h3>设备 %s（%d 点，时长 %.1fs）</h3>"
            "<table><tr><th>指标</th><th>单位</th><th>均值</th><th>最大</th><th>最小</th>"
            "<th>P95</th><th>起点</th><th>终点</th></tr>%s</table>" % (
                html_mod.escape(serial), len(times),
                times[-1] if len(times) else 0, "".join(rows)))

    marker_rows = "".join(
        "<tr><td>%s</td><td>%.2f s</td></tr>" % (html_mod.escape(m[1]), m[0])
        for m in markers
    )
    type_names = {"gc": "GC", "anr": "ANR", "crash": "崩溃", "monitor_error": "事件监听中断"}
    event_rows = "".join(
        "<tr><td>%s</td><td>%s</td><td>%.2f s</td><td>%s</td></tr>" % (
            html_mod.escape(e[0]), html_mod.escape(type_names.get(e[1], str(e[1]))),
            e[3], html_mod.escape(e[2]))
        for e in events
    )
    total_points = sum(len(s["times"]) for s in sessions.values())
    durations = [s["times"][-1] for s in sessions.values() if len(s["times"])]

    doc = """<!DOCTYPE html>
<html lang="zh"><head><meta charset="utf-8">
<title>MemTool 测试报告 - {pkg}</title>
<style>
body {{ font-family: "Microsoft YaHei", sans-serif; margin: 24px; color: #222; }}
h1 {{ font-size: 20px; }} h2 {{ font-size: 16px; margin-top: 28px; }}
h3 {{ font-size: 14px; margin-bottom: 4px; }}
table {{ border-collapse: collapse; margin: 8px 0; }}
td, th {{ border: 1px solid #ccc; padding: 4px 10px; font-size: 13px; }}
th {{ background: #f0f0f0; }}
img {{ max-width: 100%; border: 1px solid #ddd; }}
.meta {{ color: #666; font-size: 13px; }}
</style></head><body>
<h1>MemTool 测试报告</h1>
<p class="meta">应用：{pkg} ｜ 设备数：{ndev} ｜ 总采样点数：{n} ｜ 最长时长：{dur}s ｜ 生成时间：{now}</p>
<h2>曲线截图（当前视图）</h2>
<p class="meta">截图仅显示导出时的图表视图；下方泄漏分析和指标统计覆盖本次采集全程。</p>
<img src="data:image/png;base64,{img}" alt="导出时的曲线视图">
<h2>内存泄漏分析结论</h2>
<table><tr><th>设备</th><th>结论</th><th>整体增速</th><th>全程增长</th><th>依据</th></tr>{leak_rows}</table>
<h2>指标统计（按设备）</h2>{stat_blocks}
<h2>场景标记</h2>
<table><tr><th>标记</th><th>时间</th></tr>{marker_rows}</table>
<h2>异常事件（GC / ANR / 崩溃 / 事件监听中断）</h2>
<table><tr><th>设备</th><th>类型</th><th>时间</th><th>日志摘要</th></tr>{event_rows}</table>
</body></html>
""".format(
        pkg=html_mod.escape(package),
        ndev=len(sessions),
        n=total_points,
        dur=round(max(durations), 1) if durations else 0,
        now=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        img=img_b64,
        leak_rows="".join(leak_rows) or "<tr><td colspan=5>（无）</td></tr>",
        stat_blocks="".join(stat_blocks),
        marker_rows=marker_rows or "<tr><td colspan=2>（无）</td></tr>",
        event_rows=event_rows or "<tr><td colspan=4>（无）</td></tr>",
    )
    if check_cancel is not None:
        check_cancel()
    with open(path, "w", encoding="utf-8") as f:
        f.write(doc)
