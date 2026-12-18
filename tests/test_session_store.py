"""临时存储、持久快照、跨进程恢复与区间检索（全部离线）。"""

import json
import math
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from struct import Struct

import pytest

from mem_monitor import ALL_KEYS
from session_store import SessionStore


def values(base):
    return {key: base + i / 16 for i, key in enumerate(ALL_KEYS)}


@pytest.fixture
def store():
    result = SessionStore()
    try:
        yield result
    finally:
        result.close()


def test_empty_and_interleaved_devices(store):
    assert list(store.iter_rows("unknown")) == []
    a, b = "192.168.1.20:5555", "emulator-5554"
    store.append(a, 0.5, values(1))
    store.append(b, 0, values(-1))
    store.append(a, 0.5, values(2))
    store.append(a, 0.25, values(3))
    assert list(store.iter_rows(a)) == [(0.5, values(1)), (0.5, values(2)), (0.25, values(3))]
    assert list(store.iter_rows(b)) == [(0.0, values(-1))]


def test_long_session_and_simultaneous_reads(store):
    for i in range(3601):
        store.append("A", i / 4, values(i))
    first = store.iter_rows("A")
    second = store.iter_rows("A")
    assert next(first) == (0.0, values(0))
    # 即使导出暂停后又写入，两次已有的读取也有独立游标和原始终点。
    store.append("A", 901, values(3601))
    assert next(second) == (0.0, values(0))
    for i in range(1, 3601):
        expected = (i / 4, values(i))
        assert next(first) == expected
        assert next(second) == expected
    assert list(first) == list(second) == []
    assert list(store.iter_rows("A"))[-1] == (901.0, values(3601))


def test_incomplete_values_not_appended(store):
    store.append("A", 0, values(1))
    with pytest.raises(KeyError):
        store.append("A", 1, {})
    assert list(store.iter_rows("A")) == [(0.0, values(1))]


def test_close_releases_all_handles_and_rejects_access(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    handles = []
    original = tempfile.TemporaryFile

    def track(*args, **kwargs):
        handle = original(*args, **kwargs)
        handles.append(handle)
        return handle

    monkeypatch.setattr(tempfile, "TemporaryFile", track)
    store = SessionStore()
    try:
        for serial in ("A", "B", "A"):
            store.append(serial, 0, values(1))
        rows = store.iter_rows("A")
        next(rows)
    finally:
        store.close()
    store.close()
    assert len(handles) == 2 and all(handle.closed for handle in handles)
    assert list(tmp_path.iterdir()) == []
    with pytest.raises(ValueError):
        store.append("A", 0, values(1))
    with pytest.raises(ValueError):
        store.iter_rows("new")
    with pytest.raises(ValueError):
        next(rows)


def test_persistent_range_roundtrip_and_finished(tmp_path):
    directory = tmp_path / "本机会话 % #"
    assert SessionStore.list_sessions(directory) == []
    assert not directory.exists()
    with closing(SessionStore.create(directory, "com.example.app", ["A/..", "B:5555", "C"])) as writer:
        a, b, c = writer.serials
        path = writer.path
        assert path is not None and Path(path).parent == directory
        started = writer.started
        assert writer.bounds(c) is None
        writer.append(a, 4, values(4))
        v = dict(values(3), cpu_percent=float("nan"))
        writer.append(b, 3.5, v)
        writer.append(a, 1, values(1))
        writer.append(a, 2, values(2))
        writer.append(a, 2, values(20))
        writer.add_marker(4, "结束")
        writer.add_marker(1, "启动")
        writer.add_marker(1, "开始采样")
        writer.add_event(b, "ANR", "无响应", 3)
        writer.add_event(a, "CRASH", "异常", 2)
        writer.finish()
        writer.finish()
        with pytest.raises(OSError):
            writer.append(a, 99, values(0))

    with closing(SessionStore.open(path)) as reader:
        assert reader.package == "com.example.app" and reader.started == started
        assert reader.serials == [a, b, c] and reader.state == "finished"
        assert reader.samples == 5
        assert reader.bounds(a) == (1, 4) and reader.bounds(b) == (3.5, 3.5)
        assert reader.bounds(c) is None
        assert list(reader.iter_rows(a)) == [(4, values(4)), (1, values(1)), (2, values(2)), (2, values(20))]
        assert list(reader.iter_rows(a, 2, 2)) == [(2, values(2)), (2, values(20))]
        assert [t for t, _ in reader.iter_rows(a, start=2)] == [2, 2, 4]
        assert [t for t, _ in reader.iter_rows(a, end=2)] == [1, 2, 2]
        assert list(reader.iter_rows(a, 4, 1)) == list(reader.iter_rows(c)) == []
        [(elapsed, restored)] = reader.iter_rows(b)
        assert elapsed == 3.5 and math.isnan(restored.pop("cpu_percent"))
        assert restored == {k: x for k, x in v.items() if k != "cpu_percent"}
        assert reader.markers() == [(1, "启动"), (1, "开始采样"), (4, "结束")]
        assert reader.events() == [(b, "ANR", "无响应", 3), (a, "CRASH", "异常", 2)]
    [entry] = SessionStore.list_sessions(directory)
    assert entry == dict(path=path, package="com.example.app", started=started, serials=[a, b, c], samples=5, state="finished")
    # 只读打开 WAL 数据库后 SQLite 可能保留 -wal/-shm 伙伴文件，不能手动移除。
    assert list(directory.glob("*.sqlite3")) == [Path(path)]


def test_readonly_snapshot_does_not_change_writer_or_mix_tables(tmp_path):
    with closing(SessionStore.create(tmp_path, "pkg", ["A", "B"])) as writer:
        writer.append("A", 2, values(2))
        writer.append("A", 4, values(4))
        writer.add_event("A", "CRASH", "old", 3)
        writer.add_marker(1, "old")
        old_rows = writer.iter_rows("A")
        assert writer.path is not None
        with closing(SessionStore.open(writer.path)) as reader:
            assert reader.state == "active"
            paused_rows = reader.iter_rows("A")
            assert next(paused_rows) == (2, values(2))
            writer.append("A", 9, values(9))
            writer.append("B", 5, values(5))
            writer.add_event("B", "ANR", "new", 4)
            writer.add_marker(6, "new")
            writer.finish()
            assert list(paused_rows) == [(4, values(4))]
            assert list(old_rows) == [(2, values(2)), (4, values(4))]
            assert list(reader.iter_rows("B")) == [] and reader.bounds("B") is None
            assert reader.bounds("A") == (2, 4)
            assert reader.events() == [("A", "CRASH", "old", 3)] and reader.markers() == [(1, "old")]
            for method, args in [(reader.append, ("A", 2, values(0))), (reader.add_marker, (2, "no")),
                                 (reader.add_event, ("A", "X", "no", 2)), (reader.finish, ())]:
                with pytest.raises(OSError):
                    method(*args)
            assert reader.state == "active" and reader.samples == 2
            [entry] = SessionStore.list_sessions(tmp_path)
            assert (entry["state"], entry["samples"]) == ("finished", 4)
        reader.close()
        with pytest.raises(ValueError):
            reader.iter_rows("A")


def test_crash_without_close_or_finish_and_no_cross_session_cleanup(tmp_path):
    # os._exit 跳过 Python/SQLite 的正常清理，覆盖只有 WAL 已提交的恢复路径。
    code = """
import os, sys
from mem_monitor import ALL_KEYS
from session_store import SessionStore
s = SessionStore.create(sys.argv[1], 'crashed', ['A', 'B'])
s.append('B', 1.5, {k: 7 for k in ALL_KEYS})
s.add_marker(1, 'start')
s.add_event('B', 'CRASH', 'msg', 2)
os._exit(17)
"""
    with closing(SessionStore.create(tmp_path, "before", ["A"])) as other:
        other.finish()
        result = subprocess.run([sys.executable, "-c", code, str(tmp_path)],
                                cwd=Path(__file__).resolve().parents[1], timeout=15)
        assert result.returncode == 17
        newer, older = SessionStore.list_sessions(tmp_path)
        assert (newer["package"], newer["samples"], newer["state"]) == ("crashed", 1, "active")
        assert older["path"] == other.path and older["state"] == "finished"
    with closing(SessionStore.open(newer["path"])) as recovered:
        assert list(recovered.iter_rows("B")) == [(1.5, dict.fromkeys(ALL_KEYS, 7))]
        assert recovered.markers() == [(1, "start")] and recovered.events() == [("B", "CRASH", "msg", 2)]
    assert Path(older["path"]).is_file() and Path(newer["path"]).is_file()


def test_failures_do_not_create_or_remove_other_files(tmp_path):
    foreign = tmp_path / "session-foreign.sqlite3"
    foreign.write_bytes(b"not a database")
    with pytest.raises(OSError):
        SessionStore.create(foreign, "pkg", [])
    with pytest.raises(OSError):
        SessionStore.list_sessions(foreign)
    with pytest.raises(OSError):
        SessionStore.open(tmp_path / "missing.sqlite3")
    with pytest.raises(OSError):
        SessionStore.open(foreign)
    assert SessionStore.list_sessions(tmp_path) == []
    assert list(tmp_path.iterdir()) == [foreign] and foreign.read_bytes() == b"not a database"

    with closing(SessionStore.create(tmp_path, "pkg", ["A"])) as writer:
        writer.append("A", 0, values(1))
        # SQLite NOT NULL 约束拒绝此写入（nan 时间在 DB 中变为 NULL）；指标 NaN 则合法。
        with pytest.raises(OSError):
            writer.append("A", float("nan"), values(2))
        with pytest.raises(KeyError):
            writer.append("A", 1, {})
        assert writer.samples == 1 and list(writer.iter_rows("A")) == [(0, values(1))]
    assert SessionStore.list_sessions(tmp_path)[0]["state"] == "active"
    assert writer.path is not None
    with closing(sqlite3.connect(writer.path)) as db:
        db.execute("UPDATE info SET version=42")
        db.commit()
    with pytest.raises(OSError):
        SessionStore.open(writer.path)
    assert SessionStore.list_sessions(tmp_path) == [] and Path(writer.path).exists()


def test_archive_without_newer_metric_reads_it_as_unmeasured(tmp_path):
    """旧版本保存的档案没有后加的指标：仍可打开，缺少的指标按未测得（NaN）补齐。"""
    with closing(SessionStore.create(tmp_path, "pkg", ["A"])) as writer:
        writer.append("A", 1, values(1))
        writer.finish()
        path = writer.path
    assert path is not None
    older = [key for key in ALL_KEYS if key != "cpu_norm"]
    full, old = Struct(f"<{len(ALL_KEYS)}d"), Struct(f"<{len(older)}d")
    skip = ALL_KEYS.index("cpu_norm")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE info SET keys=?", (json.dumps(older),))
        for ident, metrics in db.execute("SELECT id, metrics FROM samples").fetchall():
            kept = [v for i, v in enumerate(full.unpack(metrics)) if i != skip]
            db.execute("UPDATE samples SET metrics=? WHERE id=?", (old.pack(*kept), ident))
    with closing(SessionStore.open(path)) as reader:
        [(_, restored)] = reader.iter_rows("A")
    assert math.isnan(restored.pop("cpu_norm"))
    assert restored == {k: v for k, v in values(1).items() if k != "cpu_norm"}
    assert len(SessionStore.list_sessions(tmp_path)) == 1
    # 指标名无法识别的档案仍然拒绝打开，但不能影响其他档案
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE info SET keys=?", (json.dumps(["not_a_metric"]),))
    with pytest.raises(OSError):
        SessionStore.open(path)
    assert SessionStore.list_sessions(tmp_path) == []


def test_disk_full_leaves_previous_commit_readable(tmp_path):
    with closing(SessionStore.create(tmp_path, "pkg", ["A"])) as writer:
        writer.append("A", 1, values(1))
        assert writer.path is not None and writer._db is not None
        # 仅限制测试连接可扩展的页数，触发真正的 SQLITE_FULL，不动磁盘剩余空间。
        pages = writer._db.execute("PRAGMA page_count").fetchone()[0]
        writer._db.execute(f"PRAGMA max_page_count={pages}")
        with pytest.raises(OSError, match="(?i)full"):
            writer.add_marker(2, "X" * 128000)
        with closing(SessionStore.open(writer.path)) as reader:
            assert list(reader.iter_rows("A")) == [(1, values(1))]
            assert reader.markers() == [] and reader.state == "active"
