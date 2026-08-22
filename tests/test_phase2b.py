"""P2-B 验收：诊断规则引擎（PHASE-2-PLAN §2 证据等级与关联算法）。

覆盖：retry 三种证据等级（direct 显式 turn_id / inferred thread+唯一窗口 /
unlinked 无 ID、零候选、多候选）、router_error call_id 关联、util failure、
mcp_lifecycle 线索、timeout 类型签名、幂等、隐私（正文哨兵含路径不落库）、
diagnostics list/show CLI 与 JSON meta 标注。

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

THREAD_A = "aaaaaaaa-1111-4000-8000-00000000000a"
TURN_A1 = "aaaaaaaa-2222-4000-8000-00000000000a"
TURN_A2 = "aaaaaaaa-3333-4000-8000-00000000000a"
TURN_GONE = "bbbbbbbb-9999-4000-8000-00000000000b"  # 不在 events 中的 turn
CALL_A = "call_router_test_aaaa"
BASE_TS = int(datetime(2026, 8, 19, 9, 30, 0, tzinfo=timezone.utc).timestamp())  # 回合窗口内
LATE_TS = int(datetime(2026, 8, 19, 12, 0, 0, tzinfo=timezone.utc).timestamp())  # 回合窗口外

_id_seq = [0]


def _next_id() -> int:
    _id_seq[0] += 1
    return _id_seq[0]


def retry_body(*, turn_id: str | None = None, thread_id: str | None = None,
               retries: int | None = None, tail: str = "stream disconnected before completion") -> str:
    """锚定实测模板：span 上下文 + 尾部显式字段。"""
    span = f"session_loop{{thread_id={thread_id}}}:submission_dispatch" if thread_id else "run_turn"
    fields = []
    if turn_id:
        fields.append(f"turn_id={turn_id}")
    if retries is not None:
        fields.append(f"retries={retries}")
    fields.append("max_retries=8")
    return f"{span}:run_turn: {' '.join(fields)} sampling_error={tail}: <placeholder>"


def router_body(*, call_id: str | None = None, turn_id: str | None = None) -> str:
    fields = f"turn_id={turn_id} " if turn_id else ""
    call = f'call_id="{call_id}"' if call_id else ""
    return (
        f"session_loop:handle_tool_call: tool_name=shell {fields}{call} aborted=false}}"
        ":router: error=failed to parse function arguments: missing field `target`"
    )


def util_body(turn_id: str | None) -> str:
    tid = f"turn_id={turn_id}" if turn_id else ""
    return (
        "session{cwd=/Users/someone/SECRET_CWD_SENTINEL/path}:"
        f"try_run_sampling_request{{{tid} model=<model>}}: OutputTextDelta without active item"
    )


def make_rollout(env, records) -> None:
    env.write_rollout(fx.rollout_name(THREAD_A), records)


def one_turn(cwd: str, turn_id: str = TURN_A1, complete: bool = True) -> list:
    recs = [fx.session_meta(0, cwd), fx.task_started(1, turn_id), fx.turn_context(1, turn_id, cwd)]
    if complete:
        recs.append(fx.task_complete(50, turn_id))
    return recs


def scan(env):
    return run_cli("scan", "--config", str(env.config))


def diags(db: Path, where: str = "", params: tuple = ()):
    sql = "SELECT * FROM diagnostics" + (f" WHERE {where}" if where else "")
    return db_rows(db, sql, params)


class P2BBase(AcceptanceBase):
    def env_with_turn(self, records=None, cwd: str | None = None):
        env = self.make_env()
        cwd = cwd or str(env.root)
        make_rollout(env, records if records is not None else one_turn(cwd))
        return env


class TestRetryEvidenceLevels(P2BBase):
    def test_retry_direct_by_explicit_turn_id(self) -> None:
        env = self.env_with_turn()
        fx.write_logs_db(env.logs_db, [
            fx.log_row(_next_id(), BASE_TS, "codex_core::responses_retry", level="WARN",
                       body=retry_body(turn_id=TURN_A1, thread_id=THREAD_A, retries=2)),
        ])
        code, out, _ = scan(env)
        self.assertEqual(code, 0, out)
        self.assertIn("direct=1", out)
        rows = diags(env.db, "diagnostic_kind='retry_observed'")
        self.assertEqual(len(rows), 1)
        d = rows[0]
        self.assertEqual(d["evidence_level"], "direct")
        self.assertEqual(d["turn_id"], TURN_A1)
        self.assertEqual(d["thread_id"], THREAD_A)
        self.assertEqual(d["retry_index"], 2)
        self.assertEqual(d["candidate_count"], 1)
        self.assertEqual(d["diagnostic_code"], "responses_retry")
        self.assertIsNone(d["related_event_id"])  # turn 级关联不伪造事件关联
        self.assertIsNone(d["retry_of"])

    def test_retry_inferred_by_thread_window(self) -> None:
        """无显式 turn_id；thread.id + 唯一开口回合 → inferred。"""
        env = self.make_env()
        cwd = str(env.root)
        make_rollout(env, [
            fx.session_meta(0, cwd), fx.task_started(1, TURN_A1),
            fx.turn_context(1, TURN_A1, cwd),
        ])
        fx.write_logs_db(env.logs_db, [
            fx.log_row(_next_id(), BASE_TS, "codex_core::responses_retry", level="WARN",
                       body=retry_body(thread_id=THREAD_A)),  # 只有 thread.id，无 turn_id 尾字段
        ])
        code, out, _ = scan(env)
        self.assertEqual(code, 0, out)
        self.assertIn("inferred=1", out)
        d = diags(env.db)[0]
        self.assertEqual(d["evidence_level"], "inferred")
        self.assertEqual(d["thread_id"], THREAD_A)
        self.assertEqual(d["turn_id"], TURN_A1)  # 唯一候选回合
        self.assertEqual(d["candidate_count"], 1)
        self.assertIsNone(d["related_event_id"])  # inferred 不设事件关联

    def test_retry_unlinked_no_ids(self) -> None:
        env = self.env_with_turn()
        fx.write_logs_db(env.logs_db, [
            fx.log_row(_next_id(), BASE_TS, "codex_core::responses_retry", level="WARN",
                       body=retry_body()),  # 无任何 ID
        ])
        code, _, _ = scan(env)
        self.assertEqual(code, 0)
        d = diags(env.db)[0]
        self.assertEqual(d["evidence_level"], "unlinked")
        for col in ("thread_id", "turn_id", "call_id", "project_id", "project_name",
                    "related_event_id", "retry_of"):
            self.assertIsNone(d[col], f"unlinked 不得伪造 {col}")
        self.assertEqual(d["candidate_count"], 0)

    def test_retry_unlinked_zero_candidate(self) -> None:
        """thread 命中但 ts 在所有回合窗口外 → 0 候选 unlinked。"""
        env = self.env_with_turn()  # 回合 09:01..09:50
        fx.write_logs_db(env.logs_db, [
            fx.log_row(_next_id(), LATE_TS, "codex_core::responses_retry", level="WARN",
                       body=retry_body(thread_id=THREAD_A)),
        ])
        code, _, _ = scan(env)
        self.assertEqual(code, 0)
        d = diags(env.db)[0]
        self.assertEqual(d["evidence_level"], "unlinked")
        self.assertEqual(d["candidate_count"], 0)

    def test_retry_unlinked_multi_candidate(self) -> None:
        """两个开口回合同时容纳 ts → 多候选 unlinked，不强行归因。"""
        env = self.make_env()
        cwd = str(env.root)
        make_rollout(env, [
            fx.session_meta(0, cwd),
            fx.task_started(1, TURN_A1), fx.turn_context(1, TURN_A1, cwd),
            fx.task_started(2, TURN_A2), fx.turn_context(2, TURN_A2, cwd),
            # 两个回合都不 complete → 都开口
        ])
        fx.write_logs_db(env.logs_db, [
            fx.log_row(_next_id(), BASE_TS, "codex_core::responses_retry", level="WARN",
                       body=retry_body(thread_id=THREAD_A)),
        ])
        code, _, _ = scan(env)
        self.assertEqual(code, 0)
        d = diags(env.db)[0]
        self.assertEqual(d["evidence_level"], "unlinked")
        self.assertEqual(d["candidate_count"], 2)
        self.assertIsNone(d["turn_id"])  # 多候选不得归因

    def test_retry_index_extracted(self) -> None:
        env = self.env_with_turn()
        fx.write_logs_db(env.logs_db, [
            fx.log_row(_next_id(), BASE_TS, "codex_core::responses_retry", level="WARN",
                       body=retry_body(turn_id=TURN_A1, retries=7)),
        ])
        scan(env)
        self.assertEqual(diags(env.db)[0]["retry_index"], 7)


class TestRouterAndFailure(P2BBase):
    def test_router_error_direct_by_call_id(self) -> None:
        env = self.make_env()
        cwd = str(env.root)
        make_rollout(env, one_turn(cwd)[:3] + [
            fx.function_call(2, CALL_A, "shell"),
            fx.function_call_output(3, CALL_A),
            fx.task_complete(50, TURN_A1),
        ])
        fx.write_logs_db(env.logs_db, [
            fx.log_row(_next_id(), BASE_TS, "codex_core::tools::router", level="ERROR",
                       body=router_body(call_id=CALL_A, turn_id=TURN_A1)),
        ])
        code, out, _ = scan(env)
        self.assertEqual(code, 0, out)
        d = diags(env.db, "diagnostic_kind='router_error'")[0]
        self.assertEqual(d["evidence_level"], "direct")
        self.assertEqual(d["call_id"], CALL_A)
        self.assertEqual(d["thread_id"], THREAD_A)
        self.assertEqual(d["turn_id"], TURN_A1)
        # related_event_id 指向 tool_call_started 事件
        ev = db_rows(env.db, "SELECT id FROM events WHERE call_id=? AND event_type='tool_call_started'", (CALL_A,))
        self.assertEqual(d["related_event_id"], ev[0]["id"])

    def test_router_error_unlinked_when_call_unknown(self) -> None:
        """真实数据形态：router 错误来自未归档会话，call_id 不命中 → unlinked。"""
        env = self.env_with_turn()
        fx.write_logs_db(env.logs_db, [
            fx.log_row(_next_id(), BASE_TS, "codex_core::tools::router", level="ERROR",
                       body=router_body(call_id="call_not_in_events", turn_id=TURN_GONE)),
        ])
        code, _, _ = scan(env)
        self.assertEqual(code, 0)
        d = diags(env.db, "diagnostic_kind='router_error'")[0]
        self.assertEqual(d["evidence_level"], "unlinked")
        self.assertIsNone(d["related_event_id"])
        self.assertIsNone(d["turn_id"])

    def test_core_util_failure_direct(self) -> None:
        env = self.env_with_turn()
        fx.write_logs_db(env.logs_db, [
            fx.log_row(_next_id(), BASE_TS, "codex_core::util", level="ERROR",
                       body=util_body(TURN_A1)),
        ])
        code, _, _ = scan(env)
        self.assertEqual(code, 0)
        d = diags(env.db, "diagnostic_kind='failure_observed'")[0]
        self.assertEqual(d["evidence_level"], "direct")
        self.assertEqual(d["turn_id"], TURN_A1)
        self.assertEqual(d["diagnostic_code"], "core_util_error")

    def test_mcp_lifecycle_always_unlinked(self) -> None:
        env = self.env_with_turn()
        fx.write_logs_db(env.logs_db, [
            fx.log_row(_next_id(), BASE_TS, "rmcp::service", level="INFO",
                       body="new{server_name=node_repl}:initialize: Service initialized"),
        ])
        code, _, _ = scan(env)
        self.assertEqual(code, 0)
        d = diags(env.db, "diagnostic_kind='mcp_lifecycle'")[0]
        self.assertEqual(d["evidence_level"], "unlinked")
        self.assertIsNone(d["thread_id"])

    def test_unknown_target_no_diagnostic(self) -> None:
        env = self.env_with_turn()
        fx.write_logs_db(env.logs_db, [
            fx.log_row(_next_id(), BASE_TS, "codex_http_client::transport", level="TRACE",
                       body=retry_body(turn_id=TURN_A1)),
            fx.log_row(_next_id(), BASE_TS, "codex_core::responses_retry", level="INFO",
                       body=retry_body(turn_id=TURN_A1)),  # 级别不匹配规则
        ])
        code, _, _ = scan(env)
        self.assertEqual(code, 0)
        self.assertEqual(db_count(env.db, "diagnostics"), 0)

    def test_timeout_type_signature(self) -> None:
        """PascalCase 类型签名 → timeout_observed；自然语言不触发。"""
        env = self.env_with_turn()
        fx.write_logs_db(env.logs_db, [
            fx.log_row(101, BASE_TS, "codex_core::responses_retry", level="WARN",
                       body=retry_body(turn_id=TURN_A1, tail="Err(Timeout)")),
            fx.log_row(102, BASE_TS + 1, "codex_core::responses_retry", level="WARN",
                       body=retry_body(turn_id=TURN_A1, tail="the request timed out slowly")),
        ])
        code, _, _ = scan(env)
        self.assertEqual(code, 0)
        kinds = {json.loads(r["raw_ref"])["row_id"]: r["diagnostic_kind"] for r in diags(env.db)}
        self.assertEqual(kinds[101], "timeout_observed")
        self.assertEqual(kinds[102], "retry_observed")  # "timed out" 自然语言不算类型签名


class TestIdempotencyAndPrivacy(P2BBase):
    def test_rescan_idempotent(self) -> None:
        env = self.env_with_turn()
        fx.write_logs_db(env.logs_db, [
            fx.log_row(1, BASE_TS, "codex_core::responses_retry", level="WARN",
                       body=retry_body(turn_id=TURN_A1, retries=1)),
            fx.log_row(2, BASE_TS + 1, "rmcp::service", level="INFO", body="<placeholder>"),
        ])
        scan(env)
        n1 = db_count(env.db, "diagnostics")
        self.assertEqual(n1, 2)
        code, out, _ = scan(env)
        self.assertEqual(code, 0)
        self.assertIn("diagnostics: 0 inserted", out)
        self.assertEqual(db_count(env.db, "diagnostics"), 2)

    def test_privacy_body_and_path_never_stored(self) -> None:
        env = self.env_with_turn()
        fx.write_logs_db(env.logs_db, [
            fx.log_row(1, BASE_TS, "codex_core::responses_retry", level="WARN",
                       body=retry_body(turn_id=TURN_A1, tail="SECRET_RETRY_REASON_XYZ")),
            fx.log_row(2, BASE_TS + 1, "codex_core::util", level="ERROR",
                       body=util_body(TURN_A1)),  # 含 SECRET_CWD_SENTINEL 路径
            fx.log_row(3, BASE_TS + 2, "codex_core::tools::router", level="ERROR",
                       body=router_body(call_id=CALL_A) + " SECRET_ROUTER_DETAIL"),
        ])
        scan(env)
        text = env.read_events_text()
        for sentinel in ("SECRET_RETRY_REASON_XYZ", "SECRET_CWD_SENTINEL",
                         "SECRET_ROUTER_DETAIL", "feedback_log_body"):
            self.assertNotIn(sentinel, text)

    def test_project_delete_removes_attributed_diagnostics(self) -> None:
        env = self.env_with_turn()
        fx.write_logs_db(env.logs_db, [
            fx.log_row(1, BASE_TS, "codex_core::responses_retry", level="WARN",
                       body=retry_body(turn_id=TURN_A1, retries=1)),
        ])
        code, out, _ = scan(env)
        self.assertEqual(code, 0, out)
        project_id = db_rows(
            env.db, "SELECT project_id FROM events WHERE turn_id=? LIMIT 1", (TURN_A1,)
        )[0]["project_id"]
        code, _, _ = run_cli("data", "delete", "--project", project_id, "--config", str(env.config))
        self.assertEqual(code, 0)
        self.assertEqual(db_count(env.db, "events"), 0)
        self.assertEqual(db_count(env.db, "diagnostics"), 0)


class TestDiagnosticsCli(P2BBase):
    def _seed(self):
        env = self.env_with_turn()
        fx.write_logs_db(env.logs_db, [
            fx.log_row(1, BASE_TS, "codex_core::responses_retry", level="WARN",
                       body=retry_body(turn_id=TURN_A1, retries=3)),
            fx.log_row(2, BASE_TS + 1, "codex_core::responses_retry", level="WARN",
                       body=retry_body()),
            fx.log_row(3, BASE_TS + 2, "rmcp::service", level="INFO", body="<p>"),
        ])
        scan(env)
        return env

    def test_diagnostics_list_and_filters(self) -> None:
        env = self._seed()
        code, out, _ = run_cli("diagnostics", "list", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertIn("retry_observed", out)
        self.assertIn("mcp_lifecycle", out)
        code, out, _ = run_cli("diagnostics", "list", "--level", "direct",
                               "--config", str(env.config))
        self.assertIn("retry_observed", out)
        self.assertNotIn("mcp_lifecycle", out)
        code, out, _ = run_cli("diagnostics", "list", "--kind", "mcp_lifecycle",
                               "--config", str(env.config))
        self.assertIn("mcp_lifecycle", out)
        self.assertNotIn("retry_observed", out)

    def test_diagnostics_list_json_meta(self) -> None:
        env = self._seed()
        code, out, _ = run_cli("diagnostics", "list", "--json", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        payload = json.loads(out)
        self.assertIn("meta", payload)
        self.assertEqual(payload["meta"]["evidence_level_counts"],
                         {"direct": 1, "unlinked": 2})
        self.assertEqual(payload["meta"]["diagnostic_counts"],
                         {"mcp_lifecycle": 1, "retry_observed": 2})
        self.assertIn("source_versions", payload["meta"])
        self.assertEqual(len(payload["data"]), 3)
        ref = payload["data"][0]["raw_ref"]
        self.assertEqual(ref["source"], "logs_2")
        self.assertEqual(ref["kind"], "sqlite")

    def test_diagnostics_show(self) -> None:
        env = self._seed()
        diag_id = diags(env.db, "diagnostic_kind='retry_observed'")[0]["id"]
        code, out, _ = run_cli("diagnostics", "show", diag_id, "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertIn("retry_observed", out)
        self.assertIn("logs_2.sqlite", out)  # raw_ref 可见
        self.assertNotIn("placeholder", out)  # 正文永不输出
        code, _, err = run_cli("diagnostics", "show", "nonexistent-id",
                               "--config", str(env.config))
        self.assertEqual(code, 1)
        self.assertIn("诊断不存在", err)

    def test_diagnostics_show_json_schema_keys(self) -> None:
        env = self._seed()
        diag_id = diags(env.db)[0]["id"]
        code, out, _ = run_cli("diagnostics", "show", diag_id, "--json",
                               "--config", str(env.config))
        self.assertEqual(code, 0)
        data = json.loads(out)["data"]
        schema = json.loads((ROOT / "schemas" / "diagnostic.schema.json").read_text("utf-8"))
        allowed = set(schema["properties"].keys())
        self.assertLessEqual(set(data.keys()), allowed)  # additionalProperties: false
        for key in schema["required"]:
            self.assertIn(key, data)


if __name__ == "__main__":
    unittest.main()
