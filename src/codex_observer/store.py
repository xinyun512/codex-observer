"""observer 独立 SQLite 事件库。

保存规范事件、解析错误、扫描游标与元信息；绝不写 Codex 任何文件。
去重：events.dedupe_key UNIQUE + INSERT OR IGNORE（MVP-SPEC §4）。
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
from datetime import datetime, timezone

from . import PARSER_VERSION
from .model import Event, iso_z

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT
);
CREATE TABLE IF NOT EXISTS events (
  id TEXT PRIMARY KEY,
  dedupe_key TEXT NOT NULL UNIQUE,
  timestamp TEXT NOT NULL,
  source TEXT NOT NULL,
  event_type TEXT NOT NULL,
  status TEXT NOT NULL,
  confidence REAL NOT NULL,
  parser_version TEXT NOT NULL,
  timestamp_confidence TEXT NOT NULL,
  project_id TEXT,
  project_name TEXT,
  thread_id TEXT,
  turn_id TEXT,
  call_id TEXT,
  tool_name TEXT,
  tool_kind TEXT,
  mcp_server TEXT,
  mcp_tool TEXT,
  duration_ms INTEGER,
  error_class TEXT,
  retry_of TEXT,
  retry_index INTEGER NOT NULL DEFAULT 0,
  raw_file TEXT,
  raw_line INTEGER,
  file_identity TEXT NOT NULL,
  pair_scope TEXT NOT NULL,
  scanned_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_type_ts ON events(event_type, timestamp);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(timestamp);
CREATE INDEX IF NOT EXISTS idx_events_thread ON events(thread_id);
CREATE INDEX IF NOT EXISTS idx_events_turn ON events(pair_scope, turn_id);
CREATE INDEX IF NOT EXISTS idx_events_call ON events(pair_scope, call_id);
CREATE INDEX IF NOT EXISTS idx_events_project_ts ON events(project_id, timestamp);
CREATE TABLE IF NOT EXISTS parse_errors (
  id TEXT PRIMARY KEY,
  dedupe_key TEXT NOT NULL UNIQUE,
  file_identity TEXT NOT NULL,
  raw_file TEXT,
  raw_line INTEGER,
  kind TEXT NOT NULL,            -- parse_error | warning
  reason TEXT NOT NULL,
  parser_version TEXT NOT NULL,
  scanned_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_parse_errors_file ON parse_errors(file_identity);
CREATE TABLE IF NOT EXISTS scan_cursors (
  file_name TEXT PRIMARY KEY,    -- rollout 文件名
  file_identity TEXT NOT NULL,
  byte_offset INTEGER NOT NULL,  -- 只推进到最后一个完整行（含换行符）
  line_offset INTEGER NOT NULL,  -- 已处理完整行数（行号基准）
  context_json TEXT,             -- 解析上下文快照（session_cwd/turn_cwd/open_turns）
  updated_at TEXT NOT NULL
);
"""

_EVENT_COLUMNS = (
    "id", "dedupe_key", "timestamp", "source", "event_type", "status", "confidence",
    "parser_version", "timestamp_confidence", "project_id", "project_name", "thread_id",
    "turn_id", "call_id", "tool_name", "tool_kind", "mcp_server", "mcp_tool",
    "duration_ms", "error_class", "retry_of", "retry_index", "raw_file", "raw_line",
    "file_identity", "pair_scope", "scanned_at",
)


def _now() -> str:
    return iso_z(datetime.now(timezone.utc))


class EventStore:
    def __init__(self, path: str):
        self.path = path
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        try:
            self.conn = sqlite3.connect(path)
        except sqlite3.Error as exc:
            raise StoreError(f"observer 库不可写: {path}: {exc}") from exc
        self.conn.row_factory = sqlite3.Row
        self.conn.isolation_level = None  # 手动事务，由 atomic() 驱动
        self._tx_depth = 0
        self.conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(scan_cursors)")}
        if "context_json" not in cols:
            self.conn.execute("ALTER TABLE scan_cursors ADD COLUMN context_json TEXT")

    @contextlib.contextmanager
    def atomic(self):
        """事务上下文；可嵌套，仅最外层真正 BEGIN/COMMIT。异常时整体 ROLLBACK。"""
        outermost = self._tx_depth == 0
        if outermost:
            self.conn.execute("BEGIN")
        self._tx_depth += 1
        try:
            yield
        except BaseException:
            self._tx_depth -= 1
            if outermost:
                self.conn.rollback()
            raise
        self._tx_depth -= 1
        if outermost:
            self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "EventStore":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ---- meta ----

    def get_meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self.atomic():
            self.conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def last_scan(self) -> str | None:
        return self.get_meta("last_scan")

    def touch_last_scan(self) -> None:
        self.set_meta("last_scan", _now())

    def stored_parser_versions(self) -> list[str]:
        rows = self.conn.execute("SELECT DISTINCT parser_version FROM events").fetchall()
        return sorted(r[0] for r in rows)

    # ---- 写入 ----

    def insert_events(self, events: list[Event], dedupe_keys: list[str]) -> tuple[int, int]:
        """批量 INSERT OR IGNORE；返回 (inserted, skipped)。"""
        now = _now()
        rows = [
            (
                e.id, dk, e.timestamp, e.source, e.event_type, e.status, e.confidence,
                e.parser_version, e.timestamp_confidence, e.project_id, e.project_name,
                e.thread_id, e.turn_id, e.call_id, e.tool_name, e.tool_kind, e.mcp_server,
                e.mcp_tool, e.duration_ms, e.error_class, e.retry_of, e.retry_index,
                e.raw_ref.file, e.raw_ref.line, e.file_identity, e.pair_scope, now,
            )
            for e, dk in zip(events, dedupe_keys)
        ]
        if not rows:
            return (0, 0)
        with self.atomic():
            cur = self.conn.executemany(
                f"INSERT OR IGNORE INTO events({', '.join(_EVENT_COLUMNS)}) "
                f"VALUES({', '.join('?' for _ in _EVENT_COLUMNS)})",
                rows,
            )
        inserted = cur.rowcount if cur.rowcount is not None else 0
        inserted = max(inserted, 0)
        return (inserted, len(rows) - inserted)

    def insert_parse_errors(self, errors: list[dict]) -> int:
        """errors: {dedupe_key, file_identity, raw_file, raw_line, kind, reason}。"""
        if not errors:
            return 0
        now = _now()
        rows = [
            (e["id"], e["dedupe_key"], e["file_identity"], e["raw_file"], e["raw_line"],
             e["kind"], e["reason"], PARSER_VERSION, now)
            for e in errors
        ]
        with self.atomic():
            cur = self.conn.executemany(
                "INSERT OR IGNORE INTO parse_errors"
                "(id, dedupe_key, file_identity, raw_file, raw_line, kind, reason,"
                " parser_version, scanned_at) VALUES(?,?,?,?,?,?,?,?,?)",
                rows,
            )
        return max(cur.rowcount or 0, 0)

    # ---- 游标与文件身份 ----

    def get_cursor(self, file_name: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT file_identity, byte_offset, line_offset, context_json"
            " FROM scan_cursors WHERE file_name=?",
            (file_name,),
        ).fetchone()

    def set_cursor(
        self, file_name: str, identity: str, byte_offset: int, line_offset: int,
        context_json: str | None = None,
    ) -> None:
        with self.atomic():
            self.conn.execute(
                "INSERT INTO scan_cursors"
                "(file_name, file_identity, byte_offset, line_offset, context_json, updated_at)"
                " VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(file_name) DO UPDATE SET file_identity=excluded.file_identity,"
                " byte_offset=excluded.byte_offset, line_offset=excluded.line_offset,"
                " context_json=excluded.context_json, updated_at=excluded.updated_at",
                (file_name, identity, byte_offset, line_offset, context_json, _now()),
            )

    def delete_file_data(self, file_name: str, file_identity: str) -> None:
        """同名替换/截断：删除旧身份对应的事件、错误与游标（MVP-SPEC §4）。"""
        with self.atomic():
            self.conn.execute("DELETE FROM events WHERE file_identity=?", (file_identity,))
            self.conn.execute("DELETE FROM parse_errors WHERE file_identity=?", (file_identity,))
            self.conn.execute("DELETE FROM scan_cursors WHERE file_name=?", (file_name,))

    def delete_all_rollout_data(self) -> None:
        """--full：删除全部 rollout 来源数据与游标（调用方负责包入外层事务）。"""
        with self.atomic():
            self.conn.execute("DELETE FROM events WHERE source='rollout'")
            self.conn.execute("DELETE FROM parse_errors")
            self.conn.execute("DELETE FROM scan_cursors")

    # ---- 查询支撑 ----

    def find_tool_start(self, pair_scope: str, call_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT tool_name, tool_kind, timestamp FROM events"
            " WHERE event_type='tool_call_started' AND pair_scope=? AND call_id=?"
            " ORDER BY raw_line LIMIT 1",
            (pair_scope, call_id),
        ).fetchone()

    def correct_turn_attribution(
        self, pair_scope: str, turn_id: str, project_id: str | None, project_name: str | None,
    ) -> int:
        """以随后到达的 turn_context 修正已落库事件的项目归属。

        原始记录身份、事件状态和关联键均不可变；只修正由更强证据推导出的
        规范化归属字段。该修正覆盖增量扫描恰好切在 task_started 与
        turn_context 之间的边界。
        """
        with self.atomic():
            cur = self.conn.execute(
                "UPDATE events SET project_id=?, project_name=?"
                " WHERE pair_scope=? AND turn_id=?",
                (project_id, project_name, pair_scope, turn_id),
            )
        return max(cur.rowcount or 0, 0)

    def query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, params).fetchall()

    def count(self, table: str) -> int:
        return self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def event_counts_by_type(self) -> dict[str, int]:
        return {
            r[0]: r[1]
            for r in self.conn.execute("SELECT event_type, COUNT(*) FROM events GROUP BY event_type")
        }

    def parse_error_count(self, kind: str = "parse_error") -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM parse_errors WHERE kind=?", (kind,)
        ).fetchone()[0]

    def event_time_range(self) -> tuple[str | None, str | None]:
        row = self.conn.execute("SELECT MIN(timestamp), MAX(timestamp) FROM events").fetchone()
        return (row[0], row[1])

    # ---- 数据管理 ----

    def delete_project(self, project_id: str) -> int:
        with self.atomic():
            cur = self.conn.execute("DELETE FROM events WHERE project_id=?", (project_id,))
        return max(cur.rowcount or 0, 0)

    def delete_before(self, iso_utc: str) -> int:
        with self.atomic():
            cur = self.conn.execute("DELETE FROM events WHERE timestamp < ?", (iso_utc,))
            self.conn.execute("DELETE FROM parse_errors WHERE scanned_at < ?", (iso_utc,))
        return max(cur.rowcount or 0, 0)

    def purge(self) -> None:
        """只清空 observer 自己的数据，不触碰任何 Codex 文件。"""
        with self.atomic():
            for table in ("events", "parse_errors", "scan_cursors", "meta"):
                self.conn.execute(f"DELETE FROM {table}")

    def db_size_bytes(self) -> int:
        try:
            return os.path.getsize(self.path)
        except OSError:
            return 0


class StoreError(Exception):
    """observer 库不可写等致命错误（退出码 1）。"""
