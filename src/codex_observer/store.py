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
from .model import Diagnostic, Event, iso_z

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
-- Phase 2：诊断是可重建投影，独立于追加式事件表（PHASE-2-PLAN §3）
CREATE TABLE IF NOT EXISTS diagnostics (
  id TEXT PRIMARY KEY,
  dedupe_key TEXT NOT NULL UNIQUE, -- source+source_ref+kind+parser_version 的 SHA-256
  diagnostic_kind TEXT NOT NULL,   -- retry_observed|failure_observed|timeout_observed|router_error|mcp_lifecycle|quality
  evidence_level TEXT NOT NULL,    -- direct|inferred|unlinked
  status TEXT NOT NULL,            -- observed|resolved|unknown
  project_id TEXT,
  project_name TEXT,
  thread_id TEXT,
  turn_id TEXT,
  call_id TEXT,
  related_event_id TEXT,           -- 仅 direct/唯一 inferred 才允许填写
  retry_of TEXT,
  diagnostic_code TEXT,            -- 白名单代码，如 responses_retry
  retry_index INTEGER,
  candidate_count INTEGER NOT NULL DEFAULT 0, -- 关联候选数（P2-B）
  timestamp TEXT,
  timestamp_confidence TEXT,
  raw_source TEXT NOT NULL,        -- logs_2
  raw_ref TEXT NOT NULL,           -- JSON：{source,kind,file,table,row_id}，不含路径
  source_identity TEXT NOT NULL,
  parser_version TEXT NOT NULL,
  scanned_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_diag_kind ON diagnostics(diagnostic_kind, evidence_level);
CREATE INDEX IF NOT EXISTS idx_diag_thread ON diagnostics(thread_id);
-- SQLite 类源的稳定三元组游标（ts, ts_nanos, row_id）
CREATE TABLE IF NOT EXISTS source_cursors (
  source_name TEXT PRIMARY KEY,  -- logs
  source_identity TEXT NOT NULL, -- st_dev:st_ino
  last_ts INTEGER NOT NULL,
  last_ts_nanos INTEGER NOT NULL,
  last_row_id INTEGER NOT NULL,
  rows_read INTEGER NOT NULL DEFAULT 0, -- 该源累计读取行数（含重扫后重置）
  context_version TEXT NOT NULL,        -- 写入时的 parser_version
  updated_at TEXT NOT NULL
);
-- V3-A：数据源探测报告（PRD-V3 §4.2）
CREATE TABLE IF NOT EXISTS source_probe_reports (
  id TEXT PRIMARY KEY,
  probe_id TEXT NOT NULL,        -- 探测批次 ID
  category TEXT NOT NULL,        -- skills | plugins | browser_events
  path_category TEXT NOT NULL,   -- primary | fallback | user_defined
  status TEXT NOT NULL,          -- active | available | missing | unreadable
  manifest_count INTEGER NOT NULL DEFAULT 0,
  last_modified TEXT,            -- ISO-8601
  probed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_probe_reports_category ON source_probe_reports(category, probed_at);
CREATE INDEX IF NOT EXISTS idx_probe_reports_probe_id ON source_probe_reports(probe_id);
-- V3-B：能力清单投影（PRD-V3 §5.2）
CREATE TABLE IF NOT EXISTS capability_inventory (
  id TEXT PRIMARY KEY,
  capability_type TEXT NOT NULL,    -- skill | plugin
  name TEXT NOT NULL,               -- 脱敏名称
  version TEXT,                     -- 版本
  provider TEXT,                    -- provider
  source_category TEXT NOT NULL,    -- primary | fallback | user_defined
  manifest_hash TEXT,               -- manifest 内容 SHA-256
  installed_at TEXT,                -- 首次发现时间
  last_seen_at TEXT,                -- 最近观测时间
  usage_status TEXT NOT NULL,       -- observed | installed_only | unsupported
  call_count INTEGER NOT NULL DEFAULT 0,  -- 观测到的调用次数
  evidence_level TEXT NOT NULL      -- direct | inferred | unlinked | installed | unsupported
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_capability_unique 
ON capability_inventory(capability_type, name, version, provider);
CREATE INDEX IF NOT EXISTS idx_capability_type ON capability_inventory(capability_type, usage_status);
CREATE INDEX IF NOT EXISTS idx_capability_last_seen ON capability_inventory(last_seen_at);
-- V3.3-A：Prompt 脱敏摘要事实（PRD-V3.3 §3）；仅 digest 模式写入，正文永不落库
CREATE TABLE IF NOT EXISTS prompt_facts (
  id TEXT PRIMARY KEY,
  dedupe_key TEXT NOT NULL UNIQUE, -- source+file_identity+raw_line 的 SHA-256（幂等）
  thread_id TEXT,
  turn_id TEXT,
  timestamp TEXT,
  prompt_hash TEXT NOT NULL,
  char_count INTEGER NOT NULL,
  token_estimate INTEGER NOT NULL,
  structure_json TEXT NOT NULL,    -- 布尔/计数标签，不含任何原文片段
  source TEXT NOT NULL,            -- rollout
  raw_file TEXT,
  raw_line INTEGER,
  file_identity TEXT NOT NULL,
  evidence_level TEXT NOT NULL,    -- direct（源事件明确标记为用户消息）
  timestamp_confidence TEXT NOT NULL,
  parser_version TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_prompt_facts_thread ON prompt_facts(thread_id);
CREATE INDEX IF NOT EXISTS idx_prompt_facts_turn ON prompt_facts(turn_id);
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
    def __init__(self, path: str, *, check_same_thread: bool = True):
        """check_same_thread=False 仅供 serve 多线程模式使用（调用方必须外加锁串行化）。"""
        self.path = path
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        try:
            self.conn = sqlite3.connect(path, check_same_thread=check_same_thread)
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
        dcols = {r[1] for r in self.conn.execute("PRAGMA table_info(diagnostics)")}
        if "candidate_count" not in dcols:
            self.conn.execute(
                "ALTER TABLE diagnostics ADD COLUMN candidate_count INTEGER NOT NULL DEFAULT 0"
            )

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
        # Defensive cleanup may converge on the same store more than once.
        # Idempotence prevents cleanup from masking the original result and
        # releases SQLite handles reliably on Windows.
        conn, self.conn = self.conn, None
        if conn is not None:
            conn.close()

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
        rows = self.conn.execute(
            "SELECT parser_version FROM events UNION SELECT parser_version FROM diagnostics"
        ).fetchall()
        return sorted({r[0] for r in rows})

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
            self.conn.execute("DELETE FROM prompt_facts WHERE file_identity=?", (file_identity,))
            self.conn.execute("DELETE FROM scan_cursors WHERE file_name=?", (file_name,))

    def delete_all_rollout_data(self) -> None:
        """--full：删除全部 rollout 来源数据与游标（调用方负责包入外层事务）。"""
        with self.atomic():
            self.conn.execute("DELETE FROM events WHERE source='rollout'")
            self.conn.execute("DELETE FROM parse_errors")
            self.conn.execute("DELETE FROM prompt_facts WHERE source='rollout'")
            self.conn.execute("DELETE FROM scan_cursors")

    # ---- Phase 2：诊断投影与 SQLite 源游标 ----

    _DIAG_COLUMNS = (
        "id", "dedupe_key", "diagnostic_kind", "evidence_level", "status",
        "project_id", "project_name", "thread_id", "turn_id", "call_id",
        "related_event_id", "retry_of", "diagnostic_code", "retry_index",
        "candidate_count", "timestamp", "timestamp_confidence", "raw_source", "raw_ref",
        "source_identity", "parser_version", "scanned_at",
    )

    def insert_diagnostics(self, diags: list[Diagnostic]) -> tuple[int, int]:
        """批量 INSERT OR IGNORE；返回 (inserted, skipped)。dedupe_key 保证幂等。"""
        if not diags:
            return (0, 0)
        now = _now()
        rows = [
            (
                d.id, d.dedupe_key(), d.diagnostic_kind, d.evidence_level, d.status,
                d.project_id, d.project_name, d.thread_id, d.turn_id, d.call_id,
                d.related_event_id, d.retry_of, d.diagnostic_code, d.retry_index,
                d.candidate_count, d.timestamp, d.timestamp_confidence,
                d.raw_source, d.raw_ref_json(),
                d.source_identity, d.parser_version, now,
            )
            for d in diags
        ]
        with self.atomic():
            cur = self.conn.executemany(
                f"INSERT OR IGNORE INTO diagnostics({', '.join(self._DIAG_COLUMNS)}) "
                f"VALUES({', '.join('?' for _ in self._DIAG_COLUMNS)})",
                rows,
            )
        inserted = max(cur.rowcount or 0, 0)
        return (inserted, len(rows) - inserted)

    def get_source_cursor(self, source_name: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT source_identity, last_ts, last_ts_nanos, last_row_id,"
            " rows_read, context_version, updated_at"
            " FROM source_cursors WHERE source_name=?",
            (source_name,),
        ).fetchone()

    def set_source_cursor(
        self,
        source_name: str,
        identity: str,
        last_ts: int,
        last_ts_nanos: int,
        last_row_id: int,
        rows_read: int,
        context_version: str,
    ) -> None:
        with self.atomic():
            self.conn.execute(
                "INSERT INTO source_cursors"
                "(source_name, source_identity, last_ts, last_ts_nanos, last_row_id,"
                " rows_read, context_version, updated_at) VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(source_name) DO UPDATE SET"
                " source_identity=excluded.source_identity, last_ts=excluded.last_ts,"
                " last_ts_nanos=excluded.last_ts_nanos, last_row_id=excluded.last_row_id,"
                " rows_read=excluded.rows_read, context_version=excluded.context_version,"
                " updated_at=excluded.updated_at",
                (
                    source_name, identity, last_ts, last_ts_nanos, last_row_id,
                    rows_read, context_version, _now(),
                ),
            )

    def delete_source_data(self, source_name: str, raw_source: str) -> None:
        """源替换/版本不兼容：删除该源的诊断与游标（调用方负责包入外层事务）。"""
        with self.atomic():
            self.conn.execute("DELETE FROM diagnostics WHERE raw_source=?", (raw_source,))
            self.conn.execute("DELETE FROM source_cursors WHERE source_name=?", (source_name,))

    def delete_all_source_data(self) -> None:
        """--full：删除全部 SQLite 源的诊断与游标。"""
        with self.atomic():
            self.conn.execute("DELETE FROM diagnostics")
            self.conn.execute("DELETE FROM source_cursors")

    def diagnostic_counts_by_level(self) -> dict[str, int]:
        return {
            r[0]: r[1]
            for r in self.conn.execute(
                "SELECT evidence_level, COUNT(*) FROM diagnostics GROUP BY evidence_level"
            )
        }

    def diagnostic_counts_by_kind(self) -> dict[str, int]:
        return {
            r[0]: r[1]
            for r in self.conn.execute(
                "SELECT diagnostic_kind, COUNT(*) FROM diagnostics GROUP BY diagnostic_kind"
            )
        }

    # ---- P2-B 诊断关联查询 ----

    def find_events_by_call_id(self, call_id: str, limit: int = 2) -> list[sqlite3.Row]:
        """call_id 查 tool_call_started；同一调用天然有 started+finished 两行，
        只看 started 才能用行数判断候选唯一性。"""
        return self.conn.execute(
            "SELECT id, thread_id, turn_id, project_id, project_name, event_type"
            " FROM events WHERE call_id=? AND event_type='tool_call_started'"
            " ORDER BY timestamp LIMIT ?",
            (call_id, limit),
        ).fetchall()

    def find_events_by_turn_id(self, turn_id: str, limit: int = 2) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT id, thread_id, turn_id, project_id, project_name, event_type"
            " FROM events WHERE turn_id=? ORDER BY timestamp LIMIT ?",
            (turn_id, limit),
        ).fetchall()

    def find_turn_candidates_at(self, thread_id: str, ts_iso: str) -> list[sqlite3.Row]:
        """thread 内容纳 ts_iso 的回合候选：start ≤ ts ≤ end（未结束回合开口）。"""
        rows = self.conn.execute(
            "SELECT turn_id, thread_id, project_id, project_name,"
            " MIN(CASE WHEN event_type='turn_started' THEN timestamp END) AS start_ts,"
            " MAX(CASE WHEN event_type='turn_finished' THEN timestamp END) AS end_ts"
            " FROM events WHERE thread_id=? AND turn_id IS NOT NULL GROUP BY turn_id",
            (thread_id,),
        ).fetchall()
        return [
            r for r in rows
            if r["start_ts"] is not None
            and r["start_ts"] <= ts_iso
            and (r["end_ts"] is None or ts_iso <= r["end_ts"])
        ]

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
        """删除项目事实及全部可重建 V3 清单，避免保留过期派生数据。"""
        with self.atomic():
            thread_ids = [
                r[0]
                for r in self.conn.execute(
                    "SELECT DISTINCT thread_id FROM events"
                    " WHERE project_id=? AND thread_id IS NOT NULL",
                    (project_id,),
                )
            ]
            event_cur = self.conn.execute("DELETE FROM events WHERE project_id=?", (project_id,))
            diag_cur = self.conn.execute(
                "DELETE FROM diagnostics WHERE project_id=?", (project_id,)
            )
            prompt_deleted = 0
            for tid in thread_ids:
                cur = self.conn.execute("DELETE FROM prompt_facts WHERE thread_id=?", (tid,))
                prompt_deleted += max(cur.rowcount or 0, 0)
            inventory_cur = self.conn.execute("DELETE FROM capability_inventory")
            probe_cur = self.conn.execute("DELETE FROM source_probe_reports")
        return sum(max(cur.rowcount or 0, 0)
                   for cur in (event_cur, diag_cur, inventory_cur, probe_cur)) + prompt_deleted

    def delete_before(self, iso_utc: str) -> int:
        with self.atomic():
            cur = self.conn.execute("DELETE FROM events WHERE timestamp < ?", (iso_utc,))
            self.conn.execute("DELETE FROM parse_errors WHERE scanned_at < ?", (iso_utc,))
            self.conn.execute(
                "DELETE FROM diagnostics WHERE timestamp IS NOT NULL AND timestamp < ?",
                (iso_utc,),
            )
            self.conn.execute(
                "DELETE FROM prompt_facts WHERE timestamp IS NOT NULL AND timestamp < ?",
                (iso_utc,),
            )
            inventory_cur = self.conn.execute("DELETE FROM capability_inventory")
            probe_cur = self.conn.execute("DELETE FROM source_probe_reports")
        return max(cur.rowcount or 0, 0) + max(inventory_cur.rowcount or 0, 0) + max(probe_cur.rowcount or 0, 0)

    # ---- V3.3-A：Prompt 脱敏摘要事实 ----

    _PROMPT_FACT_COLUMNS = (
        "id", "dedupe_key", "thread_id", "turn_id", "timestamp", "prompt_hash",
        "char_count", "token_estimate", "structure_json", "source", "raw_file",
        "raw_line", "file_identity", "evidence_level", "timestamp_confidence",
        "parser_version", "created_at",
    )

    def insert_prompt_facts(self, facts: list[dict]) -> tuple[int, int]:
        """批量 INSERT OR IGNORE；返回 (inserted, skipped)。dedupe_key 保证幂等。"""
        if not facts:
            return (0, 0)
        now = _now()
        rows = [
            (
                f["id"], f["dedupe_key"], f["thread_id"], f["turn_id"], f["timestamp"],
                f["prompt_hash"], f["char_count"], f["token_estimate"], f["structure_json"],
                f["source"], f["raw_file"], f["raw_line"], f["file_identity"],
                f["evidence_level"], f["timestamp_confidence"], f["parser_version"], now,
            )
            for f in facts
        ]
        with self.atomic():
            cur = self.conn.executemany(
                f"INSERT OR IGNORE INTO prompt_facts({', '.join(self._PROMPT_FACT_COLUMNS)}) "
                f"VALUES({', '.join('?' for _ in self._PROMPT_FACT_COLUMNS)})",
                rows,
            )
        inserted = max(cur.rowcount or 0, 0)
        return (inserted, len(rows) - inserted)

    def prompt_facts_for_thread(self, thread_id: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM prompt_facts WHERE thread_id=? ORDER BY timestamp, id",
            (thread_id,),
        ).fetchall()

    def prompt_summary(self, thread_id: str) -> dict:
        """会话级 prompt 摘要（PRD-V3.3 §4）：只聚合脱敏元数据。"""
        import json as _json
        rows = self.prompt_facts_for_thread(thread_id)
        total_chars = sum(r["char_count"] for r in rows)
        total_tokens = sum(r["token_estimate"] for r in rows)
        tags: dict[str, int] = {}
        sensitive: dict[str, int] = {}
        turns: dict[str, dict] = {}
        for r in rows:
            try:
                structure = _json.loads(r["structure_json"])
            except ValueError:
                structure = {}
            for key in ("has_code_block", "has_url", "has_error_stack", "has_path"):
                if structure.get(key):
                    tags[key] = tags.get(key, 0) + 1
            for label, n in (structure.get("sensitive") or {}).items():
                sensitive[label] = sensitive.get(label, 0) + int(n)
            turn_key = r["turn_id"] or ""
            bucket = turns.setdefault(turn_key, {"turn_id": r["turn_id"], "count": 0})
            bucket["count"] += 1
        timestamps = [r["timestamp"] for r in rows if r["timestamp"]]
        return {
            "thread_id": thread_id,
            "message_count": len(rows),
            "char_total": total_chars,
            "token_estimate_total": total_tokens,
            "structure_tags": tags,
            "sensitive_labels": sensitive,
            "turns": sorted(turns.values(), key=lambda t: (t["turn_id"] or "")),
            "first_at": min(timestamps) if timestamps else None,
            "last_at": max(timestamps) if timestamps else None,
        }

    def prompt_fact_count(self) -> int:
        return self.count("prompt_facts")

    def prompt_delete(
        self, thread_id: str | None = None, before: str | None = None
    ) -> int:
        """按会话/时间范围删除 prompt 事实（PRD-V3.3 §5 prompt purge）。"""
        cond, params = [], []
        if thread_id is not None:
            cond.append("thread_id=?")
            params.append(thread_id)
        if before is not None:
            cond.append("timestamp IS NOT NULL AND timestamp < ?")
            params.append(before)
        if not cond:
            raise ValueError("prompt_delete 需要 thread_id 或 before")
        with self.atomic():
            cur = self.conn.execute(
                "DELETE FROM prompt_facts WHERE " + " AND ".join(cond), tuple(params)
            )
        return max(cur.rowcount or 0, 0)

    def purge(self) -> None:
        """只清空 observer 自己的数据，不触碰任何 Codex 文件。"""
        with self.atomic():
            for table in (
                "events", "parse_errors", "scan_cursors",
                "diagnostics", "source_cursors", "meta",
                "source_probe_reports", "capability_inventory",
                "prompt_facts",
            ):
                self.conn.execute(f"DELETE FROM {table}")

    # ---- V3-A：数据源探测报告 ----

    def insert_probe_report(self, report: "ProbeReport") -> str:
        """插入探测报告，返回报告 ID。"""
        import uuid
        report_id = uuid.uuid4().hex
        with self.atomic():
            self.conn.execute(
                "INSERT INTO source_probe_reports"
                "(id, probe_id, category, path_category, status, manifest_count,"
                " last_modified, probed_at) VALUES(?,?,?,?,?,?,?,?)",
                (
                    report_id,
                    report.probe_id,
                    report.category,
                    report.path_category,
                    report.status,
                    report.manifest_count,
                    report.last_modified,
                    report.probed_at,
                ),
            )
        return report_id

    def get_latest_probe_report(self, category: str) -> sqlite3.Row | None:
        """获取指定类别的最新探测报告。"""
        return self.conn.execute(
            "SELECT * FROM source_probe_reports WHERE category=?"
            " ORDER BY probed_at DESC LIMIT 1",
            (category,),
        ).fetchone()

    def get_probe_reports_by_probe_id(self, probe_id: str) -> list[sqlite3.Row]:
        """获取指定批次的所有探测报告。"""
        return self.conn.execute(
            "SELECT * FROM source_probe_reports WHERE probe_id=? ORDER BY category",
            (probe_id,),
        ).fetchall()

    # ---- V3-B：能力清单 ----

    def capability_list(
        self,
        capability_type: str | None = None,
        provider: str | None = None,
        usage_status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[sqlite3.Row]:
        """查询能力清单。"""
        sql = "SELECT * FROM capability_inventory WHERE 1=1"
        params: list = []
        if capability_type is not None:
            sql += " AND capability_type=?"
            params.append(capability_type)
        if provider is not None:
            sql += " AND provider=?"
            params.append(provider)
        if usage_status is not None:
            sql += " AND usage_status=?"
            params.append(usage_status)
        sql += " ORDER BY last_seen_at DESC NULLS LAST, name LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        return self.conn.execute(sql, tuple(params)).fetchall()

    def capability_count(
        self,
        capability_type: str | None = None,
        provider: str | None = None,
        usage_status: str | None = None,
    ) -> int:
        """能力清单总数。"""
        sql = "SELECT COUNT(*) FROM capability_inventory WHERE 1=1"
        params: list = []
        if capability_type is not None:
            sql += " AND capability_type=?"
            params.append(capability_type)
        if provider is not None:
            sql += " AND provider=?"
            params.append(provider)
        if usage_status is not None:
            sql += " AND usage_status=?"
            params.append(usage_status)
        return self.conn.execute(sql, tuple(params)).fetchone()[0]

    def capability_get(self, capability_id: str) -> sqlite3.Row | None:
        """按 ID 获取能力。"""
        return self.conn.execute(
            "SELECT * FROM capability_inventory WHERE id=?",
            (capability_id,),
        ).fetchone()

    def capability_update_observed(
        self,
        capability_type: str,
        name: str,
        version: str | None,
        provider: str | None,
        evidence_level: str,
    ) -> None:
        """更新能力为已观测（调用事实）。

        只在证据等级为 direct 或 inferred 时调用。
        """
        if evidence_level not in ("direct", "inferred"):
            return
        now = _now()
        with self.atomic():
            self.conn.execute(
                "UPDATE capability_inventory"
                " SET usage_status='observed', last_seen_at=?, call_count=call_count+1,"
                " evidence_level=?"
                " WHERE capability_type=? AND name=? AND version IS ? AND provider IS ?",
                (now, evidence_level, capability_type, name, version, provider),
            )

    def db_size_bytes(self) -> int:
        try:
            return os.path.getsize(self.path)
        except OSError:
            return 0


class StoreError(Exception):
    """observer 库不可写等致命错误（退出码 1）。"""
