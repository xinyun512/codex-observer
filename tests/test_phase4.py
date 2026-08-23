"""Phase 4 Web UI/API regression tests.

The tests exercise the local HTTP projection without opening a browser.  The
browser-specific layout is covered by the responsive smoke check documented in
the Phase 4 acceptance notes.
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from codex_observer.cli import main  # noqa: E402
from codex_observer.config import load_config  # noqa: E402
from codex_observer.serve import _Handler, _Server  # noqa: E402
from codex_observer.store import EventStore  # noqa: E402
from tests import fixtures as fx  # noqa: E402
from tests.test_phase3a import BASE_TS, THREAD_A, TURN_A1, retry_body  # noqa: E402


class _Engine:
    ticks = 4
    scans = 2
    last_tick_at = "2026-08-21T00:00:00Z"
    last_tick_ok = True
    last_warning = None


class TestWebApi(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = fx.Env.create(Path(self.tmp.name))
        cwd = str(env.root)
        env.write_rollout(fx.rollout_name(THREAD_A), [
            fx.session_meta(0, cwd), fx.task_started(1, TURN_A1),
            fx.turn_context(1, TURN_A1, cwd), fx.task_complete(50, TURN_A1),
        ])
        fx.write_logs_db(env.logs_db, [
            fx.log_row(1, BASE_TS, "codex_core::responses_retry", level="WARN",
                       body=retry_body(turn_id=TURN_A1, retries=1)),
            fx.log_row(2, BASE_TS + 1, "rmcp::service", level="INFO",
                       body="new{server_name=fixture}:initialize: Service initialized"),
        ])
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["scan", "--config", str(env.config)]), 0)
        cfg = load_config(str(env.config))
        self.store = EventStore(cfg.database, check_same_thread=False)
        self.server = _Server(
            ("127.0.0.1", 0), _Handler, store=self.store,
            engine=_Engine(), lock=threading.Lock(),
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.addCleanup(self._close)

    def _close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.store.close()

    def get(self, path: str) -> tuple[int, dict]:
        try:
            with urllib.request.urlopen(self.base + path) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, {"body": exc.read().decode()}

    def test_diagnostics_level_filter_and_pagination(self) -> None:
        status, direct = self.get("/api/diagnostics?level=direct&limit=1")
        self.assertEqual(status, 200)
        self.assertEqual(direct["total"], 1)
        self.assertEqual(direct["rows"][0]["evidence_level"], "direct")
        status, unlinked = self.get("/api/diagnostics?level=unlinked&limit=1")
        self.assertEqual(status, 200)
        self.assertEqual(unlinked["total"], 1)
        self.assertEqual(unlinked["rows"][0]["evidence_level"], "unlinked")

    def test_diagnostics_reject_invalid_level(self) -> None:
        status, _ = self.get("/api/diagnostics?level=invalid")
        self.assertEqual(status, 400)

    def test_summary_exposes_watch_health(self) -> None:
        status, summary = self.get("/api/summary")
        self.assertEqual(status, 200)
        self.assertEqual(summary["watch"]["last_tick_ok"], True)
        self.assertEqual(summary["watch"]["last_tick_at"], _Engine.last_tick_at)

    def test_v2_task_capability_search_and_analysis_api(self) -> None:
        status, tasks = self.get("/api/tasks?limit=5&sort=recent")
        self.assertEqual(status, 200)
        self.assertEqual(tasks["total"], 1)
        thread_id = tasks["rows"][0]["thread_id"]
        status, detail = self.get("/api/task/" + thread_id[:12])
        self.assertEqual(status, 200)
        self.assertEqual(detail["thread_id"], thread_id)
        status, review = self.get("/api/session/" + thread_id[:12] + "/review")
        self.assertEqual(status, 200)
        self.assertEqual(review["thread_id"], thread_id)
        self.assertIn("conclusion", review["review"])
        self.assertIsInstance(review["review"]["failure_chain"], list)
        status, caps = self.get("/api/capabilities")
        self.assertEqual(status, 200)
        self.assertIsInstance(caps["rows"], list)
        status, search = self.get("/api/search?q=retry")
        self.assertEqual(status, 200)
        self.assertTrue(search["rows"])
        status, analysis = self.get("/api/analysis")
        self.assertEqual(status, 200)
        self.assertIn("windows", analysis)
        self.assertEqual(self.get("/api/tasks?status=bad")[0], 400)
        self.assertEqual(self.get("/api/search?q=" + "x" * 121)[0], 400)


if __name__ == "__main__":
    unittest.main()
