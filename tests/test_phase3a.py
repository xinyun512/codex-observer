"""P3-A 验收：watch 轮询引擎（PHASE-3-PLAN §2/§3/§4）。

覆盖冻结契约：stat 探测无变化不扫描、tail -f 水位线不回放历史、
新诊断精确滚动（内容/顺序/着色）、源替换积压抑制与水位线重置、
源失败 warn 去重与自愈、--events 失败事件开关、Ctrl-C 干净退出与总计、
interval 下限与版本闸、渲染隐私（正文永不滚动）。

运行：PYTHONPATH=src python3.11 -m unittest discover -s tests -t . -v
"""

from __future__ import annotations

import sys
import unittest
from types import SimpleNamespace
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from tests import fixtures as fx  # noqa: E402
from tests.test_acceptance import AcceptanceBase, db_count, run_cli  # noqa: E402
from tests.test_phase2b import BASE_TS, THREAD_A, TURN_A1, retry_body  # noqa: E402

from codex_observer.config import load_config  # noqa: E402
from codex_observer.store import EventStore  # noqa: E402
from codex_observer.watch import (  # noqa: E402
    WatchEngine,
    render_banner,
    render_diag_line,
    render_summary,
    render_tick,
)

SECRET = "SECRET_WATCH_SENTINEL"


def make_engine(env, **kw) -> WatchEngine:
    cfg = load_config(str(env.config))
    store = EventStore(cfg.database)
    kw.setdefault("source_dir", str(env.sessions))
    return WatchEngine(store, cfg, **kw)


def seed(env, logs_rows=None) -> None:
    """基础数据：一个完整回合 + 一条 retry 诊断。"""
    cwd = str(env.root)
    env.write_rollout(fx.rollout_name(THREAD_A), [
        fx.session_meta(0, cwd), fx.task_started(1, TURN_A1),
        fx.turn_context(1, TURN_A1, cwd), fx.task_complete(50, TURN_A1),
    ])
    fx.write_logs_db(env.logs_db, logs_rows if logs_rows is not None else [
        fx.log_row(1, BASE_TS, "codex_core::responses_retry", level="WARN",
                   body=retry_body(turn_id=TURN_A1, retries=1)),
    ])


class TestWatchBaseline(AcceptanceBase):
    def test_baseline_tick_scans_silently(self) -> None:
        """首个 tick 建立基线：扫描入库但不滚动任何行（不回放历史）。"""
        env = self.make_env()
        seed(env)
        engine = make_engine(env)
        r = engine.tick()
        self.assertTrue(r.scanned)
        self.assertTrue(r.baseline)
        self.assertEqual(r.new_diagnostics, [])
        self.assertEqual(render_tick(r, color=False), [])
        self.assertEqual(db_count(env.db, "diagnostics"), 1)  # 已入库，只是不滚动
        self.assertEqual(engine.diag_inserted, 0)  # 基线不计入会话统计

    def test_idle_tick_no_scan_no_output(self) -> None:
        """无变化 tick：不扫描、无输出、零成本空转。"""
        env = self.make_env()
        seed(env, logs_rows=[])
        engine = make_engine(env)
        engine.tick()
        r = engine.tick()
        self.assertFalse(r.scanned)
        self.assertEqual(render_tick(r, color=False), [])
        self.assertEqual(engine.scans, 1)  # 仅基线那次


class TestWatchScrolling(AcceptanceBase):
    def test_new_diagnostics_scrolled_in_order(self) -> None:
        env = self.make_env()
        seed(env)
        engine = make_engine(env)
        engine.tick()
        fx.append_logs_db(env.logs_db, [
            fx.log_row(2, BASE_TS + 10, "codex_core::responses_retry", level="WARN",
                       body=retry_body(turn_id=TURN_A1, thread_id=THREAD_A, retries=3)),
            fx.log_row(3, BASE_TS + 20, "codex_core::util", level="ERROR",
                       body=f"try_run_sampling_request{{turn_id={TURN_A1}}}: {SECRET}"),
        ])
        r = engine.tick()
        self.assertTrue(r.scanned)
        self.assertEqual(len(r.new_diagnostics), 2)
        lines = render_tick(r, color=False)
        self.assertEqual(len(lines), 2)
        self.assertRegex(lines[0], r"^\d{2}:\d{2}:\d{2}  ")
        self.assertIn("retry_observed", lines[0])
        self.assertIn("direct", lines[0])
        self.assertIn("retry#3", lines[0])
        self.assertIn(f"-> turn {TURN_A1[:8]}", lines[0])
        self.assertIn("failure_observed", lines[1])  # 顺序按 rowid（= 日志 id 序）
        # 隐私：正文哨兵绝不滚动
        self.assertNotIn(SECRET, "\n".join(lines))

    def test_rescan_idempotent_no_duplicate_scroll(self) -> None:
        """滚动后再次 tick 无输出；同一诊断绝不重复打印。"""
        env = self.make_env()
        seed(env)
        engine = make_engine(env)
        engine.tick()
        fx.append_logs_db(env.logs_db, [
            fx.log_row(2, BASE_TS + 1, "rmcp::service", level="INFO", body="<p>"),
        ])
        engine.tick()
        r = engine.tick()
        self.assertFalse(r.scanned)
        self.assertEqual(r.new_diagnostics, [])
        self.assertEqual(db_count(env.db, "diagnostics"), 2)


class TestWatchReplaceAndFailure(AcceptanceBase):
    def test_source_replace_suppresses_backlog(self) -> None:
        """inode 替换 → 一行通知 + 积压不回放 + 水位线重置后正常滚动。"""
        env = self.make_env()
        seed(env)
        engine = make_engine(env)
        engine.tick()
        fx.replace_logs_db(env.logs_db, [
            fx.log_row(1, BASE_TS, "codex_core::responses_retry", level="WARN",
                       body=retry_body(turn_id=TURN_A1, retries=1)),
            fx.log_row(2, BASE_TS + 1, "codex_core::responses_retry", level="WARN",
                       body=retry_body(turn_id=TURN_A1, retries=2)),
            fx.log_row(3, BASE_TS + 2, "codex_core::responses_retry", level="WARN",
                       body=retry_body(turn_id=TURN_A1, retries=3)),
        ])
        r = engine.tick()
        self.assertIn("logs", r.replaced)
        self.assertEqual(r.new_diagnostics, [])  # 积压（含新行）全部抑制
        self.assertEqual(r.suppressed, 3)
        lines = render_tick(r, color=False)
        self.assertEqual(len(lines), 1)
        self.assertIn("logs 源已替换", lines[0])
        self.assertIn("积压 3 条不回放", lines[0])
        # 水位线已重置：之后新增正常滚动
        fx.append_logs_db(env.logs_db, [
            fx.log_row(4, BASE_TS + 3, "codex_core::responses_retry", level="WARN",
                       body=retry_body(turn_id=TURN_A1, retries=4)),
        ])
        r2 = engine.tick()
        self.assertEqual(len(r2.new_diagnostics), 1)
        self.assertIn("retry#4", render_tick(r2, color=False)[0])

    def test_source_error_warns_once_and_recovers(self) -> None:
        """源读取失败：warn 不重复刷屏，自愈后一行恢复提示，积压行不丢。"""
        env = self.make_env()
        seed(env)
        engine = make_engine(env)
        engine.tick()
        fake_error = SimpleNamespace(
            error="无法只读打开: locked", replaced=False,
            diagnostics_inserted=0, diag_level_counts={},
        )
        with mock.patch("codex_observer.watch.scan_logs", return_value=fake_error):
            fx.append_logs_db(env.logs_db, [
                fx.log_row(2, BASE_TS + 1, "codex_core::responses_retry", level="WARN",
                           body=retry_body(turn_id=TURN_A1, retries=2)),
            ])
            r1 = engine.tick()
            self.assertIn("logs 源暂不可读", r1.warning)
            self.assertIn("下轮重试", r1.warning)
            fx.append_logs_db(env.logs_db, [
                fx.log_row(3, BASE_TS + 2, "codex_core::responses_retry", level="WARN",
                           body=retry_body(turn_id=TURN_A1, retries=3)),
            ])
            r2 = engine.tick()
            self.assertIsNone(r2.warning)  # 同状态去重
            self.assertFalse(r2.recovered)
        fx.append_logs_db(env.logs_db, [
            fx.log_row(4, BASE_TS + 3, "codex_core::responses_retry", level="WARN",
                       body=retry_body(turn_id=TURN_A1, retries=4)),
        ])
        r3 = engine.tick()
        self.assertIsNone(r3.warning)
        self.assertTrue(r3.recovered)
        lines = render_tick(r3, color=False)
        self.assertIn("[info] 数据源已恢复", lines[0])
        # 游标未在失败期推进：3 行积压全部补扫滚动
        self.assertEqual(len(r3.new_diagnostics), 3)

    def test_source_error_retries_when_fingerprint_is_unchanged(self) -> None:
        """源未变化也必须重试，不能被 stat 快路径永久抑制。"""
        env = self.make_env()
        seed(env)
        engine = make_engine(env)
        engine.tick()
        fx.append_logs_db(env.logs_db, [
            fx.log_row(2, BASE_TS + 1, "codex_core::other", level="INFO", body="<p>"),
        ])
        fake_error = SimpleNamespace(
            error="无法只读打开: locked", replaced=False,
            diagnostics_inserted=0, diag_level_counts={},
        )
        with mock.patch("codex_observer.watch.scan_logs", return_value=fake_error) as mocked:
            first = engine.tick()
            second = engine.tick()
        self.assertTrue(first.scanned)
        self.assertTrue(second.scanned)
        self.assertIsNotNone(first.warning)
        self.assertIsNone(second.warning)  # 相同错误不刷屏，但确实重试
        self.assertEqual(mocked.call_count, 2)


class TestWatchEventsAndLifecycle(AcceptanceBase):
    def _env_with_failure(self):
        env = self.make_env()
        env.write_rollout(fx.rollout_name(THREAD_A), fx.f2_records(str(env.root)))
        return env

    def test_events_flag_off_by_default(self) -> None:
        env = self._env_with_failure()
        engine = make_engine(env)  # include_events=False
        engine.tick()
        env.write_rollout(fx.rollout_name("ffffffff-0000-4000-8000-0000000000ff"),
                          fx.f2_records(str(env.root)))
        r = engine.tick()
        self.assertEqual(r.new_failed_events, [])

    def test_events_flag_scrolls_failed_events(self) -> None:
        env = self._env_with_failure()
        engine = make_engine(env, include_events=True)
        engine.tick()
        env.write_rollout(fx.rollout_name("ffffffff-0000-4000-8000-0000000000ff"),
                          fx.f2_records(str(env.root)))
        r = engine.tick()
        self.assertEqual(len(r.new_failed_events), 1)
        line = render_tick(r, color=False)[0]
        self.assertIn("event", line)
        self.assertIn("failed", line)
        self.assertIn("mcp_call_finished", line)
        self.assertIn("github/get_issue", line)

    def test_ctrl_c_clean_exit_and_summary(self) -> None:
        """KeyboardInterrupt（含注入 sleeper 抛出）干净返回；总计行可渲染。"""
        env = self.make_env()
        seed(env)
        sleeps = []
        emitted = []

        def fake_sleeper(sec: float) -> None:
            sleeps.append(sec)
            if len(sleeps) >= 3:
                raise KeyboardInterrupt

        engine = make_engine(env, sleeper=fake_sleeper, emit=emitted.append, interval=0.5)
        engine.run()
        self.assertEqual(sleeps, [0.5, 0.5, 0.5])
        self.assertEqual(engine.ticks, 3)
        summary = render_summary(engine)
        self.assertIn("3 ticks", summary)
        self.assertIn("scans", summary)
        self.assertIn("诊断 +0", summary)

    def test_events_in_summary_when_enabled(self) -> None:
        env = self._env_with_failure()
        engine = make_engine(env, include_events=True, sleeper=lambda s: None)
        engine.tick()
        self.assertIn("事件 +", render_summary(engine))


class TestWatchCliAndRender(AcceptanceBase):
    def test_cli_interval_floor(self) -> None:
        env = self.make_env()
        code, _, err = run_cli("watch", "--interval", "0.1", "--config", str(env.config))
        self.assertEqual(code, 1)
        self.assertIn("interval", err)

    def test_cli_version_gate(self) -> None:
        """库内旧版本 → watch 拒绝并提示 scan --full（watch 不支持 --full）。"""
        env = self.make_env()
        seed(env)
        code, _, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0)
        import sqlite3
        conn = sqlite3.connect(str(env.db))
        conn.execute("UPDATE events SET parser_version='0.3.0'")
        conn.commit()
        conn.close()
        code, _, err = run_cli("watch", "--config", str(env.config))
        self.assertEqual(code, 1)
        self.assertIn("scan --full", err)

    def test_render_color_and_banner(self) -> None:
        d = {
            "timestamp": "2026-08-19T09:30:00.000000Z",
            "diagnostic_kind": "failure_observed", "evidence_level": "unlinked",
            "retry_index": None, "call_id": None, "turn_id": None, "thread_id": None,
        }
        colored = render_diag_line(d, color=True)
        self.assertIn("\033[31m", colored)  # failure 类 kind 红
        self.assertIn("\033[2m", colored)   # unlinked 暗
        plain = render_diag_line(d, color=False)
        self.assertNotIn("\033", plain)
        d2 = dict(d, evidence_level="inferred", diagnostic_kind="retry_observed")
        self.assertIn("\033[33m", render_diag_line(d2, color=True))  # inferred 黄
        banner = render_banner("all", 2.0, want_logs=True)
        self.assertIn("rollout+logs", banner)
        self.assertIn("滞后", banner)
        self.assertNotIn("滞后", render_banner("rollout", 2.0, want_logs=False))


if __name__ == "__main__":
    unittest.main()
