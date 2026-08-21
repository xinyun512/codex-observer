"""项目归属链（MVP-SPEC §3.3）。

优先级：config.projects 手工映射（最长规范化路径前缀匹配）
→ turn_context.cwd 的 Git 根（向上找 .git）→ cwd → session_meta.cwd → unknown。

事件只保存 project_id（哈希）与展示名，绝不保存绝对项目路径。
"""

from __future__ import annotations

import hashlib
import os


def _canonical(path: str) -> str:
    # realpath 解析符号链接，保证同一 Git 根的不同写法归并到同一 project_id
    return os.path.realpath(os.path.expanduser(path))


def _git_root(path: str) -> str | None:
    """自 path 向上查找含 .git 的目录（.git 为文件或目录均可）。"""
    current = path
    while True:
        if os.path.exists(os.path.join(current, ".git")):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent


def project_id_for(root: str) -> str:
    return "project_" + hashlib.sha256(root.encode("utf-8")).hexdigest()[:16]


class ProjectResolver:
    """按归属链把 cwd 解析为 (project_id, project_name)；无法归属返回 (None, None)。"""

    def __init__(self, projects: dict[str, str] | None = None):
        # 最长前缀优先；键已在 config 加载时规范化，这里再兜底一次。
        entries = [(_canonical(k), v) for k, v in (projects or {}).items()]
        entries.sort(key=lambda e: len(e[0]), reverse=True)
        self._entries = entries
        self._cache: dict[str, tuple[str | None, str | None]] = {}

    def resolve(self, cwd: str | None) -> tuple[str | None, str | None]:
        if not cwd or not isinstance(cwd, str):
            return (None, None)
        cached = self._cache.get(cwd)
        if cached is not None:
            return cached
        result = self._resolve_uncached(_canonical(cwd))
        self._cache[cwd] = result
        return result

    def _resolve_uncached(self, path: str) -> tuple[str | None, str | None]:
        for prefix, name in self._entries:
            if path == prefix or path.startswith(prefix + os.sep):
                display = name or os.path.basename(prefix) or prefix
                return (project_id_for(prefix), display)
        root = _git_root(path) or path
        display = os.path.basename(root) or root
        return (project_id_for(root), display)
