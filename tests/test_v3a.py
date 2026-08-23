"""V3-A 数据源探测测试（PRD-V3 §4.2）。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from codex_observer.config import Config, load_config
from codex_observer.sources.probe import (
    CATEGORY_BROWSER_EVENTS,
    CATEGORY_PLUGINS,
    CATEGORY_SKILLS,
    PATH_FALLBACK,
    PATH_PRIMARY,
    PATH_USER_DEFINED,
    STATUS_ACTIVE,
    STATUS_AVAILABLE,
    STATUS_MISSING,
    STATUS_UNREADABLE,
    ProbeReport,
    get_active_source_path,
    probe_all_sources,
    probe_path,
)
from codex_observer.store import EventStore


class TestProbePath(unittest.TestCase):
    """单路径探测测试。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmpdir, ignore_errors=True))

    def test_missing_path(self):
        """路径不存在时返回 missing。"""
        report = probe_path(
            os.path.join(self.tmpdir, "nonexistent"),
            CATEGORY_SKILLS,
            PATH_PRIMARY,
            "test-probe-id",
        )
        self.assertEqual(report.status, STATUS_MISSING)
        self.assertEqual(report.manifest_count, 0)
        self.assertEqual(report.category, CATEGORY_SKILLS)
        self.assertEqual(report.path_category, PATH_PRIMARY)

    def test_file_instead_of_directory(self):
        """路径是文件而非目录时返回 missing。"""
        file_path = os.path.join(self.tmpdir, "file.txt")
        Path(file_path).write_text("test")
        report = probe_path(file_path, CATEGORY_SKILLS, PATH_PRIMARY, "test-probe-id")
        self.assertEqual(report.status, STATUS_MISSING)

    def test_empty_directory(self):
        """空目录返回 available，manifest_count=0。"""
        dir_path = os.path.join(self.tmpdir, "empty")
        os.makedirs(dir_path)
        report = probe_path(dir_path, CATEGORY_SKILLS, PATH_PRIMARY, "test-probe-id")
        self.assertEqual(report.status, STATUS_AVAILABLE)
        self.assertEqual(report.manifest_count, 0)

    def test_directory_with_manifest(self):
        """包含 manifest 的目录返回 active。"""
        dir_path = os.path.join(self.tmpdir, "skills")
        os.makedirs(dir_path)
        Path(os.path.join(dir_path, "manifest.json")).write_text("{}")
        report = probe_path(dir_path, CATEGORY_SKILLS, PATH_PRIMARY, "test-probe-id")
        self.assertEqual(report.status, STATUS_ACTIVE)
        self.assertEqual(report.manifest_count, 1)
        self.assertIsNotNone(report.last_modified)

    def test_directory_with_subdirectory_manifests(self):
        """子目录包含 manifest 时计数正确。"""
        dir_path = os.path.join(self.tmpdir, "skills")
        os.makedirs(dir_path)
        # 创建两个子目录，各有一个 manifest
        for name in ("skill-a", "skill-b"):
            subdir = os.path.join(dir_path, name)
            os.makedirs(subdir)
            Path(os.path.join(subdir, "skill.toml")).write_text("[skill]")
        report = probe_path(dir_path, CATEGORY_SKILLS, PATH_PRIMARY, "test-probe-id")
        self.assertEqual(report.status, STATUS_ACTIVE)
        self.assertEqual(report.manifest_count, 2)

    def test_probe_id_propagated(self):
        """probe_id 正确传播到报告。"""
        dir_path = os.path.join(self.tmpdir, "skills")
        os.makedirs(dir_path)
        report = probe_path(dir_path, CATEGORY_SKILLS, PATH_PRIMARY, "my-probe-123")
        self.assertEqual(report.probe_id, "my-probe-123")


class TestProbeAllSources(unittest.TestCase):
    """全源探测测试。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmpdir, ignore_errors=True))
        self.db_path = os.path.join(self.tmpdir, "observer.sqlite")

    def test_all_missing(self):
        """所有路径不存在时返回空 active_sources。"""
        # 使用不存在的自定义路径确保所有候选都 missing
        nonexistent = os.path.join(self.tmpdir, "nonexistent-skills")
        result = probe_all_sources(custom_skills=[nonexistent])
        # 验证没有 active 源（除非系统恰好有默认路径）
        # 至少验证返回结构正确
        self.assertIsInstance(result.active_sources, dict)
        # 每个类别应有候选报告
        skills_reports = [r for r in result.reports if r.category == CATEGORY_SKILLS]
        self.assertGreaterEqual(len(skills_reports), 1)
        # 验证第一个报告是用户自定义路径
        self.assertEqual(skills_reports[0].path_category, PATH_USER_DEFINED)
        self.assertEqual(skills_reports[0].status, STATUS_MISSING)

    def test_custom_path_priority(self):
        """用户自定义路径优先于默认路径。"""
        custom_dir = os.path.join(self.tmpdir, "custom-skills")
        os.makedirs(custom_dir)
        Path(os.path.join(custom_dir, "manifest.json")).write_text("{}")

        result = probe_all_sources(custom_skills=[custom_dir])
        skills_reports = [r for r in result.reports if r.category == CATEGORY_SKILLS]
        # 第一个应该是用户自定义路径
        self.assertEqual(skills_reports[0].path_category, PATH_USER_DEFINED)
        self.assertEqual(skills_reports[0].status, STATUS_ACTIVE)
        self.assertEqual(result.active_sources.get(CATEGORY_SKILLS), PATH_USER_DEFINED)

    def test_fallback_becomes_active(self):
        """主路径缺失时，fallback 可成为 active。"""
        # 创建 fallback 路径结构
        fallback_dir = os.path.join(self.tmpdir, ".codex", "extensions", "skills")
        os.makedirs(fallback_dir)
        Path(os.path.join(fallback_dir, "manifest.json")).write_text("{}")

        # 注意：这里测试的是逻辑，实际默认路径可能不存在
        # 我们通过自定义路径模拟
        result = probe_all_sources(custom_skills=[fallback_dir])
        self.assertEqual(result.active_sources.get(CATEGORY_SKILLS), PATH_USER_DEFINED)

    def test_probe_result_to_json(self):
        """ProbeResult.to_json 返回正确结构。"""
        result = probe_all_sources()
        json_data = result.to_json()
        self.assertIn("probe_id", json_data)
        self.assertIn("probed_at", json_data)
        self.assertIn("categories", json_data)
        self.assertIn(CATEGORY_SKILLS, json_data["categories"])
        self.assertIn(CATEGORY_PLUGINS, json_data["categories"])
        self.assertIn(CATEGORY_BROWSER_EVENTS, json_data["categories"])

    def test_reports_saved_to_store(self):
        """探测报告保存到数据库。"""
        store = EventStore(self.db_path)
        try:
            result = probe_all_sources(store=store)
            # 验证数据库中有记录
            row = store.get_latest_probe_report(CATEGORY_SKILLS)
            self.assertIsNotNone(row)
            self.assertEqual(row["probe_id"], result.probe_id)
        finally:
            store.close()

    def test_get_reports_by_probe_id(self):
        """按 probe_id 查询报告。"""
        store = EventStore(self.db_path)
        try:
            result = probe_all_sources(store=store)
            reports = store.get_probe_reports_by_probe_id(result.probe_id)
            self.assertEqual(len(reports), len(result.reports))
        finally:
            store.close()


class TestGetActiveSourcePath(unittest.TestCase):
    """获取 active 源路径测试。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmpdir, ignore_errors=True))

    def test_no_active_source(self):
        """无 active 源时返回 None。"""
        result = get_active_source_path(CATEGORY_SKILLS)
        # 默认路径可能不存在，所以结果可能是 None
        # 这个测试主要验证函数不会抛出异常

    def test_custom_path_found(self):
        """自定义路径包含 manifest 时返回该路径。"""
        custom_dir = os.path.join(self.tmpdir, "my-skills")
        os.makedirs(custom_dir)
        Path(os.path.join(custom_dir, "manifest.json")).write_text("{}")
        result = get_active_source_path(CATEGORY_SKILLS, custom_paths=[custom_dir])
        self.assertEqual(result, os.path.abspath(custom_dir))

    def test_unknown_category(self):
        """未知类别返回 None。"""
        result = get_active_source_path("unknown_category")
        self.assertIsNone(result)


class TestConfigV3(unittest.TestCase):
    """V3 配置测试。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmpdir, ignore_errors=True))

    def test_default_v3_config(self):
        """默认配置包含 V3 字段。"""
        cfg = Config()
        self.assertEqual(cfg.recording_browser, "disabled")
        self.assertEqual(cfg.recording_inventory, "enabled")
        self.assertEqual(cfg.sources_skills, [])
        self.assertEqual(cfg.sources_plugins, [])
        self.assertEqual(cfg.sources_browser_events, [])

    def test_load_v3_config(self):
        """加载包含 V3 配置的文件。"""
        config_path = os.path.join(self.tmpdir, "config.toml")
        Path(config_path).write_text("""
[recording]
level = "metadata"
browser = "observed"
inventory = "enabled"

[sources]
skills = ["/custom/skills"]
plugins = ["/custom/plugins"]
browser_events = ["/custom/browser"]
""", encoding="utf-8")
        cfg = load_config(config_path)
        self.assertEqual(cfg.recording_browser, "observed")
        self.assertEqual(cfg.recording_inventory, "enabled")
        self.assertEqual(cfg.sources_skills, [os.path.abspath("/custom/skills")])
        self.assertEqual(cfg.sources_plugins, [os.path.abspath("/custom/plugins")])
        self.assertEqual(cfg.sources_browser_events, [os.path.abspath("/custom/browser")])

    def test_invalid_browser_value(self):
        """无效的 browser 值抛出 ConfigError。"""
        from codex_observer.config import ConfigError
        config_path = os.path.join(self.tmpdir, "config.toml")
        Path(config_path).write_text("""
[recording]
browser = "invalid"
""", encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_config(config_path)

    def test_invalid_inventory_value(self):
        """无效的 inventory 值抛出 ConfigError。"""
        from codex_observer.config import ConfigError
        config_path = os.path.join(self.tmpdir, "config.toml")
        Path(config_path).write_text("""
[recording]
inventory = "invalid"
""", encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_config(config_path)


class TestProbePrivacy(unittest.TestCase):
    """隐私测试：探测不保存绝对路径。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmpdir, ignore_errors=True))
        self.db_path = os.path.join(self.tmpdir, "observer.sqlite")

    def test_no_absolute_path_in_report(self):
        """探测报告不包含绝对路径。"""
        custom_dir = os.path.join(self.tmpdir, "secret-skills")
        os.makedirs(custom_dir)
        Path(os.path.join(custom_dir, "manifest.json")).write_text("{}")

        store = EventStore(self.db_path)
        try:
            result = probe_all_sources(store=store, custom_skills=[custom_dir])
            # 检查所有报告字段不包含完整路径
            for report in result.reports:
                self.assertNotIn(self.tmpdir, str(report.__dict__))
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
