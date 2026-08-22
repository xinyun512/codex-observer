"""logs_2.sqlite 只读适配器（PHASE-2-PLAN §2，P2-A 切片）。

安全约束：
- 仅以 mode=ro&immutable=1 打开：不写事务、不触发 WAL/SHM、不建索引；
- 扫描只读白名单列；feedback_log_body 仅供诊断引擎提取安全原子后即弃，
  正文绝不写入 observer 库；raw show / quality 只读元数据列（不含正文）；
- 增量游标为 (ts, ts_nanos, id) 稳定三元组，不使用自增 id 单列；
- 源替换（inode 变化）或时间轴回退（库尾 < 游标）时清该源数据并从 0 重扫；
- 读取中途遇到损坏（Codex 并发写入中的不可快照读）不推进游标，下轮重试。

P2-A 只交付"安全读取 + 通用游标 + 源健康统计"，诊断表为空壳；
retry/timeout/router 规则在 P2-B 落地。
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from .. import PARSER_VERSION
from ..diagnostics import DiagnosticEngine
from ..model import SOURCE_LOGS
from ..store import EventStore

SOURCE_NAME = "logs"  # CLI --source 与 source_cursors.source_name 用名
RAW_SOURCE = SOURCE_LOGS  # diagnostics.raw_source / raw_ref.source 冻结值
LOGS_TABLE = "logs"

# 白名单列。feedback_log_body 仅供诊断引擎对白名单 target 做安全原子提取
# （UUID/整数/不透明 ID/类型签名），提取后即弃，正文绝不写入 observer 库。
READ_COLUMNS = (
    "id", "ts", "ts_nanos", "level", "target",
    "thread_id", "module_path", "file", "line",
    "feedback_log_body",
)

# raw show / quality report 的元数据列：绝不含 feedback_log_body（PHASE-2-PLAN §4）
META_COLUMNS = ("id", "ts", "ts_nanos", "level", "target", "module_path", "file", "line")


def source_row_count(path: str) -> int:
    """源库 logs 表总行数（只读快照口径，quality 游标延迟用）。"""
    conn = connect_readonly(path)
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {LOGS_TABLE}").fetchone()[0]
    finally:
        conn.close()


def read_row_metadata(path: str, row_id: int) -> dict | None:
    """raw show：仅返回白名单元数据列，正文列绝不 SELECT（PHASE-2-PLAN §4）。"""
    conn = connect_readonly(path)
    try:
        row = conn.execute(
            f"SELECT {', '.join(META_COLUMNS)} FROM {LOGS_TABLE} WHERE id=?", (row_id,)
        ).fetchone()
        return dict(row) if row is not None else None
    finally:
        conn.close()


@dataclass
class LogsScanStats:
    path: str = ""
    error: str | None = None  # 设置即视为本次源不可用（CLI 转警告退出码 2）
    replaced: bool = False  # 源替换/版本不兼容/时间轴回退触发重扫
    rescan_reason: str = ""
    rows_read: int = 0  # 本次扫描读取的行数
    rows_skipped: int = 0  # ts/id 为 NULL 等无法定位游标的行
    rows_total: int = 0  # 该源累计读取行数（重扫后重置）
    diagnostics_inserted: int = 0
    diag_level_counts: dict[str, int] = field(default_factory=dict)  # 诊断证据等级分布
    level_counts: dict[str, int] = field(default_factory=dict)
    target_counts: dict[str, int] = field(default_factory=dict)
    cursor: tuple[int, int, int] | None = None  # 扫描结束时的三元组


def file_identity(path: str) -> str:
    st = os.stat(path)
    return f"{st.st_dev}:{st.st_ino}"


def connect_readonly(path: str) -> sqlite3.Connection:
    """mode=ro&immutable=1：只读快照，不触碰 WAL/SHM。"""
    uri = Path(path).absolute().as_uri() + "?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _tail_cursor(conn: sqlite3.Connection) -> tuple[int, int, int] | None:
    row = conn.execute(
        f"SELECT ts, ts_nanos, id FROM {LOGS_TABLE}"
        " ORDER BY ts DESC, ts_nanos DESC, id DESC LIMIT 1"
    ).fetchone()
    if row is None or row["ts"] is None or row["ts_nanos"] is None or row["id"] is None:
        return None
    return (row["ts"], row["ts_nanos"], row["id"])


def scan_logs(store: EventStore, path: str, *, full: bool = False) -> LogsScanStats:
    """增量扫描 logs 表；任何失败只影响本源，不阻塞其他源。"""
    stats = LogsScanStats(path=path)
    if not os.path.isfile(path):
        stats.error = "文件不存在"
        return stats

    try:
        identity = file_identity(path)
    except OSError as exc:
        stats.error = f"无法 stat: {exc}"
        return stats

    cursor_row = store.get_source_cursor(SOURCE_NAME)
    cursor: tuple[int, int, int] | None = None
    prior_total = 0
    rescan = full
    reason = "full" if full else ""
    if cursor_row is not None and not rescan:
        if cursor_row["source_identity"] != identity:
            rescan, reason = True, "源文件已替换"
        elif cursor_row["context_version"] != PARSER_VERSION:
            rescan, reason = True, "解析版本不兼容"
        else:
            cursor = (cursor_row["last_ts"], cursor_row["last_ts_nanos"], cursor_row["last_row_id"])
            prior_total = cursor_row["rows_read"]

    try:
        conn = connect_readonly(path)
    except sqlite3.Error as exc:
        stats.error = f"无法只读打开: {exc}"
        return stats

    try:
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({LOGS_TABLE})")}
        if not cols:
            stats.error = f"{LOGS_TABLE} 表不存在"
            return stats
        missing = [c for c in READ_COLUMNS if c not in cols]
        if missing:
            stats.error = f"{LOGS_TABLE} 表缺少列: {', '.join(missing)}"
            return stats

        if cursor is not None:
            # 时间轴回退检测：库尾早于游标 → 视为替换（PHASE-2-PLAN §7）
            tail = _tail_cursor(conn)
            if tail is None or tail < cursor:
                rescan, reason, cursor = True, "时间轴回退", None

        if rescan:
            store.delete_source_data(SOURCE_NAME, RAW_SOURCE)
            cursor, prior_total = None, 0
            stats.replaced = True
            stats.rescan_reason = reason

        sql = f"SELECT {', '.join(READ_COLUMNS)} FROM {LOGS_TABLE}"
        params: tuple = ()
        if cursor is not None:
            sql += " WHERE (ts, ts_nanos, id) > (?, ?, ?)"
            params = cursor
        sql += " ORDER BY ts, ts_nanos, id"

        last = cursor
        engine = None
        try:
            engine = DiagnosticEngine(store, identity)
            for row in conn.execute(sql, params):
                if row["ts"] is None or row["id"] is None:
                    # 无法定位游标的行：跳过不计入，待 P2-C 质量报告统计
                    stats.rows_skipped += 1
                    continue
                stats.rows_read += 1
                level = row["level"] or "<none>"
                target = row["target"] or "<none>"
                stats.level_counts[level] = stats.level_counts.get(level, 0) + 1
                stats.target_counts[target] = stats.target_counts.get(target, 0) + 1
                last = (row["ts"], row["ts_nanos"] or 0, row["id"])
                engine.process(row)
            engine.flush()
        except sqlite3.Error as exc:
            # 并发写入中的不可快照读：不推进游标，下轮重试（PHASE-2-PLAN §7）
            stats.error = f"读取中断（未推进游标，下轮重试）: {exc}"
            return stats

        stats.cursor = last
        stats.rows_total = prior_total + stats.rows_read
        if engine is not None:
            stats.diagnostics_inserted = engine.inserted
            stats.diag_level_counts = engine.level_counts
        if last is not None:
            store.set_source_cursor(
                SOURCE_NAME, identity, last[0], last[1], last[2],
                stats.rows_total, PARSER_VERSION,
            )
    finally:
        conn.close()
    return stats
