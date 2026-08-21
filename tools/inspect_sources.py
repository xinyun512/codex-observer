#!/usr/bin/env python3
"""Phase 0 数据源元数据探查。

隐私约束（内建于本脚本）：
- 只输出表结构、字段名、记录类型枚举分布、JSON 键名形状。
- 绝不输出任何字段的内容值（消息正文、路径、ID 值等一律以类型名代替）。

用法：
    python3 tools/inspect_sources.py sqlite ~/.codex/logs_2.sqlite [--table logs --body-col feedback_log_body]
    python3 tools/inspect_sources.py sqlite ~/.codex/logs_2.sqlite --table logs --body-col feedback_log_body \
        --target-prefix codex_skills_extension --templates 12
    python3 tools/inspect_sources.py jsonl ~/.codex/archived_sessions [--files 8]
    python3 tools/inspect_sources.py jsonl ~/.codex/archived_sessions --files 40 --type mcp_tool_call_end --shapes 2
    python3 tools/inspect_sources.py sequence <某个 rollout 文件>
"""

from __future__ import annotations

import argparse
import collections
import glob
import json
import os
import re
import sqlite3
import sys

Counter = collections.Counter

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
_QUOTED = re.compile(r'"[^"\n]{9,}"')
_LONGTOKEN = re.compile(r"\b[A-Za-z0-9_\-./]{25,}\b")
_NUM = re.compile(r"\b\d[\d.,]*\b")


def redact(text: str) -> str:
    """文本 -> 脱敏模板：uuid/长串/引号串/数字打码，保留短枚举词。"""
    text = _UUID.sub("<uuid>", text)
    text = _QUOTED.sub('"<str>"', text)
    text = _LONGTOKEN.sub("<tok>", text)
    text = _NUM.sub("<n>", text)
    return text[:220]


def shape(value, depth: int = 0):
    """值 -> 形状描述（类型名/键名），不包含任何值。"""
    if isinstance(value, dict):
        if depth >= 2:
            return "{...}"
        return {k: shape(v, depth + 1) for k, v in list(value.items())[:24]}
    if isinstance(value, list):
        if not value:
            return []
        return [shape(value[0], depth + 1), f"(len={len(value)})"]
    return type(value).__name__


def inspect_sqlite(
    path: str,
    table: str | None,
    body_col: str | None,
    stride: int,
    target_prefix: str | None = None,
    templates: int = 0,
) -> None:
    uri = f"file:{path}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True)
    print(f"### SQLITE {path}")
    tables = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]
    for t in tables:
        cols = [(r[1], r[2]) for r in conn.execute(f'PRAGMA table_info("{t}")')]
        n = conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
        print(f"-- {t} ({n} rows)")
        for name, typ in cols:
            print(f"     {name} {typ or ''}")

    if table and body_col and table in tables and not target_prefix:
        print(f"\n[{table}.{body_col} 之外的枚举字段分布]")
        for target, level, n in conn.execute(
            f'SELECT target, level, COUNT(*) AS c FROM "{table}" GROUP BY target, level ORDER BY c DESC LIMIT 60'
        ):
            print(f"  {n:>7}  level={level or '-':<6} target={target}")

        print(f"\n[{table}.{body_col} 形状抽样：每 target 最多 2 行，仅键名/类型（id % {stride}）]")
        seen: Counter = Counter()
        for target, body in conn.execute(
            f'SELECT target, {body_col} FROM "{table}" WHERE id % {stride} = 0 ORDER BY id'
        ):
            if seen[target] >= 2:
                continue
            seen[target] += 1
            text = (body or "").strip()
            tag = "empty" if not text else ("json" if text[0] in "[{" else "text")
            desc = ""
            if tag == "json":
                try:
                    desc = json.dumps(shape(json.loads(text)), ensure_ascii=False)[:600]
                except Exception:
                    tag, desc = "broken-json", ""
            print(f"  target={target}  body={tag}  {desc}"[:800])

    if table and body_col and table in tables and target_prefix:
        like = target_prefix.replace("%", "").strip() + "%"
        n = conn.execute(
            f'SELECT COUNT(*) FROM "{table}" WHERE target LIKE ?', (like,)
        ).fetchone()[0]
        print(f"\n[target LIKE '{like}' 共 {n} 行；脱敏后 body 模板 top {templates}]")
        tpl: Counter = Counter()
        for (body,) in conn.execute(
            f'SELECT {body_col} FROM "{table}" WHERE target LIKE ?', (like,)
        ):
            tpl[redact((body or "").strip())] += 1
        for pattern, count in tpl.most_common(templates):
            print(f"  x{count:<5} {pattern}")
    conn.close()


def inspect_jsonl(
    directory: str,
    max_files: int,
    pick: str = "newest",
    type_filter: str | None = None,
    shapes: int = 0,
) -> None:
    files = sorted(glob.glob(os.path.join(directory, "*.jsonl")))
    if not files:
        print(f"### JSONL {directory}: no *.jsonl found")
        return
    sample = files[-max_files:] if pick == "newest" else files[:max_files]
    scope = f"payload.type == {type_filter!r}" if type_filter else "all"
    print(f"### JSONL {directory}  (files={len(files)}, sampled={len(sample)}, pick={pick}, scope={scope})")
    top_keys: Counter = Counter()
    rec_types: Counter = Counter()
    payload_types: Counter = Counter()
    payload_keys: Counter = Counter()
    filtered_keys: Counter = Counter()
    shape_printed = 0
    for f in sample:
        with open(f, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    top_keys["<unparsable>"] += 1
                    continue
                top_keys.update(rec.keys())
                rec_types[str(rec.get("type"))] += 1
                payload = rec.get("payload")
                if isinstance(payload, dict):
                    payload_keys.update(payload.keys())
                    pt = payload.get("type")
                    pt = str(pt) if isinstance(pt, str) else "<non-str>"
                    payload_types[pt] += 1
                    if type_filter and pt == type_filter:
                        filtered_keys.update(payload.keys())
                        if shape_printed < shapes:
                            shape_printed += 1
                            print(f"  [shape #{shape_printed}] " + json.dumps(shape(payload), ensure_ascii=False)[:700])
    if type_filter:
        print(f"\n[{type_filter} 的 payload 键名分布]")
        for k, n in filtered_keys.most_common(30):
            print(f"  {n:>8}  {k}")
        return
    print("\n[顶层键分布]")
    for k, n in top_keys.most_common(30):
        print(f"  {n:>8}  {k}")
    print("\n[记录 type 值分布]")
    for k, n in rec_types.most_common(30):
        print(f"  {n:>8}  {k}")
    print("\n[payload.type 值分布]")
    for k, n in payload_types.most_common(40):
        print(f"  {n:>8}  {k}")
    print("\n[payload 键名分布]")
    for k, n in payload_keys.most_common(30):
        print(f"  {n:>8}  {k}")


def inspect_sequence(path: str, limit: int = 80) -> None:
    """单文件类型序列：行号、记录类型、payload 类型、关键关联键是否存在。"""
    print(f"### SEQUENCE {os.path.basename(path)}")
    with open(path, encoding="utf-8", errors="replace") as fh:
        for i, line in enumerate(fh, 1):
            if i > limit:
                print("  ... (truncated)")
                break
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                print(f"  {i:>4}  <unparsable>")
                continue
            payload = rec.get("payload")
            ptype = payload.get("type") if isinstance(payload, dict) else None
            marks = []
            if isinstance(payload, dict):
                for key in ("turn_id", "call_id", "cwd", "status", "started_at"):
                    if key in payload:
                        marks.append(key)
            print(f"  {i:>4}  {str(rec.get('type')):<14} {str(ptype):<24} {' '.join(marks)}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="只提取元数据的 Codex 日志探查工具")
    sub = ap.add_subparsers(dest="mode", required=True)
    p1 = sub.add_parser("sqlite")
    p1.add_argument("path")
    p1.add_argument("--table")
    p1.add_argument("--body-col")
    p1.add_argument("--stride", type=int, default=400)
    p1.add_argument("--target-prefix", help="按 target 前缀过滤并输出脱敏 body 模板")
    p1.add_argument("--templates", type=int, default=10)
    p2 = sub.add_parser("jsonl")
    p2.add_argument("directory")
    p2.add_argument("--files", type=int, default=8)
    p2.add_argument("--pick", choices=["newest", "oldest"], default="newest")
    p2.add_argument("--type", help="只统计 payload.type 等于该值的记录")
    p2.add_argument("--shapes", type=int, default=0)
    p3 = sub.add_parser("sequence")
    p3.add_argument("path")
    p3.add_argument("--limit", type=int, default=80)
    args = ap.parse_args(argv)
    if args.mode == "sqlite":
        inspect_sqlite(args.path, args.table, args.body_col, args.stride, args.target_prefix, args.templates)
    elif args.mode == "jsonl":
        inspect_jsonl(args.directory, args.files, args.pick, args.type, args.shapes)
    else:
        inspect_sequence(args.path, args.limit)
    return 0


if __name__ == "__main__":
    sys.exit(main())
