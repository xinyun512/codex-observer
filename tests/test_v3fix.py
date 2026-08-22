"""V3 integration regressions: scan wiring, Browser events, cleanup and graph parents."""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from codex_observer.cli import main  # noqa: E402
from codex_observer.queries import task_graph  # noqa: E402
from codex_observer.store import EventStore  # noqa: E402
from codex_observer.watch import WatchEngine  # noqa: E402
from tests import fixtures as fx  # noqa: E402
from tests.test_phase2b import THREAD_A  # noqa: E402


class TestV3Integration(unittest.TestCase):
    def test_scan_wires_inventory_and_browser(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = fx.Env.create(Path(tmp))
            skills = fx.write_skill_fixture(Path(tmp), [fx.v3_skill_manifest("audit")])
            plugins = fx.write_plugin_fixture(Path(tmp), [fx.v3_plugin_manifest("github")])
            browser = fx.write_browser_events_fixture(Path(tmp), [fx.v3_browser_event("click")])
            env.write_rollout(fx.rollout_name(THREAD_A), fx.f1_records(str(env.root)))
            config_text = env.config.read_text()
            config_text = config_text.replace(
                "[projects]",
                f'skills = ["{skills}"]\nplugins = ["{plugins}"]\nbrowser_events = ["{browser}"]\n\n'
                f'[recording]\nbrowser = "observed"\ninventory = "enabled"\n\n[projects]'
            )
            env.config.write_text(config_text)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertIn(main(["scan", "--config", str(env.config)]), (0, 2))
            store = EventStore(str(env.db))
            try:
                self.assertEqual(store.capability_count(), 2)
                browser_rows = store.query("SELECT tool_name, tool_kind FROM events WHERE source='browser'")
                self.assertEqual(len(browser_rows), 1)
                self.assertEqual(browser_rows[0]["tool_name"], "browser:click")
            finally:
                store.close()

    def test_graph_contains_turn_parent_nodes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = fx.Env.create(Path(tmp))
            env.write_rollout(fx.rollout_name(THREAD_A), fx.f1_records(str(env.root)))
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                main(["scan", "--config", str(env.config)])
            store = EventStore(str(env.db))
            try:
                graph = task_graph(store, THREAD_A)
                node_ids = {node["id"] for node in graph["nodes"]}
                self.assertTrue(all(edge["from"] in node_ids for edge in graph["edges"] if edge["type"] == "parent_child"))
            finally:
                store.close()

    def test_recording_switches_are_respected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = fx.Env.create(Path(tmp))
            skills = fx.write_skill_fixture(Path(tmp), [fx.v3_skill_manifest("audit")])
            browser = fx.write_browser_events_fixture(Path(tmp), [fx.v3_browser_event("click")])
            env.config.write_text(env.config.read_text().replace(
                "[projects]", f'skills = ["{skills}"]\nbrowser_events = ["{browser}"]\n\n'
                '[recording]\nbrowser = "disabled"\ninventory = "disabled"\n\n[projects]'))
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                main(["scan", "--config", str(env.config)])
            store = EventStore(str(env.db))
            try:
                self.assertEqual(store.capability_count(), 0)
                self.assertEqual(store.count("events"), 0)
            finally:
                store.close()

    def test_delete_clears_v3_derived_tables(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = fx.Env.create(Path(tmp))
            skills = fx.write_skill_fixture(Path(tmp), [fx.v3_skill_manifest("audit")])
            env.config.write_text(env.config.read_text().replace("[projects]", f'skills = ["{skills}"]\n\n[projects]'))
            env.write_rollout(fx.rollout_name(THREAD_A), fx.f1_records(str(env.root)))
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                main(["scan", "--config", str(env.config)])
            store = EventStore(str(env.db))
            try:
                self.assertGreater(store.capability_count(), 0)
                store.delete_before("9999-01-01T00:00:00Z")
                self.assertEqual(store.capability_count(), 0)
                self.assertEqual(store.count("source_probe_reports"), 0)
            finally:
                store.close()

    def test_browser_replacement_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = fx.Env.create(root)
            browser = fx.write_browser_events_fixture(root, [fx.v3_browser_event("click")])
            store = EventStore(str(env.db))
            try:
                from codex_observer.sources.browser import scan_browser_events
                scan_browser_events(store, [str(browser)])
                self.assertEqual(store.count("events"), 1)
                replacement = browser / "replacement.jsonl"
                replacement.write_text(json.dumps(fx.v3_browser_event("goto")) + "\n")
                os.replace(replacement, browser / "events.jsonl")
                scan_browser_events(store, [str(browser)])
                rows = store.query("SELECT tool_name FROM events WHERE source='browser'")
                self.assertEqual([r["tool_name"] for r in rows], ["browser:goto"])
            finally:
                store.close()

    def test_browser_same_filename_in_two_directories_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = fx.write_browser_events_fixture(root / "one", [fx.v3_browser_event("click")])
            second = fx.write_browser_events_fixture(root / "two", [fx.v3_browser_event("goto")])
            store = EventStore(str(root / "observer.sqlite"))
            try:
                from codex_observer.sources.browser import scan_browser_events
                scan_browser_events(store, [str(first), str(second)])
                rows = store.query("SELECT tool_name FROM events WHERE source='browser' ORDER BY tool_name")
                self.assertEqual([r["tool_name"] for r in rows], ["browser:click", "browser:goto"])
            finally:
                store.close()

    def test_watch_fingerprint_tracks_manifest_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = fx.Env.create(root)
            skills = fx.write_skill_fixture(root, [fx.v3_skill_manifest("audit")])
            cfg = __import__("codex_observer.config", fromlist=["load_config"]).load_config(str(env.config))
            cfg.sources_skills = [str(skills)]
            store = EventStore(str(env.db))
            try:
                engine = WatchEngine(store, cfg, source="rollout")
                first = engine._fingerprint()
                manifest = skills / "audit" / "manifest.json"
                data = json.loads(manifest.read_text())
                data["version"] = "2.0.0"
                manifest.write_text(json.dumps(data))
                self.assertNotEqual(first, engine._fingerprint())
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
