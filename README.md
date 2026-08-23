# codex-observer

**Codex 会话的本地观测工具：把 rollout 日志变成可查询的事件链。**
**Local observability for Codex sessions — turn rollout logs into a queryable event chain.**

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python >= 3.11](https://img.shields.io/badge/python-%3E%3D3.11-blue.svg)](https://www.python.org/)
[![zero dependencies](https://img.shields.io/badge/dependencies-0-brightgreen.svg)]()

[English](#english) | [中文](#中文)

---

## 中文

`codex-observer` 从本机 Codex 日志构建可追溯事件链：

```text
项目 → 会话 → 回合 → 工具/MCP 调用 → 结果
```

它回答“**调用了什么、何时调用、是否失败、属于哪个项目、耗时多久**”，而不是只给你一个总次数。

### 特性

- **只读增量扫描** `~/.codex/archived_sessions/rollout-*.jsonl`；字节级游标，重复扫描幂等（dedupe_key 去重）
- **独立 SQLite 事件库**；`scan --full` 在同一事务内删除并重建，崩溃可回滚
- **项目归属**：按 Git 根归并同仓库会话，`project_id = sha256(git_root)[:16]`，稳定且不含路径
- **统计口径清晰**：工具完成率、MCP 成功率、耗时 P50/P95/avg/max、dangling（未配对调用）单列计数
- **重试/失败诊断**：只读接入 `logs_2.sqlite`，证据分 direct/inferred/unlinked 三级；`thread trace` 合并事件与诊断时间线，`quality report` 给出数据质量画像
- **输出友好**：终端表格、JSON（带 meta 包裹）、Markdown、CSV；任一事件可用 `raw_ref` 回溯到 `文件名:行号`
- **零第三方依赖**，Python ≥ 3.11，断网可完整运行
- **隐私优先**：默认不保存正文；显式启用 `recording.prompt = "raw_local"` 后，用户与 Codex 消息正文只写入本地隔离 `prompts.sqlite`，不进入主库、搜索、导出或网络

### 安装

```bash
git clone https://github.com/xinyun512/codex-observer.git
cd codex-observer
pip install -e .          # 安装 CLI；零依赖，仅需 Python ≥ 3.11
```

也可以不安装，直接以源码运行：下文所有 `codex-observer ...` 均可替换为
`PYTHONPATH=src python3 -m codex_observer ...`。

### 快速开始

```bash
codex-observer scan                  # 扫描并增量入库（只读，不触碰 ~/.codex）
codex-observer serve                 # 启动本地 Web 观测台（127.0.0.1:8787）
codex-observer status                # 库状态：事件数、parser 版本、数据源
codex-observer report --today        # 今日总览
codex-observer tool stats --today    # 工具调用统计（完成率/耗时）
codex-observer mcp stats --today     # MCP server/tool 统计（成功率/错误类别）
codex-observer thread show <id>      # 会话时间线（支持 id 前缀）
codex-observer events list --failed  # 只看失败事件
```

Windows 普通用户可双击仓库中的 `start.bat`，macOS 可双击 `start.command`；命令行参数会原样传递（例如 `start.bat --port 9000`）。`serve` 启动时先做一次增量扫描，再启动 watch；默认自动打开浏览器，测试或无桌面环境可使用 `--no-browser`。

报告示例：

```text
$ codex-observer report --today
codex-observer report
range: 2026-08-20T16:00:00.000Z .. 2026-08-21T16:00:00.000Z (tz=Asia/Shanghai)
last_scan: 2026-08-21T01:56:23.868Z  parser_version: 0.4.0

sessions: 3  threads: 3
turns: 12 started, 12 finished (1 cancelled, 0 dangling)
tool calls: 47 completed, 1 dangling (completion 97.9%)
mcp calls: 15 (success 93.3%, failed 1)
dangling total: 1

Top tools
tool         kind      completed  dangling  completion  p50    p95
-----------  --------  ---------  --------  ----------  -----  -----
exec_command function  30         1         96.8%       194ms  5.8s
apply_patch  custom    12         0         100.0%      98ms   371ms
```

### 命令一览

| 命令 | 说明 |
|---|---|
| `scan [--full]` | 增量扫描；`--full` 原子重建 |
| `watch [--interval SEC]` | 轮询增量扫描并滚动新诊断（tail -f 语义，Ctrl-C 退出） |
| `status` | 数据库、版本、数据源状态 |
| `analysis [--json]` | 个人任务、能力和失败链分析 |
| `report --today \| --since ISO [--until ISO]` | 窗口总览（`--json` / `--markdown`） |
| `project list` / `project show P` | 项目维度（P 支持 id 前缀或展示名） |
| `thread show THREAD_ID` | 会话时间线与 raw_ref 回溯 |
| `thread trace THREAD_ID [--turn T]` | 事件+诊断合并时间线（dangling/诊断挂点标注） |
| `diagnostics list` / `diagnostics show ID` | 诊断投影（按 kind/证据等级过滤） |
| `quality report` | 数据质量画像（源健康/游标延迟/未关联比例） |
| `raw show SOURCE REF` | 脱敏元数据回溯（正文永不输出） |
| `tool stats` / `mcp stats` | 工具 / MCP 统计（可按窗口、项目过滤） |
| `serve [--port PORT]` | 本地任务工作台（任务、能力、诊断和执行活动） |
| `events list [--type T] [--failed]` | 事件明细 |
| `export --format json\|csv\|markdown` | 导出事件 |
| `data list` / `data delete` / `data purge --yes` | observer 库的数据管理（不触碰 Codex 原始日志） |

退出码：`0` 成功；`1` 致命错误（配置损坏、库不可写）；`2` 完成但有警告（源缺失、parse_error>0）。

### 配置

默认读取平台用户配置目录（Linux: `~/.config`，macOS: `~/Library/Application Support`，Windows: `%APPDATA%`），数据库位于对应用户数据目录（Linux: `~/.local/share`，macOS/Windows: `Application Support`/`%LOCALAPPDATA%`）。可用 `--config` 覆盖，见 [examples/config.toml](examples/config.toml)。TOML 路径建议使用 `/`，Windows 反斜杠路径也会被兼容规范化：

```toml
timezone = "Asia/Shanghai"
database = "~/.local/share/codex-observer/observer.sqlite"

[sources]
archived_sessions = "~/.codex/archived_sessions"
# logs_db = "~/.codex/logs_2.sqlite"   # Phase 2 诊断源（只读接入）

[recording]
level = "metadata"  # metadata（默认）或 sanitized

[projects]
# 手工映射优先于 Git 根探测：路径前缀 → 展示名
# "/absolute/path/to/project" = "my-project"
```

### 隐私

这是本工具的核心设计约束，详见 [docs/PRIVACY.md](docs/PRIVACY.md)：

- 只读 Codex 日志；绝不写 `~/.codex` 的任何文件
- 默认模式不保存内容黑名单字段（`arguments`/`input`/`output`/`content`/`message` 等）；`raw_local` 例外只将用户与 Codex 消息写入隔离本地库
- 不保存绝对项目路径（包括增量游标快照）；MCP 失败只记录 `Err` 的类型签名（如 `Err:timeout`）
- 无网络请求，无遥测；`data purge --yes` 可彻底清空 observer 数据

### 开发

```bash
PYTHONPATH=src python3.11 -m unittest discover -s tests -t . -v
```

测试以代码合成脱敏 fixture（F1-F9 rollout + 合成 logs 库），当前共 197 项回归测试，覆盖增量幂等、只读适配器、诊断关联、watch、V3 能力清单、Browser 观测、Prompt digest/raw_local、任务图、趋势分析和隐私断言。

```text
src/codex_observer/
├── sources/rollout.py   # JSONL 增量适配器与规范化映射
├── sources/logs.py      # logs_2.sqlite 只读适配器（三元组游标）
├── diagnostics.py       # 诊断规则引擎（证据等级与关联）
├── store.py             # SQLite 事件库、游标、原子事务
├── attribution.py       # 项目归属链（手工映射 → Git 根 → unknown）
├── queries.py           # 派生查询（统计、dangling、时间线、trace、quality）
├── render.py / cli.py   # 输出渲染与命令行
└── model.py / config.py # 事件模型与配置
```

### 文档

- [MVP 规格（实现契约）](docs/MVP-SPEC.md) · [数据源验证报告](docs/DATA-SOURCES.md) · [事件模型](docs/EVENT-MODEL.md)
- [产品需求](docs/PRD.md) · [系统架构](docs/ARCHITECTURE.md) · [CLI 设计](docs/CLI.md)
- [隐私与安全](docs/PRIVACY.md) · [开发路线](docs/ROADMAP.md) · [Phase 2 计划](docs/PHASE-2-PLAN.md) · [MVP 验收清单](docs/ACCEPTANCE.md)
- [事件 JSON Schema](schemas/event.schema.json)

### 状态与非目标

Phase 1（JSONL MVP）已完成并封版。Phase 2 已封版：P2-A——`logs_2.sqlite` 只读适配器（`mode=ro&immutable=1`）、三元组增量游标、`scan --source`、诊断表与 raw_ref sqlite 分支（解析版本 0.4.0）；P2-B 已落地——重试/失败/超时/router 诊断规则与 `diagnostics list/show`，证据分 direct/inferred/unlinked 三级，关联失败不阻塞扫描、unlinked 不伪造归属；P2-C——`thread trace`（事件+诊断合并时间线，标注 dangling 与诊断挂点）、`quality report`（源健康/游标延迟/未关联比例）、`raw show`（仅输出无路径的脱敏元数据，正文永不输出）；P2-D 验收——真实库（588MB/84,734 行）双源全量 5.4s、增量 0.05s 幂等、源库零写入（详见 [DATA-SOURCES §9](docs/DATA-SOURCES.md)）。Phase 3 已封版——`watch` 轮询模式（stat 探测先行、新诊断终端滚动、源替换积压抑制、源暂不可读时即使指纹未变化也会重试、Ctrl-C 干净退出；真实源 10 分钟 soak：空转 tick 约 2ms、内存无增长、源库零写入，详见 [Phase 3 计划](docs/PHASE-3-PLAN.md) 与 [DATA-SOURCES §10](docs/DATA-SOURCES.md)）；Phase 4 Web UI 已提供预览版：仅绑定 `127.0.0.1`，浏览器轮询，诊断等级服务端过滤与分页，线程时间线和脱敏诊断详情，窄屏布局已覆盖；完整封版验收仍需真实浏览器回归。

MVP 不做：自动点击“继续”、重试 Codex 会话、修改 Codex 数据库、云端上传、团队权限与计费。

---

## English

`codex-observer` builds a traceable event chain from your local Codex logs:

```text
project → session → turn → tool/MCP call → result
```

It answers **what was called, when, whether it failed, which project it belongs to, and how long it took** — not just raw counts.

### Features

- **Read-only incremental scan** of `~/.codex/archived_sessions/rollout-*.jsonl`; byte-offset cursors, idempotent rescans (dedupe keys)
- **Standalone SQLite event store**; `scan --full` deletes and rebuilds in a single transaction (crash-safe)
- **Project attribution**: sessions merged by Git root; `project_id = sha256(git_root)[:16]` — stable, path-free
- **Clear metrics**: tool completion rate, MCP success rate, P50/P95/avg/max durations, dangling (unpaired) calls counted separately
- **Retry/failure diagnostics**: read-only intake of `logs_2.sqlite` with evidence graded direct/inferred/unlinked; `thread trace` merges events and diagnostics into one timeline; `quality report` profiles data quality
- **Friendly output**: terminal tables, JSON (meta-wrapped), Markdown, CSV; every event traceable via `raw_ref` (`file:line`)
- **Zero third-party dependencies**, Python ≥ 3.11, fully offline
- **Privacy-first**:正文 is disabled by default; opt-in `raw_local` stores only user/Codex message bodies in a private local sidecar, never in the main database, search, export, or network

### Install

```bash
git clone https://github.com/xinyun512/codex-observer.git
cd codex-observer
pip install -e .          # installs the CLI; Python ≥ 3.11, zero deps
```

Or run from source: replace `codex-observer ...` with `PYTHONPATH=src python3 -m codex_observer ...`.

### Quick start

```bash
codex-observer scan                  # incremental scan (read-only; never touches ~/.codex)
codex-observer status                # store status: events, parser version, sources
codex-observer report --today        # today's overview
codex-observer tool stats --today    # tool stats (completion / latency)
codex-observer mcp stats --today     # MCP server/tool stats (success rate / error classes)
codex-observer thread show <id>      # session timeline (id prefix supported)
codex-observer thread trace <id>     # merged event+diagnostic timeline
codex-observer diagnostics list      # diagnostic projections (filter by kind/level)
codex-observer quality report        # data-quality profile (source health / cursor lag)
codex-observer events list --failed  # failures only
```

Exit codes: `0` ok · `1` fatal (broken config, unwritable store) · `2` completed with warnings (missing source, parse errors).

### Configuration

Defaults to `~/.config/codex-observer/config.toml` (override with `--config`). See [examples/config.toml](examples/config.toml): timezone, database path, source directories, and manual project name mappings.

### Privacy

Core design constraint — see [docs/PRIVACY.md](docs/PRIVACY.md) (Chinese):

- Read-only on Codex logs; never writes to `~/.codex`
- Content-blacklisted fields (`arguments`/`input`/`output`/`content`/`message`/…) are never stored
- No absolute project paths anywhere (including incremental cursor snapshots); MCP failures record only the `Err` type signature (e.g. `Err:timeout`)
- No network, no telemetry; `data purge --yes` wipes the observer store completely

### Development

```bash
PYTHONPATH=src python3.11 -m unittest discover -s tests -t . -v
```

197 regression tests use code-generated, sanitized fixtures (F1-F9 rollouts plus a synthetic logs DB), covering incremental idempotency, read-only adapters, diagnostic correlation, watch polling, V3 capability inventory, Browser observation, Prompt digest/raw_local isolation, task graphs, trend analysis, and privacy assertions.

When the default `8787` port is occupied, `serve` automatically selects the next available loopback port and prints the actual URL. Use `--port N` to request a specific starting port.

### Status & non-goals

Phase 1 (JSONL MVP) is complete. Phase 2 is complete: P2-A — a read-only `logs_2.sqlite` adapter (`mode=ro&immutable=1`), a stable triple cursor, `scan --source`, the diagnostics table, and the sqlite `raw_ref` branch (parser version 0.4.0). P2-B has landed — retry/failure/timeout/router diagnostic rules with `diagnostics list/show`, evidence graded direct/inferred/unlinked, failed correlation never blocks scanning, and unlinked rows never fake attribution. P2-C — `thread trace` (merged event+diagnostic timeline with dangling marks and diagnostic anchors), `quality report` (source health / cursor lag / unlinked ratio), and `raw show` (path-free redacted metadata only; body text is never printed). P2-D acceptance is complete — on the real 588MB / 84,734-row store, a two-source full scan takes 5.4s, incremental rescan 0.05s and idempotent, with zero writes to the source (see [DATA-SOURCES §9](docs/DATA-SOURCES.md)). Phase 3 is complete — a `watch` polling mode (stat-first probing, live terminal scrolling of new diagnostics, retry after unchanged-source failures, backlog suppression on source replacement, clean Ctrl-C exit; 10-minute soak on the real store: ~2ms idle ticks, flat memory, zero writes to the source; see the [Phase 3 plan](docs/PHASE-3-PLAN.md) and [DATA-SOURCES §10](docs/DATA-SOURCES.md)). Phase 4 local Web UI is available as a preview with server-side diagnostic filtering/pagination, thread timelines, redacted diagnostic details, and narrow-screen layout; final browser acceptance remains.

Non-goals: auto-clicking "continue", retrying Codex sessions, modifying Codex databases, cloud upload, team permissions, billing.

## License

[MIT](LICENSE) © codex-observer contributors
