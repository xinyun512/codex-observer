"""V3-A：数据源探测模块（PRD-V3 §4.2）。

探测 Codex Desktop 的 Skills、Plugins、Browser 事件候选路径，
生成结构化探测报告，不保存绝对路径正文。
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .store import EventStore

# 探测类别
CATEGORY_SKILLS = "skills"
CATEGORY_PLUGINS = "plugins"
CATEGORY_BROWSER_EVENTS = "browser_events"

# 路径类别
PATH_PRIMARY = "primary"
PATH_FALLBACK = "fallback"
PATH_USER_DEFINED = "user_defined"

# 探测状态
STATUS_ACTIVE = "active"      # 可读且包含至少一个有效 manifest
STATUS_AVAILABLE = "available"  # 可读但无 manifest
STATUS_MISSING = "missing"     # 路径不存在
STATUS_UNREADABLE = "unreadable"  # 权限不足或其他错误


@dataclass
class ProbeReport:
    """单个路径的探测结果。"""

    probe_id: str
    category: str           # skills | plugins | browser_events
    path_category: str      # primary | fallback | user_defined
    status: str             # active | available | missing | unreadable
    manifest_count: int = 0
    last_modified: str | None = None  # ISO-8601
    probed_at: str = ""

    def __post_init__(self):
        if not self.probed_at:
            self.probed_at = _now_iso()


@dataclass
class ProbeResult:
    """一次探测的完整结果。"""

    probe_id: str
    reports: list[ProbeReport]
    active_sources: dict[str, str]  # category -> path_category

    def to_json(self) -> dict:
        """对外 JSON 形态（PRD-V3 §4.2）。"""
        return {
            "probe_id": self.probe_id,
            "probed_at": _now_iso(),
            "categories": {
                cat: {
                    "candidates": [
                        {
                            "path_category": r.path_category,
                            "status": r.status,
                            "manifest_count": r.manifest_count,
                            "last_modified": r.last_modified,
                        }
                        for r in self.reports
                        if r.category == cat
                    ],
                    "active_source": self.active_sources.get(cat),
                }
                for cat in (CATEGORY_SKILLS, CATEGORY_PLUGINS, CATEGORY_BROWSER_EVENTS)
            },
        }


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + \
        f"{datetime.now(timezone.utc).microsecond // 1000:03d}Z"


def _expand(path: str) -> str:
    return os.path.abspath(os.path.expanduser(path))


# 默认候选路径（PRD-V3 §4.2）
DEFAULT_SKILLS_CANDIDATES = [
    (PATH_PRIMARY, "~/.codex/skills"),
    (PATH_FALLBACK, "~/.codex/extensions/skills"),
    (PATH_FALLBACK, "~/Library/Application Support/codex/skills"),
]

DEFAULT_PLUGINS_CANDIDATES = [
    (PATH_PRIMARY, "~/.codex/plugins"),
    (PATH_FALLBACK, "~/.codex/extensions/plugins"),
    (PATH_FALLBACK, "~/Library/Application Support/codex/plugins"),
]

DEFAULT_BROWSER_EVENTS_CANDIDATES = [
    (PATH_PRIMARY, "~/.codex/browser_events"),
    (PATH_FALLBACK, "~/.codex/cdp_logs"),
]

# manifest 文件名（按优先级）
MANIFEST_FILES = ("manifest.json", "skill.toml", "plugin.toml")


def _count_manifests(path: str, category: str) -> int:
    """统计目录下的 manifest 数量。只读操作，不读取内容。"""
    count = 0
    try:
        entries = os.listdir(path)
    except OSError:
        return 0

    if category == CATEGORY_BROWSER_EVENTS:
        # Browser 源是 JSONL/CDP 事件流，不使用 manifest。
        return sum(1 for name in entries if name.endswith(".jsonl") and os.path.isfile(os.path.join(path, name)))

    # 检查根目录是否有 manifest
    for mf in MANIFEST_FILES:
        if mf in entries:
            count += 1
            break  # 一个目录只算一个 manifest

    # 检查子目录（Skills/Plugins 通常每个子目录一个 manifest）
    for entry in entries:
        entry_path = os.path.join(path, entry)
        if os.path.isdir(entry_path):
            try:
                sub_entries = os.listdir(entry_path)
                for mf in MANIFEST_FILES:
                    if mf in sub_entries:
                        count += 1
                        break
            except OSError:
                continue

    return count


def _get_last_modified(path: str) -> str | None:
    """获取目录最近修改时间。"""
    try:
        mtime = os.path.getmtime(path)
        dt = datetime.fromtimestamp(mtime, timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"
    except OSError:
        return None


def probe_path(path: str, category: str, path_category: str, probe_id: str) -> ProbeReport:
    """探测单个路径。

    只读操作：检查存在性、可读性、manifest 数量，不读取文件内容。
    """
    expanded = _expand(path)

    if not os.path.exists(expanded):
        return ProbeReport(
            probe_id=probe_id,
            category=category,
            path_category=path_category,
            status=STATUS_MISSING,
        )

    if not os.path.isdir(expanded):
        return ProbeReport(
            probe_id=probe_id,
            category=category,
            path_category=path_category,
            status=STATUS_MISSING,
        )

    try:
        manifest_count = _count_manifests(expanded, category)
        last_modified = _get_last_modified(expanded)
    except OSError:
        return ProbeReport(
            probe_id=probe_id,
            category=category,
            path_category=path_category,
            status=STATUS_UNREADABLE,
        )

    status = STATUS_ACTIVE if manifest_count > 0 else STATUS_AVAILABLE
    return ProbeReport(
        probe_id=probe_id,
        category=category,
        path_category=path_category,
        status=status,
        manifest_count=manifest_count,
        last_modified=last_modified,
    )


def probe_category(
    category: str,
    candidates: list[tuple[str, str]],
    probe_id: str,
    store: "EventStore | None" = None,
) -> list[ProbeReport]:
    """探测一个类别的所有候选路径。

    按优先级顺序探测，第一个 active 路径被标记为 active source。
    """
    reports: list[ProbeReport] = []
    found_active = False

    for path_category, path in candidates:
        report = probe_path(path, category, path_category, probe_id)
        reports.append(report)

        # 第一个包含 manifest 的可读路径成为 active
        if not found_active and report.status == STATUS_ACTIVE:
            found_active = True

    # 如果没有 active，但存在 available，则第一个 available 作为潜在源
    if not found_active:
        for report in reports:
            if report.status == STATUS_AVAILABLE:
                break

    return reports


def probe_all_sources(
    store: "EventStore | None" = None,
    custom_skills: list[str] | None = None,
    custom_plugins: list[str] | None = None,
    custom_browser_events: list[str] | None = None,
) -> ProbeResult:
    """探测所有 V3 数据源。

    用户自定义路径优先于默认候选路径。
    """
    probe_id = uuid.uuid4().hex
    all_reports: list[ProbeReport] = []
    active_sources: dict[str, str] = {}

    # Skills
    skills_candidates = [
        (PATH_USER_DEFINED, p) for p in (custom_skills or [])
    ] + DEFAULT_SKILLS_CANDIDATES
    skills_reports = probe_category(CATEGORY_SKILLS, skills_candidates, probe_id, store)
    all_reports.extend(skills_reports)
    for r in skills_reports:
        if r.status == STATUS_ACTIVE:
            active_sources[CATEGORY_SKILLS] = r.path_category
            break

    # Plugins
    plugins_candidates = [
        (PATH_USER_DEFINED, p) for p in (custom_plugins or [])
    ] + DEFAULT_PLUGINS_CANDIDATES
    plugins_reports = probe_category(CATEGORY_PLUGINS, plugins_candidates, probe_id, store)
    all_reports.extend(plugins_reports)
    for r in plugins_reports:
        if r.status == STATUS_ACTIVE:
            active_sources[CATEGORY_PLUGINS] = r.path_category
            break

    # Browser Events
    browser_candidates = [
        (PATH_USER_DEFINED, p) for p in (custom_browser_events or [])
    ] + DEFAULT_BROWSER_EVENTS_CANDIDATES
    browser_reports = probe_category(CATEGORY_BROWSER_EVENTS, browser_candidates, probe_id, store)
    all_reports.extend(browser_reports)
    for r in browser_reports:
        if r.status == STATUS_ACTIVE:
            active_sources[CATEGORY_BROWSER_EVENTS] = r.path_category
            break

    # 保存到数据库
    if store is not None:
        for report in all_reports:
            store.insert_probe_report(report)

    return ProbeResult(
        probe_id=probe_id,
        reports=all_reports,
        active_sources=active_sources,
    )


def get_active_source_path(
    category: str,
    custom_paths: list[str] | None = None,
) -> str | None:
    """获取指定类别的 active 源路径（不保存到数据库，用于快速查询）。

    返回 None 表示没有 active 源。
    """
    if category == CATEGORY_SKILLS:
        candidates = [(PATH_USER_DEFINED, p) for p in (custom_paths or [])] + DEFAULT_SKILLS_CANDIDATES
    elif category == CATEGORY_PLUGINS:
        candidates = [(PATH_USER_DEFINED, p) for p in (custom_paths or [])] + DEFAULT_PLUGINS_CANDIDATES
    elif category == CATEGORY_BROWSER_EVENTS:
        candidates = [(PATH_USER_DEFINED, p) for p in (custom_paths or [])] + DEFAULT_BROWSER_EVENTS_CANDIDATES
    else:
        return None

    for _, path in candidates:
        expanded = _expand(path)
        if os.path.isdir(expanded):
            try:
                if _count_manifests(expanded, category) > 0:
                    return expanded
            except OSError:
                continue
    return None
