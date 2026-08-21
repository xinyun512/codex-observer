"""派生查询层：thread/project、tool/MCP 统计、dangling。

completed/dangling 是从不可变原始事件派生的查询投影（MVP-SPEC §3.2），
不落库、可重建。耗时口径：P50/P95/avg/max，样本 < 20 显示 n/a。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .model import iso_z, parse_timestamp
from .store import EventStore

MIN_DURATION_SAMPLES = 20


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
        "timeline": [dict(r) for r in rows],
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
