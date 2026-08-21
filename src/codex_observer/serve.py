"""本地 Web UI（Phase 4 预览版）：stdlib http.server 单页 + 浏览器端轮询。

隐私边界（与全项目承诺一致）：
- 仅绑定 127.0.0.1，不接受远程连接，无任何外发请求。
- API 输出只含白名单原子（枚举/整数/UUID 前缀/截断 call_id），正文永不输出。
- 内嵌 watch 引擎持续增量入库；store 由一把锁保护（ticker 与 HTTP 线程共享）。
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import PARSER_VERSION
from .queries import (
    analytics_failures,
    analytics_trends,
    capability_stats,
    diagnostics_quality,
    parser_compatibility,
    personal_analysis,
    search_metadata,
    task_graph,
    task_list,
    task_show,
    thread_show,
)
from .watch import WatchEngine

DEFAULT_PORT = 8787
_LEVELS = {"direct", "inferred", "unlinked"}
_TASK_STATUSES = {"running", "completed", "failed", "cancelled", "possible_stuck", "unknown"}
_TASK_SORTS = {"recent", "attention", "diagnostics", "duration"}


def _now_iso() -> str:
    dt = datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"

_PAGE = """<!doctype html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>codex-observer</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body { margin: 0; background: #0b0e14; color: #c9d1d9;
         font: 13px/1.55 -apple-system, "SF Pro", "PingFang SC", sans-serif; }
  .mono { font-family: ui-monospace, "SF Mono", Menlo, monospace; }

  header { position: sticky; top: 0; z-index: 10; display: flex; align-items: center;
           gap: 14px; padding: 12px 24px; background: rgba(11,14,20,.92);
           backdrop-filter: blur(8px); border-bottom: 1px solid #21262d; }
  header .logo { font-size: 15px; font-weight: 700; color: #f0f6fc; }
  header .meta { color: #8b949e; font-size: 12px; }
  header .right { margin-left: auto; display: flex; align-items: center; gap: 8px;
                  font-size: 12px; color: #8b949e; }
  .dot { width: 8px; height: 8px; border-radius: 50%; background: #3fb950;
         box-shadow: 0 0 6px #3fb95088; }
  .dot.off { background: #f85149; box-shadow: 0 0 6px #f8514988; }
  .live { color: #3fb950; font-weight: 600; }
  .status-bad { color: #f85149; font-weight: 600; }
  #status { min-width: 0; overflow-wrap: anywhere; }

  main { padding: 20px 24px 40px; max-width: 1280px; margin: 0 auto; min-width: 0; }

  .cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
           gap: 12px; }
  .card { background: #11151d; border: 1px solid #21262d; border-radius: 10px;
          padding: 14px 16px; transition: transform .15s, border-color .15s; }
  .card:hover { transform: translateY(-2px); border-color: #30363d; }
  .card .num { font-size: 26px; font-weight: 700; color: #f0f6fc; line-height: 1.2; }
  .card .lbl { font-size: 12px; color: #8b949e; margin-top: 2px; }
  .card.bad { border-color: #f8514955; }
  .card.bad .num { color: #f85149; }

  .panel { background: #11151d; border: 1px solid #21262d; border-radius: 10px;
           padding: 14px 16px; margin-top: 16px; min-width: 0; }
  .panel h2 { margin: 0 0 10px; font-size: 13px; color: #8b949e; font-weight: 600; }
  .task-list { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 10px; }
  .task { display: block; width: 100%; text-align: left; color: inherit; cursor: pointer;
          border: 1px solid #30363d; border-radius: 7px; background: #0d1117; padding: 12px; }
  .task:hover, .task.open { border-color: #58a6ff; }
  .task-head { display: flex; justify-content: space-between; gap: 8px; align-items: center; }
  .task-project { font-weight: 650; color: #f0f6fc; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .task-status { flex: none; font-size: 12px; padding: 1px 7px; border-radius: 8px; background: #1c212b; color: #8b949e; }
  .task-status.failed, .task-status.possible_stuck { color: #f85149; }
  .task-status.running { color: #d29922; } .task-status.completed { color: #3fb950; }
  .task-action { margin: 9px 0 5px; color: #c9d1d9; overflow-wrap: anywhere; }
  .task-meta { color: #8b949e; font-size: 12px; overflow-wrap: anywhere; }
  .task-detail { grid-column: 1 / -1; border-top: 1px solid #30363d; padding-top: 12px; }
  .activity { display: grid; grid-template-columns: 82px 86px 1fr auto; gap: 8px; padding: 6px 0;
              border-bottom: 1px solid #21262d; align-items: baseline; }
  .activity:last-child { border-bottom: 0; }

  .stack { display: flex; height: 10px; border-radius: 5px; overflow: hidden;
           background: #21262d; }
  .stack i { display: block; height: 100%; }
  .stack .lv-direct { background: #3fb950; }
  .stack .lv-inferred { background: #d29922; }
  .stack .lv-unlinked { background: #484f58; }
  .legend { display: flex; gap: 14px; margin-top: 8px; font-size: 12px; color: #8b949e;
            flex-wrap: wrap; }
  .legend b { font-weight: 600; }
  .legend .lv-direct { color: #3fb950; } .legend .lv-inferred { color: #d29922; }
  .legend .lv-unlinked { color: #6e7681; }
  .kinds { margin-left: auto; display: flex; gap: 8px; flex-wrap: wrap; }
  .pill { padding: 1px 9px; border-radius: 10px; background: #1c212b; font-size: 12px;
          color: #8b949e; }
  .pill b { color: #c9d1d9; }

  .grid { display: grid; grid-template-columns: 7fr 5fr; gap: 16px; margin-top: 16px; min-width: 0; }
  @media (max-width: 960px) { .grid { grid-template-columns: 1fr; } }

  .chips { display: flex; gap: 6px; margin-bottom: 6px; align-items: center; flex-wrap: wrap; }
  #lvChips, #rgChips { display: inline-flex; gap: 6px; }
  .chip { padding: 3px 12px; border-radius: 14px; border: 1px solid #30363d;
          background: transparent; color: #8b949e; font-size: 12px; cursor: pointer; }
  .chip.on { background: #1f6feb33; border-color: #1f6feb; color: #58a6ff; }
  .sep { width: 1px; height: 16px; background: #30363d; margin: 0 4px; }
  select#kindSel { background: #1c212b; color: #c9d1d9; border: 1px solid #30363d;
                   border-radius: 14px; padding: 3px 10px; font-size: 12px; }
  .hint { color: #6e7681; font-size: 12px; margin-bottom: 10px; }

  .table-wrap { width: 100%; min-width: 0; overflow-x: auto; }
  table { border-collapse: collapse; width: 100%; }
  th, td { text-align: left; padding: 6px 10px; border-bottom: 1px solid #1c212b;
           white-space: nowrap; font-size: 12.5px; }
  th { color: #6e7681; font-weight: 600; background: #11151d; }
  tr:last-child td { border-bottom: none; }
  tbody tr:hover td { background: #161b25; }
  .kind-bad { color: #f85149; font-weight: 600; }
  .kind-warn { color: #d29922; }
  td.lv-direct { color: #3fb950; } td.lv-inferred { color: #d29922; }
  td.lv-unlinked { color: #6e7681; }
  tr.dim td { opacity: .55; }
  @keyframes flash { from { background: #1f6feb44; } to { background: transparent; } }
  tr.fresh td { animation: flash 1.6s ease-out; }
  .empty { color: #6e7681; text-align: center; padding: 18px 0; }
  .pager { display: flex; align-items: center; justify-content: flex-end; gap: 8px;
           margin-top: 10px; color: #8b949e; font-size: 12px; }
  .pager button { padding: 3px 10px; border: 1px solid #30363d; border-radius: 6px;
                  background: #1c212b; color: #c9d1d9; cursor: pointer; }
  .pager button:disabled { opacity: .45; cursor: default; }
  .detail { margin-top: 10px; padding: 10px 12px; border: 1px solid #30363d;
            border-radius: 6px; background: #0d1119; color: #c9d1d9; }
  .detail[hidden] { display: none; }
  .detail-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 6px 14px; }
  .detail-item b { color: #8b949e; font-weight: 500; margin-right: 5px; }

  .thread { cursor: pointer; }
  .thread .tid { color: #58a6ff; }
  .thread.open .tid { text-decoration: underline; }
  .tmeta { color: #8b949e; font-size: 12px; }
  .tl-row td { background: #0d1119; padding: 10px 14px; }
  .tl { border-left: 2px solid #30363d; margin: 2px 0 2px 6px; padding-left: 12px; }
  .tl .ev { display: flex; gap: 10px; padding: 2.5px 0; font-size: 12.5px; }
  .tl .t { color: #6e7681; width: 64px; flex: none; }
  .tl .et { width: 150px; flex: none; color: #8b949e; }
  .tl .st-failed { color: #f85149; } .tl .st-ok { color: #3fb950; }
  .tl .st-cancelled, .tl .st-dangling { color: #d29922; }
  .tl .detail { color: #c9d1d9; }

  footer { padding: 18px 24px; color: #484f58; font-size: 12px; text-align: center; }
  @media (max-width: 600px) {
    header { padding: 10px 12px; gap: 8px; flex-wrap: wrap; }
    header .meta { flex: 1 1 100%; order: 3; }
    header .right { margin-left: auto; }
    main { padding: 12px 12px 28px; }
    .card { padding: 11px 12px; }
    .card .num { font-size: 22px; }
    th, td { padding: 6px 8px; }
    #diags th:nth-child(5), #diags td:nth-child(5),
    #diags th:nth-child(6), #diags td:nth-child(6) { display: none; }
    .detail-grid { grid-template-columns: 1fr 1fr; }
    .tl .ev { flex-wrap: wrap; gap: 4px 8px; }
    .tl .et { width: 110px; }
    .tl .detail { min-width: 0; overflow-wrap: anywhere; }
  }
</style>
</head>
<body>
<header>
  <span class="logo">codex-observer</span>
  <span class="meta">本地观测台 · 仅 127.0.0.1 · 正文永不离开数据库</span>
  <span class="right">
    <span id="dot" class="dot off"></span>
    <span id="status" class="mono">连接中…</span>
  </span>
</header>
<main>
  <div class="cards" id="cards"></div>

  <div class="panel">
    <h2>诊断构成</h2>
    <div class="stack" id="stack"></div>
    <div class="legend" id="legend"></div>
  </div>

  <div class="panel">
    <h2>最近任务 <span class="tmeta">按需要关注优先，点击查看执行活动</span></h2>
    <div class="task-list" id="tasks"></div>
  </div>

  <div class="panel">
    <h2>能力使用 <span class="tmeta">仅统计已有直接事件证据</span></h2>
    <div class="table-wrap"><table><thead><tr><th>类型</th><th>能力</th><th>调用</th><th>成功</th><th>失败</th><th>平均耗时</th></tr></thead><tbody id="capabilities"></tbody></table></div>
  </div>

  <div class="grid">
    <div class="panel">
      <h2>诊断流 <span class="tmeta" id="diag-count"></span></h2>
      <div class="chips"><span id="lvChips"></span><span class="sep"></span><span id="rgChips"></span><select id="kindSel"><option value="">全部 kind</option></select></div>
      <div class="hint">unlinked（未关联）= 源日志缺少 call_id/turn_id 关联键，规则不伪造归属；call_id 与锚点仅 direct/inferred 行有值。</div>
      <div class="table-wrap"><table>
        <thead><tr><th>时间</th><th>kind</th><th>level</th><th>retry</th><th>call_id</th><th>锚点</th></tr></thead>
        <tbody id="diags"></tbody>
      </table></div>
      <div class="pager" id="diagPager" hidden>
        <button id="diagPrev" type="button">上一页</button>
        <span id="diagPage"></span>
        <button id="diagNext" type="button">下一页</button>
      </div>
      <div class="detail" id="diagDetail" hidden>
        <div class="detail-grid" id="diagDetailGrid"></div>
      </div>
    </div>
    <div class="panel">
      <h2>采集说明</h2>
      <div class="hint">任务与活动只来自已确认的本地事件。Skill、Plugin 和 Browser 细节没有直接证据时不会被补造；技术标识和原始引用仅在详情 API 中保留。</div>
    </div>
  </div>
</main>
<footer>codex-observer · V2 预览 · 数据每 5s 自动刷新</footer>
<script>
const $ = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[&<>"]/g, c =>
  ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const pad = n => String(n).padStart(2, '0');
function fmtTs(iso) {  // UTC ISO -> 浏览器本地时区：今天 HH:MM:SS，跨天 MM-DD HH:MM
  if (!iso) return '--:--:--';
  const d = new Date(iso);
  if (isNaN(d)) return '--:--:--';
  const t = pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds());
  return d.toDateString() === new Date().toDateString()
    ? t : pad(d.getMonth() + 1) + '-' + pad(d.getDate()) + ' ' + t.slice(0, 5);
}
const hhmmss = fmtTs;
function sinceIso() {  // 时间范围筛选：浏览器本地日界 -> UTC ISO（ISO 字符串可直接比较）
  if (range === 'all') return '';
  const d = new Date(); d.setHours(0, 0, 0, 0);
  if (range === '3d') d.setDate(d.getDate() - 2);
  return d.toISOString();
}
const RED_KINDS = new Set(['failure_observed', 'router_error', 'timeout_observed']);
const LV_NAME = {direct: '直接证据', inferred: '间接推断', unlinked: '未关联'};
const TASK_NAME = {running: '运行中', completed: '已完成', failed: '失败结束',
  cancelled: '已取消', possible_stuck: '可能卡住', unknown: '状态未知'};

let filter = 'all';
let range = 'all';
let kindFilter = '';
let diagOffset = 0;
const diagLimit = 50;
let lastDiagRows = [];
const seen = new Set();
const tlCache = new Map();
const openT = new Set();
let lastTasks = [];
let openTask = '';
const taskCache = new Map();

function fmtDuration(ms) {
  if (ms == null) return '—';
  if (ms < 60000) return Math.round(ms / 1000) + ' 秒';
  if (ms < 3600000) return Math.round(ms / 60000) + ' 分钟';
  return (ms / 3600000).toFixed(1) + ' 小时';
}
function renderTaskDetail(task) {
  if (!task) return '<div class="tmeta">加载任务详情…</div>';
  const acts = task.activities.map(a => `<div class="activity">` +
    `<span class="mono tmeta">${fmtTs(a.started_at)}</span>` +
    `<span class="mono">${esc(a.activity_type)}</span>` +
    `<span>${esc(a.label)}${a.evidence_level !== 'direct' ? ' · ' + esc(a.evidence_level) : ''}</span>` +
    `<span class="mono ${a.status === 'failed' ? 'st-failed' : ''}">${esc(a.status || 'unknown')}</span></div>`
  ).join('') || '<span class="tmeta">暂无可确认的工具、MCP 或诊断活动</span>';
  return `<div class="task-detail"><div class="task-meta">${task.turns.length} 回合 · ` +
    `诊断 ${task.diagnostics_summary.total} · thread <span class="mono">${esc(task.thread_id)}</span></div>` + acts + `</div>`;
}
function renderTasks(rows) {
  $('tasks').innerHTML = rows.map(t => {
    const diagCount = Object.values(t.diagnostics).reduce((n, x) => n + x, 0);
    const open = openTask === t.thread_id;
    return `<button class="task${open ? ' open' : ''}" type="button" data-task="${esc(t.thread_id)}">` +
      `<span class="task-head"><span class="task-project">${esc(t.project_name)}</span>` +
      `<span class="task-status ${esc(t.status)}">${TASK_NAME[t.status] || t.status}</span></span>` +
      `<span class="task-action">${esc(t.recent_action)}</span>` +
      `<span class="task-meta">${fmtDuration(t.duration_ms)} · 工具 ${t.tool_calls} · MCP ${t.mcp_calls}` +
      ` · 诊断 ${diagCount}${t.tool_dangling ? ' · 未完成 ' + t.tool_dangling : ''} · ${fmtTs(t.last_seen)}</span></button>` +
      (open ? renderTaskDetail(taskCache.get(t.thread_id)) : '');
  }).join('') || '<div class="empty">暂无可展示任务</div>';
}
async function toggleTask(tid) {
  openTask = openTask === tid ? '' : tid;
  renderTasks(lastTasks);
  if (openTask && !taskCache.has(tid)) {
    try { taskCache.set(tid, await fetch('/api/task/' + tid).then(r => r.json())); }
    catch { taskCache.set(tid, {activities: [], turns: [], diagnostics_summary: {total: 0}, thread_id: tid}); }
    renderTasks(lastTasks);
  }
}
function renderCapabilities(rows) {
  $('capabilities').innerHTML = rows.slice(0, 12).map(r =>
    `<tr><td>${esc(r.activity_type)}</td><td>${esc(r.activity_name || '未知')}</td>` +
    `<td class="mono">${r.total}</td><td class="mono st-ok">${r.success}</td>` +
    `<td class="mono ${r.failed ? 'st-failed' : ''}">${r.failed}</td>` +
    `<td class="mono">${r.avg_duration_ms == null ? '—' : r.avg_duration_ms + 'ms'}</td></tr>`
  ).join('') || '<tr><td colspan="6" class="empty">暂无能力调用</td></tr>';
}

function diagRow(r, isFresh) {
  const kc = RED_KINDS.has(r.diagnostic_kind) ? 'kind-bad'
           : (r.diagnostic_kind === 'retry_observed' ? 'kind-warn' : '');
  const anchor = r.turn_id ? 'turn ' + r.turn_id.slice(0, 8)
               : (r.thread_id ? 'thread ' + r.thread_id.slice(0, 8) : '');
  const dim = r.evidence_level === 'unlinked' ? ' dim' : '';
  return `<tr class="diag-row ${isFresh ? 'fresh' : ''}${dim}" tabindex="0" data-id="${esc(r.id)}">` +
    `<td class="mono">${hhmmss(r.timestamp)}</td>` +
    `<td class="${kc}">${esc(r.diagnostic_kind)}</td>` +
    `<td class="lv-${esc(r.evidence_level)}">${esc(r.evidence_level)}</td>` +
    `<td class="mono">${r.retry_index != null ? '#' + r.retry_index : '<span class="tmeta">—</span>'}</td>` +
    `<td class="mono">${r.call_id ? esc(r.call_id.slice(0, 12)) : '<span class="tmeta">—</span>'}</td>` +
    `<td class="mono tmeta">${anchor || '—'}</td></tr>`;
}

function renderDiags(rows, total, hasMore) {
  lastDiagRows = rows;
  const label = filter === 'all' ? '' : `（${LV_NAME[filter]}）`;
  $('diag-count').textContent = `${total} 条${label}`;
  $('diags').innerHTML = rows.map(r => diagRow(r, !seen.has(r.id))).join('') ||
    '<tr><td colspan="6" class="empty">该筛选条件下暂无诊断</td></tr>';
  rows.forEach(r => seen.add(r.id));
  const pager = $('diagPager');
  pager.hidden = total <= diagLimit && diagOffset === 0;
  $('diagPage').textContent = `${Math.floor(diagOffset / diagLimit) + 1} / ${Math.max(1, Math.ceil(total / diagLimit))}`;
  $('diagPrev').disabled = diagOffset === 0;
  $('diagNext').disabled = !hasMore;
}

function renderDiagDetail(r) {
  if (!r) { $('diagDetail').hidden = true; return; }
  const values = [
    ['类型', r.diagnostic_kind], ['证据', LV_NAME[r.evidence_level] || r.evidence_level],
    ['状态', r.status], ['代码', r.diagnostic_code || '—'],
    ['重试', r.retry_index == null ? '—' : '#' + r.retry_index],
    ['候选数', r.candidate_count], ['thread', r.thread_id || '—'],
    ['turn', r.turn_id || '—'], ['call_id', r.call_id || '—'],
    ['原始引用', r.raw_ref ? `${r.raw_ref.source}:${r.raw_ref.table}:${r.raw_ref.row_id}` : '—'],
  ];
  $('diagDetailGrid').innerHTML = values.map(([k, v]) =>
    `<span class="detail-item"><b>${esc(k)}</b><span class="mono">${esc(v)}</span></span>`).join('');
  $('diagDetail').hidden = false;
}

function renderThreads(rows) {
  $('threads').innerHTML = rows.map(t => {
    const open = openT.has(t.thread_id);
    let html = `<tr class="thread${open ? ' open' : ''}" data-tid="${t.thread_id}">` +
      `<td class="mono tid">${t.thread_id.slice(0, 8)}…</td>` +
      `<td class="mono">${t.events}</td>` +
      `<td class="mono">${t.diags || '—'}</td>` +
      `<td class="mono tmeta">${hhmmss(t.last_ts)}</td></tr>`;
    if (open) {
      const tl = tlCache.get(t.thread_id);
      html += `<tr class="tl-row"><td colspan="4">` +
        (tl ? renderTimeline(tl) : '<span class="tmeta">加载中…</span>') + `</td></tr>`;
    }
    return html;
  }).join('') || '<tr><td colspan="4" class="empty">暂无线程</td></tr>';
}

function renderTimeline(tl) {
  const rows = tl.timeline.map(r => {
    let detail = '';
    if (r.event_type.startsWith('tool_call'))
      detail = `${esc(r.tool_name || '?')} <span class="tmeta">${esc(r.tool_kind || '')}</span>`;
    else if (r.event_type === 'mcp_call_finished')
      detail = `${esc(r.mcp_server || '')}/${esc(r.mcp_tool || '')}` +
               (r.error_class ? ` <span class="st-failed">${esc(r.error_class)}</span>` : '');
    const dur = r.duration_ms != null ? ` <span class="tmeta">${r.duration_ms}ms</span>` : '';
    return `<div class="ev"><span class="t mono">${hhmmss(r.timestamp)}</span>` +
      `<span class="et mono">${esc(r.event_type)}</span>` +
      `<span class="st-${esc(r.status)}">${esc(r.status)}</span>` +
      `<span class="detail">${detail}${dur}</span></div>`;
  }).join('');
  return `<div class="tmeta" style="margin-bottom:6px">turns ${tl.turns.length} · ` +
    `工具完成 ${tl.tool_completed} · dangling ${tl.tool_dangling}</div>` +
    `<div class="tl">${rows || '<span class="tmeta">无事件</span>'}</div>`;
}

async function toggleThread(tid) {
  if (openT.has(tid)) { openT.delete(tid); }
  else {
    openT.add(tid);
    if (!tlCache.has(tid)) {
      renderThreads(lastThreads);
      try {
        const d = await fetch('/api/thread/' + tid).then(r => r.json());
        tlCache.set(tid, d);
      } catch { tlCache.set(tid, {timeline: [], turns: [], tool_completed: 0, tool_dangling: 0}); }
    }
  }
  renderThreads(lastThreads);
}

let lastThreads = [];
document.addEventListener('click', e => {
  const task = e.target.closest('[data-task]');
  if (task) { toggleTask(task.dataset.task); return; }
  const tr = e.target.closest('tr.thread');
  if (tr) toggleThread(tr.dataset.tid);
  const chip = e.target.closest('.chip');
  if (chip) {
    if (chip.dataset.lv !== undefined) filter = chip.dataset.lv;
    if (chip.dataset.rg !== undefined) range = chip.dataset.rg;
    diagOffset = 0;
    refresh();
  }
  const diag = e.target.closest('tr.diag-row');
  if (diag) renderDiagDetail(lastDiagRows.find(r => r.id === diag.dataset.id));
  if (e.target.id === 'diagPrev' && diagOffset > 0) { diagOffset -= diagLimit; refresh(); }
  if (e.target.id === 'diagNext') { diagOffset += diagLimit; refresh(); }
});
document.addEventListener('change', e => {
  if (e.target.id === 'kindSel') { kindFilter = e.target.value; diagOffset = 0; refresh(); }
});
document.addEventListener('keydown', e => {
  if ((e.key === 'Enter' || e.key === ' ') && e.target.closest('tr.diag-row')) {
    e.preventDefault();
    const row = e.target.closest('tr.diag-row');
    renderDiagDetail(lastDiagRows.find(r => r.id === row.dataset.id));
  }
});

function renderChips(levels) {
  $('lvChips').innerHTML = ['all', 'direct', 'inferred', 'unlinked'].map(lv =>
    `<button class="chip${lv === filter ? ' on' : ''}" data-lv="${lv}">` +
    (lv === 'all' ? '全部' : `${LV_NAME[lv]} ${levels[lv] || 0}`) + `</button>`).join('');
  $('rgChips').innerHTML = [['all', '全部时间'], ['today', '今天'], ['3d', '近3天']].map(([rg, label]) =>
    `<button class="chip${rg === range ? ' on' : ''}" data-rg="${rg}">${label}</button>`).join('');
}

async function refresh() {
  try {
    const [s, d, t, c] = await Promise.all([
      fetch('/api/summary').then(r => r.json()),
      fetch('/api/diagnostics?limit=' + diagLimit + '&offset=' + diagOffset +
        '&since=' + encodeURIComponent(sinceIso()) + '&kind=' + encodeURIComponent(kindFilter) +
        '&level=' + encodeURIComponent(filter === 'all' ? '' : filter)).then(r => r.json()),
      fetch('/api/tasks?limit=8&sort=attention').then(r => r.json()),
      fetch('/api/capabilities').then(r => r.json()),
    ]);
    $('dot').className = 'dot';
    const health = s.watch || {};
    const healthLabel = health.last_tick_ok === false ? '采集异常' :
      (health.last_tick_ok == null ? '采集初始化' : '采集正常');
    const healthClass = health.last_tick_ok === false ? 'status-bad' :
      (health.last_tick_ok == null ? 'tmeta' : 'live');
    $('status').innerHTML = `<span class="${healthClass}">${healthLabel}</span>` +
      ` · 扫描 ${fmtTs(s.last_scan)} · 刷新 ${fmtTs(health.last_tick_at)}` +
      ` · ${s.watch_ticks} ticks/${s.watch_scans} scans · v${s.parser_version}`;
    $('cards').innerHTML = [
      ['事件总数', s.events_total, false],
      ['失败事件', s.events_failed, s.events_failed > 0],
      ['诊断总数', s.diagnostics_total, false],
      ['任务数量', t.total, false],
    ].map(([l, n, bad]) =>
      `<div class="card${bad ? ' bad' : ''}"><div class="num">${n}</div><div class="lbl">${l}</div></div>`
    ).join('');
    const lv = s.diag_levels, total = Math.max(1, s.diagnostics_total);
    $('stack').innerHTML = ['direct', 'inferred', 'unlinked'].map(k =>
      `<i class="lv-${k}" style="width:${(lv[k] || 0) / total * 100}%"></i>`).join('');
    $('legend').innerHTML = ['direct', 'inferred', 'unlinked'].map(k =>
      `<span class="lv-${k}">● ${LV_NAME[k]} <b>${lv[k] || 0}</b></span>`).join('') +
      `<span class="kinds">` + Object.entries(s.diag_kinds).slice(0, 5).map(([k, v]) =>
        `<span class="pill">${esc(k)} <b>${v}</b></span>`).join('') + `</span>`;
    renderChips(lv);
    const ks = $('kindSel');
    if (ks.options.length <= 1)
      Object.keys(s.diag_kinds).forEach(k => ks.add(new Option(k, k)));
    renderDiags(d.rows, d.total, d.has_more);
    lastTasks = t.rows;
    renderTasks(lastTasks);
    renderCapabilities(c.rows || []);
  } catch (err) {
    $('dot').className = 'dot off';
    $('status').textContent = '连接断开，重试中…';
  }
}
refresh();
setInterval(refresh, 5000);
</script>
</body>
</html>
"""


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr, handler, *, store, engine, lock, cfg=None):
        super().__init__(addr, handler)
        self.store = store
        self.engine = engine
        self.lock = lock
        self.cfg = cfg


class _Handler(BaseHTTPRequestHandler):
    server_version = "codex-observer"

    def log_message(self, *args):  # 安静：访问日志不刷终端
        pass

    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj) -> None:
        self._send(200, json.dumps(obj, ensure_ascii=False).encode(), "application/json")

    def do_GET(self) -> None:
        url = urlparse(self.path)
        qs = parse_qs(url.query)
        if url.path == "/":
            self._send(200, _PAGE.encode(), "text/html; charset=utf-8")
            return
        srv = self.server
        if url.path == "/api/summary":
            with srv.lock:
                levels = srv.store.diagnostic_counts_by_level()
                kinds = dict(sorted(
                    srv.store.diagnostic_counts_by_kind().items(),
                    key=lambda kv: kv[1], reverse=True,
                ))
                threads = srv.store.query("SELECT COUNT(DISTINCT thread_id) AS n FROM events")[0]["n"]
                payload = {
                    "events_total": srv.store.count("events"),
                    "events_failed": srv.store.query(
                        "SELECT COUNT(*) AS n FROM events WHERE status='failed'"
                    )[0]["n"],
                    "diagnostics_total": srv.store.count("diagnostics"),
                    "diag_levels": levels,
                    "diag_kinds": kinds,
                    "threads": threads,
                    "last_scan": srv.store.last_scan(),
                    "parser_version": PARSER_VERSION,
                    "recording_level": getattr(srv.cfg, "recording_level", "metadata"),
                    "watch_ticks": srv.engine.ticks,
                    "watch_scans": srv.engine.scans,
                    "watch": {
                        "last_tick_at": srv.engine.last_tick_at,
                        "last_tick_ok": srv.engine.last_tick_ok,
                        "last_warning": srv.engine.last_warning,
                    },
                }
            self._json(payload)
            return
        if url.path == "/api/diagnostics":
            try:
                limit = min(max(int(qs.get("limit", ["50"])[0] or 50), 1), 200)
                offset = max(int(qs.get("offset", ["0"])[0] or 0), 0)
            except ValueError:
                self._send(400, b"invalid pagination", "text/plain")
                return
            cond, params = [], []
            since = qs.get("since", [""])[0]
            if since:  # ISO 字符串字典序即时间序（iso_z）
                cond.append("timestamp >= ?")
                params.append(since)
            kind = qs.get("kind", [""])[0]
            if kind:
                cond.append("diagnostic_kind = ?")
                params.append(kind)
            level = qs.get("level", [""])[0]
            if level:
                if level not in _LEVELS:
                    self._send(400, b"invalid evidence level", "text/plain")
                    return
                cond.append("evidence_level = ?")
                params.append(level)
            sql = "SELECT * FROM diagnostics"
            if cond:
                sql += " WHERE " + " AND ".join(cond)
            with srv.lock:
                total = srv.store.query(
                    "SELECT COUNT(*) AS n FROM diagnostics" +
                    ((" WHERE " + " AND ".join(cond)) if cond else ""),
                    tuple(params),
                )[0]["n"]
                rows = srv.store.query(
                    sql + " ORDER BY timestamp DESC, id LIMIT ? OFFSET ?",
                    tuple(params + [limit, offset]),
                )
            # 延迟 import 避免循环（cli 的 cmd_serve 才加载本模块）
            from .cli import _diag_row_to_json

            self._json({
                "rows": [_diag_row_to_json(dict(r)) for r in rows],
                "total": total,
                "offset": offset,
                "limit": limit,
                "has_more": offset + len(rows) < total,
            })
            return
        if url.path == "/api/threads":
            limit = min(int(qs.get("limit", ["10"])[0] or 10), 50)
            with srv.lock:
                rows = srv.store.query(
                    "SELECT thread_id, COUNT(*) AS events, MAX(timestamp) AS last_ts"
                    " FROM events WHERE thread_id IS NOT NULL"
                    " GROUP BY thread_id ORDER BY last_ts DESC LIMIT ?",
                    (limit,),
                )
                tids = [r["thread_id"] for r in rows]
                diag_map = {}
                if tids:
                    marks = ",".join("?" for _ in tids)
                    diag_map = {
                        r["thread_id"]: r["n"]
                        for r in srv.store.query(
                            f"SELECT thread_id, COUNT(*) AS n FROM diagnostics"
                            f" WHERE thread_id IN ({marks}) GROUP BY thread_id",
                            tuple(tids),
                        )
                    }
            self._json({
                "rows": [
                    {
                        "thread_id": r["thread_id"],
                        "events": r["events"],
                        "diags": diag_map.get(r["thread_id"], 0),
                        "last_ts": r["last_ts"],
                    }
                    for r in rows
                ]
            })
            return
        if url.path == "/api/tasks":
            try:
                limit = min(max(int(qs.get("limit", ["20"])[0] or 20), 1), 100)
                offset = max(int(qs.get("offset", ["0"])[0] or 0), 0)
            except ValueError:
                self._send(400, b"invalid pagination", "text/plain")
                return
            status = qs.get("status", [""])[0] or None
            if status and status not in _TASK_STATUSES:
                self._send(400, b"invalid task status", "text/plain")
                return
            sort = qs.get("sort", ["attention"])[0] or "attention"
            if sort not in _TASK_SORTS:
                self._send(400, b"invalid task sort", "text/plain")
                return
            with srv.lock:
                data = task_list(
                    srv.store, project_id=qs.get("project", [""])[0] or None,
                    status=status, since=qs.get("since", [""])[0] or None,
                    until=qs.get("until", [""])[0] or None,
                    sort=sort, limit=limit, offset=offset,
                )
            self._json(data)
            return
        if url.path.startswith("/api/task/"):
            # /api/task/<id>/graph 或 /api/task/<id>
            parts = url.path.rsplit("/", 2)
            if len(parts) == 3 and parts[-1] == "graph":
                tid = parts[-2]
                with srv.lock:
                    data = task_graph(srv.store, tid)
                if data is None:
                    self._send(404, b"not found", "text/plain")
                    return
                self._json({"meta": {"thread_id": tid}, "data": data})
                return
            tid = url.path.rsplit("/", 1)[-1]
            with srv.lock:
                data = task_show(srv.store, tid)
            if data is None:
                self._send(404, b"not found", "text/plain")
                return
            self._json(data)
            return
        if url.path == "/api/capabilities/inventory":
            try:
                limit = min(max(int(qs.get("limit", ["50"])[0] or 50), 1), 200)
                offset = max(int(qs.get("offset", ["0"])[0] or 0), 0)
            except ValueError:
                self._send(400, b"invalid pagination", "text/plain")
                return
            with srv.lock:
                rows = srv.store.capability_list(
                    capability_type=qs.get("type", [None])[0],
                    provider=qs.get("provider", [None])[0],
                    usage_status=qs.get("usage_status", [None])[0],
                    limit=limit,
                    offset=offset,
                )
                total = srv.store.capability_count(
                    capability_type=qs.get("type", [None])[0],
                    provider=qs.get("provider", [None])[0],
                    usage_status=qs.get("usage_status", [None])[0],
                )
            self._json({
                "meta": {"total": total, "limit": limit, "offset": offset},
                "data": [dict(r) for r in rows],
            })
            return
        if url.path == "/api/analytics/trends":
            group_by = qs.get("group_by", ["project"])[0]
            if group_by not in ("project", "capability", "status"):
                self._send(400, b"invalid group_by", "text/plain")
                return
            with srv.lock:
                data = analytics_trends(
                    srv.store,
                    since=qs.get("since", [None])[0],
                    until=qs.get("until", [None])[0],
                    group_by=group_by,
                )
            self._json({
                "meta": {
                    "since": qs.get("since", [None])[0],
                    "until": qs.get("until", [None])[0],
                    "group_by": group_by,
                },
                "data": data,
            })
            return
        if url.path == "/api/analytics/failures":
            with srv.lock:
                data = analytics_failures(
                    srv.store,
                    since=qs.get("since", [None])[0],
                    until=qs.get("until", [None])[0],
                )
            self._json({
                "meta": {
                    "since": qs.get("since", [None])[0],
                    "until": qs.get("until", [None])[0],
                    "total_failures": len(data),
                },
                "data": data,
            })
            return
        if url.path == "/api/diagnostics/quality":
            with srv.lock:
                data = diagnostics_quality(srv.store)
            self._json({"meta": {"generated_at": _now_iso()}, "data": data})
            return
        if url.path == "/api/parser/compatibility":
            with srv.lock:
                data = parser_compatibility(srv.store)
            self._json({
                "meta": {
                    "current_parser_version": PARSER_VERSION,
                    "checked_at": _now_iso(),
                },
                "data": data,
            })
            return
        if url.path == "/api/capabilities":
            with srv.lock:
                rows = capability_stats(
                    srv.store, since=qs.get("since", [""])[0] or None,
                    until=qs.get("until", [""])[0] or None,
                )
            self._json({"rows": rows})
            return
        if url.path == "/api/search":
            try:
                limit = min(max(int(qs.get("limit", ["50"])[0] or 50), 1), 100)
            except ValueError:
                self._send(400, b"invalid pagination", "text/plain")
                return
            query = qs.get("q", [""])[0]
            if len(query) > 120:
                self._send(400, b"query too long", "text/plain")
                return
            with srv.lock:
                data = search_metadata(srv.store, query, limit=limit)
            self._json(data)
            return
        if url.path == "/api/analysis":
            with srv.lock:
                data = personal_analysis(srv.store)
            self._json(data)
            return
        if url.path.startswith("/api/thread/"):
            tid = url.path.rsplit("/", 1)[-1]
            with srv.lock:
                data = thread_show(srv.store, tid)
            if data is None:
                self._send(404, b"not found", "text/plain")
                return
            # 白名单投影：事件类型/状态/工具名/耗时，正文与参数永不输出
            self._json({
                "thread_id": data["thread_id"],
                "turns": [{"turn_id": t["turn_id"], "status": t["status"]} for t in data["turns"]],
                "tool_completed": data["tool_completed"],
                "tool_dangling": data["tool_dangling"],
                "timeline": [
                    {
                        "timestamp": r["timestamp"],
                        "event_type": r["event_type"],
                        "status": r["status"],
                        "tool_name": r["tool_name"],
                        "tool_kind": r["tool_kind"],
                        "mcp_server": r["mcp_server"],
                        "mcp_tool": r["mcp_tool"],
                        "error_class": r["error_class"],
                        "duration_ms": r["duration_ms"],
                    }
                    for r in data["timeline"]
                ],
            })
            return
        self._send(404, b"not found", "text/plain")


def serve_forever(store, cfg, *, port: int = DEFAULT_PORT, interval: float = 2.0,
                  source: str = "all", source_dir=None) -> int:
    """前台 HTTP 服务 + 内嵌 watch ticker；Ctrl-C 干净退出返回 0。"""
    lock = threading.Lock()
    engine = WatchEngine(
        store, cfg, interval=interval, source=source,
        source_dir=source_dir, emit=lambda _line: None,  # Web 模式不滚动终端
    )
    httpd = _Server(("127.0.0.1", port), _Handler, store=store, engine=engine, lock=lock, cfg=cfg)
    stop = threading.Event()

    def _ticker() -> None:
        while not stop.is_set():
            try:
                with lock:
                    engine.tick()
            except Exception:  # ticker 永不拖垮 HTTP 服务，但必须让 UI 可见
                engine.last_tick_ok = False
                engine.last_warning = "采集轮询失败"
            stop.wait(engine.interval)

    t = threading.Thread(target=_ticker, name="watch-ticker", daemon=True)
    t.start()
    print(f"codex-observer serve  http://127.0.0.1:{port}  (Ctrl-C 退出)", flush=True)
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        t.join(timeout=2)
        httpd.server_close()
        print(
            f"serve 结束: {engine.ticks} ticks, {engine.scans} scans, "
            f"诊断 +{engine.diag_inserted}",
            flush=True,
        )
    return 0
