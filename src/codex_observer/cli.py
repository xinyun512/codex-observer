"""codex-observer CLI（MVP-SPEC §5）。

退出码：0 成功；1 致命错误（配置损坏、observer 库不可写）；
2 完成但有警告（源缺失、parse_error>0）。
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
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
    personal_analysis,
    project_list,
    project_show,
    quality_report,
    report,
    resolve_project_ref,
    resolve_window,
    thread_show,
    thread_trace,
    tool_stats,
)
from .render import fmt_ms, fmt_rate, fmt_ts, markdown_table, meta_envelope, table
from .diagnostics import epoch_to_iso
from .sources.logs import read_row_metadata, scan_logs
from .sources.browser import browser_candidate_paths, scan_browser_events
from .sources.plugins import PluginAdapter
from .sources.probe import probe_all_sources
from .sources.rollout import RolloutScanner
from .sources.skills import SkillAdapter
from .store import EventStore, StoreError
from .watch import (
    MIN_INTERVAL,
    WatchEngine,
    render_banner,
    render_summary,
)

EXIT_OK = 0
EXIT_FATAL = 1
EXIT_WARN = 2

_CLI_STORES: list[EventStore] = []


def _err(msg: str) -> None:
    print(f"codex-observer: {msg}", file=sys.stderr)


def _bootstrap(args, *, check_same_thread: bool = True) -> tuple[Config, EventStore]:
    cfg = load_config(getattr(args, "config", None))
    store = EventStore(cfg.database, check_same_thread=check_same_thread)
    _CLI_STORES.append(store)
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
            "source": row["source"],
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


_SAFE_RAW_METADATA = re.compile(r"[^A-Za-z0-9_.:-]+")


def _safe_raw_metadata(value: object, fallback: str = "-") -> str:
    """将源日志元数据收缩为无路径、无正文的展示 token。"""
    if value is None:
        return fallback
    text = str(value).replace("\\", "/").rsplit("/", 1)[-1]
    text = _SAFE_RAW_METADATA.sub("", text)[:120]
    return text or fallback


# ---- scan ----


def _print_rollout_stats(stats) -> None:
    print(f"source: {stats.source_dir}")
    print(
        f"files: {stats.files_total} found, {stats.files_scanned} scanned"
        f" ({stats.files_replaced} replaced)"
    )
    print(f"lines: {stats.lines_read}")
    print(f"events: {stats.events_inserted} inserted, {stats.events_skipped} skipped")
    if stats.prompt_facts_inserted:
        print(f"prompt facts: {stats.prompt_facts_inserted} inserted (digest)")
    print(f"parse errors: {stats.parse_errors}")


def _print_logs_stats(stats) -> None:
    note = f" ({stats.rescan_reason}，已从 0 重扫)" if stats.replaced else ""
    print(f"logs: {stats.rows_read} rows read, {stats.rows_total} total{note}")
    if stats.rows_skipped:
        _err(f"warning: logs 源 {stats.rows_skipped} 行缺 ts/id，已跳过（不计入游标）")
    levels = " ".join(f"{k}={v}" for k, v in sorted(stats.diag_level_counts.items()))
    suffix = f" ({levels})" if levels else ""
    print(f"diagnostics: {stats.diagnostics_inserted} inserted{suffix}")


def cmd_scan(args) -> int:
    cfg, store = getattr(args, "_cfg", None), getattr(args, "_store", None)
    owns_store = cfg is None or store is None
    if owns_store:
        cfg, store = _bootstrap(args)
    versions = store.stored_parser_versions()
    if versions and any(v != PARSER_VERSION for v in versions) and not args.full:
        _err(
            f"库内 parser_version={versions} 与当前 {PARSER_VERSION} 不一致；"
            "请使用 `scan --full` 重建（会删除全部派生数据后全量重扫）"
        )
        if owns_store:
            store.close()
        return EXIT_FATAL

    want_rollout = args.source in ("all", "rollout")
    want_logs = args.source in ("all", "logs")
    rc = EXIT_OK
    rollout_stats = None

    def _run_selected() -> None:
        nonlocal rc, rollout_stats
        if want_rollout:
            source_dir, probed = cfg.probe_source_dirs()
            if source_dir is None:
                _err("rollout 数据源缺失，已探测：")
                for p in probed:
                    _err(f"  - {p}")
                _err("修复方式：确认 Codex 已产生归档会话，或在配置中设置 [sources].archived_sessions")
                store.touch_last_scan()
                rc = EXIT_WARN
            else:
                raw_store = None
                if cfg.recording_prompt == "raw_local":
                    # PRD-V3.3 §6：启用警告；原文只进用户私有的独立本地存储
                    _err("warning: recording.prompt=raw_local 已启用，prompt 原文将保存到"
                         "本地隔离存储（仅当前用户可读）")
                    from .prompts import open_raw_store
                    raw_store = open_raw_store(cfg)
                try:
                    scanner = RolloutScanner(
                        store, ProjectResolver(cfg.projects),
                        prompt_mode=cfg.recording_prompt, raw_store=raw_store,
                    )
                    rollout_stats = scanner.scan(source_dir, full=args.full)
                finally:
                    if raw_store is not None:
                        raw_store.enforce_retention(cfg.prompt_retention_days)
                        raw_store.close()
                _print_rollout_stats(rollout_stats)
        if want_logs:
            logs_stats = scan_logs(store, cfg.logs_db, full=args.full)
            if logs_stats.error:
                _err(f"warning: logs 源不可用（{cfg.logs_db}: {logs_stats.error}），已跳过")
                rc = EXIT_WARN
            else:
                _print_logs_stats(logs_stats)

        # V3 adapters are derived/read-only sources. They run after the base
        # facts are available and remain opt-out through recording.inventory.
        if cfg.recording_inventory == "enabled":
            SkillAdapter(store).scan_and_save(custom_paths=cfg.sources_skills or None)
            PluginAdapter(store).scan_and_save(custom_paths=cfg.sources_plugins or None)
        if cfg.recording_browser == "observed":
            scan_browser_events(store, browser_candidate_paths(cfg.sources_browser_events))

    if args.full and want_rollout and want_logs:
        # --full 重建两个源：删除与全量重扫在同一事务内（PHASE-2-PLAN §5）
        with store.atomic():
            _run_selected()
    else:
        _run_selected()

    if rollout_stats is not None:
        for w in rollout_stats.warnings[:20]:
            _err(f"warning: {w}")
        if rollout_stats.parse_errors > 0:
            _err("存在解析错误记录（events list 不受影响，可用 data list 查看）")
            rc = EXIT_WARN
        if rollout_stats.warnings:
            rc = EXIT_WARN
    if owns_store:
        store.close()
    return rc


# ---- diagnostics（P2-B） ----


def _diag_row_to_json(row: dict) -> dict:
    """库行 -> schemas/diagnostic.schema.json 形态。"""
    return {
        "id": row["id"],
        "diagnostic_kind": row["diagnostic_kind"],
        "evidence_level": row["evidence_level"],
        "status": row["status"],
        "project_id": row["project_id"],
        "project_name": row["project_name"],
        "thread_id": row["thread_id"],
        "turn_id": row["turn_id"],
        "call_id": row["call_id"],
        "related_event_id": row["related_event_id"],
        "retry_of": row["retry_of"],
        "diagnostic_code": row["diagnostic_code"],
        "retry_index": row["retry_index"],
        "candidate_count": row["candidate_count"],
        "timestamp": row["timestamp"],
        "timestamp_confidence": row["timestamp_confidence"],
        "parser_version": row["parser_version"],
        "raw_ref": json.loads(row["raw_ref"]),
    }


def _diag_meta_extra(store: EventStore) -> dict:
    """PHASE-2-PLAN §4：JSON meta 标注证据等级与诊断计数。"""
    return {
        "source_versions": {"logs": PARSER_VERSION},
        "evidence_level_counts": store.diagnostic_counts_by_level(),
        "diagnostic_counts": store.diagnostic_counts_by_kind(),
    }


def cmd_diagnostics_list(args) -> int:
    cfg, store = _bootstrap(args)
    sql = "SELECT * FROM diagnostics"
    cond, params = [], []
    if args.kind:
        cond.append("diagnostic_kind=?")
        params.append(args.kind)
    if args.level:
        cond.append("evidence_level=?")
        params.append(args.level)
    if cond:
        sql += " WHERE " + " AND ".join(cond)
    sql += " ORDER BY timestamp, id LIMIT ?"
    params.append(args.limit)
    rows = store.query(sql, tuple(params))
    if getattr(args, "json", False):
        print(
            meta_envelope(
                [_diag_row_to_json(dict(r)) for r in rows],
                range_label=None,
                last_scan=store.last_scan(),
                extra=_diag_meta_extra(store),
            )
        )
        return EXIT_OK
    if not rows:
        print("无诊断记录。先运行 scan（需要 logs 源）。")
        return EXIT_OK
    print(table(
        ["timestamp", "kind", "level", "code", "retry", "thread", "turn", "cand"],
        [
            [
                fmt_ts(r["timestamp"]),
                r["diagnostic_kind"],
                r["evidence_level"],
                r["diagnostic_code"] or "-",
                "-" if r["retry_index"] is None else str(r["retry_index"]),
                (r["thread_id"] or "-")[:8],
                (r["turn_id"] or "-")[:8],
                str(r["candidate_count"]),
            ]
            for r in rows
        ],
    ))
    return EXIT_OK


def cmd_diagnostics_show(args) -> int:
    cfg, store = _bootstrap(args)
    rows = store.query("SELECT * FROM diagnostics WHERE id=?", (args.diagnostic_id,))
    if not rows:
        _err(f"诊断不存在: {args.diagnostic_id}")
        return EXIT_FATAL
    row = dict(rows[0])
    data = _diag_row_to_json(row)
    if getattr(args, "json", False):
        print(
            meta_envelope(
                data, range_label=None, last_scan=store.last_scan(),
                extra=_diag_meta_extra(store),
            )
        )
        return EXIT_OK
    for key, value in data.items():
        print(f"{key}: {value}")
    # 正文永不输出（PHASE-2-PLAN §4）：raw_ref 只含表与行号
    return EXIT_OK


# ---- thread trace / quality / raw（P2-C） ----


def cmd_thread_trace(args) -> int:
    cfg, store = _bootstrap(args)
    try:
        data = thread_trace(store, args.thread_id, turn_ref=args.turn)
    except LookupError as exc:
        _err(str(exc))
        return EXIT_FATAL
    if data is None:
        _err(f"未找到会话: {args.thread_id}")
        return EXIT_FATAL
    if getattr(args, "json", False):
        print(
            meta_envelope(
                data, range_label=None, last_scan=store.last_scan(),
                extra=_diag_meta_extra(store),
            )
        )
        return EXIT_OK
    s = data["summary"]
    print(f"thread: {data['thread_id']}")
    if data["turn_id"]:
        print(f"turn: {data['turn_id']}")
    levels = " ".join(f"{k}={v}" for k, v in sorted(s["evidence_level_counts"].items()))
    print(
        f"events: {s['events']}  diagnostics: {s['diagnostics']}"
        + (f" ({levels})" if levels else "")
    )
    print(f"dangling: {s['dangling_tool_calls']} tool calls, {s['dangling_turns']} turns")
    # PHASE-2-PLAN §4：不声称是 Codex 内部完整 trace
    print("note: 由已存事件与诊断投影构建，非 Codex 内部完整 trace")
    print()
    rows = [
        [
            fmt_ts(e["timestamp"]),
            "event" if e["entry_type"] == "event" else "diag",
            e["name"],
            e["status"],
            e["detail"],
            fmt_ms(e["duration_ms"]) if e["duration_ms"] is not None else "",
            e["raw_ref"],
        ]
        for e in data["entries"]
    ]
    print(table(["time", "entry", "name", "status/level", "detail", "dur", "raw_ref"], rows))
    return EXIT_OK


def _quality_text(data: dict) -> str:
    lines = ["codex-observer quality report", ""]
    for name, src in data["sources"].items():
        line = f"  {name}: {src['status']}"
        if src.get("path"):
            line += f" ({src['path']})"
        if name == "rollout" and src["status"] == "ok":
            line += f" files={src['files_on_disk']} tracked={src['files_tracked']}"
        if name == "logs" and src.get("rows_total") is not None:
            line += (
                f" rows_read={src['rows_read']}/{src['rows_total']}"
                f" lag={src['cursor_lag_rows']}"
            )
            if src.get("cursor_ts"):
                line += f" cursor={fmt_ts(src['cursor_ts'])}"
        lines.append(line)
    pe = data["parse_errors"]
    kinds = " ".join(f"{k}={v}" for k, v in pe["by_kind"].items())
    lines.append(f"parse errors: {pe['total']}" + (f" ({kinds})" if kinds else ""))
    d = data["dangling"]
    lines.append(f"dangling: {d['total']} (tool_calls={d['tool_calls']}, turns={d['turns']})")
    dg = data["diagnostics"]
    levels = " ".join(f"{k}={v}" for k, v in sorted(dg["by_level"].items()))
    ratio = fmt_rate(dg["unlinked_ratio"])
    lines.append(
        f"diagnostics: {dg['total']}" + (f" ({levels})" if levels else "")
        + f" unlinked={ratio}"
    )
    lc = data["low_confidence_timestamps"]
    lines.append(f"low-confidence timestamps: events={lc['events']}, diagnostics={lc['diagnostics']}")
    return "\n".join(lines)


def _quality_markdown(data: dict) -> str:
    lines = ["# codex-observer quality report", "", "## Sources", ""]
    for name, src in data["sources"].items():
        lines.append(f"- **{name}**: `{src['status']}` path=`{src.get('path') or '-'}`")
        if name == "rollout" and src["status"] == "ok":
            lines.append(f"  - files on disk: {src['files_on_disk']}, tracked: {src['files_tracked']}")
        if name == "logs" and src.get("rows_total") is not None:
            lines.append(
                f"  - rows read: {src['rows_read']}/{src['rows_total']},"
                f" cursor lag: {src['cursor_lag_rows']}, cursor ts: `{src.get('cursor_ts') or '-'}`"
            )
    pe = data["parse_errors"]
    d = data["dangling"]
    dg = data["diagnostics"]
    lc = data["low_confidence_timestamps"]
    lines += [
        "",
        "## Metrics",
        "",
        markdown_table(
            ["metric", "value"],
            [
                ["parse errors", str(pe["total"])],
                ["dangling (tool/turn/total)", f"{d['tool_calls']}/{d['turns']}/{d['total']}"],
                ["diagnostics total", str(dg["total"])],
                ["diagnostics by level", " ".join(
                    f"{k}={v}" for k, v in sorted(dg["by_level"].items())) or "-"],
                ["unlinked ratio", fmt_rate(dg["unlinked_ratio"])],
                ["low-confidence ts (events/diagnostics)", f"{lc['events']}/{lc['diagnostics']}"],
            ],
        ),
    ]
    return "\n".join(lines)


def cmd_quality_report(args) -> int:
    cfg, store = _bootstrap(args)
    source_dir, _ = cfg.probe_source_dirs()
    data = quality_report(store, rollout_dir=source_dir, logs_db=cfg.logs_db)
    if getattr(args, "json", False):
        print(
            meta_envelope(
                data, range_label=None, last_scan=store.last_scan(),
                extra=_diag_meta_extra(store),
            )
        )
    elif getattr(args, "markdown", False):
        print(_quality_markdown(data))
    else:
        print(_quality_text(data))
    return EXIT_OK


def cmd_raw_show(args) -> int:
    """定位 rollout 行或 logs.id 的元数据；正文绝不从库中复制（PHASE-2-PLAN §4）。"""
    cfg, store = _bootstrap(args)
    source = "logs_2" if args.source == "logs" else args.source
    if source == "rollout":
        file, sep, line_s = args.ref.rpartition(":")
        if not sep or not file or not line_s.isdigit():
            _err("rollout REF 格式: <文件名>:<行号>（如 rollout-xxx.jsonl:12）")
            return EXIT_FATAL
        events = store.query(
            "SELECT * FROM events WHERE raw_file=? AND raw_line=? ORDER BY timestamp, id",
            (file, int(line_s)),
        )
        errors = store.query(
            "SELECT kind, reason FROM parse_errors WHERE raw_file=? AND raw_line=? ORDER BY id",
            (file, int(line_s)),
        )
        if not events and not errors:
            _err(f"未找到派生记录: {args.ref}（该行不产生事件，或尚未 scan）")
            return EXIT_FATAL
        print("source: rollout")
        print(f"ref: {file}:{line_s}")
        source_dir, _ = cfg.probe_source_dirs()
        missing = source_dir is None or not os.path.exists(os.path.join(source_dir, file))
        print(f"source file: {'missing' if missing else 'present'}（正文绝不输出）")
        for r in events:
            print(
                f"event: {r['id']} {fmt_ts(r['timestamp'])} {r['event_type']}"
                f" status={r['status']} turn={r['turn_id'] or '-'} call={r['call_id'] or '-'}"
            )
        for r in errors:
            print(f"{r['kind']}: {r['reason']}")
        return EXIT_OK
    if not args.ref.isdigit():
        _err("logs_2 REF 格式: <行 id>（如 12345）")
        return EXIT_FATAL
    row_id = int(args.ref)
    if not os.path.isfile(cfg.logs_db):
        _err(f"logs 源不可用: {cfg.logs_db}")
        return EXIT_FATAL
    meta = read_row_metadata(cfg.logs_db, row_id)
    if meta is None:
        _err(f"logs.id={row_id} 不存在")
        return EXIT_FATAL
    diags = store.query(
        "SELECT id, diagnostic_kind, evidence_level, diagnostic_code FROM diagnostics"
        " WHERE raw_source='logs_2' AND json_extract(raw_ref, '$.row_id')=? ORDER BY id",
        (row_id,),
    )
    print(f"source: logs_2 ({os.path.basename(cfg.logs_db)})")
    print(f"row_id: {row_id}")
    print(f"timestamp: {epoch_to_iso(meta['ts'], meta['ts_nanos'] or 0)}")
    print(f"level: {meta['level'] or '-'}")
    print(f"target: {meta['target'] or '-'}")
    print(f"module: {_safe_raw_metadata(meta['module_path'])}")
    print(f"location: {_safe_raw_metadata(meta['file'], '?')}:{meta['line'] or 0}")
    print(f"diagnostics on this row: {len(diags)}")
    for d in diags:
        print(
            f"  {d['id']} {d['diagnostic_kind']} {d['evidence_level']}"
            f" {d['diagnostic_code'] or '-'}"
        )
    print("note: 正文永不从库中复制（PHASE-2-PLAN §4）")
    return EXIT_OK


# ---- watch（P3-A） ----


def cmd_watch(args) -> int:
    """PHASE-3-PLAN §3：轮询增量扫描 + 新诊断滚动；tail -f 语义不回放历史。"""
    cfg, store = _bootstrap(args)
    scan_args = argparse.Namespace(**vars(args))
    scan_args.full = False
    scan_args._cfg, scan_args._store = cfg, store
    scan_rc = cmd_scan(scan_args)
    if scan_rc == EXIT_FATAL:
        store.close()
        return scan_rc
    versions = store.stored_parser_versions()
    if versions and any(v != PARSER_VERSION for v in versions):
        _err(
            f"库内 parser_version={versions} 与当前 {PARSER_VERSION} 不一致；"
            "请先 `scan --full` 重建（watch 不支持 --full）"
        )
        store.close()
        return EXIT_FATAL
    try:
        interval = float(args.interval)
        if interval < MIN_INTERVAL:
            raise ValueError
    except (TypeError, ValueError):
        _err(f"--interval 需为 ≥{MIN_INTERVAL} 的秒数（got {args.interval}）")
        store.close()
        return EXIT_FATAL
    source_dir, _ = cfg.probe_source_dirs()
    color = (
        sys.stdout.isatty()
        and not args.no_color
        and not os.environ.get("NO_COLOR")
    )
    engine = WatchEngine(
        store,
        cfg,
        interval=interval,
        source=args.source,
        include_events=args.events,
        source_dir=source_dir,
        color=color,
    )
    print(render_banner(args.source, interval, want_logs=engine.want_logs), flush=True)
    engine.run()  # KeyboardInterrupt 在引擎内捕获，干净返回
    print()
    print(render_summary(engine), flush=True)
    store.close()
    return EXIT_OK


def cmd_serve(args) -> int:
    """Phase 4 预览版：本地 Web UI（仅 127.0.0.1），内嵌 watch 持续增量入库。"""
    # serve 多线程共享单连接：serve 的全局锁串行化一切访问，故关闭 sqlite 线程检查
    cfg, store = _bootstrap(args, check_same_thread=False)
    # Ensure the UI never starts against stale data: perform one normal scan
    # before creating the watch ticker.
    scan_args = argparse.Namespace(**vars(args))
    scan_args.full = False
    scan_args._cfg, scan_args._store = cfg, store
    scan_rc = cmd_scan(scan_args)
    if scan_rc == EXIT_FATAL:
        store.close()
        return scan_rc
    if cfg.recording_prompt == "raw_local":
        _err("warning: recording.prompt=raw_local 已启用，prompt 原文将保存到"
             "本地隔离存储（仅当前用户可读）")
    versions = store.stored_parser_versions()
    if versions and any(v != PARSER_VERSION for v in versions):
        _err(
            f"库内 parser_version={versions} 与当前 {PARSER_VERSION} 不一致；"
            "请先 `scan --full` 重建（serve 不支持 --full）"
        )
        store.close()
        return EXIT_FATAL
    try:
        interval = float(args.interval)
        if interval < MIN_INTERVAL:
            raise ValueError
        port = int(args.port)
        if not (1 <= port <= 65535):
            raise ValueError
    except (TypeError, ValueError):
        _err(f"--interval 需为 ≥{MIN_INTERVAL} 的秒数、--port 需为合法端口")
        store.close()
        return EXIT_FATAL
    source_dir, _ = cfg.probe_source_dirs()
    from .serve import serve_forever  # 延迟 import 避免循环

    try:
        return serve_forever(
            store, cfg, port=port, interval=interval,
            source=args.source, source_dir=source_dir,
            open_browser=not args.no_browser,
        )
    except OSError:
        store.close()
        raise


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
    logs_exists = os.path.isfile(cfg.logs_db)
    print(f"logs source: {cfg.logs_db}{'' if logs_exists else ' (missing)'}")
    logs_cur = store.get_source_cursor("logs")
    if logs_cur is not None:
        print(
            f"  logs rows read: {logs_cur['rows_read']}"
            f" (cursor ts={logs_cur['last_ts']}, nanos={logs_cur['last_ts_nanos']},"
            f" id={logs_cur['last_row_id']})"
        )
    else:
        print("  logs rows read: 0 (not scanned)")
    print(f"diagnostics: {store.count('diagnostics')}")
    print(f"events: {store.count('events')}")
    for et, n in sorted(counts.items()):
        print(f"  {et}: {n}")
    print(f"parse_errors: {store.parse_error_count()}")
    print(f"event range: {fmt_ts(first)} .. {fmt_ts(last)}")
    return EXIT_OK


# ---- V3-A: probe ----


def cmd_probe(args) -> int:
    """探测 V3 数据源（Skills/Plugins/Browser）。"""
    cfg, store = _bootstrap(args)
    result = probe_all_sources(
        store=store,
        custom_skills=cfg.sources_skills or None,
        custom_plugins=cfg.sources_plugins or None,
        custom_browser_events=cfg.sources_browser_events or None,
    )
    if args.json:
        print(json.dumps(result.to_json(), ensure_ascii=False, indent=2))
    else:
        print(f"probe_id: {result.probe_id}")
        print(f"probed_at: {result.reports[0].probed_at if result.reports else '-'}")
        print()
        for cat, label in (
            ("skills", "Skills"),
            ("plugins", "Plugins"),
            ("browser_events", "Browser Events"),
        ):
            active = result.active_sources.get(cat)
            print(f"{label}: active={active or '-'}")
            for r in result.reports:
                if r.category == cat:
                    status_mark = {
                        "active": "*",
                        "available": "+",
                        "missing": "-",
                        "unreadable": "!",
                    }.get(r.status, "?")
                    print(
                        f"  [{status_mark}] {r.path_category}: {r.status}"
                        f" (manifests: {r.manifest_count})"
                    )
            print()
    return EXIT_OK


# ---- V3-B: capabilities ----


def cmd_capabilities_inventory(args) -> int:
    """能力清单查询。"""
    cfg, store = _bootstrap(args)
    rows = store.capability_list(
        capability_type=args.type,
        provider=args.provider,
        usage_status=args.usage_status,
        limit=args.limit,
        offset=args.offset,
    )
    total = store.capability_count(
        capability_type=args.type,
        provider=args.provider,
        usage_status=args.usage_status,
    )
    if args.json:
        data = [
            {
                "id": r["id"],
                "capability_type": r["capability_type"],
                "name": r["name"],
                "version": r["version"],
                "provider": r["provider"],
                "source_category": r["source_category"],
                "usage_status": r["usage_status"],
                "call_count": r["call_count"],
                "last_seen_at": r["last_seen_at"],
                "evidence_level": r["evidence_level"],
            }
            for r in rows
        ]
        print(json.dumps({
            "meta": {"total": total, "limit": args.limit, "offset": args.offset},
            "data": data,
        }, ensure_ascii=False, indent=2))
    else:
        if not rows:
            print("no capabilities found")
            return EXIT_OK
        print(f"capabilities: {total} total (showing {len(rows)})")
        print()
        header = ["type", "name", "version", "provider", "status", "calls", "evidence"]
        table_rows = [
            [
                r["capability_type"],
                r["name"],
                r["version"] or "-",
                r["provider"] or "-",
                r["usage_status"],
                str(r["call_count"]),
                r["evidence_level"],
            ]
            for r in rows
        ]
        print(table(header, table_rows))
    return EXIT_OK


def cmd_capabilities_show(args) -> int:
    """能力详情。"""
    cfg, store = _bootstrap(args)
    row = store.capability_get(args.capability_id)
    if row is None:
        _err(f"capability not found: {args.capability_id}")
        return EXIT_FATAL
    if args.json:
        print(json.dumps({
            "id": row["id"],
            "capability_type": row["capability_type"],
            "name": row["name"],
            "version": row["version"],
            "provider": row["provider"],
            "source_category": row["source_category"],
            "manifest_hash": row["manifest_hash"],
            "installed_at": row["installed_at"],
            "last_seen_at": row["last_seen_at"],
            "usage_status": row["usage_status"],
            "call_count": row["call_count"],
            "evidence_level": row["evidence_level"],
        }, ensure_ascii=False, indent=2))
    else:
        print(f"capability: {row['name']}")
        print(f"  type: {row['capability_type']}")
        print(f"  version: {row['version'] or '-'}")
        print(f"  provider: {row['provider'] or '-'}")
        print(f"  source: {row['source_category']}")
        print(f"  usage_status: {row['usage_status']}")
        print(f"  call_count: {row['call_count']}")
        print(f"  evidence_level: {row['evidence_level']}")
        print(f"  installed_at: {row['installed_at'] or '-'}")
        print(f"  last_seen_at: {row['last_seen_at'] or '-'}")
    return EXIT_OK


# ---- V3.3：prompt 证据 ----


def cmd_prompt_status(args) -> int:
    cfg, store = _bootstrap(args)
    print(f"recording.prompt: {cfg.recording_prompt}")
    if cfg.recording_prompt == "raw_local":
        from .prompts import open_raw_store, raw_store_path
        print(f"prompt_retention_days: {cfg.prompt_retention_days}")
        path = raw_store_path(cfg.database)
        print(f"raw store: {path} ({'present' if os.path.exists(path) else 'not created'})")
        print("warning: raw_local 已启用，prompt 原文保存于本地隔离存储（仅当前用户可读）")
        raw = open_raw_store(cfg)
        if raw is not None:
            try:
                print(f"raw prompts: {raw.count()}")
            finally:
                raw.close()
    if cfg.recording_prompt == "disabled":
        print("未记录 Prompt（默认隐私边界；开启请设置 [recording].prompt）")
        return EXIT_OK
    print(f"prompt facts: {store.prompt_fact_count()}")
    return EXIT_OK


def cmd_prompt_list(args) -> int:
    cfg, store = _bootstrap(args)
    if cfg.recording_prompt == "disabled":
        print("未记录 Prompt（recording.prompt=disabled）")
        return EXIT_OK
    rows = store.prompt_facts_for_thread(args.thread)
    if args.json:
        print(json.dumps({
            "meta": {"thread_id": args.thread, "mode": cfg.recording_prompt,
                     "total": len(rows)},
            "data": [
                {
                    "id": r["id"],
                    "turn_id": r["turn_id"],
                    "timestamp": r["timestamp"],
                    "prompt_hash": r["prompt_hash"],
                    "char_count": r["char_count"],
                    "token_estimate": r["token_estimate"],
                    "structure": json.loads(r["structure_json"]),
                    "evidence_level": r["evidence_level"],
                    "raw_ref": {"source": r["source"], "file": r["raw_file"],
                                "line": r["raw_line"]},
                }
                for r in rows
            ],
        }, ensure_ascii=False, indent=2))
        return EXIT_OK
    if not rows:
        print("该会话暂无 prompt 事实")
        return EXIT_OK
    print(table(
        ["time", "turn", "chars", "tokens", "tags", "hash"],
        [
            [
                fmt_ts(r["timestamp"]),
                (r["turn_id"] or "-")[:8],
                str(r["char_count"]),
                str(r["token_estimate"]),
                ",".join(k for k, v in json.loads(r["structure_json"]).items()
                         if v is True) or "-",
                r["prompt_hash"][:12],
            ]
            for r in rows
        ],
    ))
    return EXIT_OK


def cmd_prompt_show(args) -> int:
    """按 Turn 查看原文，仅 raw_local；从独立隔离存储读取（PRD-V3.3 §5/§6）。"""
    cfg, store = _bootstrap(args)
    if cfg.recording_prompt != "raw_local":
        _err(f"原文查看不可用（recording.prompt={cfg.recording_prompt}）；"
             "digest 模式请使用 prompt list 查看脱敏摘要")
        return EXIT_FATAL
    from .prompts import open_raw_store
    raw = open_raw_store(cfg)
    if raw is None:
        _err("raw_local 原文存储不可用")
        return EXIT_FATAL
    try:
        rows = raw.get_by_turn(args.thread, args.turn)
    finally:
        raw.close()
    if not rows:
        _err(f"未找到原文: thread={args.thread} turn={args.turn}")
        return EXIT_FATAL
    if args.json:
        print(json.dumps({
            "meta": {"thread_id": args.thread, "turn_id": args.turn, "mode": "raw_local"},
            "data": [
                {
                    "id": r["id"], "timestamp": r["timestamp"],
                    "prompt_hash": r["prompt_hash"], "body": r["body"],
                    "raw_ref": {"file": r["raw_file"], "line": r["raw_line"]},
                }
                for r in rows
            ],
        }, ensure_ascii=False, indent=2))
        return EXIT_OK
    for r in rows:
        print(f"--- prompt {r['id'][:12]} {fmt_ts(r['timestamp'])}"
              f" ({r['raw_file']}:{r['raw_line']}) ---")
        print(r["body"])
    return EXIT_OK


def cmd_prompt_purge(args) -> int:
    cfg, store = _bootstrap(args)
    before = None
    if args.before:
        try:
            before = before_boundary(args.before, cfg.timezone)
        except ValueError as exc:
            _err(str(exc))
            return EXIT_FATAL
    if not args.thread and before is None:
        _err("prompt purge 需要 --thread 和/或 --before（全量清理请用 data purge --yes）")
        return EXIT_FATAL
    n = store.prompt_delete(thread_id=args.thread, before=before)
    print(f"deleted {n} prompt facts")
    # raw_local：隔离存储同步彻底清理（删除后不可恢复，§6）
    from .prompts import open_raw_store
    raw = open_raw_store(cfg)
    if raw is not None:
        try:
            rn = raw.delete(thread_id=args.thread, before=before)
        finally:
            raw.close()
        print(f"deleted {rn} raw prompts")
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
    dsum = data["diagnostics"]  # PHASE-2-PLAN §4：时间线中增加诊断摘要
    levels = " ".join(f"{k}={v}" for k, v in sorted(dsum["by_level"].items()))
    print(f"diagnostics: {dsum['total']}" + (f" ({levels})" if levels else ""))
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
            ["diagnostics", str(store.count("diagnostics"))],
            ["source_cursors", str(store.count("source_cursors"))],
            ["prompt_facts", str(store.prompt_fact_count())],
        ],
    ))
    print(f"event range: {fmt_ts(first)} .. {fmt_ts(last)}")
    print("sources: rollout jsonl + logs_2 sqlite")
    return EXIT_OK


def cmd_data_delete(args) -> int:
    cfg, store = _bootstrap(args)
    if args.project:
        try:
            pid = resolve_project_ref(store, args.project)
        except LookupError as exc:
            _err(str(exc))
            return EXIT_FATAL
        thread_ids = [r["thread_id"] for r in store.query(
            "SELECT DISTINCT thread_id FROM events WHERE project_id=? AND thread_id IS NOT NULL", (pid,)
        )]
        n = store.delete_project(pid)
        raw_deleted = 0
        from .prompts import RawPromptStore, raw_store_path
        raw_path = raw_store_path(cfg.database)
        if os.path.exists(raw_path):
            raw = RawPromptStore(raw_path)
            try:
                raw_deleted = raw.delete_threads(thread_ids)
            finally:
                raw.close()
        print(f"deleted {n} records (project {pid}, raw prompts {raw_deleted})")
        return EXIT_OK
    if args.before:
        try:
            boundary = before_boundary(args.before, cfg.timezone)
        except ValueError as exc:
            _err(str(exc))
            return EXIT_FATAL
        raw_deleted = 0
        from .prompts import RawPromptStore, raw_store_path
        raw_path = raw_store_path(cfg.database)
        if os.path.exists(raw_path):
            raw = RawPromptStore(raw_path)
            try:
                raw_deleted = raw.delete(before=boundary, event_time=True)
            finally:
                raw.close()
        n = store.delete_before(boundary)
        print(f"deleted {n} events before {boundary} (raw prompts {raw_deleted})")
        return EXIT_OK
    _err("data delete 需要 --project P 或 --before DATE")
    return EXIT_FATAL


def cmd_data_purge(args) -> int:
    if not args.yes:
        _err("data purge 会清空 observer 全部数据；确认请加 --yes（不会触碰 ~/.codex）")
        return EXIT_FATAL
    cfg, store = _bootstrap(args)
    store.purge()
    # PRD-V3.3 §3：data purge --yes 必须同时清理 raw_local 隔离存储
    raw_path = None
    from .prompts import raw_store_path
    raw_path = raw_store_path(cfg.database)
    if os.path.exists(raw_path):
        from .prompts import RawPromptStore
        raw = RawPromptStore(raw_path)
        try:
            raw.purge()
        finally:
            raw.close()
    print("observer 数据已清空（Codex 原始日志未受影响）")
    return EXIT_OK


def cmd_analysis(args) -> int:
    _cfg, store = _bootstrap(args)
    data = personal_analysis(store)
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return EXIT_OK
    print("个人分析")
    for window in data["windows"]:
        counts = ", ".join(f"{k}={v}" for k, v in sorted(window["by_status"].items())) or "无任务"
        print(f"{window['name']}: {window['tasks']} 个任务（{counts}）")
    if data["failure_chains"]:
        print("需要关注:")
        for row in data["failure_chains"]:
            print(f"- {row['project_name']} {row['status']}: {row['failure_activity'] or row['last_action']}")
    return EXIT_OK


# ---- V3-D: analytics / quality ----


def cmd_analytics_trends(args) -> int:
    """趋势分析。"""
    from .queries import analytics_trends
    _cfg, store = _bootstrap(args)
    data = analytics_trends(
        store,
        since=args.since,
        until=args.until,
        group_by=args.group_by,
    )
    if args.json:
        print(json.dumps({
            "meta": {"since": args.since, "until": args.until, "group_by": args.group_by},
            "data": data,
        }, ensure_ascii=False, indent=2))
    else:
        if not data:
            print("no data in range")
            return EXIT_OK
        print(f"trends by {args.group_by}:")
        for row in data:
            rate = f"{row['success_rate']:.0%}" if row['success_rate'] else "-"
            print(f"  {row['group_name']}: {row['task_count']} tasks, "
                  f"success {rate}, retries {row['retry_count']}")
    return EXIT_OK


def cmd_analytics_failures(args) -> int:
    """失败链分析。"""
    from .queries import analytics_failures
    _cfg, store = _bootstrap(args)
    data = analytics_failures(store, since=args.since, until=args.until)
    if args.json:
        print(json.dumps({
            "meta": {"since": args.since, "until": args.until, "total_failures": len(data)},
            "data": data,
        }, ensure_ascii=False, indent=2))
    else:
        if not data:
            print("no failures in range")
            return EXIT_OK
        print(f"failures: {len(data)}")
        for row in data:
            last = row["last_activity"]
            last_str = f"{last['type']}:{last['name']}" if last else "-"
            print(f"  {row['project_name']}: {row['task_id'][:8]}... last={last_str}")
    return EXIT_OK


def cmd_quality_compatibility(args) -> int:
    """解析器兼容性报告。"""
    from .queries import parser_compatibility
    _cfg, store = _bootstrap(args)
    data = parser_compatibility(store)
    if args.json:
        print(json.dumps({
            "meta": {"current_parser_version": PARSER_VERSION},
            "data": data,
        }, ensure_ascii=False, indent=2))
    else:
        print(f"parser_version: {PARSER_VERSION}")
        print(f"known_types: {len(data['known_types'])}")
        if data['unknown_types']:
            print(f"unknown_types: {', '.join(data['unknown_types'])}")
        for rec in data['recommendations']:
            print(f"  recommendation: {rec}")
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
    p.add_argument("--full", action="store_true", help="删除全部派生数据后全量重建")
    p.add_argument(
        "--source",
        choices=["all", "rollout", "logs"],
        default="all",
        help="数据源：all(默认) / rollout(会话 JSONL) / logs(logs_2.sqlite)",
    )

    p = add("watch", cmd_watch, help="轮询增量扫描并滚动新诊断（Ctrl-C 退出）")
    p.add_argument("--interval", type=float, default=2.0, help="轮询间隔秒（默认 2.0，下限 0.5）")
    p.add_argument(
        "--source",
        choices=["all", "rollout", "logs"],
        default="all",
        help="数据源：all(默认) / rollout / logs",
    )
    p.add_argument("--events", action="store_true", help="同时滚动新失败事件")
    p.add_argument("--no-color", action="store_true", help="关闭 ANSI 着色（另尊重 NO_COLOR）")

    p = add("serve", cmd_serve, help="本地 Web UI 预览（127.0.0.1，内嵌 watch 持续入库）")
    p.add_argument("--port", type=int, default=8787, help="监听端口（默认 8787，仅 127.0.0.1）")
    p.add_argument("--interval", type=float, default=2.0, help="内嵌 watch 轮询间隔秒（默认 2.0）")
    p.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    p.add_argument(
        "--source",
        choices=["all", "rollout", "logs"],
        default="all",
        help="数据源：all(默认) / rollout / logs",
    )

    add("status", cmd_status)

    p = add("probe", cmd_probe, help="探测 V3 数据源（Skills/Plugins/Browser）")
    p.add_argument("--json", action="store_true")

    p = add("prompt", None, help="Prompt 证据（脱敏摘要，PRD-V3.3）")
    psub = p.add_subparsers(dest="sub", required=True)
    pst = psub.add_parser("status", help="记录模式与事实计数")
    _add_config(pst)
    pst.set_defaults(fn=cmd_prompt_status)
    pli = psub.add_parser("list", help="会话的 prompt 脱敏事实")
    pli.add_argument("--thread", required=True, help="THREAD_ID")
    pli.add_argument("--json", action="store_true")
    _add_config(pli)
    pli.set_defaults(fn=cmd_prompt_list)
    psh = psub.add_parser("show", help="按 Turn 查看原文（仅 raw_local，隔离存储）")
    psh.add_argument("--thread", required=True, help="THREAD_ID")
    psh.add_argument("--turn", required=True, help="TURN_ID")
    psh.add_argument("--json", action="store_true")
    _add_config(psh)
    psh.set_defaults(fn=cmd_prompt_show)
    ppu = psub.add_parser("purge", help="删除 prompt 事实")
    ppu.add_argument("--thread", help="只删除该会话")
    ppu.add_argument("--before", help="ISO 日期，删除早于该日界的事实")
    _add_config(ppu)
    ppu.set_defaults(fn=cmd_prompt_purge)

    p = add("capabilities", None, help="能力清单（Skills/Plugins）")
    csub = p.add_subparsers(dest="sub", required=True)
    ci = csub.add_parser("inventory", help="能力清单查询")
    ci.add_argument("--type", choices=["skill", "plugin"], help="能力类型筛选")
    ci.add_argument("--provider", help="provider 筛选")
    ci.add_argument("--usage-status", choices=["observed", "installed_only", "unsupported"],
                    help="使用状态筛选")
    ci.add_argument("--limit", type=int, default=50)
    ci.add_argument("--offset", type=int, default=0)
    ci.add_argument("--json", action="store_true")
    _add_config(ci)
    ci.set_defaults(fn=cmd_capabilities_inventory)
    cs = csub.add_parser("show", help="能力详情")
    cs.add_argument("capability_id")
    cs.add_argument("--json", action="store_true")
    _add_config(cs)
    cs.set_defaults(fn=cmd_capabilities_show)

    p = add("analysis", cmd_analysis, help="个人任务、能力和失败链分析")
    p.add_argument("--json", action="store_true")

    p = add("analytics", None, help="V3 趋势与失败链分析")
    asub = p.add_subparsers(dest="sub", required=True)
    at = asub.add_parser("trends", help="趋势分析")
    at.add_argument("--since", help="ISO 日期或日期时间")
    at.add_argument("--until", help="ISO 日期或日期时间")
    at.add_argument("--group-by", choices=["project", "capability", "status"],
                    default="project", help="分组维度")
    at.add_argument("--json", action="store_true")
    _add_config(at)
    at.set_defaults(fn=cmd_analytics_trends)
    af = asub.add_parser("failures", help="失败链分析")
    af.add_argument("--since", help="ISO 日期或日期时间")
    af.add_argument("--until", help="ISO 日期或日期时间")
    af.add_argument("--json", action="store_true")
    _add_config(af)
    af.set_defaults(fn=cmd_analytics_failures)

    p = add("quality", None, help="数据质量与兼容性")
    qsub = p.add_subparsers(dest="sub", required=True)
    qr = qsub.add_parser("report", help="源健康/游标延迟/parse error/dangling/未关联诊断")
    qg = qr.add_mutually_exclusive_group()
    qg.add_argument("--json", action="store_true")
    qg.add_argument("--markdown", action="store_true")
    _add_config(qr)
    qr.set_defaults(fn=cmd_quality_report)
    qc = qsub.add_parser("compatibility", help="解析器兼容性报告")
    qc.add_argument("--json", action="store_true")
    _add_config(qc)
    qc.set_defaults(fn=cmd_quality_compatibility)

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
    tt = tsub.add_parser("trace", help="事件+诊断合并时间线（非 Codex 内部完整 trace）")
    tt.add_argument("thread_id")
    tt.add_argument("--turn", help="只看该回合（支持前缀）")
    tt.add_argument("--json", action="store_true")
    _add_config(tt)
    tt.set_defaults(fn=cmd_thread_trace)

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

    p = add("diagnostics", None)
    dgsub = p.add_subparsers(dest="sub", required=True)
    dgl = dgsub.add_parser("list")
    dgl.add_argument("--kind", help="诊断类型过滤（retry_observed/router_error/...）")
    dgl.add_argument("--level", choices=["direct", "inferred", "unlinked"], help="证据等级过滤")
    dgl.add_argument("--limit", type=int, default=100)
    dgl.add_argument("--json", action="store_true")
    _add_config(dgl)
    dgl.set_defaults(fn=cmd_diagnostics_list)
    dgs = dgsub.add_parser("show")
    dgs.add_argument("diagnostic_id")
    dgs.add_argument("--json", action="store_true")
    _add_config(dgs)
    dgs.set_defaults(fn=cmd_diagnostics_show)

    p = add("raw", None)
    rsub = p.add_subparsers(dest="sub", required=True)
    rs = rsub.add_parser("show", help="定位原始行的脱敏元数据（正文绝不输出）")
    rs.add_argument("source", choices=["rollout", "logs_2", "logs"])
    rs.add_argument("ref", help="rollout 用 <文件名>:<行号>；logs_2 用行 id")
    _add_config(rs)
    rs.set_defaults(fn=cmd_raw_show)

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
    except (OSError, ValueError) as exc:
        _err(f"操作失败: {exc}")
        return EXIT_FATAL
    except BrokenPipeError:
        return EXIT_OK
    finally:
        # Covers early returns and unexpected errors in short-lived commands.
        while _CLI_STORES:
            _CLI_STORES.pop().close()


if __name__ == "__main__":
    sys.exit(main())
