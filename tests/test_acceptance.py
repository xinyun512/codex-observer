"""MVP 验收回归：F1-F9 逐条断言 + ACCEPTANCE.md 清单项。

运行：PYTHONPATH=src python3.11 -m unittest discover -s tests -t . -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from codex_observer import PARSER_VERSION  # noqa: E402
from codex_observer.attribution import _canonical, project_id_for  # noqa: E402
from codex_observer.cli import main  # noqa: E402
from tests import fixtures as fx  # noqa: E402


def run_cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(list(argv))
    return code, out.getvalue(), err.getvalue()


def db_rows(db: Path, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def db_count(db: Path, table: str) -> int:
    conn = sqlite3.connect(str(db))
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()


class AcceptanceBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def make_env(self, projects: dict[str, str] | None = None) -> fx.Env:
        self._env_seq = getattr(self, "_env_seq", 0) + 1
        name = f"{self.id().split('.')[-1]}-{self._env_seq}"
        return fx.Env.create(self.root / name, projects)


class TestF1FullSession(AcceptanceBase):
    """F1 完整会话：事件数=10；project 归属同 Git 根稳定 id；MCP 耗时精确。"""

    def test_f1(self) -> None:
        env = self.make_env()
        proj = env.make_git_project("work/alpha")
        cwd = str(proj / "subdir")
        os.makedirs(cwd)
        env.write_rollout(fx.rollout_name(fx.F1_THREAD), fx.f1_records(cwd))

        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertIn("10 inserted", out)

        rows = db_rows(env.db, "SELECT * FROM events")
        self.assertEqual(len(rows), 10)
        expected_pid = project_id_for(_canonical(str(proj)))
        self.assertTrue(all(r["project_id"] == expected_pid for r in rows))
        self.assertTrue(all(r["project_name"] == "alpha" for r in rows))

        mcp = db_rows(env.db, "SELECT * FROM events WHERE event_type='mcp_call_finished'")
        self.assertEqual(len(mcp), 1)
        self.assertEqual(mcp[0]["duration_ms"], 1500)
        self.assertEqual(mcp[0]["mcp_server"], "filesystem")
        self.assertEqual(mcp[0]["mcp_tool"], "read_file")
        self.assertEqual(mcp[0]["status"], "success")

        # started_at 为有效 ISO-8601 时优先于记录时间戳
        t1 = db_rows(
            env.db,
            "SELECT * FROM events WHERE event_type='turn_started' AND turn_id='t-0001'",
        )
        self.assertEqual(t1[0]["timestamp"], "2026-08-19T09:01:01.000Z")

        starts = db_rows(
            env.db, "SELECT tool_name, tool_kind FROM events WHERE event_type='tool_call_started'"
        )
        self.assertEqual(
            {(r["tool_name"], r["tool_kind"]) for r in starts},
            {("shell", "function"), ("apply_patch", "custom")},
        )
        # finished 继承 start 的名称与耗时
        fins = db_rows(
            env.db, "SELECT tool_name, duration_ms FROM events WHERE event_type='tool_call_finished'"
        )
        self.assertEqual({r["tool_name"] for r in fins}, {"shell", "apply_patch"})
        self.assertTrue(all(r["duration_ms"] == 10_000 for r in fins))


class TestF2McpFailure(AcceptanceBase):
    """F2 MCP 失败：失败率 1/2；error_class 非空且不含正文。"""

    def test_f2(self) -> None:
        env = self.make_env()
        proj = env.make_git_project("work/beta")
        env.write_rollout(
            fx.rollout_name("f2f2f2f2-0000-4000-8000-000000000002"),
            fx.f2_records(str(proj)),
        )
        code, _, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0)

        code, out, _ = run_cli(
            "mcp", "stats", "--config", str(env.config),
            "--since", "2026-08-19", "--until", "2026-08-20", "--json",
        )
        self.assertEqual(code, 0)
        data = json.loads(out)["data"]
        self.assertEqual(len(data), 1)
        row = data[0]
        self.assertEqual((row["total"], row["success"], row["failed"]), (2, 1, 1))
        self.assertEqual(row["success_rate"], 0.5)
        self.assertEqual(row["top_error_class"], "Err:timeout")
        self.assertNotIn("placeholder", json.dumps(data))

        ev = db_rows(
            env.db,
            "SELECT error_class FROM events WHERE event_type='mcp_call_finished' AND status='failed'",
        )
        self.assertEqual(ev[0]["error_class"], "Err:timeout")


class TestF3Dangling(AcceptanceBase):
    """F3 dangling：初扫 dangling=2；追加 output/complete 重扫后归零且事件不重复。"""

    def test_f3(self) -> None:
        env = self.make_env()
        proj = env.make_git_project("work/gamma")
        name = fx.rollout_name("f3f3f3f3-0000-4000-8000-000000000003")
        env.write_rollout(name, fx.f3_records(str(proj)))
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertEqual(db_count(env.db, "events"), 3)

        code, out, _ = run_cli(
            "report", "--config", str(env.config),
            "--since", "2026-08-19", "--until", "2026-08-20", "--json",
        )
        data = json.loads(out)["data"]
        self.assertEqual(data["totals"]["dangling_total"], 2)
        self.assertEqual(data["totals"]["tool_dangling"], 1)
        self.assertEqual(data["totals"]["turns_dangling"], 1)
        # dangling 进完成率分母但不进耗时/成功率分母：0/(0+1)=0
        self.assertEqual(data["tool_completion_rate"], 0.0)

        env.append_rollout(name, fx.f3_append_records())
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertIn("2 inserted", out)
        self.assertIn("0 skipped", out)
        self.assertEqual(db_count(env.db, "events"), 5)

        code, out, _ = run_cli(
            "report", "--config", str(env.config),
            "--since", "2026-08-19", "--until", "2026-08-20", "--json",
        )
        data = json.loads(out)["data"]
        self.assertEqual(data["totals"]["dangling_total"], 0)
        self.assertEqual(data["totals"]["tool_completed"], 1)

        fin = db_rows(
            env.db, "SELECT * FROM events WHERE event_type='tool_call_finished'"
        )
        self.assertEqual(len(fin), 1)
        self.assertEqual(fin[0]["tool_name"], "shell")
        self.assertEqual(fin[0]["duration_ms"], 70_000)
        # P0 回归：增量批次事件必须恢复归属上下文（turn/project 不得为 NULL）
        pid = project_id_for(_canonical(str(proj)))
        self.assertEqual(fin[0]["turn_id"], "t-0001")
        self.assertEqual(fin[0]["project_id"], pid)
        tfin = db_rows(env.db, "SELECT * FROM events WHERE event_type='turn_finished'")
        self.assertEqual(tfin[0]["project_id"], pid)
        self.assertEqual(tfin[0]["turn_id"], "t-0001")


class TestResumeContextAttribution(AcceptanceBase):
    """P0 回归：游标恢复后，回合内新调用/MCP/结束事件的归属与原批次一致。"""

    def test_resume_context_attribution(self) -> None:
        env = self.make_env()
        proj = env.make_git_project("work/resume")
        name = fx.rollout_name("12345678-0000-4000-8000-0000000000f3")
        env.write_rollout(name, fx.f3_records(str(proj)))
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0, out)

        env.append_rollout(
            name,
            [
                fx.function_call(3, "call-f3-c2", "write_file"),
                fx.mcp_ok(3, "call-f3-m1", "filesystem", "read_file", 0, 1_000_000),
                fx.function_call_output(4, "call-f3-c1"),
                fx.function_call_output(4, "call-f3-c2"),
                fx.task_complete(5, "t-0001"),
            ],
        )
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertIn("5 inserted", out)

        pid = project_id_for(_canonical(str(proj)))
        resumed = db_rows(env.db, "SELECT * FROM events WHERE raw_line >= 5 ORDER BY raw_line")
        self.assertEqual(len(resumed), 5)
        for r in resumed:
            self.assertEqual(r["turn_id"], "t-0001", dict(r))
            self.assertEqual(r["project_id"], pid, dict(r))
            self.assertEqual(r["project_name"], "resume", dict(r))


class TestTurnContextAttribution(AcceptanceBase):
    """P2 回归：turn_context.cwd 优先于会话 cwd；turn_started 等 turn_context
    到达后再归属，同回合所有事件归属一致。"""

    def test_turn_started_uses_turn_context_cwd(self) -> None:
        env = self.make_env()
        proj_a = env.make_git_project("work/sess-proj")
        proj_b = env.make_git_project("work/turn-proj")
        name = fx.rollout_name("12345678-0000-4000-8000-0000000000c2")
        env.write_rollout(
            name,
            [
                fx.session_meta(0, str(proj_a)),
                fx.task_started(1, "t-0001"),
                fx.turn_context(1, "t-0001", str(proj_b)),  # 回合工作目录不同于会话
                fx.function_call(2, "call-c2-1", "shell"),
                fx.function_call_output(2, "call-c2-1"),
                fx.task_complete(3, "t-0001"),
            ],
        )
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0, out)

        pid_a = project_id_for(_canonical(str(proj_a)))
        pid_b = project_id_for(_canonical(str(proj_b)))
        rows = db_rows(env.db, "SELECT * FROM events")
        by_type: dict[str, list] = {}
        for r in rows:
            by_type.setdefault(r["event_type"], []).append(r)
        # 会话事件仍归会话 cwd
        self.assertEqual(by_type["session_started"][0]["project_id"], pid_a)
        # 同回合所有事件（含 turn_started）都归 turn_context.cwd 的项目
        for et in ("turn_started", "tool_call_started", "tool_call_finished", "turn_finished"):
            self.assertEqual(len(by_type[et]), 1, et)
            self.assertEqual(by_type[et][0]["project_id"], pid_b, et)
            self.assertEqual(by_type[et][0]["project_name"], "turn-proj", et)

    def test_turn_started_without_turn_context_falls_back(self) -> None:
        """turn_context 缺失时，turn_started 在批次结束时以会话归属兜底。"""
        env = self.make_env()
        proj = env.make_git_project("work/fallback")
        name = fx.rollout_name("12345678-0000-4000-8000-0000000000c3")
        env.write_rollout(
            name,
            [
                fx.session_meta(0, str(proj)),
                fx.task_started(1, "t-0001"),  # 无 turn_context，也无 task_complete
            ],
        )
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        rows = db_rows(env.db, "SELECT * FROM events WHERE event_type='turn_started'")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["project_id"], project_id_for(_canonical(str(proj))))

    def test_late_turn_context_corrects_previous_increment(self) -> None:
        """扫描边界落在 task_started/turn_context 之间时，后者必须纠正归属。"""
        env = self.make_env()
        session_project = env.make_git_project("work/split-session")
        turn_project = env.make_git_project("work/split-turn")
        name = fx.rollout_name("12345678-0000-4000-8000-0000000000c5")
        env.write_rollout(
            name,
            [fx.session_meta(0, str(session_project)), fx.task_started(1, "t-0001")],
        )
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0, out)

        env.append_rollout(
            name,
            [fx.turn_context(1, "t-0001", str(turn_project)), fx.task_complete(2, "t-0001")],
        )
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0, out)

        expected = project_id_for(_canonical(str(turn_project)))
        rows = db_rows(env.db, "SELECT * FROM events WHERE turn_id='t-0001'")
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r["project_id"] == expected for r in rows))


class TestLegacyCursorSnapshot(AcceptanceBase):
    """P1 回归：旧格式/不可用的游标快照不静默续扫，而是从 0 重扫（dedupe 幂等）。"""

    def test_legacy_snapshot_triggers_rescan(self) -> None:
        env = self.make_env()
        proj = env.make_git_project("work/legacy")
        name = fx.rollout_name("12345678-0000-4000-8000-0000000000c4")
        env.write_rollout(name, fx.f3_records(str(proj)))
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertEqual(db_count(env.db, "events"), 3)

        # 模拟 0.1.0 时代的旧格式快照（含绝对路径的 session_cwd/turn_cwd）
        conn = sqlite3.connect(str(env.db))
        conn.execute(
            "UPDATE scan_cursors SET context_json=?",
            (json.dumps({"session_cwd": str(proj), "turn_cwd": {}, "open_turns": ["t-0001"]}),),
        )
        conn.commit()
        conn.close()

        env.append_rollout(name, fx.f3_append_records())
        code, out, err = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 2, out)  # 有警告 → 退出码 2
        self.assertIn("游标上下文不可用", err)
        # 从 0 重扫：旧事件 dedupe 跳过，追加事件归属正确
        self.assertEqual(db_count(env.db, "events"), 5)
        pid = project_id_for(_canonical(str(proj)))
        for r in db_rows(env.db, "SELECT * FROM events"):
            self.assertEqual(r["project_id"], pid, dict(r))


class TestF4TurnAborted(AcceptanceBase):
    """F4 turn_aborted → turn_finished(status=cancelled)；int started_at 回退。"""

    def test_f4(self) -> None:
        env = self.make_env()
        proj = env.make_git_project("work/delta")
        env.write_rollout(
            fx.rollout_name("f4f4f4f4-0000-4000-8000-000000000004"),
            fx.f4_records(str(proj)),
        )
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0, out)

        fin = db_rows(env.db, "SELECT * FROM events WHERE event_type='turn_finished'")
        self.assertEqual(len(fin), 1)
        self.assertEqual(fin[0]["status"], "cancelled")

        started = db_rows(env.db, "SELECT * FROM events WHERE event_type='turn_started'")
        # started_at 为 epoch int（非 ISO-8601）→ 使用记录顶层时间戳
        self.assertEqual(started[0]["timestamp"], "2026-08-19T09:01:01.000Z")
        self.assertEqual(started[0]["timestamp_confidence"], "high")


class TestF5ParseErrors(AcceptanceBase):
    """F5 未知 payload.type 与损坏行：parse_error=2；不产生事件；退出码 2。"""

    def test_f5(self) -> None:
        env = self.make_env()
        proj = env.make_git_project("work/epsilon")
        env.write_rollout(
            fx.rollout_name("f5f5f5f5-0000-4000-8000-000000000005"),
            fx.f5_records(str(proj)),
        )
        code, out, err = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 2)
        self.assertIn("parse errors: 2", out)
        self.assertEqual(db_count(env.db, "events"), 1)  # 仅 session_started
        self.assertEqual(
            db_rows(env.db, "SELECT COUNT(*) c FROM parse_errors WHERE kind='parse_error'")[0]["c"],
            2,
        )
        self.assertIn("解析错误", err)


class TestF6IdempotentRescan(AcceptanceBase):
    """F6 重复扫描幂等：事件总数不变；游标路径 skipped=0；游标丢失时 dedupe skipped=N。"""

    def test_f6(self) -> None:
        env = self.make_env()
        proj = env.make_git_project("work/zeta")
        cwd = str(proj)
        env.write_rollout(fx.rollout_name(fx.F1_THREAD), fx.f1_records(cwd))

        code, _, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0)
        before = db_count(env.db, "events")
        self.assertEqual(before, 10)

        # 增量路径：无新增数据，什么都不读
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0)
        self.assertIn("0 inserted, 0 skipped", out)
        self.assertEqual(db_count(env.db, "events"), before)

        # 崩溃恢复路径：游标丢失 → 全量重读 → dedupe 全部跳过
        conn = sqlite3.connect(str(env.db))
        conn.execute("DELETE FROM scan_cursors")
        conn.commit()
        conn.close()
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0)
        self.assertIn("0 inserted, 10 skipped", out)
        self.assertEqual(db_count(env.db, "events"), before)


class TestF7FileReplaced(AcceptanceBase):
    """F7 同名替换：删除旧 file_identity 数据后重扫，不混入旧文件事件。"""

    def test_f7(self) -> None:
        env = self.make_env()
        proj = env.make_git_project("work/eta")
        name = fx.rollout_name("f7f7f7f7-0000-4000-8000-000000000007")
        env.write_rollout(name, fx.f7_records_old(str(proj)))
        code, _, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0)
        self.assertEqual(db_count(env.db, "events"), 3)
        self.assertEqual(
            db_rows(env.db, "SELECT COUNT(*) c FROM events WHERE turn_id='t-old'")[0]["c"], 2
        )

        # 同名替换（原子 rename → inode 变化 → 身份变化）
        env.replace_rollout(name, fx.f7_records_new(str(proj)))
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertIn("1 replaced", out)
        self.assertEqual(db_count(env.db, "events"), 5)
        self.assertEqual(
            db_rows(env.db, "SELECT COUNT(*) c FROM events WHERE turn_id='t-old'")[0]["c"], 0
        )
        # turn_started/turn_finished + 回合内的 2 个工具事件均带 turn_id='t-new'
        self.assertEqual(
            db_rows(env.db, "SELECT COUNT(*) c FROM events WHERE turn_id='t-new'")[0]["c"], 4
        )
        # 游标只有一条（新身份）
        self.assertEqual(db_count(env.db, "scan_cursors"), 1)


class TestF8LegacyCompacted(AcceptanceBase):
    """F8 compacted 忽略不计 parse_error；未知顶层/payload 计 parse_error 且不中断。"""

    def test_f8(self) -> None:
        env = self.make_env()
        proj = env.make_git_project("work/theta")
        env.write_rollout(
            fx.rollout_name("f8f8f8f8-0000-4000-8000-000000000008"),
            fx.f8_records(str(proj)),
        )
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 2)
        self.assertIn("parse errors: 2", out)
        self.assertEqual(db_count(env.db, "events"), 1)
        reasons = [
            r["reason"] for r in db_rows(env.db, "SELECT reason FROM parse_errors ORDER BY raw_line")
        ]
        self.assertEqual(reasons, ["unknown record type: future_meta_v2",
                                   "unknown payload.type: mystery_payload_v2"])


class TestF9ContentBlacklist(AcceptanceBase):
    """F9 内容黑名单：库内无黑名单字段值与绝对项目路径。"""

    def test_f9(self) -> None:
        env = self.make_env()
        proj = env.make_git_project("work/iota")
        env.write_rollout(
            fx.rollout_name("f9f9f9f9-0000-4000-8000-000000000009"),
            fx.f9_records(str(proj)),
        )
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertEqual(db_count(env.db, "events"), 8)

        dump = env.read_events_text()
        self.assertNotIn("SECRET", dump)
        self.assertNotIn(str(proj), dump)  # 绝对项目路径不落库
        self.assertNotIn(str(self.root), dump)
        # 占位符正文也不落库
        self.assertNotIn("placeholder", dump)
        # P0 回归：游标快照（context_json）同样不落绝对路径，只存归属结果与不透明 ID
        cursors = db_rows(env.db, "SELECT context_json FROM scan_cursors")
        self.assertTrue(cursors)
        for r in cursors:
            self.assertTrue(r["context_json"])
            self.assertNotIn(str(proj), r["context_json"])
            self.assertNotIn(str(self.root), r["context_json"])
            self.assertNotIn("/", r["context_json"])
        # error_class 只含类型签名
        ev = db_rows(
            env.db, "SELECT error_class FROM events WHERE event_type='mcp_call_finished'"
        )
        self.assertEqual(ev[0]["error_class"], "Err:timeout")
        # raw_ref 只存文件名
        for r in db_rows(env.db, "SELECT raw_file FROM events"):
            self.assertNotIn("/", r["raw_file"])


class TestAcceptanceChecklist(AcceptanceBase):
    """ACCEPTANCE.md 清单的其余条目。"""

    def _scanned_env(self) -> fx.Env:
        env = self.make_env()
        proj = env.make_git_project("work/alpha")
        cwd = str(proj / "sub")
        os.makedirs(cwd)
        env.write_rollout(fx.rollout_name(fx.F1_THREAD), fx.f1_records(cwd))
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        return env

    def test_meta_in_json_outputs(self) -> None:
        env = self._scanned_env()
        for argv in (
            ("report", "--since", "2026-08-19", "--until", "2026-08-20", "--json"),
            ("mcp", "stats", "--json"),
            ("tool", "stats", "--json"),
        ):
            code, out, _ = run_cli(*argv, "--config", str(env.config))
            self.assertEqual(code, 0, argv)
            meta = json.loads(out)["meta"]
            self.assertIn("range", meta)
            self.assertTrue(meta["last_scan"])
            self.assertEqual(meta["parser_version"], PARSER_VERSION)
            self.assertTrue(meta["generated_at"])

    def test_project_show_and_git_root_merge(self) -> None:
        env = self._scanned_env()
        # 同 Git 根多 thread 归并：第二个 thread 的 cwd 在同一 git 根的另一子目录
        proj = env.root / "work" / "alpha"
        env.write_rollout(
            fx.rollout_name("a2a2a2a2-0000-4000-8000-0000000000ab"),
            fx.f1_records(str(proj / "other")),
        )
        run_cli("scan", "--config", str(env.config))
        code, out, _ = run_cli("project", "list", "--json", "--config", str(env.config))
        projects = json.loads(out)["data"]
        self.assertEqual(len(projects), 1)
        self.assertEqual(projects[0]["threads"], 2)
        self.assertEqual(projects[0]["project_name"], "alpha")

        pid = projects[0]["project_id"]
        code, out, _ = run_cli("project", "show", pid, "--config", str(env.config))
        self.assertEqual(code, 0)
        self.assertIn(pid, out)
        # 用展示名也能定位
        code, out, _ = run_cli("project", "show", "alpha", "--config", str(env.config))
        self.assertEqual(code, 0)

    def test_same_name_different_root_not_merged(self) -> None:
        env = self.make_env()
        p1 = env.make_git_project("root1/app")
        p2 = env.make_git_project("root2/app")
        env.write_rollout(
            fx.rollout_name("b1b1b1b1-0000-4000-8000-0000000000b1"), fx.f1_records(str(p1))
        )
        env.write_rollout(
            fx.rollout_name("b2b2b2b2-0000-4000-8000-0000000000b2"), fx.f1_records(str(p2))
        )
        run_cli("scan", "--config", str(env.config))
        code, out, _ = run_cli("project", "list", "--json", "--config", str(env.config))
        projects = json.loads(out)["data"]
        self.assertEqual(len(projects), 2)
        self.assertEqual({p["project_name"] for p in projects}, {"app"})
        self.assertNotEqual(projects[0]["project_id"], projects[1]["project_id"])

    def test_manual_project_mapping(self) -> None:
        marker = self.root / self.id().split(".")[-1]
        proj_path = marker / "mapped" / "repo"
        env = self.make_env(projects={str(proj_path): "my-custom-name"})
        (proj_path / ".git").mkdir(parents=True)
        env.write_rollout(
            fx.rollout_name("c1c1c1c1-0000-4000-8000-0000000000c1"),
            fx.f1_records(str(proj_path / "deep" / "sub")),
        )
        run_cli("scan", "--config", str(env.config))
        code, out, _ = run_cli("project", "list", "--json", "--config", str(env.config))
        projects = json.loads(out)["data"]
        self.assertEqual(projects[0]["project_name"], "my-custom-name")
        self.assertEqual(
            projects[0]["project_id"], project_id_for(_canonical(str(proj_path)))
        )

    def test_thread_show_and_raw_ref(self) -> None:
        env = self._scanned_env()
        code, out, _ = run_cli("thread", "show", fx.F1_THREAD, "--config", str(env.config))
        self.assertEqual(code, 0)
        self.assertIn(fx.F1_THREAD, out)
        self.assertIn("turns: 2", out)
        self.assertIn("mcp_call_finished", out)
        # 前缀定位
        code, out, _ = run_cli("thread", "show", "f1f1f1f1", "--config", str(env.config))
        self.assertEqual(code, 0)
        # raw_ref 可回溯：任一事件定位到 文件名:行号
        code, out, _ = run_cli("events", "list", "--json", "--config", str(env.config))
        events = json.loads(out)["data"]
        self.assertEqual(len(events), 10)
        for ev in events:
            self.assertRegex(ev["raw_ref"]["file"], r"^rollout-.*\.jsonl$")
            self.assertGreaterEqual(ev["raw_ref"]["line"], 1)
        # 抽查第一行就是 session_meta
        sess = [e for e in events if e["event_type"] == "session_started"]
        self.assertEqual(sess[0]["raw_ref"]["line"], 1)
        # thread show --json 符合 event schema 键集
        code, out, _ = run_cli(
            "thread", "show", fx.F1_THREAD, "--json", "--config", str(env.config)
        )
        timeline = json.loads(out)["data"]["timeline"]
        schema_keys = set(
            json.loads((ROOT / "schemas" / "event.schema.json").read_text())["properties"].keys()
        )
        for ev in timeline:
            self.assertEqual(set(ev.keys()), schema_keys)

    def test_events_list_filters(self) -> None:
        env = self.make_env()
        proj = env.make_git_project("work/f2proj")
        env.write_rollout(
            fx.rollout_name("d1d1d1d1-0000-4000-8000-0000000000d1"), fx.f2_records(str(proj))
        )
        run_cli("scan", "--config", str(env.config))
        code, out, _ = run_cli(
            "events", "list", "--failed", "--json", "--config", str(env.config)
        )
        events = json.loads(out)["data"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["status"], "failed")
        code, out, _ = run_cli(
            "events", "list", "--type", "mcp_call_finished", "--json",
            "--config", str(env.config),
        )
        self.assertEqual(len(json.loads(out)["data"]), 2)

    def test_empty_data_and_missing_source(self) -> None:
        env = self.make_env()
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0)  # 空目录合法
        code, out, _ = run_cli(
            "report", "--config", str(env.config), "--since", "2026-08-19"
        )
        self.assertEqual(code, 0)
        self.assertIn("no events in range", out)
        code, out, _ = run_cli("events", "list", "--config", str(env.config))
        self.assertEqual(code, 0)
        self.assertIn("no events in range", out)

        # 源缺失：退出码 2 + stderr 可操作建议
        bad = self.root / "missing-env"
        bad.mkdir()
        cfg = bad / "config.toml"
        cfg.write_text(
            f'database = "{bad}/db.sqlite"\n'
            "[sources]\n"
            f'archived_sessions = "{bad}/nope"\n'
            f'fallback_sessions = "{bad}/nope2"\n'
        )
        code, _, err = run_cli("scan", "--config", str(cfg))
        self.assertEqual(code, 2)
        self.assertIn("nope", err)
        self.assertIn("archived_sessions", err)

    def test_data_management(self) -> None:
        env = self._scanned_env()
        # purge 需要 --yes
        code, _, err = run_cli("data", "purge", "--config", str(env.config))
        self.assertEqual(code, 1)
        self.assertIn("--yes", err)
        code, out, _ = run_cli("data", "purge", "--yes", "--config", str(env.config))
        self.assertEqual(code, 0)
        self.assertEqual(db_count(env.db, "events"), 0)
        self.assertEqual(db_count(env.db, "scan_cursors"), 0)

        # delete --before
        env = self._scanned_env()
        code, out, _ = run_cli(
            "data", "delete", "--before", "2026-08-20", "--config", str(env.config)
        )
        self.assertEqual(code, 0)
        self.assertEqual(db_count(env.db, "events"), 0)

        # delete --project
        env = self._scanned_env()
        code, out, _ = run_cli("project", "list", "--json", "--config", str(env.config))
        pid = json.loads(out)["data"][0]["project_id"]
        code, out, _ = run_cli(
            "data", "delete", "--project", pid, "--config", str(env.config)
        )
        self.assertEqual(code, 0)
        self.assertEqual(db_count(env.db, "events"), 0)

    def test_today_window_and_naive_timestamp(self) -> None:
        env = self.make_env()
        proj = env.make_git_project("work/todayproj")
        now = datetime.now(timezone.utc)
        stamp = now.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        env.write_rollout(
            fx.rollout_name("e1e1e1e1-0000-4000-8000-0000000000e1"),
            [
                fx.rec(stamp, "session_meta", {"cwd": str(proj)}),
                # 无时区时间戳 → 按 UTC 解释 + confidence=low
                fx.rec("2026-08-19T08:00:00", "event_msg",
                       {"type": "task_started", "turn_id": "t-1"}),
            ],
        )
        code, _, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0)
        code, out, _ = run_cli("report", "--today", "--json", "--config", str(env.config))
        data = json.loads(out)["data"]
        self.assertEqual(data["totals"]["sessions"], 1)
        naive = db_rows(
            env.db, "SELECT * FROM events WHERE event_type='turn_started'"
        )
        self.assertEqual(naive[0]["timestamp_confidence"], "low")
        self.assertEqual(naive[0]["timestamp"], "2026-08-19T08:00:00.000Z")

    def test_export_formats(self) -> None:
        env = self._scanned_env()
        code, out, _ = run_cli("export", "--format", "json", "--config", str(env.config))
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(out)["data"]), 10)
        code, out, _ = run_cli("export", "--format", "csv", "--config", str(env.config))
        self.assertEqual(code, 0)
        self.assertEqual(len(out.strip().splitlines()), 11)
        code, out, _ = run_cli(
            "export", "--format", "markdown", "--config", str(env.config)
        )
        self.assertEqual(code, 0)
        self.assertIn("| timestamp | event_type |", out)

    def test_status(self) -> None:
        env = self._scanned_env()
        code, out, _ = run_cli("status", "--config", str(env.config))
        self.assertEqual(code, 0)
        self.assertIn("events: 10", out)
        self.assertIn(f"parser_version: {PARSER_VERSION}", out)


class TestFullScanAtomicity(AcceptanceBase):
    """P1-a 回归：--full 删除与重建在同一事务；中途异常回滚，旧数据原样保留。"""

    def test_full_scan_atomic(self) -> None:
        from unittest import mock

        from codex_observer.store import EventStore

        env = self.make_env()
        proj = env.make_git_project("work/atomic")
        env.write_rollout(fx.rollout_name(fx.F1_THREAD), fx.f1_records(str(proj)))
        env.write_rollout(
            fx.rollout_name("f2f2f2f2-0000-4000-8000-000000000002"),
            fx.f2_records(str(proj)),
        )
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertEqual(db_count(env.db, "events"), 15)
        self.assertEqual(db_count(env.db, "scan_cursors"), 2)

        # 第二次批量插入时模拟崩溃 → 整个 --full 回滚
        real_insert = EventStore.insert_events
        calls = {"n": 0}

        def flaky(self_store, events, dedupes):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("simulated crash mid-rebuild")
            return real_insert(self_store, events, dedupes)

        with mock.patch.object(EventStore, "insert_events", flaky):
            with self.assertRaises(RuntimeError):
                run_cli("scan", "--full", "--config", str(env.config))

        self.assertEqual(db_count(env.db, "events"), 15)
        self.assertEqual(db_count(env.db, "scan_cursors"), 2)

        # 崩溃后可恢复正常重建
        code, out, _ = run_cli("scan", "--full", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertEqual(db_count(env.db, "events"), 15)


class TestDataDeleteBeforeBoundary(AcceptanceBase):
    """P1-b 回归：--before DATE 以当日零点为排他上界，不删当日数据。"""

    def test_before_boundary(self) -> None:
        env = self.make_env()
        proj = env.make_git_project("work/boundary")
        env.write_rollout(
            fx.rollout_name("aaaaaaaa-0000-4000-8000-0000000000a1"),
            [fx.rec(fx.ts(0), "session_meta", {"cwd": str(proj)})],  # 2026-08-19
        )
        env.write_rollout(
            fx.rollout_name("bbbbbbbb-0000-4000-8000-0000000000b1"),
            [fx.rec("2026-08-20T09:00:00.000Z", "session_meta", {"cwd": str(proj)})],
        )
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertEqual(db_count(env.db, "events"), 2)

        code, out, _ = run_cli(
            "data", "delete", "--before", "2026-08-20", "--config", str(env.config)
        )
        self.assertEqual(code, 0, out)
        self.assertIn("before 2026-08-20T00:00:00.000Z", out)
        remaining = db_rows(env.db, "SELECT * FROM events")
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0]["timestamp"], "2026-08-20T09:00:00.000Z")


class TestPerformanceAnchor(AcceptanceBase):
    """性能锚点：83k 行级数据源初次全量 < 60s，增量 < 5s。"""

    def test_perf(self) -> None:
        env = self.make_env()
        proj = env.make_git_project("work/perf")
        name = fx.rollout_name("99999999-0000-4000-8000-000000000999")
        # 约 83k 行：session_meta + 11800 个回合 × 7 行
        lines = [json.dumps(fx.session_meta(0, str(proj)))]
        for i in range(11_800):
            minute = i % 50
            tid = f"t-{i:05d}"
            cid = f"call-p-{i:05d}"
            lines.extend(
                json.dumps(r)
                for r in (
                    fx.task_started(minute, tid),
                    fx.turn_context(minute, tid, str(proj)),
                    fx.function_call(minute, cid, "shell"),
                    fx.function_call_output(minute, cid),
                    fx.mcp_ok(minute, f"call-pm-{i:05d}", "filesystem", "read_file", 0, 1_000_000),
                    fx.task_complete(minute, tid),
                    fx.event_msg(minute, {"type": "token_count", "info": "<placeholder>"}),
                )
            )
        path = env.sessions / name
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        total_lines = len(lines)
        self.assertGreater(total_lines, 82_000)

        t0 = time.monotonic()
        code, out, _ = run_cli("scan", "--config", str(env.config))
        full_s = time.monotonic() - t0
        self.assertEqual(code, 0, out)
        self.assertLess(full_s, 60, f"全量 {total_lines} 行耗时 {full_s:.1f}s")

        t0 = time.monotonic()
        code, _, _ = run_cli("scan", "--config", str(env.config))
        incr_s = time.monotonic() - t0
        self.assertEqual(code, 0)
        self.assertLess(incr_s, 5, f"增量耗时 {incr_s:.1f}s")


if __name__ == "__main__":
    unittest.main()
