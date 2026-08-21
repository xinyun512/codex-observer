"""规范事件模型（MVP 6 种事件）与时间戳工具。

字段口径与 schemas/event.schema.json 对齐；内部存储允许额外列
（file_identity / pair_scope），但不进入 JSON 输出。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

EVENT_TYPES = (
    "session_started",
    "turn_started",
    "turn_finished",
    "tool_call_started",
    "tool_call_finished",
    "mcp_call_finished",
)

STATUSES = (
    "success",
    "failed",
    "timeout",
    "cancelled",
    "waiting_approval",
    "waiting_user",
    "unknown",
)

SOURCE_ROLLOUT = "rollout"


def new_event_id() -> str:
    """event id：仅库内主键，不作跨扫稳定引用（MVP-SPEC §4）。"""
    return uuid.uuid4().hex


def parse_timestamp(value: object) -> tuple[datetime, str] | None:
    """解析 ISO-8601 时间戳。

    返回 (UTC aware datetime, timestamp_confidence)。
    无时区时间按 UTC 解释并标记 confidence=low（MVP-SPEC §3.4）。
    非字符串或无法解析时返回 None。
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc), "low"
    return dt.astimezone(timezone.utc), "high"


def iso_z(dt: datetime) -> str:
    """规范化为 UTC ISO-8601（毫秒精度，Z 后缀）；全库统一该格式以便字符串比较。"""
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def millis_between(start_iso: str, end_iso: str) -> int | None:
    """两个规范时间戳之差（毫秒）；异常或负值返回 None。"""
    a = parse_timestamp(start_iso)
    b = parse_timestamp(end_iso)
    if a is None or b is None:
        return None
    ms = round((b[0] - a[0]).total_seconds() * 1000)
    return ms if ms >= 0 else None


@dataclass
class RawRef:
    file: str  # 仅文件名，不存路径（MVP-SPEC §4）
    line: int  # 1-based 行号

    def to_json(self) -> dict:
        return {"source": SOURCE_ROLLOUT, "kind": "jsonl", "file": self.file, "line": self.line}


@dataclass
class Event:
    timestamp: str  # iso_z 规范格式
    event_type: str
    status: str
    confidence: float
    timestamp_confidence: str
    parser_version: str
    raw_ref: RawRef
    file_identity: str  # 内部列：替换文件时按身份删除
    pair_scope: str  # 内部列：thread_id，或文件级回退作用域
    id: str = field(default_factory=new_event_id)
    source: str = SOURCE_ROLLOUT
    project_id: str | None = None
    project_name: str | None = None
    thread_id: str | None = None
    turn_id: str | None = None
    call_id: str | None = None
    tool_name: str | None = None
    tool_kind: str | None = None  # function | custom | mcp
    mcp_server: str | None = None
    mcp_tool: str | None = None
    duration_ms: int | None = None
    error_class: str | None = None
    retry_of: str | None = None
    retry_index: int = 0

    def to_json(self) -> dict:
        """对外 JSON 形态，严格对齐 schemas/event.schema.json。"""
        return {
            "id": self.id,
            "timestamp": self.timestamp,
            "source": self.source,
            "project_id": self.project_id,
            "project_name": self.project_name,
            "thread_id": self.thread_id,
            "turn_id": self.turn_id,
            "call_id": self.call_id,
            "event_type": self.event_type,
            "tool_name": self.tool_name,
            "tool_kind": self.tool_kind,
            "mcp_server": self.mcp_server,
            "mcp_tool": self.mcp_tool,
            "status": self.status,
            "duration_ms": self.duration_ms,
            "error_class": self.error_class,
            "retry_of": self.retry_of,
            "retry_index": self.retry_index,
            "confidence": self.confidence,
            "parser_version": self.parser_version,
            "timestamp_confidence": self.timestamp_confidence,
            "raw_ref": self.raw_ref.to_json(),
        }


# 内容黑名单（MVP-SPEC §2）：映射时绝不读取这些字段的载荷正文。
CONTENT_BLACKLIST = frozenset(
    {
        "arguments",
        "input",
        "output",
        "content",
        "message",
        "text",
        "stdout",
        "stderr",
        "encrypted_content",
        "summary",
    }
)
