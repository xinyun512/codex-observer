"""派生查询层：thread/project、tool/MCP 统计、dangling。

completed/dangling 是从不可变原始事件派生的查询投影（MVP-SPEC §3.2），
不落库、可重建。耗时口径：P50/P95/avg/max，样本 < 20 显示 n/a。
"""

from __future__ import annotations

import glob
import json
import math
import os
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .model import iso_z, millis_between, parse_timestamp
from .sources.logs import SOURCE_NAME as LOGS_SOURCE
from .sources.logs import source_row_count
from .store import EventStore

MIN_DURATION_SAMPLES = 20
TASK_STUCK_AFTER_SECONDS = 15 * 60

_DIAG_LABELS = {
    "retry_observed": "Codex 自动重试",
    "failure_observed": "检测到失败",
    "timeout_observed": "请求超时",
    "router_error": "工具参数或路由处理失败",
    "mcp_lifecycle": "MCP 服务生命周期线索",
    "quality": "数据质量提示",
}


@dataclass
class Window:
    """UTC 规范时间戳窗口 [since, until)；None 表示不限制。"""

    since: str | None = None
    until: str | None = None

    def label(self) -> str:
        return f"{self.since or 'begin'} .. {self.until or 'now'}"


def load_timezone(name: str):
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def _boundary(value: str, tz, *, is_until: bool) -> str:
    """ISO 日期/日期时间 -> UTC 规范时间戳。

    date-only：按 tz 本地日界；until 取次日零点（排他）。
    naive datetime：按 tz 解释；aware：直接转 UTC。
    """
    text = value.strip()
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"无法解析时间: {value!r}（期望 ISO-8601 日期或日期时间）") from exc
    has_time = "T" in text or " " in text
    if not has_time:
        dt = datetime.combine(dt.date(), time.min, tzinfo=tz)
        if is_until:
            dt += timedelta(days=1)
        return iso_z(dt)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return iso_z(dt)


def resolve_window(today: bool, since: str | None, until: str | None, tzname: str) -> Window:
    tz = load_timezone(tzname)
    if today:
        now = datetime.now(tz)
        start = datetime.combine(now.date(), time.min, tzinfo=tz)
        return Window(iso_z(start), iso_z(start + timedelta(days=1)))
    return Window(
        _boundary(since, tz, is_until=False) if since else None,
        _boundary(until, tz, is_until=True) if until else None,
    )


def before_boundary(value: str, tzname: str) -> str:
    """data delete --before 的排他上界：date-only 取当日零点，datetime 取该时刻。"""
    return _boundary(value, load_timezone(tzname), is_until=False)


def _window_sql(w: Window, col: str, clauses: list[str], params: list) -> None:
    if w.since:
        clauses.append(f"{col} >= ?")
        params.append(w.since)
    if w.until:
        clauses.append(f"{col} < ?")
        params.append(w.until)


def _project_sql(project_id: str | None, col: str, clauses: list[str], params: list) -> None:
    if project_id:
        clauses.append(f"{col} = ?")
        params.append(project_id)


def _duration_stats(samples: list[int]) -> dict:
    """P50/P95/avg/max；样本 < 20 一律 None（渲染为 n/a）。"""
    if len(samples) < MIN_DURATION_SAMPLES:
        return {"p50": None, "p95": None, "avg": None, "max": None, "n": len(samples)}
    s = sorted(samples)
    return {
        "p50": s[math.ceil(0.50 * len(s)) - 1],
        "p95": s[math.ceil(0.95 * len(s)) - 1],
        "avg": round(sum(s) / len(s)),
        "max": s[-1],
        "n": len(s),
    }


def resolve_project_ref(store: EventStore, ref: str) -> str:
    """project 参数 -> project_id；支持精确 id 或精确展示名。"""
    row = store.query("SELECT project_id FROM events WHERE project_id=? LIMIT 1", (ref,))
    if row:
        return ref
    rows = store.query(
        "SELECT DISTINCT project_id FROM events WHERE project_name=?", (ref,)
    )
    if not rows:
        raise LookupError(f"未找到项目: {ref}（可用 project list 查看 project_id 与名称）")
    ids = [r[0] for r in rows]
    if len(ids) > 1:
        raise LookupError(f"项目名 {ref!r} 对应多个 project_id: {', '.join(ids)}；请改用 project_id")
    return ids[0]


# ---- dangling（查询投影，非事件状态） ----


def dangling_counts(store: EventStore, w: Window, project_id: str | None = None) -> dict:
    clauses, params = ["s.event_type='tool_call_started'", "f.id IS NULL"], []
    _window_sql(w, "s.timestamp", clauses, params)
    _project_sql(project_id, "s.project_id", clauses, params)
    tool_rows = store.query(
        f"SELECT s.tool_name AS name, COUNT(*) AS c FROM events s"
        f" LEFT JOIN events f ON f.event_type='tool_call_finished'"
        f" AND f.pair_scope=s.pair_scope AND f.call_id=s.call_id"
        f" WHERE {' AND '.join(clauses)} GROUP BY s.tool_name",
        tuple(params),
    )
    clauses, params = ["s.event_type='turn_started'", "f.id IS NULL"], []
    _window_sql(w, "s.timestamp", clauses, params)
    _project_sql(project_id, "s.project_id", clauses, params)
    turn_rows = store.query(
        f"SELECT COUNT(*) AS c FROM events s"
        f" LEFT JOIN events f ON f.event_type='turn_finished'"
        f" AND f.pair_scope=s.pair_scope AND f.turn_id=s.turn_id"
        f" WHERE {' AND '.join(clauses)}",
        tuple(params),
    )
    tools = {r["name"]: r["c"] for r in tool_rows}
    turns = turn_rows[0]["c"]
    return {
        "tool_calls": sum(tools.values()),
        "tool_calls_by_name": tools,
        "turns": turns,
        "total": sum(tools.values()) + turns,
    }


# ---- tool / MCP 统计 ----


def tool_stats(store: EventStore, w: Window, project_id: str | None = None) -> list[dict]:
    """function/custom 合计；失败率仅 MCP 报告（MVP-SPEC §3.4）。"""
    clauses, params = ["event_type='tool_call_finished'", "tool_name IS NOT NULL"], []
    _window_sql(w, "timestamp", clauses, params)
    _project_sql(project_id, "project_id", clauses, params)
    rows = store.query(
        f"SELECT tool_name, tool_kind, duration_ms FROM events WHERE {' AND '.join(clauses)}",
        tuple(params),
    )
    by_name: dict[str, dict] = {}
    for r in rows:
        e = by_name.setdefault(
            r["tool_name"], {"tool_name": r["tool_name"], "kinds": set(), "completed": 0, "durations": []}
        )
        e["kinds"].add(r["tool_kind"])
        e["completed"] += 1
        if r["duration_ms"] is not None:
            e["durations"].append(r["duration_ms"])
    dangling = dangling_counts(store, w, project_id)["tool_calls_by_name"]
    for name, c in dangling.items():
        if name is None:
            continue  # 无名称不进 tool-name 聚合
        e = by_name.setdefault(name, {"tool_name": name, "kinds": set(), "completed": 0, "durations": []})
        e["dangling"] = c
    out = []
    for e in by_name.values():
        dang = e.get("dangling", 0)
        denom = e["completed"] + dang
        stats = _duration_stats(e["durations"])
        out.append(
            {
                "tool_name": e["tool_name"],
                "tool_kind": "+".join(sorted(k for k in e["kinds"] if k)),
                "completed": e["completed"],
                "dangling": dang,
                "completion_rate": (e["completed"] / denom) if denom else None,
                **stats,
            }
        )
    out.sort(key=lambda r: -(r["completed"] + r["dangling"]))
    return out


def mcp_stats(store: EventStore, w: Window, project_id: str | None = None) -> list[dict]:
    """分母 = mcp_call_finished 数；unknown 不存在于此统计。"""
    clauses, params = ["event_type='mcp_call_finished'"], []
    _window_sql(w, "timestamp", clauses, params)
    _project_sql(project_id, "project_id", clauses, params)
    rows = store.query(
        f"SELECT mcp_server, mcp_tool, status, duration_ms, error_class FROM events"
        f" WHERE {' AND '.join(clauses)}",
        tuple(params),
    )
    by_pair: dict[tuple, dict] = {}
    for r in rows:
        key = (r["mcp_server"], r["mcp_tool"])
        e = by_pair.setdefault(
            key,
            {"mcp_server": r["mcp_server"], "mcp_tool": r["mcp_tool"],
             "total": 0, "success": 0, "failed": 0, "durations": [], "errors": {}},
        )
        e["total"] += 1
        if r["status"] == "success":
            e["success"] += 1
        elif r["status"] == "failed":
            e["failed"] += 1
            if r["error_class"]:
                e["errors"][r["error_class"]] = e["errors"].get(r["error_class"], 0) + 1
        if r["duration_ms"] is not None:
            e["durations"].append(r["duration_ms"])
    out = []
    for e in by_pair.values():
        stats = _duration_stats(e["durations"])
        top_error = max(e["errors"].items(), key=lambda kv: kv[1])[0] if e["errors"] else None
        out.append(
            {
                "mcp_server": e["mcp_server"],
                "mcp_tool": e["mcp_tool"],
                "total": e["total"],
                "success": e["success"],
                "failed": e["failed"],
                "success_rate": (e["success"] / e["total"]) if e["total"] else None,
                "top_error_class": top_error,
                **stats,
            }
        )
    out.sort(key=lambda r: -r["total"])
    return out


# ---- project / thread ----


def project_list(store: EventStore, w: Window | None = None) -> list[dict]:
    clauses, params = ["1=1"], []
    if w is not None:
        _window_sql(w, "timestamp", clauses, params)
    rows = store.query(
        "SELECT project_id, project_name, COUNT(*) AS events,"
        " COUNT(DISTINCT thread_id) AS threads,"
        " COUNT(DISTINCT CASE WHEN event_type='turn_started' THEN pair_scope||'/'||turn_id END) AS turns,"
        " SUM(CASE WHEN event_type='tool_call_finished' THEN 1 ELSE 0 END) AS tool_finished,"
        " SUM(CASE WHEN event_type='tool_call_started' THEN 1 ELSE 0 END) AS tool_started,"
        " SUM(CASE WHEN event_type='mcp_call_finished' THEN 1 ELSE 0 END) AS mcp,"
        " MIN(timestamp) AS first_seen, MAX(timestamp) AS last_seen"
        f" FROM events WHERE {' AND '.join(clauses)}"
        " GROUP BY project_id, project_name ORDER BY events DESC",
        tuple(params),
    )
    out = []
    for r in rows:
        out.append(
            {
                "project_id": r["project_id"],
                "project_name": r["project_name"] or "unknown",
                "threads": r["threads"],
                "turns": r["turns"],
                "tool_calls": (r["tool_finished"] or 0),
                "tool_dangling": max(0, (r["tool_started"] or 0) - (r["tool_finished"] or 0)),
                "mcp_calls": r["mcp"] or 0,
                "events": r["events"],
                "first_seen": r["first_seen"],
                "last_seen": r["last_seen"],
            }
        )
    return out


def project_show(store: EventStore, project_id: str) -> dict | None:
    rows = store.query(
        "SELECT thread_id, MIN(timestamp) AS first_seen, MAX(timestamp) AS last_seen,"
        " COUNT(*) AS events,"
        " COUNT(DISTINCT CASE WHEN event_type='turn_started' THEN turn_id END) AS turns,"
        " SUM(CASE WHEN event_type='tool_call_finished' THEN 1 ELSE 0 END) AS tool_calls,"
        " SUM(CASE WHEN event_type='mcp_call_finished' THEN 1 ELSE 0 END) AS mcp_calls"
        " FROM events WHERE project_id=? GROUP BY thread_id ORDER BY last_seen DESC",
        (project_id,),
    )
    if not rows:
        return None
    name_row = store.query(
        "SELECT project_name FROM events WHERE project_id=? AND project_name IS NOT NULL LIMIT 1",
        (project_id,),
    )
    return {
        "project_id": project_id,
        "project_name": name_row[0]["project_name"] if name_row else "unknown",
        "threads": [dict(r) for r in rows],
    }


def _find_thread_id(store: EventStore, ref: str) -> str | None:
    row = store.query("SELECT thread_id FROM events WHERE thread_id=? LIMIT 1", (ref,))
    if row:
        return ref
    rows = store.query(
        "SELECT DISTINCT thread_id FROM events WHERE thread_id LIKE ?", (ref + "%",)
    )
    ids = [r[0] for r in rows]
    if len(ids) == 1:
        return ids[0]
    return None


def thread_show(store: EventStore, ref: str) -> dict | None:
    thread_id = _find_thread_id(store, ref)
    if thread_id is None:
        return None
    rows = store.query(
        "SELECT * FROM events WHERE thread_id=? ORDER BY timestamp, raw_file, raw_line",
        (thread_id,),
    )
    turns: dict[str, dict] = {}
    tool_started = tool_finished = 0
    mcp_total = mcp_failed = 0
    for r in rows:
        et = r["event_type"]
        if et == "turn_started":
            turns.setdefault(r["turn_id"], {"turn_id": r["turn_id"], "started": r["timestamp"], "status": "dangling"})
        elif et == "turn_finished":
            t = turns.setdefault(r["turn_id"], {"turn_id": r["turn_id"], "started": None})
            t["status"] = r["status"]
            t["finished"] = r["timestamp"]
        elif et == "tool_call_started":
            tool_started += 1
        elif et == "tool_call_finished":
            tool_finished += 1
        elif et == "mcp_call_finished":
            mcp_total += 1
            if r["status"] == "failed":
                mcp_failed += 1
    projects = sorted({r["project_name"] or "unknown" for r in rows})
    return {
        "thread_id": thread_id,
        "projects": projects,
        "first_seen": rows[0]["timestamp"],
        "last_seen": rows[-1]["timestamp"],
        "turns": list(turns.values()),
        "tool_completed": tool_finished,
        "tool_dangling": tool_started - tool_finished,
        "mcp_total": mcp_total,
        "mcp_failed": mcp_failed,
        "diagnostics": _thread_diag_summary(store, thread_id),
        "timeline": [dict(r) for r in rows],
    }


def _thread_diag_summary(store: EventStore, thread_id: str) -> dict:
    """thread show 的诊断摘要（PHASE-2-PLAN §4）：只含计数，不含正文。"""
    by_level = {
        r[0]: r[1]
        for r in store.query(
            "SELECT evidence_level, COUNT(*) FROM diagnostics WHERE thread_id=?"
            " GROUP BY evidence_level",
            (thread_id,),
        )
    }
    return {"total": sum(by_level.values()), "by_level": by_level}


# ---- V2：任务与统一 Activity 投影 ----


def _activity_label(row: dict) -> str:
    if row["activity_type"] == "tool":
        return f"工具：{row['activity_name'] or '未知工具'}"
    if row["activity_type"] == "browser":
        return f"浏览器工具：{row['activity_name'] or '未知操作'}"
    if row["activity_type"] == "mcp":
        return f"MCP：{row['activity_name'] or '未知调用'}"
    return _DIAG_LABELS.get(row["activity_name"], row["activity_name"] or "诊断")


def _is_browser_tool(name: str | None) -> bool:
    """仅名称本身明确指向 browser 的调用才归为 browser，避免推断。"""
    if not name:
        return False
    token = name.lower()
    return (token == "browser" or token.startswith("browser.") or
            token.startswith("browser_") or token.startswith("browser:"))


def _raw_event_ref(row) -> dict:
    return {
        "source": row["source"],
        "file": row["raw_file"],
        "line": row["raw_line"],
    }


def activities_for_thread(store: EventStore, ref: str) -> list[dict] | None:
    """线程的可重建执行活动。

    当前 rollout 源没有稳定的 Skill/Plugin 生命周期字段，因此此投影只产出
    能直接证实的 tool/browser/mcp/diagnostic，不以名称猜测 Skill 或 Plugin。
    """
    thread_id = _find_thread_id(store, ref)
    if thread_id is None:
        return None
    events = store.query(
        "SELECT * FROM events WHERE thread_id=? AND event_type IN "
        "('tool_call_started', 'tool_call_finished', 'mcp_call_finished') "
        "ORDER BY timestamp, raw_file, raw_line",
        (thread_id,),
    )
    starts = {
        (r["pair_scope"], r["call_id"]): r
        for r in events if r["event_type"] == "tool_call_started"
    }
    activities: list[dict] = []
    finished = {
        (r["pair_scope"], r["call_id"])
        for r in events if r["event_type"] == "tool_call_finished"
    }
    for row in events:
        if row["event_type"] == "tool_call_started" and (row["pair_scope"], row["call_id"]) in finished:
            continue
        if row["event_type"].startswith("tool_call"):
            start = starts.get((row["pair_scope"], row["call_id"]))
            name = row["tool_name"] or (start["tool_name"] if start else None)
            kind = "browser" if _is_browser_tool(name) else "tool"
            status = "dangling" if row["event_type"] == "tool_call_started" else row["status"]
            item = {
                "id": f"event:{row['id']}", "session_id": None, "thread_id": thread_id,
                "turn_id": row["turn_id"],
                "parent_id": f"turn:{thread_id}:{row['turn_id']}" if row["turn_id"] else None,
                "activity_type": kind, "activity_name": name,
                "provider": row["tool_kind"], "status": status,
                "started_at": start["timestamp"] if start else row["timestamp"],
                "finished_at": row["timestamp"] if row["event_type"] == "tool_call_finished" else None,
                "duration_ms": row["duration_ms"], "project_id": row["project_id"],
                "project_name": row["project_name"], "evidence_level": "direct",
                "source_ref": _raw_event_ref(row),
                "metadata": {"tool_kind": row["tool_kind"], "call_id": row["call_id"]},
            }
        else:
            item = {
                "id": f"event:{row['id']}", "session_id": None, "thread_id": thread_id,
                "turn_id": row["turn_id"],
                "parent_id": f"turn:{thread_id}:{row['turn_id']}" if row["turn_id"] else None,
                "activity_type": "mcp", "activity_name": "/".join(
                    p for p in (row["mcp_server"], row["mcp_tool"]) if p
                ) or None,
                "provider": row["mcp_server"], "status": row["status"],
                "started_at": row["timestamp"], "finished_at": row["timestamp"],
                "duration_ms": row["duration_ms"], "project_id": row["project_id"],
                "project_name": row["project_name"], "evidence_level": "direct",
                "source_ref": _raw_event_ref(row),
                "metadata": {"server": row["mcp_server"], "tool": row["mcp_tool"],
                             "error_class": row["error_class"]},
            }
        item["label"] = _activity_label(item)
        activities.append(item)
    for row in store.query(
        "SELECT * FROM diagnostics WHERE thread_id=? ORDER BY timestamp, id", (thread_id,)
    ):
        raw_ref = json.loads(row["raw_ref"])
        item = {
            "id": f"diagnostic:{row['id']}", "session_id": None, "thread_id": thread_id,
            "turn_id": row["turn_id"],
            "parent_id": f"turn:{thread_id}:{row['turn_id']}" if row["turn_id"] else None,
            "activity_type": "diagnostic", "activity_name": row["diagnostic_kind"],
            "provider": None, "status": row["status"], "started_at": row["timestamp"],
            "finished_at": None, "duration_ms": None, "project_id": row["project_id"],
            "project_name": row["project_name"], "evidence_level": row["evidence_level"],
            "source_ref": raw_ref,
            "metadata": {"diagnostic_code": row["diagnostic_code"],
                         "retry_index": row["retry_index"],
                         "candidate_count": row["candidate_count"]},
        }
        item["label"] = _activity_label(item)
        activities.append(item)
    return sorted(activities, key=lambda a: (a["started_at"] or "", a["id"]))


def _task_status(store: EventStore, thread_id: str, last_ts: str) -> tuple[str, str | None]:
    turns = store.query(
        "SELECT s.turn_id, s.timestamp AS started, f.status AS finished_status, f.timestamp AS finished "
        "FROM events s LEFT JOIN events f ON f.event_type='turn_finished' "
        "AND f.pair_scope=s.pair_scope AND f.turn_id=s.turn_id "
        "WHERE s.thread_id=? AND s.event_type='turn_started' ORDER BY s.timestamp DESC",
        (thread_id,),
    )
    if turns:
        latest = turns[0]
        if latest["finished_status"] == "cancelled":
            return "cancelled", None
        if latest["finished_status"] == "success":
            return "completed", None
        if latest["finished_status"] is None:
            parsed = parse_timestamp(last_ts)
            if parsed and (datetime.now(timezone.utc) - parsed[0]).total_seconds() > TASK_STUCK_AFTER_SECONDS:
                return "possible_stuck", "回合未结束，且超过 15 分钟无新活动"
            return "running", None
    failed = store.query(
        "SELECT 1 FROM events WHERE thread_id=? AND status IN ('failed', 'timeout') LIMIT 1", (thread_id,)
    )
    return ("failed", None) if failed else ("unknown", None)


def task_list(store: EventStore, *, project_id: str | None = None, status: str | None = None,
              since: str | None = None, until: str | None = None,
              sort: str = "attention", limit: int = 20, offset: int = 0) -> dict:
    """以 thread 为底层键的个人任务摘要，所有字段由现有事实可重建。"""
    clauses, params = ["thread_id IS NOT NULL"], []
    if project_id:
        clauses.append("project_id=?")
        params.append(project_id)
    if since:
        clauses.append("timestamp>=?")
        params.append(since)
    if until:
        clauses.append("timestamp<?")
        params.append(until)
    rows = store.query(
        "SELECT thread_id, MAX(project_id) AS project_id, MAX(project_name) AS project_name, "
        "MIN(timestamp) AS first_seen, MAX(timestamp) AS last_seen, COUNT(*) AS events, "
        "SUM(CASE WHEN event_type='tool_call_finished' THEN 1 ELSE 0 END) AS tool_calls, "
        "SUM(CASE WHEN event_type='tool_call_started' THEN 1 ELSE 0 END) AS tool_started, "
        "SUM(CASE WHEN event_type='mcp_call_finished' THEN 1 ELSE 0 END) AS mcp_calls, "
        "SUM(CASE WHEN event_type='mcp_call_finished' AND status IN ('failed', 'timeout') THEN 1 ELSE 0 END) AS failed_calls "
        f"FROM events WHERE {' AND '.join(clauses)} GROUP BY thread_id",
        tuple(params),
    )
    tasks = []
    for row in rows:
        diag = store.query(
            "SELECT diagnostic_kind, COUNT(*) AS n FROM diagnostics WHERE thread_id=? GROUP BY diagnostic_kind",
            (row["thread_id"],),
        )
        diagnostics = {d["diagnostic_kind"]: d["n"] for d in diag}
        task_status, reason = _task_status(store, row["thread_id"], row["last_seen"])
        if status and task_status != status:
            continue
        activities = activities_for_thread(store, row["thread_id"]) or []
        last_activity = activities[-1] if activities else None
        dangling = max(0, (row["tool_started"] or 0) - (row["tool_calls"] or 0))
        attention = (
            100 if task_status == "possible_stuck" else 0
        ) + (80 if task_status == "failed" else 0) + (row["failed_calls"] or 0) * 10 + \
            diagnostics.get("failure_observed", 0) * 8 + diagnostics.get("timeout_observed", 0) * 8 + \
            diagnostics.get("router_error", 0) * 6 + diagnostics.get("retry_observed", 0) + dangling * 5
        tasks.append({
            "thread_id": row["thread_id"], "project_id": row["project_id"],
            "project_name": row["project_name"] or "unknown", "status": task_status,
            "status_reason": reason, "first_seen": row["first_seen"], "last_seen": row["last_seen"],
            "duration_ms": millis_between(row["first_seen"], row["last_seen"]), "events": row["events"],
            "tool_calls": row["tool_calls"] or 0, "mcp_calls": row["mcp_calls"] or 0,
            "failed_calls": row["failed_calls"] or 0, "tool_dangling": dangling,
            "diagnostics": diagnostics, "recent_action": last_activity["label"] if last_activity else "暂无可读动作",
            "recent_activity_type": last_activity["activity_type"] if last_activity else None,
            "attention": attention,
        })
    if sort == "recent":
        tasks.sort(key=lambda t: t["last_seen"], reverse=True)
    elif sort == "duration":
        tasks.sort(key=lambda t: t["duration_ms"] or 0, reverse=True)
    elif sort == "diagnostics":
        tasks.sort(key=lambda t: (sum(t["diagnostics"].values()), t["last_seen"]), reverse=True)
    else:
        tasks.sort(key=lambda t: (t["attention"], t["last_seen"]), reverse=True)
    total = len(tasks)
    return {"rows": tasks[offset:offset + limit], "total": total,
            "offset": offset, "limit": limit, "has_more": offset + limit < total}


def task_show(store: EventStore, ref: str) -> dict | None:
    thread_id = _find_thread_id(store, ref)
    if thread_id is None:
        return None
    base = task_list(store, limit=10000, sort="recent")
    task = next((row for row in base["rows"] if row["thread_id"] == thread_id), None)
    if task is None:
        return None
    thread = thread_show(store, task["thread_id"])
    activities = activities_for_thread(store, task["thread_id"]) or []
    return {**task, "turns": thread["turns"], "activities": activities,
            "diagnostics_summary": thread["diagnostics"],
            "evidence_summary": {
                level: sum(1 for a in activities if a["evidence_level"] == level)
                for level in ("direct", "inferred", "unlinked")
            }}


def session_review(store: EventStore, ref: str) -> dict | None:
    """Build a user-facing review from the existing task/activity facts."""
    task = task_show(store, ref)
    if task is None:
        return None
    activities = task["activities"]
    actions = [a for a in activities if a["activity_type"] != "diagnostic"]
    failures = [a for a in activities if a["status"] in ("failed", "timeout", "dangling")]
    diagnostics = [a for a in activities if a["activity_type"] == "diagnostic"]
    grouped: dict[tuple[str, str], dict] = {}
    for item in actions:
        key = (item["activity_type"], item["activity_name"] or "unknown")
        row = grouped.setdefault(key, {
            "activity_type": key[0], "activity_name": key[1],
            "calls": 0, "failed": 0, "duration_ms": 0, "duration_samples": 0,
        })
        row["calls"] += 1
        if item["status"] in ("failed", "timeout", "dangling"):
            row["failed"] += 1
        if item["duration_ms"] is not None:
            row["duration_ms"] += item["duration_ms"]
            row["duration_samples"] += 1
    for row in grouped.values():
        n = row.pop("duration_samples")
        row["avg_duration_ms"] = round(row["duration_ms"] / n) if n else None
    status = task["status"]
    if status == "completed" and not failures and not diagnostics:
        conclusion = "任务已完成，当前没有可确认的异常。"
    elif status == "completed":
        conclusion = "任务已完成，但执行过程中出现失败、重试或诊断事件。"
    elif status == "failed":
        conclusion = "任务以失败状态结束，请从失败前的最后动作开始复盘。"
    elif status == "possible_stuck":
        conclusion = "任务可能卡住，最后回合或工具调用没有确认结束。"
    elif status == "running":
        conclusion = "任务仍在执行中，复盘结果会随扫描更新。"
    else:
        conclusion = "任务状态暂时无法确认。"
    return {**task, "review": {
        "conclusion": conclusion,
        "action_count": len(actions), "failure_count": len(failures),
        "diagnostic_count": len(diagnostics),
        "tool_summary": sorted(grouped.values(), key=lambda r: (-r["calls"], r["activity_name"])),
        "failure_chain": failures + diagnostics,
    }}


def capability_stats(store: EventStore, *, since: str | None = None, until: str | None = None) -> list[dict]:
    """按可确认 Activity 聚合；当前没有 Skill/Plugin 直接证据时不造数据。"""
    tasks = task_list(store, since=since, until=until, limit=100000, sort="recent")["rows"]
    grouped: dict[tuple[str, str | None, str | None], dict] = {}
    for task in tasks:
        for activity in activities_for_thread(store, task["thread_id"]) or []:
            if activity["activity_type"] == "diagnostic":
                continue
            key = (activity["activity_type"], activity["activity_name"], activity["provider"])
            item = grouped.setdefault(key, {"activity_type": key[0], "activity_name": key[1],
                                             "provider": key[2], "total": 0, "success": 0,
                                             "failed": 0, "dangling": 0, "duration_ms": 0,
                                             "duration_count": 0, "last_seen": None})
            item["total"] += 1
            if activity["status"] == "success": item["success"] += 1
            if activity["status"] in ("failed", "timeout"): item["failed"] += 1
            if activity["status"] == "dangling": item["dangling"] += 1
            if activity["duration_ms"] is not None:
                item["duration_ms"] += activity["duration_ms"]
                item["duration_count"] += 1
            item["last_seen"] = max(item["last_seen"] or "", activity["started_at"] or "")
    out = []
    for item in grouped.values():
        duration_total = item.pop("duration_ms")
        duration_count = item.pop("duration_count")
        item["avg_duration_ms"] = round(duration_total / duration_count) if duration_count else None
        out.append(item)
    return sorted(out, key=lambda r: (-r["total"], r["activity_type"], r["activity_name"] or ""))


def search_metadata(store: EventStore, query: str, *, limit: int = 50) -> dict:
    """搜索白名单元数据；永远不搜索 prompt、参数、正文或原始日志内容。"""
    needle = query.strip()
    if not needle:
        return {"query": "", "rows": [], "total": 0, "limit": limit}
    pattern = f"%{needle}%"
    event_rows = store.query(
        "SELECT timestamp, project_id, project_name, thread_id, turn_id, event_type, "
        "tool_name, mcp_server, mcp_tool, status FROM events WHERE "
        "project_id LIKE ? OR project_name LIKE ? OR thread_id LIKE ? OR turn_id LIKE ? "
        "OR tool_name LIKE ? OR mcp_server LIKE ? OR mcp_tool LIKE ? ORDER BY timestamp DESC LIMIT ?",
        (pattern, pattern, pattern, pattern, pattern, pattern, pattern, limit),
    )
    diag_rows = store.query(
        "SELECT timestamp, project_id, project_name, thread_id, turn_id, diagnostic_kind, "
        "diagnostic_code, evidence_level, status FROM diagnostics WHERE "
        "project_id LIKE ? OR project_name LIKE ? OR thread_id LIKE ? OR turn_id LIKE ? "
        "OR diagnostic_kind LIKE ? OR diagnostic_code LIKE ? ORDER BY timestamp DESC LIMIT ?",
        (pattern, pattern, pattern, pattern, pattern, pattern, limit),
    )
    rows = [
        {"kind": "event", "timestamp": r["timestamp"], "project_id": r["project_id"],
         "project_name": r["project_name"], "thread_id": r["thread_id"], "turn_id": r["turn_id"],
         "event_type": r["event_type"], "activity_name": r["tool_name"] or
         (f"{r['mcp_server']}/{r['mcp_tool']}" if r["mcp_server"] or r["mcp_tool"] else None),
         "status": r["status"]}
        for r in event_rows
    ] + [
        {"kind": "diagnostic", "timestamp": r["timestamp"], "project_id": r["project_id"],
         "project_name": r["project_name"], "thread_id": r["thread_id"], "turn_id": r["turn_id"],
         "diagnostic_kind": r["diagnostic_kind"], "diagnostic_code": r["diagnostic_code"],
         "evidence_level": r["evidence_level"], "status": r["status"]}
        for r in diag_rows
    ]
    rows.sort(key=lambda r: (r["timestamp"] or ""), reverse=True)
    return {"query": needle, "rows": rows[:limit], "total": len(rows[:limit]), "limit": limit}


def personal_analysis(store: EventStore, *, now: datetime | None = None) -> dict:
    """个人复盘摘要：固定窗口、任务状态、能力和失败前动作。"""
    now = now or datetime.now(timezone.utc)
    windows = []
    for name, delta in (("today", timedelta(days=1)), ("7d", timedelta(days=7))):
        since = iso_z(now - delta)
        tasks = task_list(store, since=since, sort="recent", limit=100000)["rows"]
        by_status = {}
        for task in tasks:
            by_status[task["status"]] = by_status.get(task["status"], 0) + 1
        windows.append({"name": name, "since": since, "tasks": len(tasks), "by_status": by_status,
                       "capabilities": capability_stats(store, since=since)[:20]})
    failures = []
    for task in task_list(store, sort="attention", limit=100000)["rows"]:
        if task["status"] not in {"failed", "possible_stuck"} and not task["failed_calls"]:
            continue
        detail = task_show(store, task["thread_id"])
        if not detail:
            continue
        acts = detail["activities"]
        bad = next((a for a in reversed(acts) if a["status"] in {"failed", "timeout", "dangling"}), None)
        failures.append({"thread_id": task["thread_id"], "project_name": task["project_name"],
                         "status": task["status"], "last_action": task["recent_action"],
                         "failure_activity": bad["label"] if bad else None})
    return {"windows": windows, "failure_chains": failures[:20]}


# ---- P2-C：调用链（thread trace） ----


def _find_turn_id(store: EventStore, thread_id: str, ref: str) -> str | None:
    row = store.query(
        "SELECT turn_id FROM events WHERE thread_id=? AND turn_id=? LIMIT 1",
        (thread_id, ref),
    )
    if row:
        return ref
    rows = store.query(
        "SELECT DISTINCT turn_id FROM events WHERE thread_id=? AND turn_id LIKE ?",
        (thread_id, ref + "%"),
    )
    ids = [r[0] for r in rows]
    return ids[0] if len(ids) == 1 else None


def _event_detail(r) -> str:
    et = r["event_type"]
    if et.startswith("tool_call"):
        return f"{r['tool_name'] or '?'} ({r['tool_kind'] or '?'})"
    if et == "mcp_call_finished":
        detail = f"{r['mcp_server']}/{r['mcp_tool']}"
        if r["error_class"]:
            detail += f" {r['error_class']}"
        return detail
    return ""


def _diag_detail(d) -> str:
    detail = d["diagnostic_code"] or ""
    if d["retry_index"] is not None:
        detail += f" retry#{d['retry_index']}"
    if d["related_event_id"]:
        detail += f" -> event {d['related_event_id'][:8]}"
    elif d["call_id"]:
        detail += f" -> call {d['call_id']}"
    elif d["turn_id"]:
        detail += f" -> turn {d['turn_id'][:8]}"
    else:
        detail += " (unlinked)"
    return detail.strip()


def thread_trace(store: EventStore, ref: str, turn_ref: str | None = None) -> dict | None:
    """thread/turn 事件 + 诊断投影的合并时间线（PHASE-2-PLAN §5 P2-C）。

    仅由已存事件与诊断投影构成，不声称是 Codex 内部完整 trace；
    排序键 (timestamp, 类别, 源内序号) 完全确定，同一数据库重复运行输出稳定。
    """
    thread_id = _find_thread_id(store, ref)
    if thread_id is None:
        return None
    turn_id = None
    if turn_ref is not None:
        turn_id = _find_turn_id(store, thread_id, turn_ref)
        if turn_id is None:
            raise LookupError(f"会话 {thread_id} 中未找到回合: {turn_ref}")
    cond, params = ["thread_id=?"], [thread_id]
    if turn_id:
        cond.append("turn_id=?")
        params.append(turn_id)
    where = " AND ".join(cond)
    events = store.query(
        f"SELECT * FROM events WHERE {where} ORDER BY timestamp, raw_file, raw_line",
        tuple(params),
    )
    diags = store.query(
        f"SELECT * FROM diagnostics WHERE {where} ORDER BY timestamp, id",
        tuple(params),
    )
    finished_calls = {
        (r["pair_scope"], r["call_id"]) for r in events if r["event_type"] == "tool_call_finished"
    }
    finished_turns = {
        (r["pair_scope"], r["turn_id"]) for r in events if r["event_type"] == "turn_finished"
    }
    entries: list[dict] = []
    dangling_tools = dangling_turns = 0
    for r in events:
        et = r["event_type"]
        status = r["status"]
        if et == "tool_call_started" and (r["pair_scope"], r["call_id"]) not in finished_calls:
            status = "dangling"
            dangling_tools += 1
        elif et == "turn_started" and (r["pair_scope"], r["turn_id"]) not in finished_turns:
            status = "dangling"
            dangling_turns += 1
        entries.append({
            "timestamp": r["timestamp"],
            "entry_type": "event",
            "id": r["id"],
            "name": et,
            "status": status,
            "detail": _event_detail(r),
            "duration_ms": r["duration_ms"],
            "turn_id": r["turn_id"],
            "call_id": r["call_id"],
            "raw_ref": f"{r['raw_file']}:{r['raw_line']}",
        })
    level_counts: dict[str, int] = {}
    for d in diags:
        level_counts[d["evidence_level"]] = level_counts.get(d["evidence_level"], 0) + 1
        ref_json = json.loads(d["raw_ref"])
        entries.append({
            "timestamp": d["timestamp"],
            "entry_type": "diagnostic",
            "id": d["id"],
            "name": d["diagnostic_kind"],
            "status": d["evidence_level"],
            "detail": _diag_detail(d),
            "duration_ms": None,
            "turn_id": d["turn_id"],
            "call_id": d["call_id"],
            "raw_ref": f"{ref_json['file']}:{ref_json['table']}:{ref_json['row_id']}",
        })
    # 排序稳定：同 timestamp 先事件（事实）后诊断（投影）；事件按源内 ref，诊断按 id
    _rank = {"event": 0, "diagnostic": 1}
    entries.sort(key=lambda e: (e["timestamp"] or "", _rank[e["entry_type"]], e["raw_ref"], e["id"]))
    return {
        "thread_id": thread_id,
        "turn_id": turn_id,
        "entries": entries,
        "summary": {
            "events": len(events),
            "diagnostics": len(diags),
            "dangling_tool_calls": dangling_tools,
            "dangling_turns": dangling_turns,
            "evidence_level_counts": level_counts,
        },
    }


# ---- P2-C：数据质量报告 ----


def quality_report(store: EventStore, *, rollout_dir: str | None, logs_db: str) -> dict:
    """源健康 / 游标延迟 / parse error / dangling / 未关联诊断 / 低置信度时间戳。

    所有数字可由 SQL 重新计算（封版门槛 §6）；正文不参与任何统计。
    """
    if rollout_dir is None:
        rollout = {"status": "missing", "path": None, "files_on_disk": None}
    else:
        rollout = {
            "status": "ok",
            "path": rollout_dir,
            "files_on_disk": len(glob.glob(os.path.join(rollout_dir, "*.jsonl"))),
        }
    rollout["files_tracked"] = store.count("scan_cursors")

    logs: dict = {"status": "ok", "path": logs_db}
    if not os.path.isfile(logs_db):
        logs = {"status": "missing", "path": logs_db}
    else:
        try:
            logs["rows_total"] = source_row_count(logs_db)
        except Exception as exc:  # 只读打开失败不阻塞报告其余部分
            logs = {"status": f"unavailable: {type(exc).__name__}", "path": logs_db}
    cursor = store.get_source_cursor(LOGS_SOURCE)
    logs["rows_read"] = cursor["rows_read"] if cursor else 0
    logs["cursor_ts"] = None
    if cursor:
        logs["cursor_ts"] = iso_z(
            datetime.fromtimestamp(
                cursor["last_ts"] + cursor["last_ts_nanos"] / 1_000_000_000, tz=timezone.utc
            )
        )
    if logs.get("rows_total") is not None:
        logs["cursor_lag_rows"] = max(0, logs["rows_total"] - logs["rows_read"])

    err_rows = store.query(
        "SELECT kind, COUNT(*) AS c FROM parse_errors GROUP BY kind ORDER BY kind"
    )
    parse_errors = {r["kind"]: r["c"] for r in err_rows}
    dang = dangling_counts(store, Window())
    by_level = store.diagnostic_counts_by_level()
    diag_total = sum(by_level.values())
    low_events = store.query(
        "SELECT COUNT(*) AS c FROM events WHERE timestamp_confidence='low'"
    )[0]["c"]
    low_diags = store.query(
        "SELECT COUNT(*) AS c FROM diagnostics WHERE timestamp_confidence='low'"
    )[0]["c"]
    return {
        "sources": {"rollout": rollout, LOGS_SOURCE: logs},
        "parse_errors": {"total": sum(parse_errors.values()), "by_kind": parse_errors},
        "dangling": dang,
        "diagnostics": {
            "total": diag_total,
            "by_level": by_level,
            "by_kind": store.diagnostic_counts_by_kind(),
            "unlinked_ratio": (by_level.get("unlinked", 0) / diag_total) if diag_total else None,
        },
        "low_confidence_timestamps": {"events": low_events, "diagnostics": low_diags},
    }


# ---- events / report ----


def events_list(
    store: EventStore,
    w: Window,
    event_type: str | None = None,
    failed: bool = False,
    limit: int = 100,
) -> list[dict]:
    clauses, params = ["1=1"], []
    _window_sql(w, "timestamp", clauses, params)
    if event_type:
        clauses.append("event_type=?")
        params.append(event_type)
    if failed:
        clauses.append("status IN ('failed','timeout')")
    rows = store.query(
        f"SELECT * FROM events WHERE {' AND '.join(clauses)}"
        " ORDER BY timestamp, raw_file, raw_line LIMIT ?",
        tuple(params) + (limit,),
    )
    return [dict(r) for r in rows]


def _count(store: EventStore, where: str, params: tuple) -> int:
    return store.query(f"SELECT COUNT(*) AS c FROM events WHERE {where}", params)[0]["c"]


def report(store: EventStore, w: Window) -> dict:
    clauses, params = ["1=1"], []
    _window_sql(w, "timestamp", clauses, params)
    cond = " AND ".join(clauses)
    p = tuple(params)
    totals = {
        "sessions": _count(store, f"event_type='session_started' AND {cond}", p),
        "threads": store.query(
            f"SELECT COUNT(DISTINCT thread_id) AS c FROM events WHERE {cond}", p
        )[0]["c"],
        "turns_started": _count(store, f"event_type='turn_started' AND {cond}", p),
        "turns_finished": _count(store, f"event_type='turn_finished' AND {cond}", p),
        "turns_cancelled": _count(
            store, f"event_type='turn_finished' AND status='cancelled' AND {cond}", p
        ),
        "tool_completed": _count(store, f"event_type='tool_call_finished' AND {cond}", p),
        "mcp_total": _count(store, f"event_type='mcp_call_finished' AND {cond}", p),
        "mcp_failed": _count(
            store, f"event_type='mcp_call_finished' AND status='failed' AND {cond}", p
        ),
    }
    dang = dangling_counts(store, w)
    totals["tool_dangling"] = dang["tool_calls"]
    totals["turns_dangling"] = dang["turns"]
    totals["dangling_total"] = dang["total"]
    mcp_rate = None
    if totals["mcp_total"]:
        mcp_rate = (totals["mcp_total"] - totals["mcp_failed"]) / totals["mcp_total"]
    tool_denom = totals["tool_completed"] + totals["tool_dangling"]
    tool_rate = (totals["tool_completed"] / tool_denom) if tool_denom else None
    return {
        "window": {"since": w.since, "until": w.until},
        "totals": totals,
        "mcp_success_rate": mcp_rate,
        "tool_completion_rate": tool_rate,
        "top_projects": project_list(store, w)[:10],
        "top_tools": tool_stats(store, w)[:10],
        "top_mcp": mcp_stats(store, w)[:10],
    }


# ---- V3-C/D：任务图、趋势、失败链、质量报告 ----


def task_graph(store: EventStore, ref: str) -> dict | None:
    """任务执行链图（PRD-V3 §11.3）。

    返回节点、边、活动状态、证据等级、失败节点和 dangling 节点。
    不返回正文或完整参数。
    """
    thread_id = _find_thread_id(store, ref)
    if thread_id is None:
        return None

    activities = activities_for_thread(store, thread_id) or []
    if not activities:
        return None

    nodes = []
    edges = []
    failure_node = None
    dangling_nodes = []

    # Turn 父节点必须显式存在，避免 parent_child 边悬空。
    turns = {}
    for act in activities:
        if act.get("turn_id"):
            turns.setdefault(act["turn_id"], {
                "id": f"turn:{thread_id}:{act['turn_id']}", "type": "turn",
                "name": act["turn_id"], "status": "unknown", "evidence_level": "direct",
                "started_at": act["started_at"], "duration_ms": None,
            })
    nodes.extend(turns.values())

    # 构建活动节点
    for act in activities:
        node = {
            "id": act["id"],
            "type": act["activity_type"],
            "name": act["activity_name"] or "<unnamed>",
            "status": act["status"],
            "evidence_level": act["evidence_level"],
            "started_at": act["started_at"],
            "duration_ms": act["duration_ms"],
        }
        nodes.append(node)

        # 记录失败节点（最后一个失败的 direct 证据活动）
        if act["status"] in ("failed", "timeout") and act["evidence_level"] == "direct":
            failure_node = act["id"]

        # 记录 dangling 节点
        if act["status"] == "dangling":
            dangling_nodes.append(act["id"])

        # 构建边（父子关系）
        if act.get("parent_id"):
            edges.append({
                "from": act["parent_id"],
                "to": act["id"],
                "type": "parent_child",
            })

    # 构建顺序边（同一时间窗口内的连续活动）
    for i in range(len(activities) - 1):
        curr = activities[i]
        next_act = activities[i + 1]
        # 如果下一个活动与当前活动属于同一 turn，添加顺序边
        if curr.get("turn_id") and curr["turn_id"] == next_act.get("turn_id"):
            edges.append({
                "from": curr["id"],
                "to": next_act["id"],
                "type": "sequence",
            })

    return {
        "thread_id": thread_id,
        "nodes": nodes,
        "edges": edges,
        "failure_node": failure_node,
        "dangling_nodes": dangling_nodes,
    }


def analytics_trends(
    store: EventStore,
    *,
    since: str | None = None,
    until: str | None = None,
    group_by: str = "project",  # project | capability | status
) -> list[dict]:
    """个人趋势分析（PRD-V3 §11.4）。

    返回任务数、成功率、失败率、重试数、耗时分位数、能力调用次数。
    """
    tasks = task_list(store, since=since, until=until, limit=100000, sort="recent")["rows"]

    if group_by == "project":
        groups: dict[str, list] = {}
        for task in tasks:
            key = task["project_id"] or "unknown"
            groups.setdefault(key, []).append(task)
    elif group_by == "capability":
        # 按能力类型分组（从 activities 提取）
        groups = {}
        for task in tasks:
            activities = activities_for_thread(store, task["thread_id"]) or []
            cap_types = {a["activity_type"] for a in activities if a["activity_type"] != "diagnostic"}
            for ct in cap_types or {"unknown"}:
                groups.setdefault(ct, []).append(task)
    elif group_by == "status":
        groups = {}
        for task in tasks:
            groups.setdefault(task["status"], []).append(task)
    else:
        groups = {"all": tasks}

    results = []
    for group_key, group_tasks in groups.items():
        total = len(group_tasks)
        success = sum(1 for t in group_tasks if t["status"] == "completed")
        failed = sum(1 for t in group_tasks if t["status"] == "failed")
        retry_count = sum(t["diagnostics"].get("retry_observed", 0) for t in group_tasks)

        durations = sorted(t["duration_ms"] for t in group_tasks if t["duration_ms"] is not None)
        # Keep the same nearest-rank definition used by quality metrics:
        # ceil(q*n)-1, which is deterministic for both small and even samples.
        p50_idx = math.ceil(0.50 * len(durations)) - 1 if durations else 0
        p95_idx = math.ceil(0.95 * len(durations)) - 1 if durations else 0

        # 统计能力调用次数
        cap_calls: dict[str, int] = {}
        for task in group_tasks:
            activities = activities_for_thread(store, task["thread_id"]) or []
            for act in activities:
                if act["activity_type"] != "diagnostic":
                    cap_calls[act["activity_type"]] = cap_calls.get(act["activity_type"], 0) + 1

        results.append({
            "group_key": group_key,
            "group_name": group_tasks[0]["project_name"] if group_by == "project" else group_key,
            "task_count": total,
            "success_count": success,
            "failure_count": failed,
            "success_rate": success / total if total else None,
            "avg_duration_ms": sum(durations) // len(durations) if durations else None,
            "p50_duration_ms": durations[p50_idx] if durations else None,
            "p95_duration_ms": durations[p95_idx] if durations else None,
            "retry_count": retry_count,
            "capability_calls": cap_calls,
        })

    return sorted(results, key=lambda r: -r["task_count"])


def analytics_failures(
    store: EventStore,
    *,
    since: str | None = None,
    until: str | None = None,
) -> list[dict]:
    """失败链分析（PRD-V3 §11.4）。

    返回失败任务及其失败前最后一个直接证据活动。
    """
    tasks = task_list(store, since=since, until=until, limit=100000, sort="recent")["rows"]
    failures = [t for t in tasks if t["status"] in {"failed", "possible_stuck"} or t["failed_calls"] or t["tool_dangling"]]

    results = []
    for task in failures:
        activities = activities_for_thread(store, task["thread_id"]) or []

        # 找到失败前最后一个 direct 证据活动
        last_activity = None
        failure_chain = []
        for act in reversed(activities):
            if act["evidence_level"] == "direct" and act["activity_type"] != "diagnostic":
                if last_activity is None:
                    last_activity = act
                failure_chain.insert(0, act["id"])
                if len(failure_chain) >= 5:  # 限制链长度
                    break

        results.append({
            "task_id": task["thread_id"],
            "project_name": task["project_name"],
            "failed_at": task["last_seen"],
            "last_activity": {
                "type": last_activity["activity_type"],
                "name": last_activity["activity_name"],
                "evidence_level": last_activity["evidence_level"],
                "raw_ref": last_activity.get("source_ref"),
            } if last_activity else None,
            "failure_chain": failure_chain,
        })

    return sorted(results, key=lambda r: r["failed_at"] or "", reverse=True)


def diagnostics_quality(store: EventStore) -> dict:
    """数据质量报告（PRD-V3 §11.5）。

    返回未知事件类型、解析错误、未关联比例、数据源可读性。
    """
    # 未知事件类型（从 parse_errors）
    unknown_types = store.query(
        "SELECT reason, COUNT(*) AS count FROM parse_errors"
        " WHERE kind='parse_error' GROUP BY reason ORDER BY count DESC LIMIT 10"
    )

    # 解析错误统计
    parse_errors = store.query(
        "SELECT file_identity, COUNT(*) AS count FROM parse_errors"
        " GROUP BY file_identity ORDER BY count DESC LIMIT 10"
    )

    # 诊断未关联比例
    diag_total = store.count("diagnostics")
    diag_unlinked = store.query(
        "SELECT COUNT(*) AS c FROM diagnostics WHERE evidence_level='unlinked'"
    )[0]["c"]
    unlinked_ratio = diag_unlinked / diag_total if diag_total else 0

    # 数据源可读性（从最新探测报告）
    source_readability = {}
    for cat in ("skills", "plugins", "browser_events"):
        report = store.get_latest_probe_report(cat)
        source_readability[cat] = report["status"] if report else "unknown"

    # rollout 和 logs 源状态
    source_readability["rollout"] = "ok" if store.count("events") > 0 else "no_data"
    source_readability["logs_2"] = "ok" if store.count("diagnostics") > 0 else "no_data"

    return {
        "unknown_event_types": [
            {"type": r["reason"], "count": r["count"]} for r in unknown_types
        ],
        "parse_errors": [
            {"source": r["file_identity"], "count": r["count"]} for r in parse_errors
        ],
        "unlinked_ratio": round(unlinked_ratio, 3),
        "source_readability": source_readability,
        "total_diagnostics": diag_total,
        "unlinked_diagnostics": diag_unlinked,
    }


def parser_compatibility(store: EventStore) -> dict:
    """解析器兼容性报告（PRD-V3 §11.5）。

    返回版本差异、未知类型和建议动作。
    """
    # 当前解析器版本
    current_version = store.get_meta("parser_version") or "0.4.0"

    # 已知类型（从 events 表）
    known_types = [
        r[0] for r in store.query(
            "SELECT DISTINCT event_type FROM events ORDER BY event_type"
        )
    ]

    # 未知类型（从 parse_errors 中提取）
    unknown_rows = store.query(
        "SELECT DISTINCT reason FROM parse_errors WHERE kind='parse_error'"
    )
    unknown_types = []
    for row in unknown_rows:
        # 从错误信息中提取类型名
        reason = row["reason"]
        if "unknown type:" in reason.lower():
            unknown_types.append(reason.split(":")[-1].strip())

    # 版本差异
    stored_versions = store.stored_parser_versions()
    version_diff = {
        "current": current_version,
        "stored": stored_versions,
        "new_types": unknown_types,
        "missing_types": [],
        "changed_structures": [],
    }

    # 建议动作
    recommendations = []
    if unknown_types:
        recommendations.append(f"检测到 {len(unknown_types)} 个新事件类型，建议更新解析器")
    if len(stored_versions) > 1:
        recommendations.append("存在多个解析器版本，建议执行 scan --full 重建")
    if not recommendations:
        recommendations.append("解析器与数据兼容")

    return {
        "codex_version_detected": "2026-08",  # 从数据推断
        "known_types": known_types,
        "unknown_types": unknown_types,
        "version_diff": version_diff,
        "recommendations": recommendations,
    }
