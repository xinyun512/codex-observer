"""诊断规则引擎（PHASE-2-PLAN §2，P2-B 切片）。

规则锚定 DATA-SOURCES §8 实测模板（脱敏探查，不依赖自然语言）：
- codex_core::responses_retry (WARN)：尾部显式 turn_id=<uuid>、retries=<n>；
- codex_core::tools::router (ERROR)：call_id="<id>" + 显式 turn_id；
- codex_core::util (ERROR)：显式 turn_id；
- rmcp::service：首版仅未关联线索，不提取任何 ID；
- Timeout/TimedOut/DeadlineExceeded 类型签名 → timeout_observed
  （只匹配 PascalCase 类型签名形态，不匹配 "timed out" 自然语言）。

正文解析只产生：UUID、整数、call_id 不透明 ID、白名单类型签名；
正文本身绝不写入 observer 库。关联失败不阻塞扫描（PHASE-2-PLAN §5）。
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from . import PARSER_VERSION
from .model import SOURCE_LOGS, Diagnostic, iso_z
from .store import EventStore

LOGS_TABLE = "logs"  # logs_2.sqlite 的日志表（PHASE-2-PLAN §2 冻结结构）

_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_TURN_ID_RE = re.compile(rf"\bturn_id=({_UUID})\b")
_THREAD_ID_RE = re.compile(rf"\bthread[._]id=({_UUID})\b")  # 兼容 thread.id / thread_id 两种 span 字段
_CALL_ID_RE = re.compile(r'\bcall_id="([A-Za-z0-9_\-]{4,80})"')
_RETRIES_RE = re.compile(r"\bretries=(\d{1,3})\b")
_TIMEOUT_TYPE_RE = re.compile(r"\b(?:Timeout|TimedOut|DeadlineExceeded)(?:::[A-Za-z]{2,40})?\b")

# (target, level) -> (diagnostic_kind, diagnostic_code)；未列入的 target 一律不产生诊断
TARGET_RULES = {
    ("codex_core::responses_retry", "WARN"): ("retry_observed", "responses_retry"),
    ("codex_core::tools::router", "ERROR"): ("router_error", "router_error"),
    ("codex_core::util", "ERROR"): ("failure_observed", "core_util_error"),
}
RMCP_TARGET = "rmcp::service"

_FLUSH_EVERY = 500


def epoch_to_iso(ts: int, ts_nanos: int) -> str:
    """epoch 秒 + 纳秒 → UTC iso_z。epoch 为绝对时间，timestamp_confidence=high。"""
    dt = datetime.fromtimestamp(ts + ts_nanos / 1_000_000_000, tz=timezone.utc)
    return iso_z(dt)


class DiagnosticEngine:
    """逐行消费 logs 记录，产出诊断投影；dedupe_key 保证幂等。"""

    def __init__(self, store: EventStore, source_identity: str):
        self.store = store
        self.source_identity = source_identity
        self._buf: list[Diagnostic] = []
        self.inserted = 0
        self.level_counts: dict[str, int] = {}

    def process(self, row) -> None:
        target = row["target"] or ""
        level = row["level"] or ""
        ts_iso = epoch_to_iso(row["ts"], row["ts_nanos"] or 0)

        if target == RMCP_TARGET:
            # 首版仅未关联线索和数量（PHASE-2-PLAN §1）
            self._add(
                Diagnostic(
                    diagnostic_kind="mcp_lifecycle",
                    evidence_level="unlinked",
                    status="observed",
                    diagnostic_code="mcp_lifecycle",
                    **self._base(row, ts_iso),
                )
            )
            return

        rule = TARGET_RULES.get((target, level))
        if rule is None:
            return
        kind, code = rule
        body = row["feedback_log_body"] or ""

        turn_id = self._group(_TURN_ID_RE, body)
        thread_hint = self._group(_THREAD_ID_RE, body)
        call_id = self._group(_CALL_ID_RE, body) if kind == "router_error" else None
        retry_index = None
        m = _RETRIES_RE.search(body)
        if m:
            retry_index = int(m.group(1))
        if _TIMEOUT_TYPE_RE.search(body):
            kind, code = "timeout_observed", "timeout"

        diag = Diagnostic(
            diagnostic_kind=kind,
            evidence_level="unlinked",
            status="observed",
            diagnostic_code=code,
            retry_index=retry_index,
            **self._base(row, ts_iso),
        )
        self._correlate(diag, call_id, turn_id, thread_hint, ts_iso)
        self._add(diag)

    def _base(self, row, ts_iso: str) -> dict:
        return {
            "raw_source": SOURCE_LOGS,
            "raw_table": LOGS_TABLE,
            "raw_row_id": row["id"],
            "source_identity": self.source_identity,
            "parser_version": PARSER_VERSION,
            "timestamp": ts_iso,
            "timestamp_confidence": "high",
        }

    @staticmethod
    def _group(rx: re.Pattern, text: str) -> str | None:
        m = rx.search(text)
        return m.group(1) if m else None

    # ---- 关联（PHASE-2-PLAN §2 关联算法） ----

    def _correlate(
        self,
        diag: Diagnostic,
        call_id: str | None,
        turn_id: str | None,
        thread_hint: str | None,
        ts_iso: str,
    ) -> None:
        # a. call_id 精确命中唯一事件 → direct + related_event_id
        if call_id:
            events = self.store.find_events_by_call_id(call_id)
            if len(events) == 1:
                self._inherit(diag, events[0], level="direct")
                diag.call_id = call_id
                diag.related_event_id = events[0]["id"]
                diag.candidate_count = 1
                return
            if len(events) > 1:
                diag.candidate_count = len(events)
                return  # 多候选：unlinked
        # b. 显式 turn_id 命中 → direct
        if turn_id:
            events = self.store.find_events_by_turn_id(turn_id)
            if events:
                self._inherit(diag, events[0], level="direct")
                diag.candidate_count = 1
                return
        # c. thread + 时间窗口唯一候选 → inferred
        if thread_hint:
            candidates = self.store.find_turn_candidates_at(thread_hint, ts_iso)
            diag.candidate_count = len(candidates)
            if len(candidates) == 1:
                self._inherit(diag, candidates[0], level="inferred")
                diag.thread_id = thread_hint
                return
        # d. 其他：unlinked，归属字段保持 NULL，不伪造关联

    def _inherit(self, diag: Diagnostic, event, *, level: str) -> None:
        """从命中事件继承归属；turn_id/thread_id 以事件为准（显式证据）。"""
        diag.evidence_level = level
        diag.thread_id = event["thread_id"]
        diag.turn_id = event["turn_id"]
        diag.project_id = event["project_id"]
        diag.project_name = event["project_name"]

    # ---- 落库 ----

    def _add(self, diag: Diagnostic) -> None:
        self._buf.append(diag)
        if len(self._buf) >= _FLUSH_EVERY:
            self.flush()

    def flush(self) -> None:
        if not self._buf:
            return
        ins, _ = self.store.insert_diagnostics(self._buf)
        self.inserted += ins
        for d in self._buf:
            self.level_counts[d.evidence_level] = self.level_counts.get(d.evidence_level, 0) + 1
        self._buf = []
