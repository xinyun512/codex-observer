"""F1-F9 脱敏 fixture：由代码从结构模板合成（结构保真，内容替换为占位符）。

结构锚定 2026-08-19 本机 rollout 格式（DATA-SOURCES §3）：
- 信封 {"timestamp", "type", "payload"}；
- function_call/custom_tool_call 系列在顶层 response_item 下；
- task_started/task_complete/turn_aborted/mcp_tool_call_end 在顶层 event_msg 下；
- session_meta/turn_context/world_state/compacted 为顶层类型。
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid as uuid_mod
from pathlib import Path

T = "2026-08-19T09:{:02d}:{:02d}.{:03d}Z"


def ts(minute: int, second: int = 0, ms: int = 0) -> str:
    return T.format(minute, second, ms)


def rec(timestamp: str, top: str, payload: dict) -> dict:
    return {"timestamp": timestamp, "type": top, "payload": payload}


def event_msg(timestamp: str, payload: dict) -> dict:
    return rec(timestamp, "event_msg", payload)


def response_item(timestamp: str, payload: dict) -> dict:
    return rec(timestamp, "response_item", payload)


def rollout_name(thread_uuid: str) -> str:
    return f"rollout-2026-08-19T09-10-51-{thread_uuid}.jsonl"


def task_started(minute: int, turn_id: str, started_at_iso: str | None = None) -> dict:
    payload: dict = {"type": "task_started", "turn_id": turn_id}
    if started_at_iso is not None:
        payload["started_at"] = started_at_iso
    return event_msg(ts(minute, 1), payload)


def turn_context(minute: int, turn_id: str, cwd: str) -> dict:
    return rec(
        ts(minute, 1, 500),
        "turn_context",
        {"turn_id": turn_id, "cwd": cwd, "model": "<model>", "timezone": "UTC"},
    )


def task_complete(minute: int, turn_id: str) -> dict:
    return event_msg(ts(minute, 50), {"type": "task_complete", "turn_id": turn_id})


def function_call(minute: int, call_id: str, name: str) -> dict:
    return response_item(
        ts(minute, 10),
        {"type": "function_call", "call_id": call_id, "name": name, "arguments": "<placeholder>"},
    )


def function_call_output(minute: int, call_id: str) -> dict:
    return response_item(
        ts(minute, 20),
        {"type": "function_call_output", "call_id": call_id, "output": "<placeholder>"},
    )


def custom_tool_call(minute: int, call_id: str, name: str) -> dict:
    return response_item(
        ts(minute, 10),
        {"type": "custom_tool_call", "call_id": call_id, "name": name, "input": "<placeholder>"},
    )


def custom_tool_call_output(minute: int, call_id: str) -> dict:
    return response_item(
        ts(minute, 20),
        {"type": "custom_tool_call_output", "call_id": call_id, "output": "<placeholder>"},
    )


def mcp_ok(minute: int, call_id: str, server: str, tool: str, secs: int, nanos: int) -> dict:
    return event_msg(
        ts(minute, 30),
        {
            "type": "mcp_tool_call_end",
            "call_id": call_id,
            "invocation": {"server": server, "tool": tool, "arguments": {"<k>": "<placeholder>"}},
            "duration": {"secs": secs, "nanos": nanos},
            "result": {"Ok": {"content": "<placeholder>"}},
        },
    )


def mcp_err(minute: int, call_id: str, server: str, tool: str, err_kind: str) -> dict:
    return event_msg(
        ts(minute, 30),
        {
            "type": "mcp_tool_call_end",
            "call_id": call_id,
            "invocation": {"server": server, "tool": tool, "arguments": {"<k>": "<placeholder>"}},
            "duration": {"secs": 0, "nanos": 250_000_000},
            "result": {"Err": {err_kind: {"message": "<placeholder>"}}},
        },
    )


def session_meta(minute: int, cwd: str) -> dict:
    return rec(
        ts(minute, 0),
        "session_meta",
        {"id": str(uuid_mod.uuid4()), "cwd": cwd, "cli_version": "<v>", "source": "<placeholder>"},
    )


class Env:
    """独立临时环境：sessions 源目录、logs_2.sqlite、git 根、config.toml、observer db。"""

    def __init__(self, root: Path):
        self.root = root
        self.sessions = root / "sessions"
        self.sessions.mkdir(parents=True, exist_ok=True)
        self.db = root / "observer.sqlite"
        self.config = root / "config.toml"
        self.logs_db = root / "logs_2.sqlite"

    @classmethod
    def create(
        cls, root: Path, projects: dict[str, str] | None = None, logs: bool = True
    ) -> "Env":
        env = cls(root)
        lines = [
            'timezone = "UTC"',
            f'database = "{env.db.as_posix()}"',
            "",
            "[sources]",
            f'archived_sessions = "{env.sessions.as_posix()}"',
            f'logs_db = "{env.logs_db.as_posix()}"',
            "",
            "[projects]",
        ]
        for path, name in (projects or {}).items():
            lines.append(f'"{Path(path).as_posix()}" = "{name}"')
        env.config.write_text("\n".join(lines) + "\n", encoding="utf-8")
        if logs:
            write_logs_db(env.logs_db, [])  # 空表：源可用但无数据
        return env

    def make_git_project(self, rel: str) -> Path:
        """创建带 .git 的项目根，返回项目根路径。"""
        proj = self.root / rel
        (proj / ".git").mkdir(parents=True)
        return proj

    def write_rollout(self, name: str, records: list) -> Path:
        path = self.sessions / name
        with open(path, "w", encoding="utf-8") as fh:
            for r in records:
                fh.write(r if isinstance(r, str) else json.dumps(r, ensure_ascii=False))
                fh.write("\n")
        return path

    def replace_rollout(self, name: str, records: list) -> Path:
        """原子替换（先写临时文件再 rename），inode 变化 → file_identity 变化。"""
        path = self.sessions / name
        tmp = self.sessions / (name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            for r in records:
                fh.write(r if isinstance(r, str) else json.dumps(r, ensure_ascii=False))
                fh.write("\n")
        os.replace(tmp, path)
        return path

    def append_rollout(self, name: str, records: list) -> None:
        path = self.sessions / name
        with open(path, "a", encoding="utf-8") as fh:
            for r in records:
                fh.write(r if isinstance(r, str) else json.dumps(r, ensure_ascii=False))
                fh.write("\n")

    def read_events_text(self) -> str:
        """导出全部持久化表的文本列拼接，用于隐私断言（F9/P2，含游标快照）。"""
        conn = sqlite3.connect(str(self.db))
        try:
            parts: list[str] = []
            for table in (
                "events", "parse_errors", "scan_cursors",
                "diagnostics", "source_cursors", "meta",
            ):
                for row in conn.execute(f"SELECT * FROM {table}"):
                    parts.extend(str(v) for v in row if v is not None)
            return "\n".join(parts)
        finally:
            conn.close()


# ---- logs_2.sqlite fixture（PHASE-2-PLAN §5 P2-A：结构保真，正文为占位符） ----

LOGS_SCHEMA = """
CREATE TABLE logs (
  id INTEGER PRIMARY KEY,
  ts INTEGER NOT NULL,
  ts_nanos INTEGER NOT NULL DEFAULT 0,
  level TEXT,
  target TEXT,
  feedback_log_body TEXT,
  module_path TEXT,
  file TEXT,
  line INTEGER,
  thread_id TEXT,
  process_uuid TEXT,
  estimated_bytes INTEGER
)
"""

_LOGS_COLUMNS = (
    "id", "ts", "ts_nanos", "level", "target", "feedback_log_body",
    "module_path", "file", "line", "thread_id", "process_uuid", "estimated_bytes",
)


def log_row(
    row_id: int,
    ts: int,
    target: str,
    *,
    level: str = "INFO",
    ts_nanos: int = 0,
    thread_id: str | None = None,
    body: str = "<placeholder>",
    module_path: str = "codex_core::mod",
    file: str = "mod.rs",
    line: int = 1,
) -> dict:
    """单行 logs 记录；body 由调用方放哨兵串，断言绝不进 observer 库。"""
    return {
        "id": row_id,
        "ts": ts,
        "ts_nanos": ts_nanos,
        "level": level,
        "target": target,
        "feedback_log_body": body,
        "module_path": module_path,
        "file": file,
        "line": line,
        "thread_id": thread_id,
        "process_uuid": "<process>",
        "estimated_bytes": len(body),
    }


def _insert_logs(conn: sqlite3.Connection, rows: list[dict]) -> None:
    cols = ", ".join(_LOGS_COLUMNS)
    marks = ", ".join(f":{c}" for c in _LOGS_COLUMNS)
    conn.executemany(f"INSERT INTO logs ({cols}) VALUES ({marks})", rows)
    conn.commit()


def write_logs_db(path: Path, rows: list[dict]) -> Path:
    """新建 logs fixture 库（已存在则先删除）。"""
    path = Path(path)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(LOGS_SCHEMA)
        _insert_logs(conn, rows)
    finally:
        conn.close()
    return path


def append_logs_db(path: Path, rows: list[dict]) -> None:
    """向既有 logs fixture 追加行（保持同一 inode，测试增量游标）。"""
    conn = sqlite3.connect(str(path))
    try:
        _insert_logs(conn, rows)
    finally:
        conn.close()


def replace_logs_db(path: Path, rows: list[dict]) -> Path:
    """原子替换 logs fixture（先写临时文件再 rename），inode 变化 → 身份变化。"""
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    write_logs_db(tmp, rows)
    os.replace(tmp, path)
    return path


# ---- F1-F9 结构模板 ----

F1_THREAD = "f1f1f1f1-0000-4000-8000-000000000001"


def f1_records(cwd: str) -> list[dict]:
    """完整会话：2 turn、2 tool call 配对、1 mcp 成功 → 10 事件。"""
    return [
        session_meta(0, cwd),
        # turn 1：function_call 配对 + mcp 成功（duration 1.5s 精确值）
        task_started(1, "t-0001", started_at_iso=ts(1, 1)),
        turn_context(1, "t-0001", cwd),
        function_call(2, "call-f1-c1", "shell"),
        function_call_output(2, "call-f1-c1"),
        mcp_ok(3, "call-f1-m1", "filesystem", "read_file", secs=1, nanos=500_000_000),
        task_complete(3, "t-0001"),
        # turn 2：custom_tool_call 配对
        task_started(4, "t-0002"),
        turn_context(4, "t-0002", cwd),
        custom_tool_call(5, "call-f1-c2", "apply_patch"),
        custom_tool_call_output(5, "call-f1-c2"),
        task_complete(5, "t-0002"),
    ]


def f2_records(cwd: str) -> list[dict]:
    """MCP 失败：1 Ok + 1 Err(timeout) → 失败率 1/2。"""
    return [
        session_meta(0, cwd),
        task_started(1, "t-0001"),
        turn_context(1, "t-0001", cwd),
        mcp_ok(2, "call-f2-m1", "github", "get_issue", secs=0, nanos=120_000_000),
        mcp_err(3, "call-f2-m2", "github", "get_issue", "timeout"),
        task_complete(4, "t-0001"),
    ]


def f3_records(cwd: str) -> list[dict]:
    """dangling：call 无 output、turn 无 complete。"""
    return [
        session_meta(0, cwd),
        task_started(1, "t-0001"),
        turn_context(1, "t-0001", cwd),
        function_call(2, "call-f3-c1", "shell"),
    ]


def f3_append_records() -> list[dict]:
    """F3 追加：补上 output 与 complete → dangling 归零。"""
    return [
        function_call_output(3, "call-f3-c1"),
        task_complete(4, "t-0001"),
    ]


def f4_records(cwd: str) -> list[dict]:
    """turn_aborted → turn_finished(cancelled)；started_at 为 epoch int → 回退记录时间戳。"""
    epoch_ms = 1_787_184_061_000  # 2026-08-19T09:01:01Z
    return [
        session_meta(0, cwd),
        rec(ts(1, 1), "event_msg",
            {"type": "task_started", "turn_id": "t-0001", "started_at": epoch_ms}),
        turn_context(1, "t-0001", cwd),
        event_msg(ts(2), {"type": "turn_aborted", "turn_id": "t-0001", "reason": "<placeholder>"}),
    ]


def f5_records(cwd: str) -> list:
    """未知 payload.type + 损坏行 → parse_error=2；首行 session_started 不受影响。"""
    return [
        session_meta(0, cwd),
        event_msg(1, {"type": "mystery_future_event", "data": "<placeholder>"}),
        "{broken json line",
    ]


def f6_thread() -> str:
    return F1_THREAD


def f7_records_old(cwd: str) -> list[dict]:
    return [
        session_meta(0, cwd),
        task_started(1, "t-old"),
        turn_context(1, "t-old", cwd),
        task_complete(2, "t-old"),
    ]


def f7_records_new(cwd: str) -> list[dict]:
    return [
        session_meta(0, cwd),
        task_started(1, "t-new"),
        turn_context(1, "t-new", cwd),
        function_call(2, "call-f7-c1", "shell"),
        function_call_output(2, "call-f7-c1"),
        task_complete(3, "t-new"),
    ]


def f8_records(cwd: str) -> list[dict]:
    """compacted 顶层类型忽略不计 parse_error；未知顶层/未知 payload 计 parse_error。"""
    return [
        session_meta(0, cwd),
        rec(ts(1), "compacted", {"summary": "<placeholder>"}),
        rec(ts(2), "future_meta_v2", {"<k>": "<placeholder>"}),
        event_msg(3, {"type": "mystery_payload_v2", "data": "<placeholder>"}),
    ]


def f9_records(cwd: str) -> list[dict]:
    """内容黑名单：各载荷正文含哨兵串，断言绝不落库。"""
    return [
        session_meta(0, cwd),
        task_started(1, "t-0001"),
        turn_context(1, "t-0001", cwd),
        response_item(
            ts(2, 10),
            {"type": "function_call", "call_id": "call-f9-c1", "name": "shell",
             "arguments": {"command": ["echo", "SECRET_ARG_SENTINEL"]}},
        ),
        response_item(
            ts(2, 20),
            {"type": "function_call_output", "call_id": "call-f9-c1",
             "output": "SECRET_OUTPUT_SENTINEL"},
        ),
        response_item(
            ts(2, 30),
            {"type": "custom_tool_call", "call_id": "call-f9-c2", "name": "apply_patch",
             "input": "SECRET_INPUT_SENTINEL"},
        ),
        response_item(
            ts(2, 40),
            {"type": "custom_tool_call_output", "call_id": "call-f9-c2",
             "output": "SECRET_OUTPUT2_SENTINEL"},
        ),
        event_msg(
            ts(3, 30),
            {"type": "mcp_tool_call_end", "call_id": "call-f9-m1",
             "invocation": {"server": "filesystem", "tool": "read_file",
                            "arguments": {"path": "SECRET_PATH_SENTINEL"}},
             "duration": {"secs": 0, "nanos": 5_000_000},
             "result": {"Err": {"timeout": {"message": "SECRET_ERR_SENTINEL"}}}},
        ),
        event_msg(ts(3, 40), {"type": "user_message", "message": "SECRET_USER_SENTINEL"}),
        response_item(
            ts(3, 50),
            {"type": "message", "role": "assistant",
             "content": [{"type": "output_text", "text": "SECRET_MSG_SENTINEL"}]},
        ),
        task_complete(4, "t-0001"),
    ]


# ---- V3-A fixture：Skills/Plugins/Browser 探测脱敏样本 ----

def v3_skill_manifest(name: str, version: str = "1.0.0", provider: str = "codex") -> dict:
    """Skill manifest 脱敏样本（结构保真，内容为占位符）。"""
    return {
        "name": name,
        "version": version,
        "provider": provider,
        "description": "<placeholder>",
        "entry": "<placeholder>",
        "capabilities": ["<placeholder>"],
    }


def v3_plugin_manifest(name: str, version: str = "1.0.0", provider: str = "codex") -> dict:
    """Plugin manifest 脱敏样本（结构保真，内容为占位符）。"""
    return {
        "name": name,
        "version": version,
        "provider": provider,
        "description": "<placeholder>",
        "main": "<placeholder>",
        "permissions": ["<placeholder>"],
    }


def v3_browser_event(action: str, domain: str = "example.com") -> dict:
    """Browser 事件脱敏样本。"""
    return {
        "type": "browser_action",
        "action": action,
        "domain": domain,
        "path": "/<placeholder>",
        "timestamp": "2026-08-19T09:00:00.000Z",
        "thread_id": "<placeholder>",
        "turn_id": "<placeholder>",
    }


def write_skill_fixture(root: Path, skills: list[dict]) -> Path:
    """创建 Skills 目录 fixture。"""
    skills_dir = root / "skills"
    skills_dir.mkdir(parents=True, exist_ok=True)
    for skill in skills:
        skill_dir = skills_dir / skill["name"]
        skill_dir.mkdir(exist_ok=True)
        manifest_path = skill_dir / "manifest.json"
        manifest_path.write_text(json.dumps(skill, ensure_ascii=False, indent=2), encoding="utf-8")
    return skills_dir


def write_plugin_fixture(root: Path, plugins: list[dict]) -> Path:
    """创建 Plugins 目录 fixture。"""
    plugins_dir = root / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    for plugin in plugins:
        plugin_dir = plugins_dir / plugin["name"]
        plugin_dir.mkdir(exist_ok=True)
        manifest_path = plugin_dir / "manifest.json"
        manifest_path.write_text(json.dumps(plugin, ensure_ascii=False, indent=2), encoding="utf-8")
    return plugins_dir


def write_browser_events_fixture(root: Path, events: list[dict]) -> Path:
    """创建 Browser 事件目录 fixture。"""
    events_dir = root / "browser_events"
    events_dir.mkdir(parents=True, exist_ok=True)
    events_file = events_dir / "events.jsonl"
    with open(events_file, "w", encoding="utf-8") as fh:
        for event in events:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")
    return events_dir
