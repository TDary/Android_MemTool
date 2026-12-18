"""模拟 logcat 游标、多个进程交错及结构化事件；不访问 adb/设备。"""

import io
import re
import shlex
from unittest.mock import Mock

import pytest

import events_watcher as ew

PKG = "com.acme.app"
SUB = PKG + ":worker"
OTHER = PKG + ".demo"


def entry(tag, msg, pid=61, tid=62, level="E", at="100.000001"):
    return f"         {at}  {pid:5d} {tid:5d} {level} {tag:<8}: {msg}"


@pytest.fixture
def capture(monkeypatch):
    watch = ew.EventWatcher("SERIAL", package=PKG)
    watch._since = 100_000_000_000
    messages = []
    watch.event.connect(lambda *args: messages.append(args))
    monkeypatch.setattr(ew.time, "monotonic", lambda: 808.5)
    return watch, messages


def test_java_pairs_headers_only_with_own_thread(capture):
    watch, out = capture
    def java(msg, **kw):
        watch._dispatch(entry("AndroidRuntime", msg, **kw))
    java("FATAL EXCEPTION: main")
    java("FATAL EXCEPTION: worker thread", pid=71, tid=71)
    java(f"Process: {OTHER}, PID: 71", pid=71, tid=71)
    java(f"Process: {PKG}, PID: 61", tid=63)  # 同 PID，另一线程
    assert not out
    java(f"Process: {SUB}, PID: 61")
    assert [o[:2] for o in out] == [("SERIAL", "crash")]
    assert SUB in out[0][2] and out[0][3] == 808.5
    java(f"Process: {PKG}, PID: 61")  # 未匹配 FATAL 的孤立行
    java("FATAL EXCEPTION: main")
    java(f"Process: {PKG}, PID: 102")  # 正文 PID 与日志 PID 不一致
    java("FATAL EXCEPTION: main")
    java(f"Process: {PKG}, PID: 61", at="104.000000")  # 过期上下文
    assert len(out) == 1


def test_native_attribution_and_duplicate_sources(capture):
    watch, out = capture
    def sig(process, thread=PKG):
        watch._dispatch(entry("libc", f"Fatal signal 11 (SIGSEGV) in tid 62 ({thread}), pid 61 ({process})", level="F"))
    sig(OTHER)  # 打印目标名的是 tid 字段，不是受影响的进程
    watch._dispatch(entry("DEBUG", f"pid: 61, tid: 62, name: test  >>> {OTHER} <<<", level="F"))
    assert not out
    sig(PKG)
    watch._dispatch(entry("DEBUG", f"pid: 61, tid: 62, name: test  >>> {PKG} <<<", pid=999, level="F"))
    watch._dispatch(entry("am_crash", f"[0,61,{PKG},1,Native crash,reason]", level="I"))
    assert len(out) == 1
    watch._dispatch(entry("DEBUG", f"pid: 63, tid: 64, name: test  >>> {SUB} <<<", pid=999, level="F"))
    watch._dispatch(entry("am_crash", f"[0,83,{PKG},1,Native crash,reason]", level="I"))
    assert [o[1] for o in out] == ["crash"] * 3


def test_libc_ambiguous_comm_waits_for_full_tombstone():
    name = "com.example.app"  # 恰好 15 字节，与截断的 com.example.app.extra 无法区分
    watch = ew.EventWatcher("SERIAL", package=name)
    watch._since = 0
    out = []
    watch.event.connect(lambda *args: out.append(args))
    watch._dispatch(entry("libc", f"Fatal signal 6 in tid 62 (main), pid 61 ({name})", level="F"))
    assert not out
    watch._dispatch(entry("DEBUG", f"pid: 61, tid: 62, name: main >>> {name} <<<", level="F"))
    watch._dispatch(entry("libc", f"Fatal signal 6 in tid 72 (main), pid 71 ({name}:long)", pid=71, level="F"))
    assert [o[1] for o in out] == ["crash", "crash"]


def test_anr_and_structured_crash_match_only_victim(capture):
    watch, out = capture
    for name in (OTHER, "pref" + PKG, PKG + "_foo", PKG + ":", PKG + ":p:junk"):
        watch._dispatch(entry("ActivityManager", f"ANR in {name} ({PKG}/.Main)"))
        watch._dispatch(entry("am_crash", f"[0,61,{name},1,{PKG},ex,message]"))
    watch._dispatch(entry("ANRManager", f"watchdog ok {PKG}"))
    watch._dispatch(entry("other", f"ANR in {PKG}"))
    assert not out
    watch._dispatch(entry("ActivityManager", f"ANR in {SUB} ({PKG}/.Main)"))
    watch._dispatch(entry("am_anr", f"[0,61,{SUB},1,timeout]"))
    watch._dispatch(entry("am_anr", f"[0,63,{SUB},1,timeout]"))
    watch._dispatch(entry("am_anr", f"[0,63,{SUB},1,timeout]", at="111.000000"))
    assert [o[1] for o in out] == ["anr"] * 3


def test_gc_requires_full_process_tag_and_never_reuses_pid(capture):
    watch, out = capture
    for tag in (PKG, SUB, OTHER, "art", "dalvikvm"):
        watch._dispatch(entry(tag, f"concurrent copying GC freed 75 objects (ref {PKG})", level="I"))
    watch._dispatch(entry(PKG, "No GC activity", level="I"))
    assert [o[1] for o in out] == ["gc", "gc"]
    assert all(o[3] == 808.5 for o in out)


def fake_run(watch, monkeypatch, lines):
    proc = Mock(stdout=io.BytesIO(("\n".join(lines) + "\n").encode()))
    # 用例不依赖这台机器是否安装了 adb：固定按名字调用
    monkeypatch.setattr(ew, "find_adb", lambda: "adb")
    popen = Mock(return_value=proc)
    monkeypatch.setattr(ew.subprocess, "Popen", popen)
    errors = []
    watch.error.connect(lambda *args: errors.append(args))
    watch.run()
    assert proc.stdout.closed and proc.terminate.called
    return popen.call_args.args[0], errors


def test_run_uses_device_boundary_and_ignores_old_or_equal_lines(capture, monkeypatch):
    watch, out = capture
    cmd, errors = fake_run(watch, monkeypatch, [
        "MEMTOOL_SINCE=100.123456789",
        entry("AndroidRuntime", "FATAL EXCEPTION: main", at="100.111111"),
        entry("AndroidRuntime", f"Process: {PKG}, PID: 61", at="100.123458"),
        entry("ActivityManager", f"ANR in {PKG}", at="100.123456789"),
        entry("am_crash", f"[0,63,{SUB},1,error]", at="100.123457"),
    ])
    assert cmd[:4] == ["adb", "-s", "SERIAL", "shell"]
    assert 'logcat -T "$since"' in cmd[-1] and "date +%s.%N" in cmd[-1]
    opts = shlex.split(cmd[-1].split('exec logcat -T "$since" ', 1)[1])
    assert "crash" in opts and "events" in opts
    device_filter = re.compile(opts[opts.index("-e") + 1])
    for msg in ("FATAL EXCEPTION: main", f"Process: {SUB}, PID: 61", ">>> name <<<",
                "Fatal signal 6", f"[0,63,{SUB},1,error]", f"[0,63,{PKG},1,error]",
                "concurrent copying GC freed 75 objects", f"ANR in {PKG}"):
        assert device_filter.search(msg)
    assert [(s, k, t) for s, k, _, t in out] == [("SERIAL", "crash", 808.5)]
    assert errors and "中断" in errors[0][1]  # 假流结束，不能静默假装仍在监听


def test_no_event_on_missing_clock_or_invalid_package(capture, monkeypatch):
    watch, out = capture
    _, errors = fake_run(watch, monkeypatch, ["MEMTOOL_SINCE=100.%N", entry("ActivityManager", f"ANR in {PKG}")])
    assert not out and "起点" in errors[0][1]
    popen = Mock(side_effect=AssertionError("不应启动 adb"))
    monkeypatch.setattr(ew.subprocess, "Popen", popen)
    for name in ("", "com.acme;id"):
        ew.EventWatcher("SERIAL", package=name).run()
    stopped = ew.EventWatcher("SERIAL", package=PKG)
    stopped.stop()
    stopped.run()
    popen.assert_not_called()
