"""V3-B：Plugin Adapter（PRD-V3 §7）。

解析 Plugin manifest，生成能力清单投影。
只保存白名单字段：name、version、provider、manifest_hash。
Plugin 版本变化必须产生新的 inventory 版本，不覆盖历史。
"""

from __future__ import annotations

import hashlib
import json
import os
import tomllib
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..store import EventStore

from .probe import (
    CATEGORY_PLUGINS,
    STATUS_ACTIVE,
    get_active_source_path,
)
from .skills import (
    EVIDENCE_INSTALLED,
    USAGE_INSTALLED_ONLY,
    _hash_content,
    _now_iso,
)

CAPABILITY_TYPE_PLUGIN = "plugin"


@dataclass
class PluginManifest:
    """Plugin manifest 白名单字段。"""

    name: str
    version: str | None = None
    provider: str | None = None
    entry_type: str | None = None        # 入口类型（如 mcp、tool）
    capabilities_hash: str | None = None  # 能力声明 SHA-256
    manifest_hash: str | None = None     # 完整 manifest SHA-256
    source_category: str = "primary"
    parse_error: str | None = None


@dataclass
class PluginScanResult:
    """Plugin 扫描结果。"""

    type: str = "plugin_scan_result"
    installed: list[PluginManifest] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)
    new_cursor: str | None = None


def _parse_manifest_json(path: str) -> PluginManifest | None:
    """解析 manifest.json。"""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        return PluginManifest(
            name="<parse_error>",
            parse_error=f"JSON 解析失败: {type(exc).__name__}",
        )

    if not isinstance(data, dict):
        return PluginManifest(
            name="<parse_error>",
            parse_error="manifest 必须是 JSON 对象",
        )

    content = json.dumps(data, sort_keys=True, ensure_ascii=False)
    capabilities = data.get("capabilities", [])
    return PluginManifest(
        name=str(data.get("name", "<unnamed>")),
        version=str(data.get("version")) if data.get("version") else None,
        provider=str(data.get("provider")) if data.get("provider") else None,
        entry_type=str(data.get("main", data.get("entry"))) if data.get("main") or data.get("entry") else None,
        capabilities_hash=_hash_content(json.dumps(capabilities, sort_keys=True)) if capabilities else None,
        manifest_hash=_hash_content(content),
    )


def _parse_manifest_toml(path: str) -> PluginManifest | None:
    """解析 plugin.toml。"""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = tomllib.loads(fh.read())
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return PluginManifest(
            name="<parse_error>",
            parse_error=f"TOML 解析失败: {type(exc).__name__}",
        )

    if not isinstance(data, dict):
        return PluginManifest(
            name="<parse_error>",
            parse_error="manifest 必须是 TOML 表",
        )

    plugin_data = data.get("plugin", data)
    content = json.dumps(plugin_data, sort_keys=True, ensure_ascii=False)
    capabilities = plugin_data.get("capabilities", [])
    return PluginManifest(
        name=str(plugin_data.get("name", "<unnamed>")),
        version=str(plugin_data.get("version")) if plugin_data.get("version") else None,
        provider=str(plugin_data.get("provider")) if plugin_data.get("provider") else None,
        entry_type=str(plugin_data.get("main", plugin_data.get("entry"))) if plugin_data.get("main") or plugin_data.get("entry") else None,
        capabilities_hash=_hash_content(json.dumps(capabilities, sort_keys=True)) if capabilities else None,
        manifest_hash=_hash_content(content),
    )


def parse_manifest(path: str, source_category: str = "primary") -> PluginManifest | None:
    """解析 Plugin manifest（支持 manifest.json 和 plugin.toml）。

    只提取白名单字段，不保存正文内容。
    """
    filename = os.path.basename(path)
    if filename == "manifest.json":
        result = _parse_manifest_json(path)
    elif filename == "plugin.toml":
        result = _parse_manifest_toml(path)
    else:
        return None

    if result is not None:
        result.source_category = source_category
    return result


def scan_plugin_directory(dir_path: str, source_category: str = "primary") -> PluginScanResult:
    """扫描 Plugin 目录，返回安装清单。

    只读操作：解析 manifest，不保存正文内容。
    """
    result = PluginScanResult()
    expanded = os.path.abspath(os.path.expanduser(dir_path))

    if not os.path.isdir(expanded):
        result.errors.append({
            "path_category": source_category,
            "error_type": "not_found",
            "message": "目录不存在",
        })
        return result

    try:
        entries = os.listdir(expanded)
    except OSError as exc:
        result.errors.append({
            "path_category": source_category,
            "error_type": "permission_denied",
            "message": f"无法读取目录: {type(exc).__name__}",
        })
        return result

    # 检查根目录 manifest
    for manifest_name in ("manifest.json", "plugin.toml"):
        manifest_path = os.path.join(expanded, manifest_name)
        if os.path.isfile(manifest_path):
            manifest = parse_manifest(manifest_path, source_category)
            if manifest is not None:
                result.installed.append(manifest)
            break

    # 检查子目录
    for entry in entries:
        entry_path = os.path.join(expanded, entry)
        if not os.path.isdir(entry_path):
            continue
        for manifest_name in ("manifest.json", "plugin.toml"):
            manifest_path = os.path.join(entry_path, manifest_name)
            if os.path.isfile(manifest_path):
                manifest = parse_manifest(manifest_path, source_category)
                if manifest is not None:
                    result.installed.append(manifest)
                break

    return result


class PluginAdapter:
    """Plugin Adapter：解析 Plugin manifest，生成能力清单投影。

    关键规则：Plugin 版本变化必须产生新的 inventory 版本，不覆盖历史。
    """

    def __init__(self, store: "EventStore | None" = None):
        self.store = store

    def probe(self, custom_paths: list[str] | None = None) -> dict:
        """探测 Plugin 数据源，返回可读性和候选路径。"""
        active_path = get_active_source_path(CATEGORY_PLUGINS, custom_paths=custom_paths)
        return {
            "category": CATEGORY_PLUGINS,
            "active_path": active_path,
            "available": active_path is not None,
        }

    def scan(self, cursor: str | None = None, custom_paths: list[str] | None = None) -> PluginScanResult:
        """扫描 Plugin 安装清单。

        当前版本只支持安装清单扫描，不支持增量游标。
        """
        active_path = get_active_source_path(CATEGORY_PLUGINS, custom_paths=custom_paths)
        if active_path is None:
            return PluginScanResult(
                errors=[{
                    "path_category": "unknown",
                    "error_type": "not_found",
                    "message": "未找到 Plugin 数据源",
                }]
            )

        # 确定 path_category
        from .probe import DEFAULT_PLUGINS_CANDIDATES
        path_category = "primary"
        custom_paths = custom_paths or []
        if any(os.path.abspath(os.path.expanduser(p)) == active_path for p in custom_paths):
            path_category = "user_defined"
        for cat, path in DEFAULT_PLUGINS_CANDIDATES:
            if os.path.abspath(os.path.expanduser(path)) == active_path:
                path_category = cat
                break

        return scan_plugin_directory(active_path, path_category)

    def scan_and_save(self, custom_paths: list[str] | None = None) -> PluginScanResult:
        """扫描并保存到能力清单。

        关键规则：版本变化产生新记录，不覆盖历史（PRD-V3 §7.2）。
        """
        result = self.scan(custom_paths=custom_paths)
        if self.store is None:
            return result

        now = _now_iso()
        for manifest in result.installed:
            if manifest.parse_error is not None:
                continue

            # 检查是否已存在相同版本
            existing = self.store.conn.execute(
                "SELECT id, manifest_hash FROM capability_inventory"
                " WHERE capability_type=? AND name=? AND version IS ? AND provider IS ?",
                (CAPABILITY_TYPE_PLUGIN, manifest.name, manifest.version, manifest.provider),
            ).fetchone()

            if existing is not None:
                # 相同版本已存在：更新 last_seen_at（如果 manifest 变化）
                if existing["manifest_hash"] != manifest.manifest_hash:
                    # manifest 内容变化但版本相同：更新 hash
                    self.store.conn.execute(
                        "UPDATE capability_inventory"
                        " SET manifest_hash=?, last_seen_at=?"
                        " WHERE id=?",
                        (manifest.manifest_hash, now, existing["id"]),
                    )
                else:
                    # 仅更新 last_seen_at
                    self.store.conn.execute(
                        "UPDATE capability_inventory SET last_seen_at=? WHERE id=?",
                        (now, existing["id"]),
                    )
            else:
                # 新版本或新安装：插入新记录（不覆盖历史）
                self.store.conn.execute(
                    "INSERT INTO capability_inventory"
                    "(id, capability_type, name, version, provider, source_category,"
                    " manifest_hash, installed_at, last_seen_at, usage_status, evidence_level)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        uuid.uuid4().hex,
                        CAPABILITY_TYPE_PLUGIN,
                        manifest.name,
                        manifest.version,
                        manifest.provider,
                        manifest.source_category,
                        manifest.manifest_hash,
                        now,  # installed_at
                        None,  # last_seen_at（未观测到调用）
                        USAGE_INSTALLED_ONLY,
                        EVIDENCE_INSTALLED,
                    ),
                )

        return result
