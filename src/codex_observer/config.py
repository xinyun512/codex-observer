"""配置加载：TOML（Python 3.11 标准库 tomllib），零第三方依赖。

默认路径 ~/.config/codex-observer/config.toml；缺失时使用默认值，
损坏时抛 ConfigError（CLI 转为退出码 1）。
"""

from __future__ import annotations

import os
import re
import sys
import tomllib
from dataclasses import dataclass, field

def _platform_defaults() -> tuple[str, str]:
    """Return user config/data locations without introducing platform deps."""
    if sys.platform == "win32":
        config_root = os.environ.get("APPDATA") or os.path.expanduser("~\\AppData\\Roaming")
        data_root = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~\\AppData\\Local")
        return (
            os.path.join(config_root, "codex-observer", "config.toml"),
            os.path.join(data_root, "codex-observer", "observer.sqlite"),
        )
    if sys.platform == "darwin":
        home = os.path.expanduser("~")
        return (
            os.path.join(home, "Library", "Application Support", "codex-observer", "config.toml"),
            os.path.join(home, "Library", "Application Support", "codex-observer", "observer.sqlite"),
        )
    config_root = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
    data_root = os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/.local/share"))
    return (
        os.path.join(config_root, "codex-observer", "config.toml"),
        os.path.join(data_root, "codex-observer", "observer.sqlite"),
    )


DEFAULT_CONFIG_PATH, DEFAULT_DATABASE = _platform_defaults()
DEFAULT_SOURCE = "~/.codex/archived_sessions"
FALLBACK_SOURCE = "~/.codex/sqlite/archived_sessions"
DEFAULT_LOGS_DB = "~/.codex/logs_2.sqlite"


class ConfigError(Exception):
    """配置损坏或不可读。"""


def _expand(path: str) -> str:
    # TOML paths should use forward slashes on Windows; accepting either form
    # here keeps explicit paths portable after parsing.
    return os.path.abspath(os.path.normpath(os.path.expandvars(os.path.expanduser(path))))


def _toml_path_compat(text: str) -> str:
    """Normalize common Windows path literals before TOML escape handling."""
    path_keys = r"database|archived_sessions|fallback_sessions|logs_db|skills|plugins|browser_events"
    value_pattern = re.compile(rf"(^\s*(?:{path_keys})\s*=.*$)", re.MULTILINE)
    text = value_pattern.sub(lambda m: m.group(1).replace("\\", "/"), text)
    # Project mappings use the Windows path as a quoted TOML key.
    key_pattern = re.compile(r'(^\s*"[^"]*\\[^"]*"\s*=.*$)', re.MULTILINE)
    return key_pattern.sub(lambda m: m.group(1).replace("\\", "/"), text)


@dataclass
class Config:
    timezone: str = "UTC"
    database: str = field(default_factory=lambda: _expand(DEFAULT_DATABASE))
    retention_days: int = 180
    archived_sessions: str = field(default_factory=lambda: _expand(DEFAULT_SOURCE))
    fallback_sessions: str = field(default_factory=lambda: _expand(FALLBACK_SOURCE))
    logs_db: str = field(default_factory=lambda: _expand(DEFAULT_LOGS_DB))  # Phase 2 补充源
    recording_level: str = "metadata"
    projects: dict[str, str] = field(default_factory=dict)  # 规范化路径 -> 展示名
    config_path: str | None = None
    # V3 配置（PRD-V3 §13）
    recording_browser: str = "disabled"  # disabled | observed
    recording_inventory: str = "enabled"  # enabled | disabled
    # V3.3 配置（PRD-V3.3 §1）
    recording_prompt: str = "disabled"  # disabled | digest | raw_local
    prompt_retention_days: int = 30  # 仅 raw_local 生效，0 表示跟随数据库生命周期
    sources_skills: list[str] = field(default_factory=list)
    sources_plugins: list[str] = field(default_factory=list)
    sources_browser_events: list[str] = field(default_factory=list)

    def probe_source_dirs(self) -> tuple[str | None, list[str]]:
        """按 MVP-SPEC §1 顺序探测主源与降级源。

        返回 (可用目录或 None, 探测过的路径列表)。
        """
        probed = [self.archived_sessions, self.fallback_sessions]
        for d in probed:
            if os.path.isdir(d):
                return d, probed
        return None, probed


def load_config(path: str | None = None) -> Config:
    cfg = Config()
    cfg_path = _expand(path or DEFAULT_CONFIG_PATH)
    if not os.path.exists(cfg_path):
        if path is not None:
            raise ConfigError(f"配置文件不存在: {cfg_path}")
        return cfg
    try:
        with open(cfg_path, "rb") as fh:
            raw = fh.read()
        source_text = _toml_path_compat(raw.decode("utf-8"))
        try:
            data = tomllib.loads(source_text)
        except tomllib.TOMLDecodeError:
            # Preserve the original parser error for non-path TOML mistakes.
            data = tomllib.loads(raw.decode("utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"配置文件损坏: {cfg_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"配置文件损坏: {cfg_path}: 顶层必须是表")

    if "timezone" in data:
        cfg.timezone = str(data["timezone"])
    if "database" in data:
        cfg.database = _expand(str(data["database"]))
    if "retention_days" in data:
        cfg.retention_days = int(data["retention_days"])

    recording = data.get("recording") or {}
    if not isinstance(recording, dict):
        raise ConfigError(f"配置文件损坏: {cfg_path}: [recording] 必须是表")
    if "level" in recording:
        level = str(recording["level"])
        if level not in {"metadata", "sanitized"}:
            raise ConfigError(f"配置文件损坏: {cfg_path}: recording.level 必须是 metadata 或 sanitized")
        cfg.recording_level = level
    # V3 配置
    if "browser" in recording:
        browser = str(recording["browser"])
        if browser not in {"disabled", "observed"}:
            raise ConfigError(f"配置文件损坏: {cfg_path}: recording.browser 必须是 disabled 或 observed")
        cfg.recording_browser = browser
    if "inventory" in recording:
        inventory = str(recording["inventory"])
        if inventory not in {"enabled", "disabled"}:
            raise ConfigError(f"配置文件损坏: {cfg_path}: recording.inventory 必须是 enabled 或 disabled")
        cfg.recording_inventory = inventory
    # V3.3 配置
    if "prompt" in recording:
        prompt = str(recording["prompt"])
        if prompt not in {"disabled", "digest", "raw_local"}:
            raise ConfigError(
                f"配置文件损坏: {cfg_path}: recording.prompt 必须是 disabled、digest 或 raw_local"
            )
        cfg.recording_prompt = prompt
    if "prompt_retention_days" in recording:
        cfg.prompt_retention_days = int(recording["prompt_retention_days"])
        if cfg.prompt_retention_days < 0:
            raise ConfigError(f"配置文件损坏: {cfg_path}: recording.prompt_retention_days 不能为负数")

    sources = data.get("sources") or {}
    if not isinstance(sources, dict):
        raise ConfigError(f"配置文件损坏: {cfg_path}: [sources] 必须是表")
    if "archived_sessions" in sources:
        cfg.archived_sessions = _expand(str(sources["archived_sessions"]))
    if "fallback_sessions" in sources:
        cfg.fallback_sessions = _expand(str(sources["fallback_sessions"]))
    if "logs_db" in sources:
        cfg.logs_db = _expand(str(sources["logs_db"]))
    # V3 自定义路径
    if "skills" in sources:
        if not isinstance(sources["skills"], list):
            raise ConfigError(f"配置文件损坏: {cfg_path}: sources.skills 必须是列表")
        cfg.sources_skills = [_expand(str(p)) for p in sources["skills"]]
    if "plugins" in sources:
        if not isinstance(sources["plugins"], list):
            raise ConfigError(f"配置文件损坏: {cfg_path}: sources.plugins 必须是列表")
        cfg.sources_plugins = [_expand(str(p)) for p in sources["plugins"]]
    if "browser_events" in sources:
        if not isinstance(sources["browser_events"], list):
            raise ConfigError(f"配置文件损坏: {cfg_path}: sources.browser_events 必须是列表")
        cfg.sources_browser_events = [_expand(str(p)) for p in sources["browser_events"]]

    projects = data.get("projects") or {}
    if not isinstance(projects, dict):
        raise ConfigError(f"配置文件损坏: {cfg_path}: [projects] 必须是表")
    cfg.projects = {os.path.normpath(_expand(k)): str(v) for k, v in projects.items()}

    cfg.config_path = cfg_path
    return cfg
