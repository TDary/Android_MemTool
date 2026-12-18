"""MemTool 命令行模式：无人值守采集（内存/CPU/电池）并输出 CSV。

示例：
    python memtool_cli.py -p com.tencent.tmgp.fl -s SERIAL -i 1 -d 600 -o game.csv
"""

import argparse
import csv
import math
import sys
import time

from mem_monitor import (ALL_KEYS, MEM_KEYS, AppNotRunningError, MemMonitor,
                         validate_interval)


def main():
    ap = argparse.ArgumentParser(
        description="MemTool 命令行采集：adb dumpsys 内存 + CPU/电池 -> CSV")
    ap.add_argument("-p", "--package", required=True, help="应用包名")
    ap.add_argument("-s", "--serial", default=None, help="设备序列号（多设备时必填）")
    ap.add_argument("-i", "--interval", type=float, default=1.0, help="采样间隔（秒）")
    ap.add_argument("-d", "--duration", type=float, default=0,
                    help="采集时长（秒），0 表示持续到 Ctrl+C")
    ap.add_argument("-o", "--out", required=True, help="输出 CSV 路径")
    args = ap.parse_args()

    try:
        monitor = MemMonitor(args.package, args.serial)
        monitor.interval = validate_interval(args.interval)
    except ValueError as exc:
        ap.error(str(exc))
    if not math.isfinite(args.duration) or args.duration < 0:
        ap.error("采集时长必须为有限非负数（秒）")

    rows = 0
    waiting = False
    try:
        monitor.start_stream()
        print("监控 %s @ %s，输出 -> %s" % (
            args.package, args.serial or "默认设备", args.out))
        t0 = time.monotonic()
        with open(args.out, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(
                ["time_s"]
                + [k + "_mb" if k in MEM_KEYS else k for k in ALL_KEYS]
            )
            while True:
                try:
                    data = monitor.read_sample()
                except AppNotRunningError as exc:
                    if not waiting:
                        print(f"\n{exc}，等待应用启动…", file=sys.stderr)
                    waiting = True
                    if args.duration and time.monotonic() - t0 >= args.duration:
                        break
                    continue
                waiting = False
                t = time.monotonic() - t0
                row: list[float | None] = [round(t, 2)]
                for key in ALL_KEYS:
                    v = data.get(key)
                    if v is None or not math.isfinite(v):
                        row.append(None)  # CSV 空字段代表未测得，不伪造 0%。
                    else:
                        row.append(round(v / 1024.0, 2) if key in MEM_KEYS else v)
                writer.writerow(row)
                f.flush()
                rows += 1
                print("\r采样 %d | 已进行 %.0fs" % (rows, t), end="", flush=True)
                if args.duration and t >= args.duration:
                    break
    except KeyboardInterrupt:
        pass
    except (OSError, RuntimeError, ValueError) as exc:
        ap.exit(1, f"\n采集失败：{exc}（已采集 {rows} 个采样点）\n")
    finally:
        monitor.stop_stream()
    print("\n已保存：%s（%d 个采样点）" % (args.out, rows))


if __name__ == "__main__":
    main()
