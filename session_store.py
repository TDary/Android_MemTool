"""本机会话存储。默认临时；create 创建自动保存的档案，open 打开只读快照。"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import tempfile
import time
from collections.abc import Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from struct import Struct
from typing import BinaryIO

from mem_monitor import ALL_KEYS


_KEYS = tuple(ALL_KEYS)
_ROW = Struct(f"<{1 + len(_KEYS)}d")  # 临时格式：相对时间 + 指标的最终单位值
_METRICS = Struct(f"<{len(_KEYS)}d")  # SQLite REAL 会将 NaN 变为 NULL，指标保留 IEEE 原值
_READ_BATCH = 256
_VERSION = 1
_PATTERN = "session-*.sqlite3"
_SCHEMA = """
BEGIN;
CREATE TABLE info (version INTEGER, package TEXT, started REAL, serials TEXT, keys TEXT, state TEXT);
CREATE TABLE samples (id INTEGER PRIMARY KEY, serial TEXT NOT NULL, t REAL NOT NULL, metrics BLOB NOT NULL);
CREATE INDEX device_time ON samples (serial, t);
CREATE INDEX device_order ON samples (serial, id);
CREATE TABLE markers (id INTEGER PRIMARY KEY, t REAL NOT NULL, label TEXT NOT NULL);
CREATE TABLE events (id INTEGER PRIMARY KEY, serial TEXT NOT NULL, etype TEXT NOT NULL, message TEXT NOT NULL, t REAL NOT NULL);
"""


@contextmanager
def _db_errors():
    try:
        yield
    except sqlite3.Error as exc:
        raise OSError(f"会话数据库读写失败：{exc}") from exc


@dataclass
class _Device:
    file: BinaryIO
    rows: int = 0


class SessionStore:
    """一个实例由其创建线程使用；其他线程/进程可通过路径独立打开快照。"""

    def __init__(self):
        self.path: str | None = None
        self.package = ""
        self.serials: list[str] = []
        self.started = time.time()
        self.state = "active"
        self.samples = 0
        self._markers: list[tuple[float, str]] = []
        self._events: list[tuple[str, str, str, float]] = []
        self._devices: dict[str, _Device] = {}
        self._files = ExitStack()
        self._db: sqlite3.Connection | None = None
        self._marker_id = self._event_id = 0
        self._readonly = self._closed = False
        self._keys = _KEYS      # 档案实际保存的指标：旧档案可能少于当前指标
        self._metrics = _METRICS

    @classmethod
    def create(cls, directory: str | Path, package: str, serials: Iterable[str]) -> SessionStore:
        """独占创建新文件；不使用包名、设备序列号作为路径。每次成功写入即提交。"""
        store = cls()
        store.package = package
        store.serials = list(dict.fromkeys(serials))
        directory = Path(directory).resolve()
        directory.mkdir(parents=True, exist_ok=True)
        fd, store.path = tempfile.mkstemp(prefix="session-", suffix=".sqlite3", dir=directory)
        os.close(fd)
        try:
            with _db_errors():
                db = store._db = sqlite3.connect(store.path, isolation_level=None)
                if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                    raise OSError("此目录不支持会话所需的 SQLite WAL 模式")
                db.execute("PRAGMA synchronous=FULL")
                db.executescript(_SCHEMA)
                db.execute("INSERT INTO info VALUES (?, ?, ?, ?, ?, 'active')",
                           (_VERSION, package, store.started, json.dumps(store.serials), json.dumps(_KEYS)))
                db.execute("COMMIT")
            return store
        except BaseException:
            store.close()
            # 仅清理本次独占创建但未初始化成功的空壳，不清理目录中已有档案。
            Path(store.path).unlink(missing_ok=True)
            raise

    @classmethod
    def open(cls, path: str | Path) -> SessionStore:
        """只读打开；一次查询固定所有表的末端，不因长期浏览而占住读事务。"""
        store = cls()
        resolved = Path(path).resolve()
        store.path = str(resolved)
        store._readonly = True
        try:
            with _db_errors():
                db = store._db = sqlite3.connect(resolved.as_uri() + "?mode=ro", uri=True, isolation_level=None)
                row = db.execute("""SELECT version, package, started, serials, keys, state,
                    (SELECT IFNULL(MAX(id),0) FROM samples), (SELECT IFNULL(MAX(id),0) FROM markers),
                    (SELECT IFNULL(MAX(id),0) FROM events) FROM info""").fetchone()
            if (row is None or row[0] != _VERSION or not isinstance(row[1], str)
                    or not isinstance(row[2], (int, float)) or not math.isfinite(row[2])
                    or row[5] not in ("active", "finished")):
                raise OSError("无法识别会话版本或元数据")
            serials = json.loads(row[3])
            keys = json.loads(row[4])
            # 指标只增不减：旧档案的指标必须是当前指标的子集，读取时把缺少的指标补为「未测得」。
            if (not isinstance(serials, list) or not all(isinstance(s, str) for s in serials)
                    or not isinstance(keys, list) or not keys
                    or not all(isinstance(k, str) and k in _KEYS for k in keys)
                    or len(set(keys)) != len(keys)):
                raise OSError("不兼容的会话设备或指标定义")
            store._keys, store._metrics = tuple(keys), Struct(f"<{len(keys)}d")
            store.package, store.started, store.serials, store.state = row[1], row[2], serials, row[5]
            store.samples, store._marker_id, store._event_id = row[6:]
            return store
        except (TypeError, ValueError) as exc:
            store.close()
            raise OSError("会话元数据无效") from exc
        except BaseException:
            store.close()
            raise

    @classmethod
    def list_sessions(cls, directory: str | Path) -> list[dict]:
        """最新在前，忽略非本工具的文件或损坏档；不修改或回收任何文件。"""
        try:
            paths = list(Path(directory).iterdir())
        except FileNotFoundError:
            return []
        result = []
        for path in paths:
            if not path.match(_PATTERN):
                continue
            try:
                store = cls.open(path)
            except OSError:
                continue
            try:
                result.append(dict(path=store.path, package=store.package, started=store.started,
                                   serials=store.serials, samples=store.samples, state=store.state))
            finally:
                store.close()
        return sorted(result, key=lambda entry: (entry["started"], entry["path"]), reverse=True)

    def _check_open(self):
        if self._closed:
            raise ValueError("会话存储已关闭")

    def _check_writable(self):
        self._check_open()
        if self._readonly or self.state == "finished":
            raise OSError("会话存储只读或已经结束")

    def append(self, serial: str, elapsed: float, values: Mapping[str, float]) -> None:
        self._check_writable()
        if self._db is not None:
            if serial not in self.serials:
                raise ValueError(f"设备不在本次会话中：{serial}")
            metrics = _METRICS.pack(*(values[key] for key in _KEYS))
            with _db_errors():
                self._db.execute("INSERT INTO samples(serial,t,metrics) VALUES(?,?,?)", (serial, elapsed, metrics))
        else:
            row = _ROW.pack(elapsed, *(values[key] for key in _KEYS))
            device = self._devices.get(serial)
            if device is None:
                file = self._files.enter_context(tempfile.TemporaryFile(mode="w+b", buffering=0))
                device = self._devices[serial] = _Device(file)
                self.serials.append(serial)
            device.file.seek(device.rows * _ROW.size)
            if device.file.write(row) != len(row):
                raise OSError("临时会话文件写入不完整")
            device.rows += 1
        self.samples += 1  # samples 只追加，id 从 1 连续增长，为快照上界兼采样总数

    def iter_rows(self, serial: str, start: float | None = None, end: float | None = None
                  ) -> Iterator[tuple[float, dict[str, float]]]:
        """全量按写入顺序读取；持久档的闭区间查询按时间、写入顺序读取，可只指定一端。"""
        self._check_open()
        if self._db is not None:
            sql = "SELECT t, metrics FROM samples WHERE serial=? AND id<=?"
            args: list = [serial, self.samples]
            if start is not None:
                sql += " AND t>=?"
                args.append(start)
            if end is not None:
                sql += " AND t<=?"
                args.append(end)
            order = " ORDER BY t,id" if start is not None or end is not None else " ORDER BY id"
            return self._read_db_rows(self._db, sql + order, args)
        device = self._devices.get(serial)
        if device is None:
            return iter(())
        return ((elapsed, values) for elapsed, values in self._read_rows(device.file, device.rows)
                if (start is None or elapsed >= start) and (end is None or elapsed <= end))

    def _read_db_rows(self, db: sqlite3.Connection, sql: str, args: list) -> Iterator[tuple[float, dict[str, float]]]:
        self._check_open()
        with _db_errors():
            for elapsed, metrics in db.execute(sql, args):
                if len(metrics) != self._metrics.size:
                    raise OSError("会话指标记录长度无效")
                values = dict(zip(self._keys, self._metrics.unpack(metrics)))
                values.update((key, math.nan) for key in _KEYS if key not in values)
                yield elapsed, values
                self._check_open()

    def _read_rows(self, file: BinaryIO, count: int) -> Iterator[tuple[float, dict[str, float]]]:
        for start in range(0, count, _READ_BATCH):
            size = min(_READ_BATCH, count - start) * _ROW.size
            file.seek(start * _ROW.size)
            batch = file.read(size)
            if len(batch) != size:
                raise OSError("临时会话文件读取不完整")
            for elapsed, *values in _ROW.iter_unpack(batch):
                self._check_open()
                yield elapsed, dict(zip(_KEYS, values))

    def bounds(self, serial: str) -> tuple[float, float] | None:
        """设备首末时间（不要求写入时钟单调）；持久档走时间索引的两个端点。"""
        self._check_open()
        if self._db is not None:
            with _db_errors():
                lo, hi = self._db.execute("""SELECT
                    (SELECT MIN(t) FROM samples WHERE serial=? AND id<=?),
                    (SELECT MAX(t) FROM samples WHERE serial=? AND id<=?)""",
                                          (serial, self.samples, serial, self.samples)).fetchone()
            return None if lo is None else (lo, hi)
        lo, hi = float("inf"), float("-inf")
        for elapsed, _ in self.iter_rows(serial):
            lo, hi = min(lo, elapsed), max(hi, elapsed)
        return None if hi < lo else (lo, hi)

    def add_marker(self, t: float, label: str) -> None:
        self._check_writable()
        if self._db is None:
            self._markers.append((t, label))
        else:
            with _db_errors():
                self._db.execute("INSERT INTO markers(t,label) VALUES(?,?)", (t, label))
            self._marker_id += 1

    def add_event(self, serial: str, etype: str, message: str, t: float) -> None:
        self._check_writable()
        if self._db is None:
            self._events.append((serial, etype, message, t))
        else:
            with _db_errors():
                self._db.execute("INSERT INTO events(serial,etype,message,t) VALUES(?,?,?,?)",
                                 (serial, etype, message, t))
            self._event_id += 1

    def markers(self) -> list[tuple[float, str]]:
        self._check_open()
        if self._db is None:
            return sorted(self._markers, key=lambda m: m[0])
        with _db_errors():
            return self._db.execute("SELECT t,label FROM markers WHERE id<=? ORDER BY t,id",
                                    (self._marker_id,)).fetchall()

    def events(self) -> list[tuple[str, str, str, float]]:
        self._check_open()
        if self._db is None:
            return list(self._events)
        with _db_errors():
            return self._db.execute("SELECT serial,etype,message,t FROM events WHERE id<=? ORDER BY id",
                                    (self._event_id,)).fetchall()

    def finish(self) -> None:
        """正常停止时显式写入 finished；只关闭、崩溃、另一个只读实例均不会改状态。"""
        self._check_open()
        if self._readonly:
            raise OSError("会话存储只读")
        if self.state == "finished":
            return
        if self._db is not None:
            with _db_errors():
                self._db.execute("UPDATE info SET state='finished'")
        self.state = "finished"

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._devices.clear()
        self._files.close()
        if self._db is not None:
            with _db_errors():
                self._db.close()
