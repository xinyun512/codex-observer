"""渲染层：终端表格 / JSON 包裹 / Markdown。CLI、JSON、Markdown 共用查询层输出。

JSON 一律包裹 {"meta": {...}, "data": ...}，无 ANSI 色码（MVP-SPEC §5）。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from . import PARSER_VERSION
from .model import iso_z


def fmt_ms(ms: int | None) -> str:
    if ms is None:
        return "n/a"
    if ms < 1000:
        return f"{ms}ms"
    if ms < 60_000:
        return f"{ms / 1000:.1f}s"
    return f"{ms / 60_000:.1f}m"


def fmt_rate(rate: float | None) -> str:
    return "n/a" if rate is None else f"{rate * 100:.1f}%"


def fmt_ts(iso: str | None) -> str:
    return iso[:19].replace("T", " ") + "Z" if iso else "-"


def table(headers: list[str], rows: list[list[str]]) -> str:
    """定宽终端表格；空 rows 仍输出表头。"""
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(str(cell)))
    lines = ["  ".join(h.ljust(widths[i]) for i, h in enumerate(headers))]
    lines.append("  ".join("-" * widths[i] for i in range(len(headers))))
    for row in rows:
        lines.append("  ".join(str(c).ljust(widths[i]) for i, c in enumerate(row)))
    return "\n".join(lines)


def markdown_table(headers: list[str], rows: list[list[str]]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    for row in rows:
        lines.append("| " + " | ".join(str(c) for c in row) + " |")
    return "\n".join(lines)


def meta_envelope(
    data, *, range_label: dict | None, last_scan: str | None, extra: dict | None = None
) -> str:
    meta = {
        "range": range_label,
        "last_scan": last_scan,
        "parser_version": PARSER_VERSION,
        "generated_at": iso_z(datetime.now(timezone.utc)),
    }
    if extra:
        meta.update(extra)
    return json.dumps({"meta": meta, "data": data}, ensure_ascii=False, indent=2)
