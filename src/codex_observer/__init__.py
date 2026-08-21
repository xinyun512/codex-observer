"""codex-observer: 本地 Codex 会话观测工具（只读扫描，独立 SQLite 事件库）。"""

__version__ = "0.1.0"

# 解析/映射规则版本；映射规则变更必须递增（MVP-SPEC §4）。
# 0.3.0：turn_context 到达时修正跨增量边界上已落库事件的归属；旧库需 full 重建。
# 0.4.0：Phase 2 P2-A，新增 diagnostics/source_cursors 表与 logs 只读源；旧库需 full 重建。
PARSER_VERSION = "0.4.0"
