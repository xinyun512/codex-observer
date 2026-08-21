"""codex-observer CLI（MVP-SPEC §5）。

退出码：0 成功；1 致命错误（配置损坏、observer 库不可写）；
2 完成但有警告（源缺失、parse_error>0）。
"""

from __future__ import annotations

import argparse
import csv
import os
import sys

from . import PARSER_VERSION, __version__
from .attribution import ProjectResolver
from .config import Config, ConfigError, load_config
from .queries import (
    Window,
    before_boundary,
    dangling_counts,
    events_list,
    mcp_stats,
    project_list,
    project_show,
    report,
    resolve_project_ref,
    resolve_window,
    thread_show,
    tool_stats,
)
from .render import fmt_ms, fmt_rate, fmt_ts, markdown_table, meta_envelope, table
from .sources.rollout import RolloutScanner
from .store import EventStore, StoreError

EXIT_OK = 0
EXIT_FATAL = 1
EXIT_WARN = 2


def _err(msg: str) -> None:
    print(f"codex-observer: {msg}", file=sys.stderr)


def _bootstrap(args) -> tuple[Config, EventStore]:
    cfg = load_config(getattr(args, "config", None))
    store = EventStore(cfg.database)
    return cfg, store


def _window_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--today", action="store_true", help="按 config.timezone 本地日界取今天")
    parser.add_argument("--since", help="ISO 日期或日期时间（本地日界转 UTC）")
    parser.add_argument("--until", help="ISO 日期或日期时间（排他边界）")


def _make_window(args, cfg: Config) -> Window:
    return resolve_window(args.today, args.since, args.until, cfg.timezone)


def _row_to_event_json(row: dict) -> dict:
    """库行 -> schemas/event.schema.json 形态（剔除内部列）。"""
    return {
        "id": row["id"],
        "timestamp": row["timestamp"],
        "source": row["source"],
        "project_id": row["project_id"],
        "project_name": row["project_name"],
        "thread_id": row["thread_id"],
        "turn_id": row["turn_id"],
        "call_id": row["call_id"],
        "event_type": row["event_type"],
        "tool_name": row["tool_name"],
        "tool_kind": row["tool_kind"],
        "mcp_server": row["mcp_server"],
        "mcp_tool": row["mcp_tool"],
        "status": row["status"],
        "duration_ms": row["duration_ms"],
        "error_class": row["error_class"],
        "retry_of": row["retry_of"],
        "retry_index": row["retry_index"],
        "confidence": row["confidence"],
        "parser_version": row["parser_version"],
        "timestamp_confidence": row["timestamp_confidence"],
        "raw_ref": {
            "source": "rollout",
            "kind": "jsonl",
            "file": row["raw_file"],
            "line": row["raw_line"],
        },
    }


def _missing_mark(store_rows, source_dir: str | None) -> dict[str, bool]:
    """raw_file -> 是否仍在源目录中（缺失时展示 file (missing)）。"""
    names = {r["raw_file"] for r in store_rows if r.get("raw_file")}
    return {
        n: not (source_dir and os.path.exists(os.path.join(source_dir, n)))
        for n in names
    }


# ---- scan ----


def cmd_scan(args) -> int:
    cfg, store = _bootstrap(args)
    versions = store.stored_parser_versions()
    if versions and any(v != PARSER_VERSION for v in versions) and not args.full:
        _err(
            f"库内 parser_version={versions} 与当前 {PARSER_VERSION} 不一致；"
            "请使用 `scan --full` 重建（会删除全部 rollout 派生数据后全量重扫）"
        )
        return EXIT_FATAL
    source_dir, probed = cfg.probe_source_dirs()
    if source_dir is None:
        _err("数据源缺失，已探测：")
        for p in probed:
            _err(f"  - {p}")
        _err("修复方式：确认 Codex 已产生归档会话，或在配置中设置 [sources].archived_sessions")
        store.touch_last_scan()
        return EXIT_WARN

    scanner = RolloutScanner(store, ProjectResolver(cfg.projects))
    stats = scanner.scan(source_dir, full=args.full)
    print(f"source: {source_dir}")
    print(
        f"files: {stats.files_total} found, {stats.files_scanned} scanned"
        f" ({stats.files_replaced} replaced)"
    )
    print(f"lines: {stats.lines_read}")
    print(f"events: {stats.events_inserted} inserted, {stats.events_skipped} skipped")
    print(f"parse errors: {stats.parse_errors}")
    for w in stats.warnings[:20]:
        _err(f"warning: {w}")
    if stats.parse_errors > 0:
        _err("存在解析错误记录（events list 不受影响，可用 data list 查看）")
        return EXIT_WARN
    return EXIT_WARN if stats.warnings else EXIT_OK


# ---- status ----


def cmd_status(args) -> int:
    cfg, store = _bootstrap(args)
    counts = store.event_counts_by_type()
    first, last = store.event_time_range()
    source_dir, probed = cfg.probe_source_dirs()
    print(f"database: {cfg.database} ({store.db_size_bytes()} bytes)")
    print(f"config: {cfg.config_path or '(defaults)'}")
    print(f"parser_version: {PARSER_VERSION} (stored: {store.stored_parser_versions() or '-'})")
    print(f"last_scan: {store.last_scan() or '-'}")
    print(f"source: {source_dir or 'MISSING (probed: ' + ', '.join(probed) + ')'}")
    print(f"timezone: {cfg.timezone}")
    print(f"files tracked: {store.count('scan_cursors')}")
    print(f"events: {store.count('events')}")
    for et, n in sorted(counts.items()):
        print(f"  {et}: {n}")
    print(f"parse_errors: {store.parse_error_count()}")
    print(f"event range: {fmt_ts(first)} .. {fmt_ts(last)}")
    return EXIT_OK


# ---- report ----


def _report_text(cfg, store, data) -> str:
    w = data["window"]
    t = data["totals"]
    lines = [
        "codex-observer report",
        f"range: {w['since'] or 'begin'} .. {w['until'] or 'now'} (tz={cfg.timezone})",
        f"last_scan: {store.last_scan() or '-'}  parser_version: {PARSER_VERSION}",
        "",
    ]
    if not any(t.values()):
        lines.append("no events in range")
        return "\n".join(lines)
    lines += [
        f"sessions: {t['sessions']}  threads: {t['threads']}",
        f"turns: {t['turns_started']} started, {t['turns_finished']} finished"
        f" ({t['turns_cancelled']} cancelled, {t['turns_dangling']} dangling)",
        f"tool calls: {t['tool_completed']} completed, {t['tool_dangling']} dangling"
        f" (completion {fmt_rate(data['tool_completion_rate'])})",
        f"mcp calls: {t['mcp_total']} (success {fmt_rate(data['mcp_success_rate'])},"
        f" failed {t['mcp_failed']})",
        f"dangling total: {t['dangling_total']}",
        "",
    ]
    if data["top_projects"]:
        lines.append("Top projects")
        lines.append(_project_table(data["top_projects"]))
        lines.append("")
    if data["top_tools"]:
        lines.append("Top tools")
        lines.append(_tool_table(data["top_tools"]))
        lines.append("")
    if data["top_mcp"]:
        lines.append("Top MCP")
        lines.append(_mcp_table(data["top_mcp"]))
    return "\n".join(lines).rstrip()


def _project_table(rows) -> str:
    return table(
        ["project", "name", "threads", "turns", "tools", "dangling", "mcp", "last activity"],
        [
            [
                r["project_id"] or "unknown",
                r["project_name"],
                str(r["threads"]),
                str(r["turns"]),
                str(r["tool_calls"]),
                str(r["tool_dangling"]),
                str(r["mcp_calls"]),
                fmt_ts(r["last_seen"]),
            ]
            for r in rows
        ],
    )


def _tool_table(rows) -> str:
    return table(
        ["tool", "kind", "completed", "dangling", "completion", "p50", "p95", "avg", "max"],
        [
            [
                r["tool_name"], r["tool_kind"], str(r["completed"]), str(r["dangling"]),
                fmt_rate(r["completion_rate"]), fmt_ms(r["p50"]), fmt_ms(r["p95"]),
                fmt_ms(r["avg"]), fmt_ms(r["max"]),
            ]
            for r in rows
        ],
    )


def _mcp_table(rows) -> str:
    return table(
        ["server", "tool", "total", "success", "failed", "rate", "p50", "p95", "avg", "max", "top error"],
        [
            [
                r["mcp_server"] or "-", r["mcp_tool"] or "-", str(r["total"]),
                str(r["success"]), str(r["failed"]), fmt_rate(r["success_rate"]),
                fmt_ms(r["p50"]), fmt_ms(r["p95"]), fmt_ms(r["avg"]), fmt_ms(r["max"]),
                r["top_error_class"] or "-",
            ]
            for r in rows
        ],
    )


def cmd_report(args) -> int:
    cfg, store = _bootstrap(args)
    if not args.today and not args.since and not args.until:
        _err("report 需要 --today 或 --since/--until 指定窗口")
        return EXIT_FATAL
    try:
        w = _make_window(args, cfg)
    except ValueError as exc:
        _err(str(exc))
        return EXIT_FATAL
    data = report(store, w)
    if args.json:
        print(meta_envelope(data, range_label=data["window"], last_scan=store.last_scan()))
    elif args.markdown:
        print(_report_markdown(cfg, store, data))
    else:
        print(_report_text(cfg, store, data))
    return EXIT_OK


def _report_markdown(cfg, store, data) -> str:
    w = data["window"]
    t = data["totals"]
    lines = [
        "# codex-observer report",
        "",
        f"- range: `{w['since'] or 'begin'} .. {w['until'] or 'now'}` (tz={cfg.timezone})",
        f"- last_scan: `{store.last_scan() or '-'}`  parser_version: `{PARSER_VERSION}`",
        "",
    ]
    if not any(t.values()):
        lines.append("no events in range")
        return "\n".join(lines)
    lines.append("## Totals")
    lines.append("")
    lines.append(
        markdown_table(
            ["metric", "value"],
            [
                ["sessions", str(t["sessions"])],
                ["threads", str(t["threads"])],
                ["turns started/finished/cancelled/dangling",
                 f"{t['turns_started']}/{t['turns_finished']}/{t['turns_cancelled']}/{t['turns_dangling']}"],
                ["tool completed/dangling", f"{t['tool_completed']}/{t['tool_dangling']}"],
                ["tool completion", fmt_rate(data["tool_completion_rate"])],
                ["mcp total/failed", f"{t['mcp_total']}/{t['mcp_failed']}"],
                ["mcp success", fmt_rate(data["mcp_success_rate"])],
            ],
        )
    )
    if data["top_projects"]:
        lines += ["", "## Top projects", "", markdown_table(
            ["project", "name", "threads", "turns", "tools", "dangling", "mcp", "last activity"],
            [[r["project_id"] or "unknown", r["project_name"], str(r["threads"]), str(r["turns"]),
              str(r["tool_calls"]), str(r["tool_dangling"]), str(r["mcp_calls"]), fmt_ts(r["last_seen"])]
             for r in data["top_projects"]],
        )]
    return "\n".join(lines)


# ---- project / thread ----


def cmd_project_list(args) -> int:
    cfg, store = _bootstrap(args)
    rows = project_list(store)
    if args.json:
        print(meta_envelope(rows, range_label=None, last_scan=store.last_scan()))
        return EXIT_OK
    if not rows:
        print(_project_table([]))
        print("no events in range")
        return EXIT_OK
    print(_project_table(rows))
    return EXIT_OK


def cmd_project_show(args) -> int:
    cfg, store = _bootstrap(args)
    try:
        pid = resolve_project_ref(store, args.project)
    except LookupError as exc:
        _err(str(exc))
        return EXIT_FATAL
    data = project_show(store, pid)
    if data is None:
        _err(f"项目无事件: {pid}")
        return EXIT_FATAL
    if args.json:
        print(meta_envelope(data, range_label=None, last_scan=store.last_scan()))
        return EXIT_OK
    print(f"project: {data['project_id']} ({data['project_name']})")
    print(f"threads: {len(data['threads'])}")
    print(
        table(
            ["thread", "turns", "tools", "mcp", "events", "first", "last"],
            [
                [
                    t["thread_id"] or "-", str(t["turns"]), str(t["tool_calls"] or 0),
                    str(t["mcp_calls"] or 0), str(t["events"]),
                    fmt_ts(t["first_seen"]), fmt_ts(t["last_seen"]),
                ]
                for t in data["threads"]
            ],
        )
    )
    return EXIT_OK


def cmd_thread_show(args) -> int:
    cfg, store = _bootstrap(args)
    data = thread_show(store, args.thread_id)
    if data is None:
        _err(f"未找到会话: {args.thread_id}")
        return EXIT_FATAL
    if args.json:
        payload = dict(data)
        payload["timeline"] = [_row_to_event_json(r) for r in data["timeline"]]
        print(meta_envelope(payload, range_label=None, last_scan=store.last_scan()))
        return EXIT_OK
    source_dir, _ = cfg.probe_source_dirs()
    missing = _missing_mark(data["timeline"], source_dir)
    turns = data["turns"]
    n_cancelled = sum(1 for t in turns if t["status"] == "cancelled")
    n_dangling = sum(1 for t in turns if t["status"] == "dangling")
    print(f"thread: {data['thread_id']}")
    print(f"projects: {', '.join(data['projects'])}")
    print(f"span: {fmt_ts(data['first_seen'])} .. {fmt_ts(data['last_seen'])}")
    print(f"turns: {len(turns)} ({n_cancelled} cancelled, {n_dangling} dangling)")
    print(f"tool calls: {data['tool_completed']} completed, {data['tool_dangling']} dangling")
    print(f"mcp calls: {data['mcp_total']} ({data['mcp_failed']} failed)")
    print()
    rows = []
    for r in data["timeline"]:
        detail = ""
        if r["event_type"].startswith("tool_call"):
            detail = f"{r['tool_name'] or '?'} ({r['tool_kind'] or '?'})"
        elif r["event_type"] == "mcp_call_finished":
            detail = f"{r['mcp_server']}/{r['mcp_tool']}"
            if r["error_class"]:
                detail += f" {r['error_class']}"
        dur = fmt_ms(r["duration_ms"]) if r["duration_ms"] is not None else ""
        ref = r["raw_file"] + (" (missing)" if missing.get(r["raw_file"]) else "")
        rows.append(
            [fmt_ts(r["timestamp"]), r["event_type"], r["status"], detail, dur, f"{ref}:{r['raw_line']}"]
        )
    print(table(["time", "event", "status", "detail", "dur", "raw_ref"], rows))
    return EXIT_OK


# ---- stats ----


def _stats_window(args, cfg) -> Window | None:
    try:
        return _make_window(args, cfg)
    except ValueError as exc:
        _err(str(exc))
        return None


def _stats_project(store, args) -> str | None:
    if not getattr(args, "project", None):
        return None
    try:
        return resolve_project_ref(store, args.project)
    except LookupError as exc:
        _err(str(exc))
        return None


def cmd_mcp_stats(args) -> int:
    cfg, store = _bootstrap(args)
    w = _stats_window(args, cfg)
    if w is None:
        return EXIT_FATAL
    if args.project:
        pid = _stats_project(store, args)
        if pid is None:
            return EXIT_FATAL
    else:
        pid = None
    rows = mcp_stats(store, w, pid)
    if args.json:
        print(meta_envelope(rows, range_label={"since": w.since, "until": w.until}, last_scan=store.last_scan()))
        return EXIT_OK
    print(_mcp_table(rows))
    if not rows:
        print("no events in range")
    return EXIT_OK


def cmd_tool_stats(args) -> int:
    cfg, store = _bootstrap(args)
    w = _stats_window(args, cfg)
    if w is None:
        return EXIT_FATAL
    if args.project:
        pid = _stats_project(store, args)
        if pid is None:
            return EXIT_FATAL
    else:
        pid = None
    rows = tool_stats(store, w, pid)
    if args.json:
        print(meta_envelope(rows, range_label={"since": w.since, "until": w.until}, last_scan=store.last_scan()))
        return EXIT_OK
    print(_tool_table(rows))
    if not rows:
        print("no events in range")
    dang = dangling_counts(store, w, pid)
    if dang["total"]:
        print(f"dangling: {dang['tool_calls']} tool calls, {dang['turns']} turns")
    return EXIT_OK


# ---- events ----


def cmd_events_list(args) -> int:
    cfg, store = _bootstrap(args)
    w = _stats_window(args, cfg)
    if w is None:
        return EXIT_FATAL
    rows = events_list(store, w, event_type=args.type, failed=args.failed, limit=args.limit)
    if args.json:
        print(meta_envelope(
            [_row_to_event_json(r) for r in rows],
            range_label={"since": w.since, "until": w.until},
            last_scan=store.last_scan(),
        ))
        return EXIT_OK
    source_dir, _ = cfg.probe_source_dirs()
    missing = _missing_mark(rows, source_dir)
    out_rows = []
    for r in rows:
        name = r["tool_name"] or (f"{r['mcp_server']}/{r['mcp_tool']}" if r["mcp_server"] else "")
        ref = r["raw_file"] + (" (missing)" if missing.get(r["raw_file"]) else "")
        out_rows.append(
            [
                fmt_ts(r["timestamp"]), r["event_type"], r["status"], name,
                fmt_ms(r["duration_ms"]) if r["duration_ms"] is not None else "",
                r["project_name"] or "unknown", f"{ref}:{r['raw_line']}",
            ]
        )
    print(table(["time", "type", "status", "target", "dur", "project", "raw_ref"], out_rows))
    if not rows:
        print("no events in range")
    return EXIT_OK


# ---- export ----

_CSV_COLUMNS = [
    "id", "timestamp", "event_type", "status", "project_id", "project_name", "thread_id",
    "turn_id", "call_id", "tool_name", "tool_kind", "mcp_server", "mcp_tool",
    "duration_ms", "error_class", "confidence", "timestamp_confidence", "parser_version",
    "raw_file", "raw_line",
]


def cmd_export(args) -> int:
    cfg, store = _bootstrap(args)
    w = _stats_window(args, cfg)
    if w is None:
        return EXIT_FATAL
    rows = events_list(store, w, limit=1_000_000)
    if args.format == "json":
        print(meta_envelope(
            [_row_to_event_json(r) for r in rows],
            range_label={"since": w.since, "until": w.until},
            last_scan=store.last_scan(),
        ))
    elif args.format == "csv":
        writer = csv.writer(sys.stdout)
        writer.writerow(_CSV_COLUMNS)
        for r in rows:
            writer.writerow(["" if r.get(c) is None else r[c] for c in _CSV_COLUMNS])
    else:
        body = [
            [
                r["timestamp"], r["event_type"], r["status"], r["tool_name"] or "",
                f"{r['mcp_server'] or ''}/{r['mcp_tool'] or ''}" if r["mcp_server"] else "",
                "" if r["duration_ms"] is None else str(r["duration_ms"]),
                r["project_name"] or "unknown", f"{r['raw_file']}:{r['raw_line']}",
            ]
            for r in rows
        ]
        print(markdown_table(
            ["timestamp", "event_type", "status", "tool", "mcp", "duration_ms", "project", "raw_ref"],
            body,
        ))
    return EXIT_OK


# ---- data ----


def cmd_data_list(args) -> int:
    cfg, store = _bootstrap(args)
    first, last = store.event_time_range()
    print(f"database: {cfg.database} ({store.db_size_bytes()} bytes)")
    print(table(
        ["table", "rows"],
        [
            ["events", str(store.count("events"))],
            ["parse_errors", str(store.count("parse_errors"))],
            ["scan_cursors", str(store.count("scan_cursors"))],
        ],
    ))
    print(f"event range: {fmt_ts(first)} .. {fmt_ts(last)}")
    print("sources: rollout jsonl only (MVP)")
    return EXIT_OK


def cmd_data_delete(args) -> int:
    cfg, store = _bootstrap(args)
    if args.project:
        try:
            pid = resolve_project_ref(store, args.project)
        except LookupError as exc:
            _err(str(exc))
            return EXIT_FATAL
        n = store.delete_project(pid)
        print(f"deleted {n} events (project {pid})")
        return EXIT_OK
    if args.before:
        try:
            boundary = before_boundary(args.before, cfg.timezone)
        except ValueError as exc:
            _err(str(exc))
            return EXIT_FATAL
        n = store.delete_before(boundary)
        print(f"deleted {n} events before {boundary}")
        return EXIT_OK
    _err("data delete 需要 --project P 或 --before DATE")
    return EXIT_FATAL


def cmd_data_purge(args) -> int:
    if not args.yes:
        _err("data purge 会清空 observer 全部数据；确认请加 --yes（不会触碰 ~/.codex）")
        return EXIT_FATAL
    cfg, store = _bootstrap(args)
    store.purge()
    print("observer 数据已清空（Codex 原始日志未受影响）")
    return EXIT_OK


# ---- 入口 ----


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="codex-observer", description=__doc__)
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = ap.add_subparsers(dest="command", required=True)

    def add(name, fn, **kw):
        p = sub.add_parser(name, **kw)
        _add_config(p)
        p.set_defaults(fn=fn)
        return p

    def _add_config(p):
        p.add_argument("--config", help="配置文件路径（默认 ~/.config/codex-observer/config.toml）")

    p = add("scan", cmd_scan)
    p.add_argument("--full", action="store_true", help="删除全部 rollout 派生数据后全量重建")

    add("status", cmd_status)

    p = add("report", cmd_report)
    _window_args(p)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--json", action="store_true")
    g.add_argument("--markdown", action="store_true")

    p = add("project", None)
    psub = p.add_subparsers(dest="sub", required=True)
    pl = psub.add_parser("list")
    pl.add_argument("--json", action="store_true")
    _add_config(pl)
    pl.set_defaults(fn=cmd_project_list)
    ps = psub.add_parser("show")
    ps.add_argument("project")
    ps.add_argument("--json", action="store_true")
    _add_config(ps)
    ps.set_defaults(fn=cmd_project_show)

    p = add("thread", None)
    tsub = p.add_subparsers(dest="sub", required=True)
    ts = tsub.add_parser("show")
    ts.add_argument("thread_id")
    ts.add_argument("--json", action="store_true")
    _add_config(ts)
    ts.set_defaults(fn=cmd_thread_show)

    for name, fn in (("mcp", cmd_mcp_stats), ("tool", cmd_tool_stats)):
        p = add(name, None)
        msub = p.add_subparsers(dest="sub", required=True)
        ms = msub.add_parser("stats")
        _window_args(ms)
        ms.add_argument("--project")
        ms.add_argument("--json", action="store_true")
        _add_config(ms)
        ms.set_defaults(fn=fn)

    p = add("events", None)
    esub = p.add_subparsers(dest="sub", required=True)
    el = esub.add_parser("list")
    el.add_argument("--type", help="事件类型过滤")
    el.add_argument("--failed", action="store_true", help="仅失败/超时")
    el.add_argument("--limit", type=int, default=100)
    el.add_argument("--json", action="store_true")
    _window_args(el)
    _add_config(el)
    el.set_defaults(fn=cmd_events_list)

    p = add("export", cmd_export)
    p.add_argument("--format", choices=["json", "csv", "markdown"], required=True)
    _window_args(p)

    p = add("data", None)
    dsub = p.add_subparsers(dest="sub", required=True)
    dl = dsub.add_parser("list")
    _add_config(dl)
    dl.set_defaults(fn=cmd_data_list)
    dd = dsub.add_parser("delete")
    dg = dd.add_mutually_exclusive_group()
    dg.add_argument("--project")
    dg.add_argument("--before", help="ISO 日期，删除早于该日界的事件")
    _add_config(dd)
    dd.set_defaults(fn=cmd_data_delete)
    dp = dsub.add_parser("purge")
    dp.add_argument("--yes", action="store_true")
    _add_config(dp)
    dp.set_defaults(fn=cmd_data_purge)
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except ConfigError as exc:
        _err(str(exc))
        return EXIT_FATAL
    except StoreError as exc:
        _err(str(exc))
        return EXIT_FATAL
    except BrokenPipeError:
        return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
