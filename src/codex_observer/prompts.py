"""V3.3-A：Prompt 脱敏摘要（digest）计算（PRD-V3.3 §1.2/§6）。

只在用户明确开启 digest/raw_local 后被扫描器调用；输入正文不出本进程，
输出只含不可逆哈希、长度与布尔/计数标签，绝不保存匹配文本或原文片段。
不调用网络，不访问任何外部服务。
"""

from __future__ import annotations

import hashlib
import math
import re

# ---- 结构标签（§1.2）：只保存布尔 ----

_CODE_BLOCK_RE = re.compile(r"```")
_URL_RE = re.compile(r"https?://", re.I)
_ERROR_STACK_RE = re.compile(r"(Traceback \(most recent call last\)|^\s+at .+\(.*:\d+\)|panic:)", re.M)
_PATH_STYLE_RE = re.compile(r"(?:^|\s)/[\w.\-]+/|(?:^|\s)[A-Za-z]:\\", re.M)

# ---- 高风险模式（§6）：只保存布尔标签与计数，不保存匹配文本 ----

_SENSITIVE_PATTERNS: dict[str, re.Pattern[str]] = {
    "api_key": re.compile(r"(?i)(api[_-]?key|apikey)\s*[:=]\s*['\"]?[\w\-]{8,}"),
    "bearer_token": re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{10,}"),
    "cookie": re.compile(r"(?i)(cookie|set-cookie)\s*[:=]"),
    "password": re.compile(r"(?i)(password|passwd|pwd)\s*[:=]\s*\S+"),
    "private_key": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |PGP )?PRIVATE KEY-----"),
    "jwt": re.compile(r"eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{4,}"),
    "connection_string": re.compile(r"(?i)(mongodb|postgres|mysql|redis|amqp)://\S+"),
    "email": re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"),
    "phone": re.compile(r"(?<!\d)(?:\+\d[\d \-]{7,14}\d|\d{3}[ \-]\d[\d \-]{5,12}\d)(?!\d)"),
}


def estimate_tokens(text: str) -> int:
    """粗略估算 token 数（约 4 字符/token），仅用于量级展示。"""
    return max(1, math.ceil(len(text) / 4)) if text else 0


def digest_prompt(text: str) -> dict:
    """正文 -> 脱敏摘要。返回结构只含哈希、整数与布尔，可安全落库。"""
    structure = {
        "has_code_block": bool(_CODE_BLOCK_RE.search(text)),
        "has_url": bool(_URL_RE.search(text)),
        "has_error_stack": bool(_ERROR_STACK_RE.search(text)),
        "has_path": bool(_PATH_STYLE_RE.search(text)),
    }
    sensitive: dict[str, int] = {}
    for label, pattern in _SENSITIVE_PATTERNS.items():
        count = len(pattern.findall(text))
        if count:
            sensitive[label] = count
    structure["sensitive"] = sensitive
    structure["sensitive_total"] = sum(sensitive.values())
    return {
        "prompt_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "char_count": len(text),
        "token_estimate": estimate_tokens(text),
        "structure": structure,
    }


# ---- V3.3-C：raw_local 独立本地存储（PRD-V3.3 §1.3/§3/§6） ----
#
# 原文绝不进入 events/diagnostics/prompt_facts/搜索索引/普通导出；
# 独立 SQLite 文件，文件权限 0600、目录 0700，仅当前用户可读写。

import os  # noqa: E402
import sqlite3  # noqa: E402
import uuid  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402

_RAW_SCHEMA = """
CREATE TABLE IF NOT EXISTS prompt_raw (
  id TEXT PRIMARY KEY,
  dedupe_key TEXT NOT NULL UNIQUE,  -- source+file_identity+raw_line（与 prompt_facts 对齐幂等）
  thread_id TEXT,
  turn_id TEXT,
  role TEXT NOT NULL DEFAULT 'user',
  timestamp TEXT,
  prompt_hash TEXT NOT NULL,        -- 与 prompt_facts 对齐，便于核对
  body TEXT NOT NULL,               -- 原文，仅此表持有
  source TEXT NOT NULL,
  raw_file TEXT,
  raw_line INTEGER,
  file_identity TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_prompt_raw_thread ON prompt_raw(thread_id, turn_id);
"""


def raw_store_path(database_path: str) -> str:
    """raw 库与主库同目录、独立文件（不参与普通导出/搜索）。"""
    return os.path.join(os.path.dirname(os.path.abspath(database_path)), "prompts.sqlite")


class RawPromptStore:
    """raw_local 原文隔离存储。调用方负责只在 recording.prompt=raw_local 时打开。"""

    def __init__(self, path: str):
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
            os.chmod(parent, 0o700)
        self.path = path
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(_RAW_SCHEMA)
        columns = {row[1] for row in self.conn.execute("PRAGMA table_info(prompt_raw)")}
        if "role" not in columns:
            self.conn.execute("ALTER TABLE prompt_raw ADD COLUMN role TEXT NOT NULL DEFAULT 'user'")
        os.chmod(path, 0o600)  # 用户私有（§6）

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "RawPromptStore":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def insert(self, fact: dict, body: str) -> bool:
        """写入原文；dedupe_key 幂等。返回是否新插入。"""
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO prompt_raw"
            "(id, dedupe_key, thread_id, turn_id, role, timestamp, prompt_hash, body,"
            " source, raw_file, raw_line, file_identity, created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                uuid.uuid4().hex, fact["dedupe_key"], fact["thread_id"], fact["turn_id"],
                fact.get("role", "user"),
                fact["timestamp"], fact["prompt_hash"], body, fact["source"],
                fact["raw_file"], fact["raw_line"], fact["file_identity"], now,
            ),
        )
        self.conn.commit()
        return (cur.rowcount or 0) > 0

    def get_by_turn(self, thread_id: str, turn_id: str) -> list[sqlite3.Row]:
        """按会话+Turn 精确取原文（§5：不允许模糊搜索/批量导出/跨项目查询）。"""
        return self.conn.execute(
            "SELECT id, thread_id, turn_id, role, timestamp, prompt_hash, body, raw_file, raw_line"
            " FROM prompt_raw WHERE thread_id=? AND turn_id=? ORDER BY timestamp, id",
            (thread_id, turn_id),
        ).fetchall()

    def has_thread(self, thread_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM prompt_raw WHERE thread_id=? LIMIT 1", (thread_id,)
        ).fetchone()
        return row is not None

    def summary_for_thread(self, thread_id: str) -> dict:
        """Return body-free conversation facts for a raw_local session."""
        rows = self.conn.execute(
            "SELECT turn_id, COUNT(*) AS count, MIN(timestamp) AS first_at, "
            "MAX(timestamp) AS last_at, SUM(LENGTH(body)) AS char_total "
            "FROM prompt_raw WHERE thread_id=? GROUP BY turn_id ORDER BY first_at, turn_id",
            (thread_id,),
        ).fetchall()
        return {
            "message_count": sum(r["count"] for r in rows),
            "char_total": sum(r["char_total"] or 0 for r in rows),
            "token_estimate_total": 0,
            "first_at": rows[0]["first_at"] if rows else None,
            "last_at": rows[-1]["last_at"] if rows else None,
            "turns": [
                {"turn_id": r["turn_id"], "count": r["count"],
                 "first_at": r["first_at"], "last_at": r["last_at"]}
                for r in rows if r["turn_id"]
            ],
        }

    def count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM prompt_raw").fetchone()[0]

    def delete(self, thread_id: str | None = None, before: str | None = None, *, event_time: bool = False) -> int:
        cond, params = [], []
        if thread_id is not None:
            cond.append("thread_id=?")
            params.append(thread_id)
        if before is not None:
            cond.append(("timestamp IS NOT NULL AND timestamp < ?") if event_time else "created_at < ?")
            params.append(before)
        where = (" WHERE " + " AND ".join(cond)) if cond else ""
        cur = self.conn.execute(f"DELETE FROM prompt_raw{where}", tuple(params))
        self.conn.commit()
        return max(cur.rowcount or 0, 0)

    def delete_file_identity(self, file_identity: str) -> int:
        cur = self.conn.execute("DELETE FROM prompt_raw WHERE file_identity=?", (file_identity,))
        self.conn.commit()
        return max(cur.rowcount or 0, 0)

    def delete_all_rollout(self) -> int:
        cur = self.conn.execute("DELETE FROM prompt_raw WHERE source='rollout'")
        self.conn.commit()
        return max(cur.rowcount or 0, 0)

    def delete_threads(self, thread_ids: list[str]) -> int:
        ids = [x for x in thread_ids if isinstance(x, str) and x]
        if not ids:
            return 0
        marks = ",".join("?" for _ in ids)
        cur = self.conn.execute(f"DELETE FROM prompt_raw WHERE thread_id IN ({marks})", tuple(ids))
        self.conn.commit()
        return max(cur.rowcount or 0, 0)

    def enforce_retention(self, retention_days: int) -> int:
        """保留期清理（§1.3）；0 表示跟随数据库生命周期，不自动清理。"""
        if retention_days <= 0:
            return 0
        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=retention_days)
        ).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        return self.delete(before=cutoff)

    def purge(self) -> None:
        self.conn.execute("DELETE FROM prompt_raw")
        self.conn.commit()


def open_raw_store(cfg) -> RawPromptStore | None:
    """仅 raw_local 模式返回打开的原文库，其他模式返回 None（绝不创建文件）。"""
    if getattr(cfg, "recording_prompt", "disabled") != "raw_local":
        return None
    return RawPromptStore(raw_store_path(cfg.database))
