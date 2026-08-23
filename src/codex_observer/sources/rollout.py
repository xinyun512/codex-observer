"""rollout JSONL 增量适配器 + 规范化映射（MVP-SPEC §2/§3/§4）。

职责边界：
- 读取与游标：二进制读取，byte_offset 只推进到最后一个完整行（含换行符）。
- 文件身份：st_dev:st_ino；不可用时回退 文件名+首个完整非空行 SHA-256。
  身份变化/截断视为同名替换，由调用方删除旧身份数据后从 0 重扫。
- 规范化：rollout 记录 -> 6 种规范事件；内容黑名单字段绝不读取正文。
- 配对：tool_call_finished 回查本批或库内 started，继承 tool_name/tool_kind；
  找不到 start 仍存 finished（名称为空）并写 warning，不并入 tool-name 聚合。
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import uuid
from dataclasses import dataclass, field

from .. import PARSER_VERSION
from ..attribution import ProjectResolver
from ..model import Event, RawRef, iso_z, millis_between, parse_timestamp
from ..store import EventStore

_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9_.:\-]+")

# 事件型 payload.type -> 规范事件类型
_EVENT_PAYLOADS = {
    "task_started": "turn_started",
    "task_complete": "turn_finished",
    "turn_aborted": "turn_finished",
    "function_call": "tool_call_started",
    "custom_tool_call": "tool_call_started",
    "function_call_output": "tool_call_finished",
    "custom_tool_call_output": "tool_call_finished",
    "mcp_tool_call_end": "mcp_call_finished",
}

_TOOL_KIND = {
    "function_call": "function",
    "custom_tool_call": "custom",
    "function_call_output": "function",
    "custom_tool_call_output": "custom",
    "mcp_tool_call_end": "mcp",
}

# 已知但非事件的 payload.type：仅计数忽略（DATA-SOURCES §3.2 全量枚举）
# user_message 例外：recording.prompt != disabled 时由 prompt 证据路径单独处理
_KNOWN_NON_EVENT_PAYLOADS = frozenset(
    {
        "message", "reasoning", "agent_message", "agent_reasoning",
        "token_count", "patch_apply_end", "thread_settings_applied", "thread_rolled_back",
        "context_compacted", "web_search_call", "web_search_end",
        "tool_search_call", "tool_search_output",
    }
)

# 明确标记为用户输入的 payload.type（PRD-V3.3 §2，evidence_level=direct）
_USER_MESSAGE_PAYLOAD = "user_message"

# 已知但非事件的顶层类型（compacted 为旧格式，忽略且不计 parse_error；F8）
_KNOWN_NON_EVENT_TOP = frozenset({"world_state", "compacted"})

# turn_context 非事件：维护 turn_id -> (cwd, model) 上下文用于归属
_TOP_TURN_CONTEXT = "turn_context"
_TOP_SESSION_META = "session_meta"
_TOP_WRAPPERS = frozenset({"response_item", "event_msg"})

_FLUSH_EVERY = 5000


@dataclass
class ScanStats:
    source_dir: str | None = None
    files_total: int = 0
    files_scanned: int = 0  # 有新数据或重扫的文件数
    files_replaced: int = 0
    lines_read: int = 0
    events_inserted: int = 0
    events_skipped: int = 0
    prompt_facts_inserted: int = 0
    parse_errors: int = 0
    warnings: list[str] = field(default_factory=list)


def thread_id_from_filename(name: str) -> str | None:
    m = _UUID_RE.search(name)
    return m.group(0) if m else None


def _sanitize_token(value: object, limit: int = 80) -> str:
    """reason 中只允许类型名级记号，避免泄露正文。"""
    text = str(value)[:limit]
    return _SAFE_TOKEN_RE.sub("", text) or "<unprintable>"


def _file_identity(path: str, name: str, st: os.stat_result) -> str:
    try:
        return f"{st.st_dev}:{st.st_ino}"
    except (AttributeError, OSError):
        pass
    # 回退：文件名 + 首个完整非空行的 SHA-256
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for line in fh:
            if line.strip():
                digest.update(line)
                break
    return f"name:{name}:{digest.hexdigest()}"


class _FileState:
    """单文件解析状态（回合归属、批内配对、挂起的 turn_started）。

    归属上下文随游标持久化（scan_cursors.context_json），增量扫描恢复时还原，
    保证追加批次中的 output/complete/MCP 事件仍能归属到正确的 turn 与 project。

    隐私约束：状态与快照只保存已解析的 (project_id, project_name) 与不透明 ID，
    绝不保存 cwd 等绝对路径（PRIVACY.md）。
    """

    _SNAPSHOT_VERSION = 2

    def __init__(self, thread_id: str | None, pair_scope: str):
        self.thread_id = thread_id
        self.pair_scope = pair_scope
        # None=尚未见到 session_meta；否则为已解析归属（元素可为 None=unknown）
        self.session_project: tuple[str | None, str | None] | None = None
        self.turn_project: dict[str, tuple[str | None, str | None]] = {}
        self.open_turns: list[str] = []
        # call_id -> (tool_name, tool_kind, timestamp_iso)
        self.call_starts: dict[str, tuple[str, str, str]] = {}
        # task_started 先挂起，待紧随的 turn_context 到达后按其 cwd 归属
        self.pending_turn_starts: list[dict] = []

    @property
    def current_turn(self) -> str | None:
        return self.open_turns[-1] if self.open_turns else None

    def project_for(self, turn_id: str | None) -> tuple[str | None, str | None]:
        """回合归属 → 会话归属 → unknown。"""
        if turn_id:
            proj = self.turn_project.get(turn_id)
            if proj is not None:
                return proj
        if self.session_project is not None:
            return self.session_project
        return (None, None)

    def snapshot(self) -> str:
        return json.dumps(
            {
                "v": self._SNAPSHOT_VERSION,
                "session_project": (
                    list(self.session_project) if self.session_project is not None else None
                ),
                "turn_project": {t: list(p) for t, p in self.turn_project.items()},
                "open_turns": self.open_turns,
            },
            ensure_ascii=False,
        )

    def restore(self, context_json: str | None) -> bool:
        """从游标快照恢复归属上下文；快照缺失或格式过旧返回 False（调用方应重扫）。"""
        if not context_json:
            return False
        try:
            data = json.loads(context_json)
        except ValueError:
            return False
        if not isinstance(data, dict) or data.get("v") != self._SNAPSHOT_VERSION:
            return False
        sp = data.get("session_project")
        if isinstance(sp, list) and len(sp) == 2:
            self.session_project = (sp[0], sp[1])
        tp = data.get("turn_project")
        if isinstance(tp, dict):
            self.turn_project = {
                str(k): (v[0], v[1])
                for k, v in tp.items()
                if isinstance(v, list) and len(v) == 2
            }
        open_turns = data.get("open_turns")
        if isinstance(open_turns, list):
            self.open_turns = [t for t in open_turns if isinstance(t, str)]
        return True


class RolloutScanner:
    def __init__(self, store: EventStore, resolver: ProjectResolver,
                 prompt_mode: str = "disabled", raw_store=None):
        self.store = store
        self.resolver = resolver
        # PRD-V3.3 §1：disabled 完全不读 prompt 正文；raw_local 的原文只写入
        # 独立的 RawPromptStore（用户私有文件），绝不进 events/diagnostics/prompt_facts。
        self.prompt_mode = prompt_mode if prompt_mode in ("digest", "raw_local") else "disabled"
        self.raw_store = raw_store if self.prompt_mode == "raw_local" else None
        self.stats = ScanStats()
        self._events: list[Event] = []
        self._dedupes: list[str] = []
        self._errors: list[dict] = []
        self._prompt_facts: list[dict] = []

    # ---- 扫描驱动 ----

    def scan(self, directory: str, full: bool = False) -> ScanStats:
        self.stats.source_dir = directory
        pattern = os.path.join(directory, "rollout-*.jsonl")
        files = sorted(glob.glob(pattern))
        self.stats.files_total = len(files)
        if full:
            # --full：删除与全量重建在同一事务内（MVP-SPEC §4）；异常回滚保留旧库
            with self.store.atomic():
                self.store.delete_all_rollout_data()
                if self.raw_store is not None:
                    self.raw_store.delete_all_rollout()
                for path in files:
                    self._scan_file(path)
                self._flush()
                self.store.touch_last_scan()
        else:
            for path in files:
                self._scan_file(path)
            self._flush()
            self.store.touch_last_scan()
        return self.stats

    def _scan_file(self, path: str) -> None:
        name = os.path.basename(path)
        try:
            st = os.stat(path)
        except OSError as exc:
            self.stats.warnings.append(f"无法读取文件 {name}: {exc}")
            return
        identity = _file_identity(path, name, st)
        cursor = self.store.get_cursor(name)
        offset, line_offset = 0, 0
        if cursor is not None:
            if cursor["file_identity"] != identity or st.st_size < cursor["byte_offset"]:
                # 同名替换或截断：删除旧身份数据后从 0 扫描
                self.store.delete_file_data(name, cursor["file_identity"])
                if self.raw_store is not None:
                    self.raw_store.delete_file_identity(cursor["file_identity"])
                self.stats.files_replaced += 1
            else:
                offset = cursor["byte_offset"]
                line_offset = cursor["line_offset"]
        if st.st_size == offset:
            return  # 无新增完整数据
        self.stats.files_scanned += 1

        thread_id = thread_id_from_filename(name)
        state = _FileState(thread_id, thread_id or f"file:{identity}")
        if offset > 0:
            # 增量恢复：还原上次扫描结束时的归属上下文
            if not state.restore(cursor["context_json"] if cursor is not None else None):
                # 快照缺失或为旧格式：无法安全续扫，从 0 重扫（dedupe 保证幂等）
                self.stats.warnings.append(f"{name}: 游标上下文不可用，已从 0 重扫")
                offset, line_offset = 0, 0

        line_no = line_offset
        with open(path, "rb") as fh:
            fh.seek(offset)
            buf = b""
            while True:
                chunk = fh.read(1 << 16)
                if not chunk:
                    break
                buf += chunk
                while True:
                    idx = buf.find(b"\n")
                    if idx < 0:
                        break
                    raw = buf[: idx + 1]
                    buf = buf[idx + 1 :]
                    line_no += 1
                    self._handle_line(raw, name, line_no, identity, state)
            new_offset = fh.tell() - len(buf)  # 只推进到最后完整行
        self.stats.lines_read += line_no - line_offset
        # 本批结束：仍未等到 turn_context 的 turn_started 以当前归属兜底冲刷
        self._flush_pending_turn_starts(state)
        self.store.set_cursor(name, identity, new_offset, line_no, state.snapshot())
        self._flush()

    # ---- 记录分发 ----

    def _handle_line(self, raw: bytes, name: str, line_no: int, identity: str, st: _FileState) -> None:
        line = raw.strip()
        if not line:
            return
        try:
            rec = json.loads(line.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            self._error(name, line_no, identity, "invalid JSON line")
            return
        if not isinstance(rec, dict):
            self._error(name, line_no, identity, "record is not a JSON object")
            return
        top = rec.get("type")
        payload = rec.get("payload")

        if top == _TOP_SESSION_META and isinstance(payload, dict):
            cwd = payload.get("cwd")
            # 立即解析为归属结果：状态中只保留 (project_id, project_name)，
            # 绝不保存 cwd 绝对路径（快照随游标落库，PRIVACY.md）
            st.session_project = self.resolver.resolve(cwd if isinstance(cwd, str) else None)
            self._emit(
                rec, name, line_no, identity, st,
                event_type="session_started", status="unknown", confidence=1.0,
                project=st.session_project,
            )
            return
        if top == _TOP_TURN_CONTEXT and isinstance(payload, dict):
            turn_id = payload.get("turn_id")
            cwd = payload.get("cwd")
            if isinstance(turn_id, str):
                # turn_context 紧随 task_started：立即解析归属并冲刷挂起的 turn_started
                if isinstance(cwd, str):
                    project = self.resolver.resolve(cwd)
                    st.turn_project[turn_id] = project
                    # 增量扫描可能在 task_started 后、turn_context 前结束。已在上个
                    # 批次按会话 cwd 暂定归属的事件在这里以更强的回合证据修正。
                    self.store.correct_turn_attribution(
                        st.pair_scope, turn_id, project[0], project[1]
                    )
                    self._correct_buffered_turn_attribution(st, turn_id, project)
                self._flush_pending_turn_starts(st, turn_id)
            return
        if top in _KNOWN_NON_EVENT_TOP:
            return
        if top not in _TOP_WRAPPERS:
            self._error(name, line_no, identity, f"unknown record type: {_sanitize_token(top)}")
            return
        if not isinstance(payload, dict):
            self._error(name, line_no, identity, "payload is not an object")
            return
        ptype = payload.get("type")
        if not isinstance(ptype, str):
            self._error(name, line_no, identity, "missing payload.type")
            return
        if ptype in _KNOWN_NON_EVENT_PAYLOADS:
            if (
                ptype == "message"
                and self.prompt_mode != "disabled"
                and payload.get("role") == "user"
            ):
                if self.prompt_mode == "raw_local":
                    self._handle_conversation_message(rec, payload, name, line_no, identity, st, "user")
                else:
                    # digest 仍只接受 canonical user_message，避免读取正文。
                    self._error(name, line_no, identity,
                                "user-role message not in canonical form, skipped", kind="warning")
            elif (
                ptype == "message"
                and self.prompt_mode == "raw_local"
                and payload.get("role") == "assistant"
            ):
                self._handle_assistant_message(rec, payload, name, line_no, identity, st)
            return
        if ptype == _USER_MESSAGE_PAYLOAD:
            self._handle_user_message(rec, payload, name, line_no, identity, st)
            return
        if ptype not in _EVENT_PAYLOADS:
            self._error(name, line_no, identity, f"unknown payload.type: {_sanitize_token(ptype)}")
            return
        self._map_event(rec, payload, ptype, name, line_no, identity, st)

    # ---- 映射 ----

    def _map_event(self, rec, payload, ptype, name, line_no, identity, st: _FileState) -> None:
        kind = _EVENT_PAYLOADS[ptype]
        if kind == "turn_started":
            turn_id = payload.get("turn_id")
            if not isinstance(turn_id, str):
                self._error(name, line_no, identity, f"{_sanitize_token(ptype)} missing turn_id")
                return
            st.open_turns.append(turn_id)
            # started_at 为有效 ISO-8601 时优先（新版为 epoch int，回退记录时间戳）
            started_at = payload.get("started_at")
            # 归属决策挂起：turn_context 紧随 task_started 到达，其 cwd 优先于会话 cwd
            # （MVP-SPEC §3.3）；若到本批扫描结束仍未到达，以会话归属兜底冲刷。
            st.pending_turn_starts.append(
                {
                    "rec": rec,
                    "name": name,
                    "line_no": line_no,
                    "identity": identity,
                    "turn_id": turn_id,
                    "ts_override": started_at if isinstance(started_at, str) else None,
                }
            )
            return
        if kind == "turn_finished":
            turn_id = payload.get("turn_id")
            if not isinstance(turn_id, str):
                self._error(name, line_no, identity, f"{_sanitize_token(ptype)} missing turn_id")
                return
            # 回合结束：若 turn_started 仍在挂起（缺 turn_context），以当前归属兜底冲刷
            self._flush_pending_turn_starts(st, turn_id)
            if turn_id in st.open_turns:
                st.open_turns.remove(turn_id)
            status = "cancelled" if ptype == "turn_aborted" else "success"
            self._emit(
                rec, name, line_no, identity, st,
                event_type="turn_finished", status=status, confidence=1.0,
                turn_id=turn_id, project=st.project_for(turn_id),
            )
            return
        if kind == "tool_call_started":
            call_id = payload.get("call_id")
            tool_name = payload.get("name")
            if not isinstance(call_id, str) or not isinstance(tool_name, str):
                self._error(name, line_no, identity, f"{_sanitize_token(ptype)} missing call_id/name")
                return
            tool_kind = _TOOL_KIND[ptype]
            ts_iso, _ = self._record_ts(rec)
            if ts_iso is not None:
                st.call_starts[call_id] = (tool_name, tool_kind, ts_iso)
            self._emit(
                rec, name, line_no, identity, st,
                event_type="tool_call_started", status="unknown", confidence=1.0,
                call_id=call_id, tool_name=tool_name, tool_kind=tool_kind,
                turn_id=st.current_turn,
                project=st.project_for(st.current_turn),
            )
            return
        if kind == "tool_call_finished":
            call_id = payload.get("call_id")
            if not isinstance(call_id, str):
                self._error(name, line_no, identity, f"{_sanitize_token(ptype)} missing call_id")
                return
            ts_iso, _ = self._record_ts(rec)
            start = st.call_starts.pop(call_id, None)
            if start is None:
                row = self.store.find_tool_start(st.pair_scope, call_id)
                start = (row["tool_name"], row["tool_kind"], row["timestamp"]) if row else None
            duration = millis_between(start[2], ts_iso) if start and ts_iso else None
            if start is None:
                self._error(
                    name, line_no, identity,
                    f"tool output without matching start: {_sanitize_token(call_id)}",
                    kind="warning",
                )
            self._emit(
                rec, name, line_no, identity, st,
                event_type="tool_call_finished", status="success", confidence=0.9,
                call_id=call_id,
                tool_name=start[0] if start else None,
                tool_kind=(start[1] if start else _TOOL_KIND[ptype]),
                duration_ms=duration,
                turn_id=st.current_turn,
                project=st.project_for(st.current_turn),
            )
            return
        if kind == "mcp_call_finished":
            call_id = payload.get("call_id")
            invocation = payload.get("invocation")
            duration = payload.get("duration")
            result = payload.get("result")
            if not isinstance(call_id, str) or not isinstance(invocation, dict):
                self._error(name, line_no, identity, "mcp_tool_call_end missing call_id/invocation")
                return
            server = invocation.get("server")
            tool = invocation.get("tool")
            status, error_class = self._mcp_result(result)
            duration_ms = None
            if isinstance(duration, dict):
                secs = duration.get("secs")
                nanos = duration.get("nanos")
                if isinstance(secs, int) and isinstance(nanos, int):
                    duration_ms = secs * 1000 + nanos // 1_000_000
            self._emit(
                rec, name, line_no, identity, st,
                event_type="mcp_call_finished", status=status, confidence=1.0,
                call_id=call_id, tool_kind="mcp",
                mcp_server=server if isinstance(server, str) else None,
                mcp_tool=tool if isinstance(tool, str) else None,
                duration_ms=duration_ms, error_class=error_class,
                turn_id=st.current_turn,
                project=st.project_for(st.current_turn),
            )
            return

    def _handle_user_message(self, rec, payload, name, line_no, identity, st: _FileState) -> None:
        """V3.3-A：明确标记为用户消息的事件 -> prompt_facts 脱敏摘要。

        disabled 模式不读取正文直接返回；digest/raw_local 只落哈希与标签。
        """
        if self.prompt_mode == "disabled":
            return
        text = payload.get("message")
        if not isinstance(text, str):
            # 无法确认正文的用户消息不落库，只留兼容性告警（PRD-V3.3 §2）
            self._error(name, line_no, identity,
                        "user_message missing text body", kind="warning")
            return
        from ..prompts import digest_prompt
        digest = digest_prompt(text)
        ts_iso, ts_conf = self._record_ts(rec)
        fact = {
                "id": uuid.uuid4().hex,
                "dedupe_key": hashlib.sha256(
                    f"prompt|rollout|{identity}|{line_no}".encode("utf-8")
                ).hexdigest(),
                "thread_id": st.thread_id,
                "turn_id": st.current_turn,
                "timestamp": ts_iso,
                "prompt_hash": digest["prompt_hash"],
                "char_count": digest["char_count"],
                "token_estimate": digest["token_estimate"],
                "structure_json": json.dumps(digest["structure"], ensure_ascii=False),
                "source": "rollout",
                "raw_file": name,
                "raw_line": line_no,
                "file_identity": identity,
                "evidence_level": "direct",
                "timestamp_confidence": ts_conf,
                "parser_version": PARSER_VERSION,
            }
        self._prompt_facts.append(fact)
        if self.raw_store is not None:
            # raw_local：原文只进隔离存储；不落 events/诊断/日志/终端（§6）
            self.raw_store.insert(fact, text)

    def _handle_assistant_message(self, rec, payload, name, line_no, identity, st: _FileState) -> None:
        """raw_local 下保存助手回复正文到隔离库，不写入主库。"""
        content = payload.get("content")
        parts: list[str] = []
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    parts.append(item["text"])
        text = "\n".join(parts)
        if not text or self.raw_store is None:
            return
        from ..prompts import digest_prompt
        digest = digest_prompt(text)
        ts_iso, ts_conf = self._record_ts(rec)
        fact = {
            "id": uuid.uuid4().hex,
            "dedupe_key": hashlib.sha256(
                f"assistant|rollout|{identity}|{line_no}".encode("utf-8")
            ).hexdigest(),
            "thread_id": st.thread_id, "turn_id": st.current_turn, "role": "assistant",
            "timestamp": ts_iso, "prompt_hash": digest["prompt_hash"],
            "char_count": digest["char_count"], "token_estimate": digest["token_estimate"],
            "structure_json": json.dumps(digest["structure"], ensure_ascii=False),
            "source": "rollout", "raw_file": name, "raw_line": line_no,
            "file_identity": identity, "evidence_level": "direct",
            "timestamp_confidence": ts_conf, "parser_version": PARSER_VERSION,
        }
        self.raw_store.insert(fact, text)

    def _handle_conversation_message(self, rec, payload, name, line_no, identity, st: _FileState, role: str) -> None:
        """Save a user/assistant message body in raw_local storage only."""
        content = payload.get("content")
        parts: list[str] = []
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    parts.append(item["text"])
        text = "\n".join(parts)
        if not text or self.raw_store is None:
            return
        from ..prompts import digest_prompt
        digest = digest_prompt(text)
        ts_iso, ts_conf = self._record_ts(rec)
        fact = {
            "id": uuid.uuid4().hex,
            "dedupe_key": hashlib.sha256(
                f"{role}|rollout|{identity}|{line_no}".encode("utf-8")
            ).hexdigest(),
            "thread_id": st.thread_id, "turn_id": st.current_turn, "role": role,
            "timestamp": ts_iso, "prompt_hash": digest["prompt_hash"],
            "char_count": digest["char_count"], "token_estimate": digest["token_estimate"],
            "structure_json": json.dumps(digest["structure"], ensure_ascii=False),
            "source": "rollout", "raw_file": name, "raw_line": line_no,
            "file_identity": identity, "evidence_level": "direct",
            "timestamp_confidence": ts_conf, "parser_version": PARSER_VERSION,
        }
        self.raw_store.insert(fact, text)

    @staticmethod
    def _mcp_result(result: object) -> tuple[str, str | None]:
        """Ok->success；Err->failed，error_class 取 Err 键的类型签名（不取正文）。"""
        if isinstance(result, dict) and "Err" in result:
            err = result["Err"]
            if isinstance(err, dict) and err:
                sig = next(iter(err.keys()))
            elif isinstance(err, str) and re.fullmatch(r"[A-Za-z][\w:\-]{0,60}", err):
                sig = err  # 枚举单元变体名属于类型签名
            else:
                sig = type(err).__name__
            return "failed", f"Err:{_sanitize_token(sig)}"
        return "success", None

    def _flush_pending_turn_starts(self, st: _FileState, turn_id: str | None = None) -> None:
        """冲刷挂起的 turn_started 事件。

        turn_id 指定时只冲刷该回合（其 turn_context 已到达，归属已确定）；
        None 时冲刷全部（扫描批次结束或回合终结，以 project_for 兜底）。
        若该 turn_started 已在前一增量批次按会话归属兜底落库，随后到达的
        turn_context 会通过 correct_turn_attribution 修正其归属。
        """
        if not st.pending_turn_starts:
            return
        keep: list[dict] = []
        for p in st.pending_turn_starts:
            if turn_id is not None and p["turn_id"] != turn_id:
                keep.append(p)
                continue
            self._emit(
                p["rec"], p["name"], p["line_no"], p["identity"], st,
                event_type="turn_started", status="unknown", confidence=1.0,
                turn_id=p["turn_id"], ts_override=p["ts_override"],
                project=st.project_for(p["turn_id"]),
            )
        st.pending_turn_starts = keep

    def _correct_buffered_turn_attribution(
        self,
        st: _FileState,
        turn_id: str,
        project: tuple[str | None, str | None],
    ) -> None:
        """修正同一批内已进入写入缓冲、但早于 turn_context 的事件。"""
        for event in self._events:
            if event.pair_scope == st.pair_scope and event.turn_id == turn_id:
                event.project_id, event.project_name = project

    # ---- 事件构造与落库 ----

    def _record_ts(self, rec: dict) -> tuple[str | None, str]:
        parsed = parse_timestamp(rec.get("timestamp"))
        if parsed is None:
            return None, "low"
        return iso_z(parsed[0]), parsed[1]

    def _emit(
        self, rec, name, line_no, identity, st: _FileState, *,
        event_type, status, confidence,
        turn_id=None, call_id=None, tool_name=None, tool_kind=None,
        mcp_server=None, mcp_tool=None, duration_ms=None, error_class=None,
        project=None, ts_override=None,
    ) -> None:
        ts_raw = ts_override if ts_override is not None else rec.get("timestamp")
        parsed = parse_timestamp(ts_raw)
        if parsed is None:
            parsed = parse_timestamp(rec.get("timestamp"))
        if parsed is None:
            self._error(name, line_no, identity, f"{event_type} missing/invalid timestamp")
            return
        ts_iso, ts_conf = iso_z(parsed[0]), parsed[1]
        project_id, project_name = project if project is not None else (None, None)
        event = Event(
            timestamp=ts_iso,
            event_type=event_type,
            status=status,
            confidence=confidence,
            timestamp_confidence=ts_conf,
            parser_version=PARSER_VERSION,
            raw_ref=RawRef(file=name, line=line_no),
            file_identity=identity,
            pair_scope=st.pair_scope,
            project_id=project_id,
            project_name=project_name,
            thread_id=st.thread_id,
            turn_id=turn_id,
            call_id=call_id,
            tool_name=tool_name,
            tool_kind=tool_kind,
            mcp_server=mcp_server,
            mcp_tool=mcp_tool,
            duration_ms=duration_ms,
            error_class=error_class,
        )
        payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
        ptype = payload.get("type") or ""
        assoc = call_id or turn_id or ""
        dedupe = hashlib.sha256(
            "|".join(
                ["rollout", identity, str(line_no), str(rec.get("type")), str(ptype), str(assoc)]
            ).encode("utf-8")
        ).hexdigest()
        self._events.append(event)
        self._dedupes.append(dedupe)
        if len(self._events) >= _FLUSH_EVERY:
            self._flush()

    def _error(self, name, line_no, identity, reason, kind: str = "parse_error") -> None:
        self._errors.append(
            {
                "id": uuid.uuid4().hex,
                "dedupe_key": hashlib.sha256(
                    f"rollout|{identity}|{line_no}|{kind}".encode("utf-8")
                ).hexdigest(),
                "file_identity": identity,
                "raw_file": name,
                "raw_line": line_no,
                "kind": kind,
                "reason": reason,
            }
        )
        if kind == "warning":
            self.stats.warnings.append(f"{name}:{line_no} {reason}")

    def _flush(self) -> None:
        if self._events:
            ins, skip = self.store.insert_events(self._events, self._dedupes)
            self.stats.events_inserted += ins
            self.stats.events_skipped += skip
            self._events, self._dedupes = [], []
        if self._prompt_facts:
            ins, _ = self.store.insert_prompt_facts(self._prompt_facts)
            self.stats.prompt_facts_inserted += ins
            self._prompt_facts = []
        if self._errors:
            self.stats.parse_errors += self.store.insert_parse_errors(
                [e for e in self._errors if e["kind"] == "parse_error"]
            )
            self.store.insert_parse_errors([e for e in self._errors if e["kind"] != "parse_error"])
            self._errors = []
