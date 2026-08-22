"""P2-A 验收：logs_2.sqlite 只读适配器（PHASE-2-PLAN §8 第一切片）。

覆盖：安全读、三元组游标、幂等重扫、追加、替换恢复、时间轴回退、
源缺失警告、--source 过滤、--full 双源同事务重建、只读无副作用、
隐私（正文哨兵不落库）、版本闸覆盖诊断、诊断空壳幂等、status 输出。

运行：PYTHONPATH=src python3.11 -m unittest discover -s tests -t . -v
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from codex_observer import PARSER_VERSION  # noqa: E402
from codex_observer.model import Diagnostic  # noqa: E402
from codex_observer.sources.logs import file_identity  # noqa: E402
from codex_observer.store import EventStore  # noqa: E402
from tests import fixtures as fx  # noqa: E402
from tests.test_acceptance import AcceptanceBase, db_count, db_rows, run_cli  # noqa: E402

BASE_TS = 1_755_000_000  # epoch 秒


def make_rows(n: int, start_id: int = 1, target: str = "codex_core::other") -> list[dict]:
    return [
        fx.log_row(i, BASE_TS + i, target, level="INFO", ts_nanos=i * 1000)
        for i in range(start_id, start_id + n)
    ]


def source_cursor(db: Path, name: str = "logs"):
    rows = db_rows(db, "SELECT * FROM source_cursors WHERE source_name=?", (name,))
    return rows[0] if rows else None


class TestLogsScanBasic(AcceptanceBase):
    def test_logs_scan_counts_and_empty_diagnostics(self) -> None:
        env = self.make_env()
        fx.write_logs_db(env.logs_db, make_rows(5))
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertIn("logs: 5 rows read, 5 total", out)
        self.assertIn("diagnostics: 0 inserted", out)
        cur = source_cursor(env.db)
        self.assertIsNotNone(cur)
        self.assertEqual(cur["rows_read"], 5)
        self.assertEqual(cur["last_row_id"], 5)
        self.assertEqual(cur["context_version"], PARSER_VERSION)
        self.assertEqual(db_count(env.db, "diagnostics"), 0)

    def test_incremental_append(self) -> None:
        env = self.make_env()
        fx.write_logs_db(env.logs_db, make_rows(5))
        run_cli("scan", "--config", str(env.config))
        fx.append_logs_db(env.logs_db, make_rows(3, start_id=6))
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertIn("logs: 3 rows read, 8 total", out)
        self.assertEqual(source_cursor(env.db)["rows_read"], 8)

    def test_idempotent_rescan(self) -> None:
        env = self.make_env()
        fx.write_logs_db(env.logs_db, make_rows(5))
        run_cli("scan", "--config", str(env.config))
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertIn("logs: 0 rows read, 5 total", out)
        self.assertEqual(source_cursor(env.db)["rows_read"], 5)

    def test_cursor_triple_tiebreak(self) -> None:
        """同 ts 同 ts_nanos 靠 id 决胜；游标恢复不重不漏。"""
        env = self.make_env()
        rows = [
            fx.log_row(1, BASE_TS, "t", ts_nanos=5),
            fx.log_row(2, BASE_TS, "t", ts_nanos=5),
            fx.log_row(3, BASE_TS, "t", ts_nanos=7),
        ]
        fx.write_logs_db(env.logs_db, rows)
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertIn("logs: 3 rows read, 3 total", out)
        # 同 (ts, nanos) 追加 id=4 → 恰好多读 1 行
        fx.append_logs_db(env.logs_db, [fx.log_row(4, BASE_TS, "t", ts_nanos=7)])
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertIn("logs: 1 rows read, 4 total", out)
        # 乱序追加更早的 ts（id=5, ts 更早）→ 游标不回退，0 新行
        fx.append_logs_db(env.logs_db, [fx.log_row(5, BASE_TS - 10, "t", ts_nanos=1)])
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertIn("logs: 0 rows read, 4 total", out)


class TestLogsScanRecovery(AcceptanceBase):
    def test_replacement_rescans_from_zero(self) -> None:
        env = self.make_env()
        fx.write_logs_db(env.logs_db, make_rows(5))
        run_cli("scan", "--config", str(env.config))
        self.assertEqual(source_cursor(env.db)["rows_read"], 5)
        fx.replace_logs_db(env.logs_db, make_rows(2))  # 新 inode → 新身份
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertIn("源文件已替换", out)
        cur = source_cursor(env.db)
        self.assertEqual(cur["rows_read"], 2)  # 重扫后重置
        self.assertEqual(cur["last_row_id"], 2)

    def test_timeline_regression_rescans(self) -> None:
        """库尾 < 游标（同身份被截断/重建）→ 从 0 重扫。"""
        env = self.make_env()
        fx.write_logs_db(env.logs_db, make_rows(3))
        run_cli("scan", "--config", str(env.config))
        # 手工把游标拨到遥远未来（身份不变），模拟时间轴回退
        with EventStore(str(env.db)) as store:
            store.set_source_cursor(
                "logs", file_identity(str(env.logs_db)),
                BASE_TS + 10_000, 0, 999, 999, PARSER_VERSION,
            )
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertIn("时间轴回退", out)
        self.assertEqual(source_cursor(env.db)["rows_read"], 3)

    def test_missing_logs_warns_exit2(self) -> None:
        env = self.make_env()
        env.logs_db.unlink()
        env.write_rollout(fx.rollout_name(fx.F1_THREAD), fx.f1_records(str(env.root)))
        code, out, err = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 2, out)
        self.assertIn("logs 源不可用", err)
        # rollout 源不受影响，照常落库
        self.assertIn("10 inserted", out)
        self.assertIsNone(source_cursor(env.db))

    def test_full_rebuilds_both_sources(self) -> None:
        env = self.make_env()
        fx.write_logs_db(env.logs_db, make_rows(5))
        env.write_rollout(fx.rollout_name(fx.F1_THREAD), fx.f1_records(str(env.root)))
        run_cli("scan", "--config", str(env.config))
        fx.append_logs_db(env.logs_db, make_rows(3, start_id=6))
        code, out, _ = run_cli("scan", "--full", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertIn("logs: 8 rows read, 8 total", out)  # 从 0 重扫
        self.assertIn("10 inserted", out)  # rollout 全量重建
        self.assertEqual(source_cursor(env.db)["rows_read"], 8)
        self.assertEqual(db_count(env.db, "diagnostics"), 0)
        # full 后重扫幂等
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertIn("logs: 0 rows read, 8 total", out)


class TestSourceFilter(AcceptanceBase):
    def _env_with_both(self):
        env = self.make_env()
        fx.write_logs_db(env.logs_db, make_rows(5))
        env.write_rollout(fx.rollout_name(fx.F1_THREAD), fx.f1_records(str(env.root)))
        return env

    def test_source_rollout_only(self) -> None:
        env = self._env_with_both()
        code, out, _ = run_cli("scan", "--source", "rollout", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertIn("10 inserted", out)
        self.assertNotIn("logs:", out)
        self.assertIsNone(source_cursor(env.db))  # logs 未触碰

    def test_source_logs_only(self) -> None:
        env = self._env_with_both()
        code, out, _ = run_cli("scan", "--source", "logs", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertIn("logs: 5 rows read, 5 total", out)
        self.assertNotIn("events:", out)
        self.assertEqual(db_count(env.db, "events"), 0)  # rollout 未触碰


class TestReadonlyAndPrivacy(AcceptanceBase):
    def test_readonly_no_side_effects(self) -> None:
        env = self.make_env()
        fx.write_logs_db(env.logs_db, make_rows(20))
        before_bytes = env.logs_db.read_bytes()
        before_hash = hashlib.sha256(before_bytes).hexdigest()
        before_mtime = os.stat(env.logs_db).st_mtime_ns
        code, _, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0)
        # 源文件字节与 mtime 不变；不产生 WAL/SHM/journal 伴生文件
        self.assertEqual(hashlib.sha256(env.logs_db.read_bytes()).hexdigest(), before_hash)
        self.assertEqual(os.stat(env.logs_db).st_mtime_ns, before_mtime)
        siblings = {p.name for p in env.root.iterdir()}
        for name in siblings:
            self.assertFalse(
                name.startswith("logs_2.sqlite-"),
                f"出现伴生文件 {name}（WAL/SHM/journal）",
            )

    def test_privacy_no_body_leak(self) -> None:
        env = self.make_env()
        rows = [
            fx.log_row(i, BASE_TS + i, "codex_core::responses_retry",
                       level="WARN", body=f"SECRET_BODY_SENTINEL_{i}")
            for i in range(1, 6)
        ]
        fx.write_logs_db(env.logs_db, rows)
        code, _, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0)
        text = env.read_events_text()
        self.assertNotIn("SECRET_BODY_SENTINEL", text)
        self.assertNotIn("feedback_log_body", text)


class TestDiagnosticsShell(AcceptanceBase):
    def _sample_diag(self, row_id: int = 7) -> Diagnostic:
        return Diagnostic(
            diagnostic_kind="retry_observed",
            evidence_level="unlinked",
            status="observed",
            raw_source="logs_2",
            raw_table="logs",
            raw_row_id=row_id,
            source_identity="1:2",
            parser_version=PARSER_VERSION,
        )

    def test_diagnostics_shell_roundtrip(self) -> None:
        env = self.make_env()
        fx.write_logs_db(env.logs_db, make_rows(3))
        diag = self._sample_diag()
        with EventStore(str(env.db)) as store:
            ins, skip = store.insert_diagnostics([diag])
            self.assertEqual((ins, skip), (1, 0))
            # 同一 source+source_ref+kind+version：换 id 也幂等
            again = self._sample_diag()
            self.assertEqual(diag.dedupe_key(), again.dedupe_key())
            ins, skip = store.insert_diagnostics([again])
            self.assertEqual((ins, skip), (0, 1))
        row = db_rows(env.db, "SELECT * FROM diagnostics")[0]
        ref = json.loads(row["raw_ref"])
        self.assertEqual(ref["source"], "logs_2")
        self.assertEqual(ref["kind"], "sqlite")
        self.assertEqual(ref["row_id"], 7)
        self.assertNotIn("/", ref["file"])
        self.assertNotIn("\\", ref["file"])

    def test_version_gate_covers_diagnostics(self) -> None:
        env = self.make_env()
        fx.write_logs_db(env.logs_db, make_rows(3))
        old = Diagnostic(
            diagnostic_kind="quality",
            evidence_level="unlinked",
            status="unknown",
            raw_source="logs_2",
            raw_table="logs",
            raw_row_id=1,
            source_identity="1:2",
            parser_version="0.3.0",
        )
        with EventStore(str(env.db)) as store:
            store.insert_diagnostics([old])
        code, _, err = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 1)
        self.assertIn("--full", err)
        code, _, _ = run_cli("scan", "--full", "--config", str(env.config))
        self.assertEqual(code, 0)
        self.assertEqual(db_count(env.db, "diagnostics"), 0)  # 旧诊断已随 full 清除


class TestStatusAndSchema(AcceptanceBase):
    def test_data_list_includes_both_source_tables(self) -> None:
        env = self.make_env()
        fx.write_logs_db(env.logs_db, make_rows(1))
        code, out, _ = run_cli("scan", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        code, out, _ = run_cli("data", "list", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertIn("diagnostics", out)
        self.assertIn("source_cursors", out)
        self.assertIn("rollout jsonl + logs_2 sqlite", out)

    def test_status_shows_logs_health(self) -> None:
        env = self.make_env()
        fx.write_logs_db(env.logs_db, make_rows(5))
        run_cli("scan", "--config", str(env.config))
        code, out, _ = run_cli("status", "--config", str(env.config))
        self.assertEqual(code, 0, out)
        self.assertIn("logs source:", out)
        self.assertIn("logs rows read: 5", out)
        self.assertIn("diagnostics: 0", out)

    def test_raw_ref_schema_sqlite_branch(self) -> None:
        schema = json.loads((ROOT / "schemas" / "event.schema.json").read_text("utf-8"))
        branches = schema["properties"]["raw_ref"]["oneOf"]
        sqlite_branch = next(
            b for b in branches
            if b.get("properties", {}).get("kind", {}).get("const") == "sqlite"
        )
        self.assertEqual(sqlite_branch["properties"]["source"]["const"], "logs_2")
        pattern = sqlite_branch["properties"]["file"]["pattern"]
        self.assertRegex("logs_2.sqlite", pattern)
        self.assertNotRegex("a/b", pattern)
        self.assertNotRegex("a\\b", pattern)
        # 诊断 schema 同步冻结 sqlite 分支
        diag_schema = json.loads((ROOT / "schemas" / "diagnostic.schema.json").read_text("utf-8"))
        kinds = diag_schema["properties"]["diagnostic_kind"]["enum"]
        for kind in ("retry_observed", "failure_observed", "timeout_observed",
                     "router_error", "mcp_lifecycle", "quality"):
            self.assertIn(kind, kinds)
        ref = Diagnostic(
            diagnostic_kind="retry_observed",
            evidence_level="unlinked",
            status="observed",
            raw_source="logs_2",
            raw_table="logs",
            raw_row_id=42,
            source_identity="1:2",
            parser_version=PARSER_VERSION,
        ).to_json()["raw_ref"]
        self.assertEqual(ref["row_id"], 42)
        self.assertTrue(re.match(pattern, ref["file"]))


if __name__ == "__main__":
    unittest.main()
