"""V3.3-D 验收封版：旧库迁移、幂等重扫、零读取断言、隐私横扫（PRD-V3.3 §7/§8）。"""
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

from codex_observer import PARSER_VERSION  # noqa: E402
from codex_observer.cli import main  # noqa: E402
from codex_observer.store import SCHEMA, EventStore  # noqa: E402
from tests import fixtures as fx  # noqa: E402
from tests.test_v33 import SECRET, THREAD, prompt_records, run_cli  # noqa: E402


def _make_env(root: Path, prompt: str | None = None) -> fx.Env:
    env = fx.Env.create(root)
    if prompt is not None:
        env.config.write_text(
            env.config.read_text().replace(
                "[projects]", f'[recording]\nprompt = "{prompt}"\n\n[projects]'
            )
        )
    env.write_rollout(fx.rollout_name(THREAD), prompt_records(str(env.root)))
    return env


def _scan(env: fx.Env) -> tuple[int, str, str]:
    code, out, err = run_cli("scan", "--config", str(env.config))
    assert code in (0, 2)
    return code, out, err


def _old_schema() -> str:
    """模拟 V3.3 之前的库结构（无 prompt_facts 表）。"""
    marker = "-- V3.3-A：Prompt 脱敏摘要事实"
    return SCHEMA[: SCHEMA.index(marker)]


class _Engine:
    ticks = 1
    scans = 1
    last_tick_at = "2026-08-19T09:00:00Z"
    last_tick_ok = True
    last_warning = None


class TestOldDbMigration(unittest.TestCase):
    def test_old_db_opens_and_scans(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = _make_env(Path(tmp), "digest")
            # 先用旧结构建库并写入一条旧事件
            conn = sqlite3.connect(str(env.db))
            conn.executescript(_old_schema())
            conn.execute(
                "INSERT INTO events(id, dedupe_key, timestamp, source, event_type, status,"
                " confidence, parser_version, timestamp_confidence, file_identity,"
                " pair_scope, scanned_at)"
                " VALUES('legacy', 'legacy-dk', '2026-08-19T09:00:00.000Z', 'rollout',"
                " 'session_started', 'unknown', 1.0, ?, 'high', 'legacy:1', 'legacy',"
                " '2026-08-19T09:00:00.000Z')",
                (PARSER_VERSION,),
            )
            conn.commit()
            conn.close()
            # 打开即迁移：prompt_facts 表被创建，旧数据不动
            store = EventStore(str(env.db))
            try:
                tables = {
                    r[0] for r in store.query(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                self.assertIn("prompt_facts", tables)
                self.assertEqual(store.prompt_fact_count(), 0)
            finally:
                store.close()
            # 迁移后扫描/重扫幂等
            _scan(env)
            _scan(env)
            store = EventStore(str(env.db))
            try:
                self.assertEqual(store.prompt_fact_count(), 1)
                self.assertEqual(
                    store.query("SELECT COUNT(*) AS n FROM events WHERE id='legacy'")[0]["n"],
                    1,
                )
            finally:
                store.close()


class TestZeroReadAssertion(unittest.TestCase):
    def test_disabled_never_touches_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = _make_env(Path(tmp))  # 默认 disabled
            code, out, err = _scan(env)
            self.assertNotIn(SECRET, out + err)
            self.assertNotIn("prompt facts", out)
            # 整库字节级断言：正文与敏感片段不出现在任何页中
            blob = Path(env.db).read_bytes()
            self.assertNotIn(b"sk-live", blob)
            self.assertNotIn("SECRET".encode(), blob)
            conn = sqlite3.connect(str(env.db))
            try:
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM prompt_facts").fetchone()[0], 0
                )
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) FROM parse_errors WHERE reason LIKE '%prompt%'"
                        " OR reason LIKE '%message%'"
                    ).fetchone()[0],
                    0,
                )
            finally:
                conn.close()


class TestPrivacySweep(unittest.TestCase):
    """digest/raw_local 下，导出、搜索、普通 API 与 CLI 输出均不出现 prompt 正文。"""

    SENTINELS = ("sk-live", "example.com")

    def _assert_clean(self, text: str, where: str) -> None:
        for s in self.SENTINELS:
            self.assertNotIn(s, text, f"{where} 泄露了 {s}")

    def _sweep(self, env: fx.Env) -> None:
        cfg = ["--config", str(env.config)]
        cli_outputs = [
            ("export", "--format", "json", "--today"),
            ("export", "--format", "csv", "--today"),
            ("export", "--format", "markdown", "--today"),
            ("events", "list"),
            ("thread", "show", THREAD),
            ("thread", "trace", THREAD),
            ("diagnostics", "list"),
            ("prompt", "list", "--thread", THREAD, "--json"),
            ("quality", "report", "--json"),
            ("data", "list"),
            ("status",),
        ]
        for argv in cli_outputs:
            code, out, err = run_cli(*argv, *cfg)
            self.assertIn(code, (0, 2), f"{argv} 失败: {err}")
            self._assert_clean(out + err, " ".join(argv))
        # 主库文件字节级断言（digest 事实只含哈希与标签）
        self._assert_clean(Path(env.db).read_bytes().decode("latin-1"), "observer db bytes")

    def test_digest_sweep(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = _make_env(Path(tmp), "digest")
            _scan(env)
            self._sweep(env)
            # digest 结构标签存在且只含布尔/计数
            conn = sqlite3.connect(str(env.db))
            try:
                row = conn.execute("SELECT structure_json FROM prompt_facts").fetchone()
            finally:
                conn.close()
            structure = json.loads(row[0])
            self.assertEqual(structure["sensitive"].get("api_key"), 1)
            self._assert_clean(row[0], "structure_json")

    def test_raw_local_sweep(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = _make_env(Path(tmp), "raw_local")
            _scan(env)
            self._sweep(env)  # 普通 CLI/导出仍干净（原文只在独立库与 prompt show）
            # 搜索 API 不覆盖原文
            import threading
            import urllib.request
            from codex_observer.config import load_config
            from codex_observer.serve import _Handler, _Server

            cfg = load_config(str(env.config))
            store = EventStore(cfg.database, check_same_thread=False)
            server = _Server(
                ("127.0.0.1", 0), _Handler, store=store,
                engine=_Engine(), lock=threading.Lock(), cfg=cfg,
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{server.server_port}"

                def get(path: str) -> str:
                    with urllib.request.urlopen(base + path) as response:
                        return response.read().decode()

                self._assert_clean(get("/api/search?q=api_key"), "search api")
                self._assert_clean(get(f"/api/task/{THREAD}"), "task api")
                self._assert_clean(get(f"/api/task/{THREAD}/prompt-summary"), "summary api")
                self._assert_clean(get("/api/summary"), "summary")
                self._assert_clean(get("/"), "index page")
            finally:
                server.shutdown()
                server.server_close()
                store.close()
            # prompt show 是唯一能看原文的出口
            code, out, _ = run_cli("prompt", "show", "--thread", THREAD, "--turn", "t-0001",
                                   "--config", str(env.config))
            self.assertEqual(code, 0)
            self.assertIn(SECRET, out)


class TestFullIdempotency(unittest.TestCase):
    def test_repeated_scans_all_modes(self) -> None:
        for mode in (None, "digest", "raw_local"):
            with tempfile.TemporaryDirectory() as tmp:
                env = _make_env(Path(tmp), mode)
                _scan(env)
                _scan(env)
                _scan(env)
                store = EventStore(str(env.db))
                try:
                    events = store.count("events")
                    facts = store.prompt_fact_count()
                finally:
                    store.close()
                _scan(env)
                store = EventStore(str(env.db))
                try:
                    self.assertEqual(store.count("events"), events)
                    self.assertEqual(store.prompt_fact_count(), facts)
                finally:
                    store.close()
                expected_facts = 0 if mode is None else 1
                self.assertEqual(facts, expected_facts)


if __name__ == "__main__":
    unittest.main()
