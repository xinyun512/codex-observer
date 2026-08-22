"""P2-C 验收：thread trace 调用链、quality report、raw show、输出快照稳定性。

契约（PHASE-2-PLAN §4/§5/§6）：
- thread trace 仅由已存事件与诊断投影构成，同库重复运行输出逐字节稳定；
- quality report 覆盖源健康/游标延迟/parse error/dangling/未关联诊断/低置信度时间戳；
- raw show 只输出脱敏元数据，正文永不从库中复制；
- thread show 时间线中增加诊断摘要。

运行：PYTHONPATH=src python3.11 -m unittest discover -s tests -t . -v
"""

from __future__ import annotations

import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from tests import fixtures as fx  # noqa: E402
from tests.test_acceptance import AcceptanceBase, db_count, db_rows, run_cli  # noqa: E402
from tests.test_phase2b import (  # noqa: E402
    BASE_TS,
    THREAD_A,
    TURN_A1,
    TURN_A2,
    retry_body,
    router_body,
    CALL_A,
)


def _norm_json(out: str) -> str:
    """JSON 快照规范化：剔除生成时刻字段后比较（PHASE-2-PLAN §5 稳定性门槛）。"""
    payload = json.loads(out)
    payload["meta"].pop("generated_at", None)
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


class P2CBase(AcceptanceBase):
    def env_with_thread(self, records=None, logs_rows=None, cwd: str | None = None):
        env = self.make_env()
        cwd = cwd or str(env.root)
        if records is None:
            records = [
                fx.session_meta(0, cwd),
                fx.task_started(1, TURN_A1), fx.turn_context(1, TURN_A1, cwd),
                fx.function_call(2, CALL_A, "shell"), fx.function_call_output(2, CALL_A),
                fx.task_complete(3, TURN_A1),
            ]
        env.write_rollout(fx.rollout_name(THREAD_A), records)
        if logs_rows is not None:
            fx.write_logs_db(env.logs_db, logs_rows)
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        return env


class TestThreadTrace(P2CBase):
    def test_trace_merges_events_and_diagnostics(self) -> None:
        env = self.env_with_thread(logs_rows=[
            fx.log_row(1, BASE_TS, "codex_core::responses_retry", level="WARN",
                       body=retry_body(turn_id=TURN_A1, thread_id=THREAD_A, retries=2)),
        ])
        code, out, _ = run_cli("thread", "trace", THREAD_A, "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertIn("events: 5", out)  # turn_context 只做归属，不产生事件
        self.assertIn("diagnostics: 1 (direct=1)", out)
        self.assertIn("dangling: 0 tool calls, 0 turns", out)
        self.assertIn("非 Codex 内部完整 trace", out)
        self.assertIn("retry_observed", out)
        self.assertIn("retry#2", out)
        self.assertIn("-> turn", out)
        # 时间线序：诊断挂点在事件之后（BASE_TS=09:30 晚于回合 09:01-09:03）
        lines = [ln for ln in out.splitlines() if "2026-08-19" in ln]
        self.assertEqual(len(lines), 6)  # 5 事件 + 1 诊断
        self.assertIn("retry_observed", lines[-1])

    def test_trace_dangling_marks(self) -> None:
        env = self.env_with_thread(records=[  # 开口回合 + dangling tool
            fx.session_meta(0, str(self.root)),
            fx.task_started(1, TURN_A1), fx.turn_context(1, TURN_A1, str(self.root)),
            fx.function_call(2, CALL_A, "shell"),
        ])
        code, out, _ = run_cli("thread", "trace", THREAD_A, "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertIn("dangling: 1 tool calls, 1 turns", out)
        dangling_lines = [ln for ln in out.splitlines() if "dangling" in ln and "2026" in ln]
        self.assertEqual(len(dangling_lines), 2)  # turn_started + tool_call_started

    def test_trace_turn_filter(self) -> None:
        env = self.make_env()
        cwd = str(env.root)
        env.write_rollout(fx.rollout_name(THREAD_A), [
            fx.session_meta(0, cwd),
            fx.task_started(1, TURN_A1), fx.turn_context(1, TURN_A1, cwd),
            fx.task_complete(3, TURN_A1),
            fx.task_started(4, TURN_A2), fx.turn_context(4, TURN_A2, cwd),
            fx.task_complete(5, TURN_A2),
        ])
        fx.write_logs_db(env.logs_db, [
            fx.log_row(1, BASE_TS, "codex_core::responses_retry", level="WARN",
                       body=retry_body(turn_id=TURN_A2, retries=1)),
        ])
        run_cli("scan", "--config", str(env.config))
        code, out, _ = run_cli(
            "thread", "trace", THREAD_A, "--turn", TURN_A2, "--config", str(env.config)
        )
        self.assertEqual(code, 0, out)
        self.assertIn(f"turn: {TURN_A2}", out)
        self.assertIn("events: 2", out)  # 仅 turn_started/turn_finished（turn_context 不是事件）
        self.assertIn("diagnostics: 1", out)
        # 前缀定位 turn（须能区分 TURN_A1=...-2222- 与 TURN_A2=...-3333-）
        code, out, _ = run_cli(
            "thread", "trace", THREAD_A, "--turn", TURN_A2[:10], "--config", str(env.config)
        )
        self.assertEqual(code, 0, out)
        self.assertIn(f"turn: {TURN_A2}", out)

    def test_trace_turn_not_found(self) -> None:
        env = self.env_with_thread()
        code, _, err = run_cli(
            "thread", "trace", THREAD_A, "--turn", "ffffffff", "--config", str(env.config)
        )
        self.assertEqual(code, 1)
        self.assertIn("未找到回合", err)

    def test_trace_unknown_thread(self) -> None:
        env = self.env_with_thread()
        code, _, err = run_cli("thread", "trace", "ffffffff", "--config", str(env.config))
        self.assertEqual(code, 1)
        self.assertIn("未找到会话", err)

    def test_trace_json_meta_and_entries(self) -> None:
        env = self.env_with_thread(logs_rows=[
            fx.log_row(1, BASE_TS, "codex_core::responses_retry", level="WARN",
                       body=retry_body(turn_id=TURN_A1, retries=1)),
        ])
        code, out, _ = run_cli("thread", "trace", THREAD_A, "--json", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        payload = json.loads(out)
        meta = payload["meta"]
        self.assertEqual(meta["evidence_level_counts"], {"direct": 1})
        self.assertIn("source_versions", meta)
        self.assertIn("diagnostic_counts", meta)
        data = payload["data"]
        self.assertEqual(data["thread_id"], THREAD_A)
        self.assertIsNone(data["turn_id"])
        kinds = [(e["entry_type"], e["name"]) for e in data["entries"]]
        self.assertEqual(kinds.count(("event", "turn_started")), 1)
        self.assertIn(("diagnostic", "retry_observed"), kinds)
        for e in data["entries"]:
            self.assertEqual(
                set(e.keys()),
                {"timestamp", "entry_type", "id", "name", "status", "detail",
                 "duration_ms", "turn_id", "call_id", "raw_ref"},
            )
        # 诊断条目的 raw_ref 指向 logs 行
        diag = [e for e in data["entries"] if e["entry_type"] == "diagnostic"][0]
        self.assertEqual(diag["raw_ref"], "logs_2.sqlite:logs:1")
        self.assertEqual(diag["status"], "direct")


class TestQualityReport(P2CBase):
    def _seed(self):
        env = self.env_with_thread(logs_rows=[
            fx.log_row(1, BASE_TS, "codex_core::responses_retry", level="WARN",
                       body=retry_body(turn_id=TURN_A1, retries=1)),
            fx.log_row(2, BASE_TS + 1, "rmcp::service", level="INFO", body="<p>"),
        ])
        return env

    def test_quality_text(self) -> None:
        env = self._seed()
        code, out, _ = run_cli("quality", "report", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertIn("rollout: ok", out)
        self.assertIn("files=1 tracked=1", out)
        self.assertIn("logs: ok", out)
        self.assertIn("rows_read=2/2 lag=0", out)
        self.assertIn("parse errors: 0", out)
        self.assertIn("dangling: 0", out)
        self.assertIn("diagnostics: 2 (direct=1 unlinked=1) unlinked=50.0%", out)
        self.assertIn("low-confidence timestamps: events=0, diagnostics=0", out)

    def test_quality_json(self) -> None:
        env = self._seed()
        code, out, _ = run_cli("quality", "report", "--json", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        payload = json.loads(out)
        self.assertIn("evidence_level_counts", payload["meta"])
        data = payload["data"]
        self.assertEqual(data["sources"]["rollout"]["status"], "ok")
        self.assertEqual(data["sources"]["rollout"]["files_on_disk"], 1)
        logs = data["sources"]["logs"]
        self.assertEqual(logs["status"], "ok")
        self.assertEqual((logs["rows_read"], logs["rows_total"], logs["cursor_lag_rows"]), (2, 2, 0))
        self.assertTrue(logs["cursor_ts"])
        self.assertEqual(data["parse_errors"], {"total": 0, "by_kind": {}})
        self.assertEqual(data["dangling"]["total"], 0)
        self.assertEqual(data["diagnostics"]["unlinked_ratio"], 0.5)
        self.assertEqual(data["low_confidence_timestamps"], {"events": 0, "diagnostics": 0})

    def test_quality_cursor_lag(self) -> None:
        """扫描后向源库追加 3 行：游标延迟 = 3。"""
        env = self._seed()
        fx.append_logs_db(env.logs_db, [
            fx.log_row(3, BASE_TS + 2, "codex_core::util", level="ERROR",
                       body="<placeholder>"),
            fx.log_row(4, BASE_TS + 3, "codex_core::util", level="ERROR",
                       body="<placeholder>"),
            fx.log_row(5, BASE_TS + 4, "codex_core::util", level="ERROR",
                       body="<placeholder>"),
        ])
        code, out, _ = run_cli("quality", "report", "--json", "--config", str(env.config))
        self.assertEqual(code, 0)
        logs = json.loads(out)["data"]["sources"]["logs"]
        self.assertEqual((logs["rows_read"], logs["rows_total"], logs["cursor_lag_rows"]), (2, 5, 3))

    def test_quality_missing_sources(self) -> None:
        env = self._seed()
        env.logs_db.unlink()
        code, out, _ = run_cli("quality", "report", "--json", "--config", str(env.config))
        self.assertEqual(code, 0)  # 源缺失不致命，如实报告
        data = json.loads(out)["data"]
        self.assertEqual(data["sources"]["logs"]["status"], "missing")
        self.assertEqual(data["sources"]["rollout"]["status"], "ok")

    def test_quality_parse_errors_and_low_ts(self) -> None:
        env = self.make_env()
        cwd = str(env.root)
        env.write_rollout(fx.rollout_name(THREAD_A), [
            fx.session_meta(0, cwd),
            "{broken json line",
            # 无时区时间戳 → timestamp_confidence=low
            fx.rec("2026-08-19T09:01:01", "event_msg",
                   {"type": "task_started", "turn_id": TURN_A1}),
        ])
        run_cli("scan", "--config", str(env.config))
        code, out, _ = run_cli("quality", "report", "--json", "--config", str(env.config))
        self.assertEqual(code, 0)
        data = json.loads(out)["data"]
        self.assertEqual(data["parse_errors"]["total"], 1)
        self.assertEqual(data["low_confidence_timestamps"]["events"], 1)

    def test_quality_markdown(self) -> None:
        env = self._seed()
        code, out, _ = run_cli("quality", "report", "--markdown", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertIn("## Sources", out)
        self.assertIn("| metric | value |", out)


class TestRawShow(P2CBase):
    def _seed(self):
        return self.env_with_thread(logs_rows=[
            fx.log_row(1, BASE_TS, "codex_core::responses_retry", level="WARN",
                       body=retry_body(turn_id=TURN_A1, retries=2, tail="SECRET_RAW_SENTINEL")),
            fx.log_row(2, BASE_TS + 1, "rmcp::service", level="INFO", body="SECRET_MCP_SENTINEL"),
        ])

    def test_raw_show_logs_metadata_only(self) -> None:
        env = self._seed()
        code, out, _ = run_cli("raw", "show", "logs_2", "1", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertIn("row_id: 1", out)
        self.assertIn("level: WARN", out)
        self.assertIn("target: codex_core::responses_retry", out)
        self.assertIn("module: codex_core::mod", out)
        self.assertIn("location: mod.rs:1", out)
        self.assertIn("diagnostics on this row: 1", out)
        self.assertIn("retry_observed direct responses_retry", out)
        # 正文永不从库中复制：哨兵与正文字段名均不出现
        self.assertNotIn("SECRET_RAW_SENTINEL", out)
        self.assertNotIn("feedback_log_body", out)

    def test_raw_show_logs_redacts_absolute_source_paths(self) -> None:
        env = self.env_with_thread(logs_rows=[
            fx.log_row(
                1, BASE_TS, "codex_core::responses_retry", level="WARN",
                body=retry_body(turn_id=TURN_A1, retries=2),
                module_path="/private/SECRET_MODULE_PATH/codex_core.rs",
                file="C:\\private\\SECRET_FILE_PATH\\mod.rs",
            ),
        ])
        code, out, _ = run_cli("raw", "show", "logs_2", "1", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertIn("module: codex_core.rs", out)
        self.assertIn("location: mod.rs:1", out)
        self.assertNotIn("SECRET_MODULE_PATH", out)
        self.assertNotIn("SECRET_FILE_PATH", out)

    def test_raw_show_logs_alias_and_zero_diag(self) -> None:
        env = self._seed()
        code, out, _ = run_cli("raw", "show", "logs", "2", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertIn("row_id: 2", out)
        self.assertIn("diagnostics on this row: 1", out)  # mcp_lifecycle 也是该行诊断
        self.assertNotIn("SECRET_MCP_SENTINEL", out)

    def test_raw_show_logs_missing_row(self) -> None:
        env = self._seed()
        code, _, err = run_cli("raw", "show", "logs_2", "999", "--config", str(env.config))
        self.assertEqual(code, 1)
        self.assertIn("不存在", err)
        code, _, err = run_cli("raw", "show", "logs_2", "abc", "--config", str(env.config))
        self.assertEqual(code, 1)

    def test_raw_show_rollout(self) -> None:
        env = self._seed()
        name = fx.rollout_name(THREAD_A)
        code, out, _ = run_cli("raw", "show", "rollout", f"{name}:2", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertIn("source: rollout", out)
        self.assertIn(f"ref: {name}:2", out)
        self.assertIn("source file: present", out)
        self.assertIn("turn_started", out)
        self.assertIn(TURN_A1, out)

    def test_raw_show_rollout_errors(self) -> None:
        env = self._seed()
        name = fx.rollout_name(THREAD_A)
        code, _, err = run_cli("raw", "show", "rollout", f"{name}:999", "--config", str(env.config))
        self.assertEqual(code, 1)
        self.assertIn("未找到派生记录", err)
        code, _, err = run_cli("raw", "show", "rollout", "no-colon-ref", "--config", str(env.config))
        self.assertEqual(code, 1)
        self.assertIn("格式", err)


class TestThreadShowDiagSummary(P2CBase):
    def test_thread_show_includes_diag_summary(self) -> None:
        env = self.env_with_thread(logs_rows=[
            fx.log_row(1, BASE_TS, "codex_core::responses_retry", level="WARN",
                       body=retry_body(turn_id=TURN_A1, retries=1)),
            fx.log_row(2, BASE_TS + 1, "rmcp::service", level="INFO", body="<p>"),
        ])
        code, out, _ = run_cli("thread", "show", THREAD_A, "--config", str(env.config))
        self.assertEqual(code, 0, out)
        # 只有 direct 诊断挂到 thread；unlinked（mcp_lifecycle）无归属不进摘要
        self.assertIn("diagnostics: 1 (direct=1)", out)
        # JSON 同样带摘要
        code, out, _ = run_cli("thread", "show", THREAD_A, "--json", "--config", str(env.config))
        self.assertEqual(code, 0)
        summary = json.loads(out)["data"]["diagnostics"]
        self.assertEqual(summary, {"total": 1, "by_level": {"direct": 1}})

    def test_thread_show_zero_diag(self) -> None:
        env = self.env_with_thread()
        code, out, _ = run_cli("thread", "show", THREAD_A, "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertIn("diagnostics: 0", out)


class TestOutputSnapshot(P2CBase):
    """封版门槛 §6：同一数据库重复生成，输出稳定。"""

    def _seed(self):
        env = self.make_env()
        cwd = str(env.root)
        env.write_rollout(fx.rollout_name(THREAD_A), [
            fx.session_meta(0, cwd),
            fx.task_started(1, TURN_A1), fx.turn_context(1, TURN_A1, cwd),
            fx.function_call(2, CALL_A, "shell"),
            # dangling：无 output、无 complete
        ])
        fx.write_logs_db(env.logs_db, [
            fx.log_row(1, BASE_TS, "codex_core::responses_retry", level="WARN",
                       body=retry_body(turn_id=TURN_A1, retries=3)),
            fx.log_row(2, BASE_TS + 1, "codex_core::tools::router", level="ERROR",
                       body=router_body(call_id=CALL_A, turn_id=TURN_A1)),
            fx.log_row(3, BASE_TS + 2, "rmcp::service", level="INFO", body="<p>"),
        ])
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        return env

    def test_trace_snapshot_stable(self) -> None:
        env = self._seed()
        argv = ("thread", "trace", THREAD_A, "--config", str(env.config))
        code1, out1, _ = run_cli(*argv)
        code2, out2, _ = run_cli(*argv)
        self.assertEqual((code1, code2), (0, 0))
        self.assertEqual(out1, out2)  # 文本逐字节稳定
        argv_j = ("thread", "trace", THREAD_A, "--json", "--config", str(env.config))
        _, j1, _ = run_cli(*argv_j)
        _, j2, _ = run_cli(*argv_j)
        self.assertEqual(_norm_json(j1), _norm_json(j2))

    def test_quality_snapshot_stable(self) -> None:
        env = self._seed()
        argv = ("quality", "report", "--config", str(env.config))
        _, out1, _ = run_cli(*argv)
        _, out2, _ = run_cli(*argv)
        self.assertEqual(out1, out2)
        argv_j = ("quality", "report", "--json", "--config", str(env.config))
        _, j1, _ = run_cli(*argv_j)
        _, j2, _ = run_cli(*argv_j)
        self.assertEqual(_norm_json(j1), _norm_json(j2))

    def test_thread_show_and_diagnostics_snapshot_stable(self) -> None:
        env = self._seed()
        argv = ("thread", "show", THREAD_A, "--config", str(env.config))
        _, out1, _ = run_cli(*argv)
        _, out2, _ = run_cli(*argv)
        self.assertEqual(out1, out2)
        argv = ("diagnostics", "list", "--config", str(env.config))
        _, out1, _ = run_cli(*argv)
        _, out2, _ = run_cli(*argv)
        self.assertEqual(out1, out2)

    def test_snapshot_numbers_recomputable(self) -> None:
        """dangling/retry/quality 数字能由查询重新计算（封版门槛 §6）。"""
        env = self._seed()
        code, out, _ = run_cli("quality", "report", "--json", "--config", str(env.config))
        data = json.loads(out)["data"]
        dang_db = db_rows(
            env.db,
            "SELECT COUNT(*) c FROM events s WHERE s.event_type='tool_call_started'"
            " AND NOT EXISTS (SELECT 1 FROM events f WHERE f.event_type='tool_call_finished'"
            " AND f.pair_scope=s.pair_scope AND f.call_id=s.call_id)",
        )[0]["c"]
        self.assertEqual(data["dangling"]["tool_calls"], dang_db)
        retry_db = db_count(env.db, "diagnostics")
        self.assertEqual(data["diagnostics"]["total"], retry_db)


if __name__ == "__main__":
    unittest.main()
