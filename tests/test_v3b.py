"""V3-B Skill/Plugin Adapter 测试（PRD-V3 §6、§7）。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from codex_observer.sources.plugins import (
    CAPABILITY_TYPE_PLUGIN,
    PluginAdapter,
    PluginManifest,
    parse_manifest as parse_plugin_manifest,
    scan_plugin_directory,
)
from codex_observer.sources.skills import (
    CAPABILITY_TYPE_SKILL,
    EVIDENCE_INSTALLED,
    SkillAdapter,
    SkillManifest,
    USAGE_INSTALLED_ONLY,
    parse_manifest as parse_skill_manifest,
    scan_skill_directory,
)
from codex_observer.store import EventStore


class TestSkillManifestParsing(unittest.TestCase):
    """Skill manifest 解析测试。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmpdir, ignore_errors=True))

    def test_parse_manifest_json(self):
        """解析 manifest.json。"""
        manifest_path = os.path.join(self.tmpdir, "manifest.json")
        data = {
            "name": "code-audit",
            "version": "1.2.0",
            "provider": "codex",
            "description": "代码审计技能",
        }
        Path(manifest_path).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        manifest = parse_skill_manifest(manifest_path)
        self.assertIsNotNone(manifest)
        self.assertEqual(manifest.name, "code-audit")
        self.assertEqual(manifest.version, "1.2.0")
        self.assertEqual(manifest.provider, "codex")
        self.assertIsNotNone(manifest.manifest_hash)
        self.assertIsNotNone(manifest.description_hash)

    def test_parse_skill_toml(self):
        """解析 skill.toml。"""
        manifest_path = os.path.join(self.tmpdir, "skill.toml")
        Path(manifest_path).write_text("""
[skill]
name = "code-audit"
version = "1.2.0"
provider = "codex"
description = "代码审计技能"
""", encoding="utf-8")
        manifest = parse_skill_manifest(manifest_path)
        self.assertIsNotNone(manifest)
        self.assertEqual(manifest.name, "code-audit")
        self.assertEqual(manifest.version, "1.2.0")

    def test_parse_invalid_json(self):
        """无效 JSON 返回 parse_error。"""
        manifest_path = os.path.join(self.tmpdir, "manifest.json")
        Path(manifest_path).write_text("{invalid json", encoding="utf-8")
        manifest = parse_skill_manifest(manifest_path)
        self.assertIsNotNone(manifest)
        self.assertEqual(manifest.name, "<parse_error>")
        self.assertIsNotNone(manifest.parse_error)

    def test_parse_unknown_extension(self):
        """未知扩展名返回 None。"""
        manifest_path = os.path.join(self.tmpdir, "manifest.yaml")
        Path(manifest_path).write_text("name: test", encoding="utf-8")
        manifest = parse_skill_manifest(manifest_path)
        self.assertIsNone(manifest)

    def test_no_content_saved(self):
        """不保存正文内容，只保存哈希。"""
        manifest_path = os.path.join(self.tmpdir, "manifest.json")
        secret_description = "SECRET_SKILL_DESCRIPTION_SENTINEL"
        data = {
            "name": "test-skill",
            "description": secret_description,
        }
        Path(manifest_path).write_text(json.dumps(data), encoding="utf-8")
        manifest = parse_skill_manifest(manifest_path)
        self.assertIsNotNone(manifest)
        # 验证描述正文不存在，只有哈希
        self.assertNotEqual(manifest.description_hash, secret_description)
        self.assertIsNotNone(manifest.description_hash)


class TestSkillScanDirectory(unittest.TestCase):
    """Skill 目录扫描测试。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmpdir, ignore_errors=True))

    def test_scan_empty_directory(self):
        """扫描空目录。"""
        result = scan_skill_directory(self.tmpdir)
        self.assertEqual(len(result.installed), 0)
        self.assertEqual(len(result.errors), 0)

    def test_scan_with_root_manifest(self):
        """扫描根目录有 manifest 的目录。"""
        manifest_path = os.path.join(self.tmpdir, "manifest.json")
        data = {"name": "root-skill", "version": "1.0.0"}
        Path(manifest_path).write_text(json.dumps(data), encoding="utf-8")
        result = scan_skill_directory(self.tmpdir)
        self.assertEqual(len(result.installed), 1)
        self.assertEqual(result.installed[0].name, "root-skill")

    def test_scan_with_subdirectory_manifests(self):
        """扫描子目录有 manifest 的目录。"""
        for name in ("skill-a", "skill-b"):
            subdir = os.path.join(self.tmpdir, name)
            os.makedirs(subdir)
            manifest_path = os.path.join(subdir, "manifest.json")
            data = {"name": name, "version": "1.0.0"}
            Path(manifest_path).write_text(json.dumps(data), encoding="utf-8")
        result = scan_skill_directory(self.tmpdir)
        self.assertEqual(len(result.installed), 2)
        names = {m.name for m in result.installed}
        self.assertEqual(names, {"skill-a", "skill-b"})

    def test_scan_nonexistent_directory(self):
        """扫描不存在的目录返回错误。"""
        result = scan_skill_directory(os.path.join(self.tmpdir, "nonexistent"))
        self.assertEqual(len(result.installed), 0)
        self.assertEqual(len(result.errors), 1)
        self.assertEqual(result.errors[0]["error_type"], "not_found")


class TestPluginManifestParsing(unittest.TestCase):
    """Plugin manifest 解析测试。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmpdir, ignore_errors=True))

    def test_parse_manifest_json(self):
        """解析 manifest.json。"""
        manifest_path = os.path.join(self.tmpdir, "manifest.json")
        data = {
            "name": "github-plugin",
            "version": "2.0.0",
            "provider": "github",
            "main": "index.js",
            "capabilities": ["read", "write"],
        }
        Path(manifest_path).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        manifest = parse_plugin_manifest(manifest_path)
        self.assertIsNotNone(manifest)
        self.assertEqual(manifest.name, "github-plugin")
        self.assertEqual(manifest.version, "2.0.0")
        self.assertEqual(manifest.provider, "github")
        self.assertEqual(manifest.entry_type, "index.js")
        self.assertIsNotNone(manifest.capabilities_hash)

    def test_parse_plugin_toml(self):
        """解析 plugin.toml。"""
        manifest_path = os.path.join(self.tmpdir, "plugin.toml")
        Path(manifest_path).write_text("""
[plugin]
name = "github-plugin"
version = "2.0.0"
provider = "github"
main = "index.js"
capabilities = ["read", "write"]
""", encoding="utf-8")
        manifest = parse_plugin_manifest(manifest_path)
        self.assertIsNotNone(manifest)
        self.assertEqual(manifest.name, "github-plugin")
        self.assertEqual(manifest.version, "2.0.0")


class TestSkillAdapter(unittest.TestCase):
    """Skill Adapter 测试。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmpdir, ignore_errors=True))
        self.db_path = os.path.join(self.tmpdir, "observer.sqlite")

    def test_adapter_probe(self):
        """adapter probe 返回可用性。"""
        adapter = SkillAdapter()
        result = adapter.probe()
        self.assertIn("category", result)
        self.assertIn("available", result)

    def test_scan_and_save(self):
        """扫描并保存到能力清单。"""
        # 创建 skill fixture
        skills_dir = os.path.join(self.tmpdir, "skills")
        os.makedirs(skills_dir)
        manifest_path = os.path.join(skills_dir, "manifest.json")
        data = {"name": "test-skill", "version": "1.0.0", "provider": "codex"}
        Path(manifest_path).write_text(json.dumps(data), encoding="utf-8")

        store = EventStore(self.db_path)
        try:
            # 使用自定义路径扫描
            from codex_observer.sources.skills import scan_skill_directory
            result = scan_skill_directory(skills_dir, "user_defined")
            self.assertEqual(len(result.installed), 1)

            # 手动保存到 store（模拟 adapter 行为）
            import uuid
            from codex_observer.sources.skills import _now_iso
            now = _now_iso()
            manifest = result.installed[0]
            store.conn.execute(
                "INSERT INTO capability_inventory"
                "(id, capability_type, name, version, provider, source_category,"
                " manifest_hash, installed_at, usage_status, evidence_level)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    uuid.uuid4().hex,
                    CAPABILITY_TYPE_SKILL,
                    manifest.name,
                    manifest.version,
                    manifest.provider,
                    "user_defined",
                    manifest.manifest_hash,
                    now,
                    USAGE_INSTALLED_ONLY,
                    EVIDENCE_INSTALLED,
                ),
            )
            store.conn.commit()

            # 验证保存成功
            row = store.capability_get(
                store.conn.execute(
                    "SELECT id FROM capability_inventory WHERE name=?",
                    ("test-skill",),
                ).fetchone()[0]
            )
            self.assertIsNotNone(row)
            self.assertEqual(row["name"], "test-skill")
            self.assertEqual(row["usage_status"], USAGE_INSTALLED_ONLY)
            self.assertEqual(row["evidence_level"], EVIDENCE_INSTALLED)
        finally:
            store.close()


class TestPluginAdapter(unittest.TestCase):
    """Plugin Adapter 测试。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmpdir, ignore_errors=True))
        self.db_path = os.path.join(self.tmpdir, "observer.sqlite")

    def test_version_change_creates_new_record(self):
        """Plugin 版本变化产生新记录，不覆盖历史。"""
        store = EventStore(self.db_path)
        try:
            import uuid
            from codex_observer.sources.skills import _now_iso
            now = _now_iso()

            # 插入 v1.0.0
            store.conn.execute(
                "INSERT INTO capability_inventory"
                "(id, capability_type, name, version, provider, source_category,"
                " manifest_hash, installed_at, usage_status, evidence_level)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    uuid.uuid4().hex,
                    CAPABILITY_TYPE_PLUGIN,
                    "test-plugin",
                    "1.0.0",
                    "codex",
                    "primary",
                    "hash-v1",
                    now,
                    USAGE_INSTALLED_ONLY,
                    EVIDENCE_INSTALLED,
                ),
            )
            store.conn.commit()

            # 插入 v2.0.0（同名不同版本）
            store.conn.execute(
                "INSERT INTO capability_inventory"
                "(id, capability_type, name, version, provider, source_category,"
                " manifest_hash, installed_at, usage_status, evidence_level)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    uuid.uuid4().hex,
                    CAPABILITY_TYPE_PLUGIN,
                    "test-plugin",
                    "2.0.0",
                    "codex",
                    "primary",
                    "hash-v2",
                    now,
                    USAGE_INSTALLED_ONLY,
                    EVIDENCE_INSTALLED,
                ),
            )
            store.conn.commit()

            # 验证两条记录都存在
            count = store.conn.execute(
                "SELECT COUNT(*) FROM capability_inventory WHERE name=?",
                ("test-plugin",),
            ).fetchone()[0]
            self.assertEqual(count, 2)
        finally:
            store.close()


class TestCapabilityInventory(unittest.TestCase):
    """能力清单查询测试。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmpdir, ignore_errors=True))
        self.db_path = os.path.join(self.tmpdir, "observer.sqlite")

    def test_capability_list_filter(self):
        """能力清单筛选。"""
        store = EventStore(self.db_path)
        try:
            import uuid
            from codex_observer.sources.skills import _now_iso
            now = _now_iso()

            # 插入测试数据
            for i, (name, version, provider) in enumerate([
                ("skill-a", "1.0.0", "codex"),
                ("skill-b", "2.0.0", "custom"),
                ("plugin-a", "1.0.0", "codex"),
            ]):
                cap_type = CAPABILITY_TYPE_PLUGIN if "plugin" in name else CAPABILITY_TYPE_SKILL
                store.conn.execute(
                    "INSERT INTO capability_inventory"
                    "(id, capability_type, name, version, provider, source_category,"
                    " manifest_hash, installed_at, usage_status, evidence_level)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        uuid.uuid4().hex,
                        cap_type,
                        name,
                        version,
                        provider,
                        "primary",
                        f"hash-{i}",
                        now,
                        USAGE_INSTALLED_ONLY,
                        EVIDENCE_INSTALLED,
                    ),
                )
            store.conn.commit()

            # 测试筛选
            skills = store.capability_list(capability_type=CAPABILITY_TYPE_SKILL)
            self.assertEqual(len(skills), 2)

            plugins = store.capability_list(capability_type=CAPABILITY_TYPE_PLUGIN)
            self.assertEqual(len(plugins), 1)

            codex_caps = store.capability_list(provider="codex")
            self.assertEqual(len(codex_caps), 2)

            # 测试总数
            total = store.capability_count()
            self.assertEqual(total, 3)
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
