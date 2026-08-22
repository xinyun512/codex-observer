"""V2-A/B 回归：Activity 投影、任务摘要和能力统计。"""

from __future__ import annotations

import contextlib
import io
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from codex_observer.cli import main  # noqa: E402
from codex_observer.config import load_config  # noqa: E402
from codex_observer.queries import (activities_for_thread, capability_stats, personal_analysis,
                                    search_metadata, task_list, task_show)  # noqa: E402
from codex_observer.store import EventStore  # noqa: E402
from tests import fixtures as fx  # noqa: E402
from tests.test_phase2b import THREAD_A  # noqa: E402
from tests.test_acceptance import AcceptanceBase  # noqa: E402


class TestV2Projection(AcceptanceBase):
    def scan(self, env: fx.Env) -> EventStore:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["scan", "--config", str(env.config)]), 0)
        return EventStore(load_config(str(env.config)).database)

    def test_activity_merges_tool_pair_and_keeps_mcp(self) -> None:
        env = self.make_env()
        env.write_rollout(fx.rollout_name(THREAD_A), fx.f1_records(str(env.root)))
        store = self.scan(env)
        self.addCleanup(store.close)
        activities = activities_for_thread(store, THREAD_A)
        self.assertIsNotNone(activities)
        tools = [a for a in activities if a["activity_type"] == "tool"]
        self.assertEqual(len(tools), 2)
        self.assertTrue(all(a["finished_at"] and a["status"] == "success" for a in tools))
        self.assertEqual(len([a for a in activities if a["activity_type"] == "mcp"]), 1)
        self.assertTrue(all(a["session_id"] is None for a in activities))

    def test_browser_requires_explicit_name_and_no_skill_plugin_fabrication(self) -> None:
        env = self.make_env()
        records = [fx.session_meta(0, str(env.root)), fx.task_started(1, "turn-browser"),
                   fx.turn_context(1, "turn-browser", str(env.root)),
                   fx.function_call(2, "browser-call", "browser:click"),
                   fx.function_call_output(2, "browser-call"),
                   fx.custom_tool_call(3, "generic-call", "exec"),
                   fx.custom_tool_call_output(3, "generic-call"), fx.task_complete(4, "turn-browser")]
        env.write_rollout(fx.rollout_name(THREAD_A), records)
        store = self.scan(env)
        self.addCleanup(store.close)
        activities = activities_for_thread(store, THREAD_A)
        self.assertEqual(sum(a["activity_type"] == "browser" for a in activities), 1)
        self.assertFalse(any(a["activity_type"] in ("skill", "plugin") for a in activities))

    def test_task_summary_and_capability_stats(self) -> None:
        env = self.make_env(projects={str(self.root): "demo"})
        env.write_rollout(fx.rollout_name(THREAD_A), fx.f1_records(str(env.root)))
        store = self.scan(env)
        self.addCleanup(store.close)
        result = task_list(store, sort="recent")
        self.assertEqual(result["total"], 1)
        task = result["rows"][0]
        self.assertEqual(task["status"], "completed")
        self.assertIn("工具：", task["recent_action"])
        detail = task_show(store, THREAD_A[:12])
        self.assertEqual(detail["thread_id"], THREAD_A)
        self.assertGreater(len(detail["activities"]), 0)
        stats = capability_stats(store)
        self.assertTrue(any(row["activity_type"] == "mcp" for row in stats))

    def test_incomplete_old_turn_is_possible_stuck(self) -> None:
        env = self.make_env()
        env.write_rollout(fx.rollout_name(THREAD_A), fx.f3_records(str(env.root)))
        store = self.scan(env)
        self.addCleanup(store.close)
        row = task_list(store)["rows"][0]
        self.assertEqual(row["status"], "possible_stuck")
        self.assertGreater(row["tool_dangling"], 0)

    def test_search_and_personal_analysis_are_metadata_only(self) -> None:
        env = self.make_env()
        env.write_rollout(fx.rollout_name(THREAD_A), fx.f1_records(str(env.root)))
        store = self.scan(env)
        self.addCleanup(store.close)
        result = search_metadata(store, "shell")
        self.assertTrue(result["rows"])
        self.assertTrue(all("arguments" not in row and "output" not in row for row in result["rows"]))
        analysis = personal_analysis(store)
        self.assertEqual(len(analysis["windows"]), 2)
        self.assertIn("failure_chains", analysis)


if __name__ == "__main__":
    unittest.main()
