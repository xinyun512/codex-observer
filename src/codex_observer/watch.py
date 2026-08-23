"""watch 模式轮询引擎（PHASE-3-PLAN §2，P3-A 切片）。

契约要点：
- stat 探测先行，无变化不扫描（空转 tick < 10ms）；
- 有变化走现有增量扫描路径，watch 不维护第二套扫描逻辑；
- logs_2.sqlite 保持 mode=ro&immutable=1，每 tick 由 scan_logs 重开连接取新
  快照；WAL 未 checkpoint 行的可见性滞后为冻结接受的取舍；
- 新行水位线 = MAX(rowid)，tail -f 语义不回放历史；
- 源替换触发重扫时水位线直接重置，积压不回放（仅一行通知）；
- sleeper/monotonic 可注入，单测零真实等待。
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

from .attribution import ProjectResolver
from .config import Config
from .sources.logs import scan_logs
from .sources.browser import browser_candidate_paths, scan_browser_events
from .sources.plugins import PluginAdapter
from .sources.rollout import RolloutScanner
from .sources.skills import SkillAdapter
from .store import EventStore

DEFAULT_INTERVAL = 2.0
MIN_INTERVAL = 0.5

_FAILED_EVENT_TYPES = ("tool_call_finished", "mcp_call_finished")
# 渲染用：失败类 kind 红色（仅装饰，不承载语义）
_RED_KINDS = {"failure_observed", "router_error", "timeout_observed"}

_RED = "\033[31m"
_YELLOW = "\033[33m"
_DIM = "\033[2m"
_RESET = "\033[0m"


@dataclass
class TickResult:
    """单轮轮询结果；渲染层只消费本结构。"""

    n: int
    baseline: bool = False  # 首个 tick：静默基线扫描，不回放
    scanned: bool = False
    new_diagnostics: list[dict] = field(default_factory=list)
    new_failed_events: list[dict] = field(default_factory=list)
    replaced: list[str] = field(default_factory=list)  # 本 tick 触发重扫的源
    suppressed: int = 0  # 重扫积压抑制条数
    warning: str | None = None  # 已按状态去重；None 表示本 tick 无需报告
    recovered: bool = False  # 上一 tick 有 warning，本 tick 恢复


def _max_rowid(store: EventStore, table: str) -> int:
    row = store.query(f"SELECT MAX(rowid) AS m FROM {table}")
    return row[0]["m"] or 0


class WatchEngine:
    """轮询引擎；渲染与打印分离，tick() 语义独立可测。"""

    def __init__(
        self,
        store: EventStore,
        cfg: Config,
        *,
        interval: float = DEFAULT_INTERVAL,
        source: str = "all",
        include_events: bool = False,
        source_dir: str | None = None,
        color: bool = False,
        sleeper: Callable[[float], None] = time.sleep,
        emit: Callable[[str], None] | None = None,
    ):
        if interval < MIN_INTERVAL:
            raise ValueError(f"interval 下限 {MIN_INTERVAL}s（got {interval}）")
        self.store = store
        self.cfg = cfg
        self.interval = interval
        self.want_rollout = source in ("all", "rollout")
        self.want_logs = source in ("all", "logs")
        self.include_events = include_events
        self.source_dir = source_dir
        self.color = color
        self.sleeper = sleeper
        self.emit = emit or (lambda line: print(line, flush=True))

        self._resolver = ProjectResolver(cfg.projects)
        # V3.3-C：raw_local 时打开独立原文库（用户私有），并在扫描后执行保留期清理
        self._raw_store = None
        if cfg.recording_prompt == "raw_local":
            from .prompts import open_raw_store
            self._raw_store = open_raw_store(cfg)
            self._raw_store.enforce_retention(cfg.prompt_retention_days)
        self._fp: tuple | None = None
        self._wm_diag: int | None = None  # diagnostics rowid 水位线（基线后建立）
        self._wm_evt: int | None = None
        self._last_warning: str | None = None

        # 会话统计（退出总计用）
        self.ticks = 0
        self.scans = 0
        self.diag_inserted = 0
        self.events_inserted = 0
        self.level_counts: dict[str, int] = {}
        self.last_tick_at: str | None = None
        self.last_tick_ok: bool | None = None
        self.last_warning: str | None = None

    def close(self) -> None:
        """Release resources opened by the polling engine."""
        raw, self._raw_store = self._raw_store, None
        if raw is not None:
            raw.close()
        store, self.store = self.store, None
        if store is not None:
            store.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    # ---- 探测 ----

    def _fingerprint(self) -> tuple:
        """源探测指纹：rollout、logs 和已启用 Browser 事件文件。"""
        rollout = None
        if self.want_rollout and self.source_dir:
            try:
                entries = []
                for name in os.listdir(self.source_dir):
                    if not (name.startswith("rollout-") and name.endswith(".jsonl")):
                        continue
                    st = os.stat(os.path.join(self.source_dir, name))
                    entries.append((name, st.st_mtime_ns, st.st_size))
                rollout = tuple(sorted(entries))
            except OSError:
                rollout = None
        logs = None
        if self.want_logs:
            try:
                st = os.stat(self.cfg.logs_db)
                logs = (st.st_mtime_ns, st.st_size, st.st_ino)
            except OSError:
                logs = None
        inventory = None
        if self.cfg.recording_inventory == "enabled":
            from .sources.probe import DEFAULT_PLUGINS_CANDIDATES, DEFAULT_SKILLS_CANDIDATES
            entries = []
            paths = list(self.cfg.sources_skills) + list(self.cfg.sources_plugins)
            paths += [p for _cat, p in DEFAULT_SKILLS_CANDIDATES + DEFAULT_PLUGINS_CANDIDATES]
            for directory in paths:
                try:
                    path = os.path.abspath(os.path.expanduser(directory))
                    if os.path.isdir(path):
                        # Directory mtime is not guaranteed to change when an
                        # existing manifest is edited; fingerprint manifests.
                        for root, _dirs, files in os.walk(path):
                            for name in sorted(files):
                                if name not in {"manifest.json", "skill.toml", "plugin.toml"}:
                                    continue
                                manifest_path = os.path.join(root, name)
                                st = os.stat(manifest_path)
                                entries.append((manifest_path, st.st_mtime_ns, st.st_size, st.st_ino))
                    else:
                        st = os.stat(path)
                        entries.append((path, st.st_mtime_ns, st.st_ino))
                except OSError:
                    continue
            inventory = tuple(sorted(entries))
        browser = None
        if self.cfg.recording_browser == "observed":
            from .sources.browser import browser_candidate_paths
            entries = []
            for directory in browser_candidate_paths(self.cfg.sources_browser_events):
                try:
                    for name in os.listdir(os.path.abspath(os.path.expanduser(directory))):
                        if name.endswith(".jsonl"):
                            path = os.path.join(os.path.abspath(os.path.expanduser(directory)), name)
                            st = os.stat(path)
                            entries.append((path, st.st_mtime_ns, st.st_size, st.st_ino))
                except OSError:
                    continue
            browser = tuple(sorted(entries))
        return (rollout, logs, inventory, browser)

    # ---- 单轮 ----

    def tick(self) -> TickResult:
        self.ticks += 1
        self.last_tick_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        result = TickResult(n=self.ticks)
        # 失败源不能被“指纹未变”永久抑制：下一 tick 必须重试。rollout
        # 启动时缺失时也在此重新探测，避免目录后来出现仍始终视为缺失。
        retrying = self._last_warning is not None
        if retrying and self.want_rollout:
            self.source_dir, _ = self.cfg.probe_source_dirs()
        fp = self._fingerprint()
        if fp == self._fp and not retrying:
            self.last_tick_ok = True
            self.last_warning = None
            return result  # 无变化：不扫描不输出
        baseline = self._fp is None
        result.baseline = baseline
        self._fp = fp
        result.scanned = True
        self.scans += 1

        warning = None
        replaced_diag = False
        replaced_evt = False
        if self.want_rollout:
            if self.source_dir is None:
                warning = "rollout 数据源缺失"
            else:
                stats = RolloutScanner(
                    self.store, self._resolver, prompt_mode=self.cfg.recording_prompt,
                    raw_store=self._raw_store,
                ).scan(self.source_dir)
                if not baseline:  # 基线插入属历史，不计入会话统计
                    self.events_inserted += stats.events_inserted
                if stats.files_replaced:
                    # 文件替换重扫会以新 rowid 重插入，不得当新行刷屏
                    result.replaced.append("rollout")
                    result.suppressed += stats.events_inserted
                    replaced_evt = True
        if self.want_logs:
            stats = scan_logs(self.store, self.cfg.logs_db)
            if stats.error:
                warning = f"logs 源暂不可读（{stats.error}），下轮重试"
            else:
                if not baseline:
                    self.diag_inserted += stats.diagnostics_inserted
                    for k, v in stats.diag_level_counts.items():
                        self.level_counts[k] = self.level_counts.get(k, 0) + v
                if stats.replaced:
                    result.replaced.append("logs")
                    result.suppressed += stats.diagnostics_inserted
                    replaced_diag = True

        if self.cfg.recording_inventory == "enabled" and (baseline or result.scanned):
            SkillAdapter(self.store).scan_and_save(custom_paths=self.cfg.sources_skills or None)
            PluginAdapter(self.store).scan_and_save(custom_paths=self.cfg.sources_plugins or None)
        if self.cfg.recording_browser == "observed" and (baseline or result.scanned):
            scan_browser_events(self.store, browser_candidate_paths(self.cfg.sources_browser_events))

        # 水位线：基线 tick 只建线不取行；重扫源对应表直接重置（积压不回放）
        wm_diag = _max_rowid(self.store, "diagnostics")
        wm_evt = _max_rowid(self.store, "events")
        if not baseline and not replaced_diag:
            result.new_diagnostics = self.store.query(
                "SELECT * FROM diagnostics WHERE rowid > ? ORDER BY rowid",
                (self._wm_diag or 0,),
            )
        if not baseline and self.include_events and not replaced_evt:
            result.new_failed_events = self.store.query(
                "SELECT * FROM events WHERE rowid > ? AND status='failed'"
                f" AND event_type IN {_FAILED_EVENT_TYPES} ORDER BY rowid",
                (self._wm_evt or 0,),
            )
        self._wm_diag = wm_diag
        self._wm_evt = wm_evt

        # warning 状态去重：同状态不重复刷屏，恢复时给一行提示
        if warning is not None and warning == self._last_warning:
            result.warning = None
        else:
            result.warning = warning
        result.recovered = warning is None and self._last_warning is not None
        self._last_warning = warning
        self.last_warning = warning
        self.last_tick_ok = warning is None
        return result

    # ---- 循环 ----

    def run(self) -> None:
        """前台循环；KeyboardInterrupt（含注入 sleeper 抛出）干净返回。"""
        try:
            while True:
                result = self.tick()
                for line in render_tick(result, color=self.color):
                    self.emit(line)
                self.sleeper(self.interval)
        except KeyboardInterrupt:
            return
        finally:
            self.close()


# ---- 渲染（纯函数，快照可测） ----


def _hhmmss(iso: str | None) -> str:
    """iso_z(UTC) -> HH:MM:SS。诊断/事件时间戳均为 epoch 级 high confidence。"""
    if not iso:
        return "--:--:--"
    return iso[11:19]


def _wrap(text: str, code: str, color: bool) -> str:
    return f"{code}{text}{_RESET}" if color else text


def render_diag_line(d: dict, *, color: bool) -> str:
    kind = d["diagnostic_kind"]
    level = d["evidence_level"]
    parts = []
    if d["retry_index"] is not None:
        parts.append(f"retry#{d['retry_index']}")
    if d["call_id"]:
        parts.append(f"call_id={d['call_id'][:12]}")
    if d["turn_id"]:
        parts.append(f"-> turn {d['turn_id'][:8]}")
    elif d["thread_id"]:
        parts.append(f"-> thread {d['thread_id'][:8]}")
    kind_s = f"{kind:<16}"
    if kind in _RED_KINDS:
        kind_s = _wrap(kind_s, _RED, color)
    level_s = f"{level:<8}"
    if level == "inferred":
        level_s = _wrap(level_s, _YELLOW, color)
    elif level == "unlinked":
        level_s = _wrap(level_s, _DIM, color)
    detail = "  ".join(parts)
    line = f"{_hhmmss(d['timestamp'])}  {kind_s}  {level_s}"
    return f"{line}  {detail}" if detail else line


def render_event_line(e: dict, *, color: bool) -> str:
    name = e["tool_name"] or (
        f"{e['mcp_server']}/{e['mcp_tool']}" if e["mcp_server"] else "?"
    )
    status = _wrap(f"{e['status']:<8}", _RED, color)
    anchor = f"-> turn {e['turn_id'][:8]}" if e["turn_id"] else ""
    line = f"{_hhmmss(e['timestamp'])}  {'event':<16}  {status}  {e['event_type']} {name}"
    return f"{line}  {anchor}" if anchor else line


def render_tick(result: TickResult, *, color: bool) -> list[str]:
    """单 tick 的输出行序列；无内容时为空列表（终端保持安静）。"""
    lines: list[str] = []
    for src in result.replaced:
        lines.append(f"[info] {src} 源已替换，重建基线（积压 {result.suppressed} 条不回放）")
    if result.warning:
        lines.append(f"[warn] {result.warning}")
    elif result.recovered:
        lines.append("[info] 数据源已恢复")
    for d in result.new_diagnostics:
        lines.append(render_diag_line(d, color=color))
    for e in result.new_failed_events:
        lines.append(render_event_line(e, color=color))
    return lines


def render_banner(source: str, interval: float, *, want_logs: bool) -> str:
    label = {"all": "rollout+logs", "rollout": "rollout", "logs": "logs"}[source]
    lines = [f"codex-observer watch  (sources: {label}, interval: {interval}s)"]
    if want_logs:
        lines.append("注意: logs 诊断可见性滞后于 Codex checkpoint（分钟级）；仅显示新产生的行。")
    else:
        lines.append("仅显示新产生的行。")
    return "\n".join(lines)


def render_summary(engine: WatchEngine) -> str:
    levels = " ".join(f"{k}={v}" for k, v in sorted(engine.level_counts.items()))
    diag = f"诊断 +{engine.diag_inserted}" + (f" ({levels})" if levels else "")
    line = f"watch 结束: {engine.ticks} ticks, {engine.scans} scans, {diag}"
    if engine.include_events:
        line += f", 事件 +{engine.events_inserted}"
    return line
