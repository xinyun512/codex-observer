"""V3.3-A/B 回归：prompt 证据探测、digest 脱敏、prompt-summary API/CLI。"""
from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from codex_observer.cli import main  # noqa: E402
from codex_observer.prompts import digest_prompt, estimate_tokens  # noqa: E402
from codex_observer.store import EventStore  # noqa: E402
from tests import fixtures as fx  # noqa: E402

THREAD = "11111111-2222-3333-4444-555555555555"
SECRET = "please use api_key = sk-live-1234567890abcdef and see https://example.com"


def run_cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(list(argv))
    return code, out.getvalue(), err.getvalue()


def prompt_records(cwd: str) -> list[dict]:
    return [
        fx.session_meta(0, cwd),
        fx.task_started(1, "t-0001", started_at_iso=fx.ts(1, 1)),
        fx.turn_context(1, "t-0001", cwd),
        fx.event_msg(fx.ts(2, 0), {"type": "user_message", "message": SECRET}),
        fx.response_item(
            fx.ts(2, 30),
            {"type": "message", "role": "user",
             "content": [{"type": "input_text", "text": "non-canonical"}]},
        ),
        fx.task_complete(3, "t-0001"),
    ]


class V33Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def make_env(self, prompt: str | None = None) -> fx.Env:
        env = fx.Env.create(self.root)
        if prompt is not None:
            env.config.write_text(
                env.config.read_text().replace(
                    "[projects]",
                    f'[recording]\nprompt = "{prompt}"\n\n[projects]',
                )
            )
        env.write_rollout(fx.rollout_name(THREAD), prompt_records(str(env.root)))
        return env

    def scan(self, env: fx.Env) -> int:
        code, _, _ = run_cli("scan", "--config", str(env.config))
        self.assertIn(code, (0, 2))
        return code


class TestDigestUnit(unittest.TestCase):
    def test_digest_contains_no_text(self) -> None:
        d = digest_prompt(SECRET)
        blob = json.dumps(d, ensure_ascii=False)
        self.assertNotIn("sk-live", blob)
        self.assertNotIn("example.com", blob)
        self.assertEqual(d["char_count"], len(SECRET))
        self.assertEqual(d["token_estimate"], estimate_tokens(SECRET))
        self.assertTrue(d["structure"]["has_url"])
        self.assertEqual(d["structure"]["sensitive"].get("api_key"), 1)
        self.assertEqual(d["structure"]["sensitive_total"], 1)
        self.assertEqual(len(d["prompt_hash"]), 64)

    def test_structure_tags(self) -> None:
        d = digest_prompt("```py\ncode\n```\nTraceback (most recent call last):\n /a/b/c")
        self.assertTrue(d["structure"]["has_code_block"])
        self.assertTrue(d["structure"]["has_error_stack"])
        self.assertTrue(d["structure"]["has_path"])
        self.assertEqual(d["structure"]["sensitive_total"], 0)


class TestDisabledMode(V33Base):
    def test_disabled_records_nothing(self) -> None:
        env = self.make_env()  # 默认 disabled
        self.scan(env)
        store = EventStore(str(env.db))
        try:
            self.assertEqual(store.prompt_fact_count(), 0)
        finally:
            store.close()
        conn = sqlite3.connect(str(env.db))
        try:
            for table in ("events", "prompt_facts", "parse_errors"):
                for row in conn.execute(f"SELECT * FROM {table}"):
                    self.assertNotIn("sk-live", str(tuple(row)))
        finally:
            conn.close()

    def test_prompt_status_disabled(self) -> None:
        env = self.make_env()
        code, out, _ = run_cli("prompt", "status", "--config", str(env.config))
        self.assertEqual(code, 0)
        self.assertIn("disabled", out)
        self.assertIn("未记录", out)


class TestDigestMode(V33Base):
    def test_digest_records_facts(self) -> None:
        env = self.make_env("digest")
        self.scan(env)
        store = EventStore(str(env.db))
        try:
            rows = store.prompt_facts_for_thread(THREAD)
            self.assertEqual(len(rows), 1)  # 非 user_message 形态的用户消息不落库
            r = rows[0]
            self.assertEqual(r["turn_id"], "t-0001")
            self.assertEqual(r["char_count"], len(SECRET))
            self.assertEqual(r["evidence_level"], "direct")
            self.assertEqual(r["source"], "rollout")
            structure = json.loads(r["structure_json"])
            self.assertEqual(structure["sensitive"].get("api_key"), 1)
            self.assertNotIn("sk-live", r["structure_json"])
            self.assertNotIn("sk-live", str(dict(r)))
        finally:
            store.close()

    def test_rescan_is_idempotent(self) -> None:
        env = self.make_env("digest")
        self.scan(env)
        self.scan(env)
        store = EventStore(str(env.db))
        try:
            self.assertEqual(store.prompt_fact_count(), 1)
        finally:
            store.close()

    def test_summary_and_turn_alignment(self) -> None:
        env = self.make_env("digest")
        self.scan(env)
        store = EventStore(str(env.db))
        try:
            summary = store.prompt_summary(THREAD)
            self.assertEqual(summary["message_count"], 1)
            self.assertEqual(summary["char_total"], len(SECRET))
            self.assertEqual(summary["turns"][0]["turn_id"], "t-0001")
            self.assertEqual(summary["structure_tags"].get("has_url"), 1)
            self.assertEqual(summary["sensitive_labels"].get("api_key"), 1)
        finally:
            store.close()

    def test_prompt_list_cli(self) -> None:
        env = self.make_env("digest")
        self.scan(env)
        code, out, _ = run_cli("prompt", "list", "--thread", THREAD,
                               "--json", "--config", str(env.config))
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data["meta"]["total"], 1)
        self.assertNotIn("sk-live", out)

    def test_prompt_show_requires_raw_local(self) -> None:
        env = self.make_env("digest")
        code, _, err = run_cli("prompt", "show", "--thread", THREAD, "--turn", "t-0001",
                               "--config", str(env.config))
        self.assertEqual(code, 1)
        self.assertIn("不可用", err)

    def test_prompt_purge(self) -> None:
        env = self.make_env("digest")
        self.scan(env)
        code, out, _ = run_cli("prompt", "purge", "--thread", THREAD,
                               "--config", str(env.config))
        self.assertEqual(code, 0)
        self.assertIn("deleted 1", out)
        store = EventStore(str(env.db))
        try:
            self.assertEqual(store.prompt_fact_count(), 0)
        finally:
            store.close()

    def test_data_purge_clears_prompt_facts(self) -> None:
        env = self.make_env("digest")
        self.scan(env)
        code, _, _ = run_cli("data", "purge", "--yes", "--config", str(env.config))
        self.assertEqual(code, 0)
        store = EventStore(str(env.db))
        try:
            self.assertEqual(store.prompt_fact_count(), 0)
        finally:
            store.close()

    def test_noncanonical_user_message_warns(self) -> None:
        env = self.make_env("digest")
        self.scan(env)
        conn = sqlite3.connect(str(env.db))
        try:
            rows = conn.execute(
                "SELECT reason FROM parse_errors WHERE kind='warning'"
            ).fetchall()
        finally:
            conn.close()
        reasons = " ".join(r[0] for r in rows)
        self.assertIn("canonical", reasons)


class TestPromptApi(unittest.TestCase):
    def setUp(self) -> None:
        import threading
        from codex_observer.config import load_config
        from codex_observer.serve import _Handler, _Server

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.env = self._env_with_digest(Path(self._tmp.name))
        run_cli("scan", "--config", str(self.env.config))
        cfg = load_config(str(self.env.config))
        self.store = EventStore(cfg.database, check_same_thread=False)
        self.addCleanup(self.store.close)
        self.server = _Server(
            ("127.0.0.1", 0), _Handler, store=self.store,
            engine=None, lock=threading.Lock(), cfg=cfg,
        )
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    @staticmethod
    def _env_with_digest(root: Path) -> fx.Env:
        env = fx.Env.create(root)
        env.config.write_text(
            env.config.read_text().replace(
                "[projects]", '[recording]\nprompt = "digest"\n\n[projects]'
            )
        )
        env.write_rollout(fx.rollout_name(THREAD), prompt_records(str(env.root)))
        return env

    def get(self, path: str) -> tuple[int, dict]:
        import urllib.error
        import urllib.request
        try:
            with urllib.request.urlopen(self.base + path) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, {"body": exc.read().decode()}

    def delete(self, path: str) -> tuple[int, dict]:
        import urllib.error
        import urllib.request
        req = urllib.request.Request(self.base + path, method="DELETE")
        try:
            with urllib.request.urlopen(req) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, {"body": exc.read().decode()}

    def test_prompt_summary_digest(self) -> None:
        status, data = self.get(f"/api/task/{THREAD}/prompt-summary")
        self.assertEqual(status, 200)
        self.assertTrue(data["recorded"])
        self.assertEqual(data["mode"], "digest")
        self.assertEqual(data["message_count"], 1)
        self.assertEqual(data["turns"][0]["turn_id"], "t-0001")
        self.assertNotIn("sk-live", json.dumps(data))

    def test_prompt_summary_missing_thread(self) -> None:
        status, data = self.get("/api/task/00000000-0000-0000-0000-000000000000/prompt-summary")
        self.assertEqual(status, 200)
        self.assertFalse(data["recorded"])
        self.assertIn("reason", data)

    def test_raw_prompt_api_unavailable(self) -> None:
        status, _ = self.get(f"/api/task/{THREAD}/prompt/t-0001")
        self.assertEqual(status, 403)

    def test_delete_prompt(self) -> None:
        status, data = self.delete(f"/api/prompt?thread_id={THREAD}")
        self.assertEqual(status, 200)
        self.assertEqual(data["deleted"], 1)
        status, data = self.get(f"/api/task/{THREAD}/prompt-summary")
        self.assertFalse(data["recorded"])

    def test_delete_prompt_requires_filter(self) -> None:
        status, _ = self.delete("/api/prompt")
        self.assertEqual(status, 400)


class TestPromptApiDisabled(unittest.TestCase):
    def test_prompt_summary_disabled_mode(self) -> None:
        import threading
        from codex_observer.config import load_config
        from codex_observer.serve import _Handler, _Server

        with tempfile.TemporaryDirectory() as tmp:
            env = fx.Env.create(Path(tmp))
            env.write_rollout(fx.rollout_name(THREAD), prompt_records(str(env.root)))
            run_cli("scan", "--config", str(env.config))
            cfg = load_config(str(env.config))
            store = EventStore(cfg.database, check_same_thread=False)
            server = _Server(
                ("127.0.0.1", 0), _Handler, store=store,
                engine=None, lock=threading.Lock(), cfg=cfg,
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                import urllib.request
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{server.server_port}"
                    f"/api/task/{THREAD}/prompt-summary"
                ) as response:
                    data = json.loads(response.read())
                self.assertEqual(data["mode"], "disabled")
                self.assertFalse(data["recorded"])
                self.assertIn("disabled", data["reason"])
            finally:
                server.shutdown()
                server.server_close()
                store.close()


class TestRawLocalMode(V33Base):
    def _raw_path(self, env: fx.Env) -> Path:
        from codex_observer.prompts import raw_store_path
        return Path(raw_store_path(str(env.db)))

    def test_raw_local_stores_body_isolated(self) -> None:
        env = self.make_env("raw_local")
        _, _, err = run_cli("scan", "--config", str(env.config))
        self.assertIn("raw_local", err)  # 启用警告（§6）
        store = EventStore(str(env.db))
        try:
            self.assertEqual(store.prompt_fact_count(), 1)
            # 主库任何表都不含原文
            conn = sqlite3.connect(str(env.db))
            try:
                for table in ("events", "prompt_facts", "diagnostics", "parse_errors"):
                    for row in conn.execute(f"SELECT * FROM {table}"):
                        self.assertNotIn(SECRET, str(tuple(row)))
            finally:
                conn.close()
        finally:
            store.close()
        # 独立隔离存储持有原文，权限为用户私有
        raw_path = self._raw_path(env)
        self.assertTrue(raw_path.exists())
        # POSIX exposes the 0600 mode bits; Windows enforces privacy through
        # ACLs and does not provide a meaningful chmod mode projection.
        if sys.platform != "win32":
            self.assertEqual(raw_path.stat().st_mode & 0o777, 0o600)
        from codex_observer.prompts import RawPromptStore
        raw = RawPromptStore(str(raw_path))
        try:
            rows = raw.get_by_turn(THREAD, "t-0001")
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["body"], SECRET)
        finally:
            raw.close()

    def test_prompt_show_raw_local(self) -> None:
        env = self.make_env("raw_local")
        run_cli("scan", "--config", str(env.config))
        code, out, _ = run_cli("prompt", "show", "--thread", THREAD, "--turn", "t-0001",
                               "--config", str(env.config))
        self.assertEqual(code, 0)
        self.assertIn(SECRET, out)

    def test_prompt_purge_clears_raw(self) -> None:
        env = self.make_env("raw_local")
        run_cli("scan", "--config", str(env.config))
        code, out, _ = run_cli("prompt", "purge", "--thread", THREAD,
                               "--config", str(env.config))
        self.assertEqual(code, 0)
        self.assertIn("deleted 2 raw prompts", out)
        from codex_observer.prompts import RawPromptStore
        raw = RawPromptStore(str(self._raw_path(env)))
        try:
            self.assertEqual(raw.count(), 0)
        finally:
            raw.close()

    def test_data_purge_clears_raw(self) -> None:
        env = self.make_env("raw_local")
        run_cli("scan", "--config", str(env.config))
        code, _, _ = run_cli("data", "purge", "--yes", "--config", str(env.config))
        self.assertEqual(code, 0)
        from codex_observer.prompts import RawPromptStore
        raw = RawPromptStore(str(self._raw_path(env)))
        try:
            self.assertEqual(raw.count(), 0)
        finally:
            raw.close()

    def test_retention_cleanup(self) -> None:
        from codex_observer.prompts import RawPromptStore
        env = self.make_env("raw_local")
        run_cli("scan", "--config", str(env.config))
        raw = RawPromptStore(str(self._raw_path(env)))
        try:
            self.assertEqual(raw.count(), 2)
            # 将 created_at 拨回 40 天前，30 天保留期应清理
            raw.conn.execute(
                "UPDATE prompt_raw SET created_at='2026-07-01T00:00:00Z'"
            )
            raw.conn.commit()
            self.assertEqual(raw.enforce_retention(30), 2)
            self.assertEqual(raw.count(), 0)
            # 0 = 跟随数据库生命周期，不自动清理
            raw.conn.execute(
                "INSERT INTO prompt_raw"
                "(id, dedupe_key, thread_id, turn_id, timestamp, prompt_hash, body,"
                " source, raw_file, raw_line, file_identity, created_at)"
                " VALUES('x', 'k', 't', 'u', NULL, 'h', 'b', 'rollout', 'f', 1, 'i',"
                " '2026-07-01T00:00:00Z')"
            )
            raw.conn.commit()
            self.assertEqual(raw.enforce_retention(0), 0)
            self.assertEqual(raw.count(), 1)
        finally:
            raw.close()

    def test_data_delete_before_clears_isolated_raw(self) -> None:
        env = self.make_env("raw_local")
        run_cli("scan", "--config", str(env.config))
        code, out, _ = run_cli("data", "delete", "--before", "2026-08-20", "--config", str(env.config))
        self.assertEqual(code, 0)
        self.assertIn("raw prompts 2", out)
        from codex_observer.prompts import RawPromptStore
        raw = RawPromptStore(str(self._raw_path(env)))
        try:
            self.assertEqual(raw.count(), 0)
        finally:
            raw.close()

    def test_rescan_idempotent_raw(self) -> None:
        env = self.make_env("raw_local")
        run_cli("scan", "--config", str(env.config))
        run_cli("scan", "--config", str(env.config))
        from codex_observer.prompts import RawPromptStore
        raw = RawPromptStore(str(self._raw_path(env)))
        try:
            self.assertEqual(raw.count(), 2)
        finally:
            raw.close()


class TestRawLocalApi(unittest.TestCase):
    def test_raw_prompt_api(self) -> None:
        import threading
        from codex_observer.config import load_config
        from codex_observer.serve import _Handler, _Server

        with tempfile.TemporaryDirectory() as tmp:
            env = fx.Env.create(Path(tmp))
            env.config.write_text(
                env.config.read_text().replace(
                    "[projects]", '[recording]\nprompt = "raw_local"\n\n[projects]'
                )
            )
            env.write_rollout(fx.rollout_name(THREAD), prompt_records(str(env.root)))
            run_cli("scan", "--config", str(env.config))
            cfg = load_config(str(env.config))
            store = EventStore(cfg.database, check_same_thread=False)
            server = _Server(
                ("127.0.0.1", 0), _Handler, store=store,
                engine=None, lock=threading.Lock(), cfg=cfg,
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                import urllib.request

                def get(path: str) -> dict:
                    with urllib.request.urlopen(
                        f"http://127.0.0.1:{server.server_port}{path}"
                    ) as response:
                        return json.loads(response.read())

                summary = get(f"/api/task/{THREAD}/prompt-summary")
                self.assertEqual(summary["mode"], "raw_local")
                self.assertTrue(summary["raw_available"])
                raw = get(f"/api/task/{THREAD}/prompt/t-0001")
                self.assertEqual(raw["prompts"][0]["body"], SECRET)
                # 删除后不可通过 API 恢复（§6）
                import urllib.error
                req = urllib.request.Request(
                    f"http://127.0.0.1:{server.server_port}/api/prompt?thread_id={THREAD}",
                    method="DELETE",
                )
                with urllib.request.urlopen(req) as response:
                    deleted = json.loads(response.read())
                self.assertEqual(deleted["raw_deleted"], 2)
                try:
                    get(f"/api/task/{THREAD}/prompt/t-0001")
                    self.fail("expected 404 after delete")
                except urllib.error.HTTPError as exc:
                    self.assertEqual(exc.code, 404)
            finally:
                server.shutdown()
                server.server_close()
                store.close()


class TestConfigValidation(unittest.TestCase):
    def test_invalid_prompt_mode_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = fx.Env.create(Path(tmp))
            env.config.write_text(
                env.config.read_text().replace(
                    "[projects]", '[recording]\nprompt = "bogus"\n\n[projects]'
                )
            )
            code, _, err = run_cli("status", "--config", str(env.config))
            self.assertEqual(code, 1)
            self.assertIn("recording.prompt", err)


if __name__ == "__main__":
    unittest.main()
