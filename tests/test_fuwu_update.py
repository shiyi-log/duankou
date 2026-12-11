import hashlib
import io
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import call, patch

from fuwu_launch_agent import LaunchAgentError
from fuwu_update import Installation, REQUIRED_FILES, UpdateError


class TestCatalog:
    def latest(self):
        return self.version("1.0.3")

    def version(self, version):
        return {"version": version}

    def download(self, release, destination):
        with tarfile.open(destination, "w:gz") as archive:
            for name in sorted(REQUIRED_FILES):
                content = (release["version"] + "\n").encode() if name == "VERSION" else b"test"
                member = tarfile.TarInfo(name)
                member.size = len(content)
                archive.addfile(member, io.BytesIO(content))
        return hashlib.sha256(release["version"].encode()).hexdigest()


class FuwuUpdateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.installation = Installation(self.folder / "installation")
        self.catalog = TestCatalog()

    def test_upgrade_and_downgrade_preserve_external_registry_and_ignore_older_stable_pointer(self):
        registry = self.folder / "registry.json"
        registry.write_bytes(b'{"projects":{"demo":{"ports":[5123]}}}')
        self.installation.change(self.catalog, "install", "1.0.2")
        self.installation.change(self.catalog, "upgrade")
        self.assertEqual(self.installation.active_version(), "1.0.3")
        with patch.object(self.catalog, "latest", return_value={"version": "1.0.2"}):
            self.assertIn("无需升级", self.installation.change(self.catalog, "upgrade"))
        self.assertEqual(self.installation.active_version(), "1.0.3")
        self.installation.change(self.catalog, "downgrade", "1.0.2")
        self.assertEqual(self.installation.active_version(), "1.0.2")
        self.assertEqual(registry.read_bytes(), b'{"projects":{"demo":{"ports":[5123]}}}')
        with self.assertRaisesRegex(UpdateError, "必须低于"):
            self.installation.change(self.catalog, "downgrade", "1.0.3")

    def test_unsafe_update_archive_keeps_current_version(self):
        self.installation.change(self.catalog, "install", "1.0.2")

        def download(_release, destination):
            with tarfile.open(destination, "w:gz") as archive:
                archive.addfile(tarfile.TarInfo("../outside"))
            return "invalid"

        with patch.object(self.catalog, "download", side_effect=download):
            with self.assertRaisesRegex(UpdateError, "无效"):
                self.installation.change(self.catalog, "upgrade")
        self.assertEqual(self.installation.active_version(), "1.0.2")
        self.assertFalse((self.installation.releases / "1.0.3").exists())
        self.assertFalse((self.installation.root / "outside").exists())

    def test_modified_historical_version_is_not_activated(self):
        self.installation.change(self.catalog, "install", "1.0.2")
        self.installation.change(self.catalog, "upgrade")
        (self.installation.releases / "1.0.2" / "server.py").write_bytes(b"corrupt")
        with self.assertRaisesRegex(UpdateError, "与 Fuwu 制品不一致"):
            self.installation.change(self.catalog, "downgrade", "1.0.2")
        self.assertEqual(self.installation.active_version(), "1.0.3")

    def test_interrupted_switch_restores_previous_link(self):
        self.installation.change(self.catalog, "install", "1.0.2")
        set_active = self.installation._set_active

        def interrupt_after_switch(version):
            set_active(version)
            if version == "1.0.3":
                raise KeyboardInterrupt()

        with patch.object(self.installation, "_set_active", side_effect=interrupt_after_switch):
            with self.assertRaisesRegex(UpdateError, "已恢复原状态 1.0.2"):
                self.installation.change(self.catalog, "upgrade")
        self.assertEqual(self.installation.active_version(), "1.0.2")

    @patch("fuwu_update.LaunchAgent")
    def test_failed_restart_restores_and_restarts_previous_version(self, launch_agent):
        self.installation.change(self.catalog, "install", "1.0.2")
        self.installation.agent_file.write_text("com.example.duankou\n", encoding="utf-8")
        restart = launch_agent.return_value.restart

        def check_active(expected):
            self.assertEqual(self.installation.active_version(), expected)
            if expected == "1.0.3":
                raise LaunchAgentError("健康检查失败")

        restart.side_effect = check_active
        with self.assertRaisesRegex(UpdateError, "已恢复原状态 1.0.2"):
            self.installation.change(self.catalog, "upgrade")
        self.assertEqual(self.installation.active_version(), "1.0.2")
        self.assertEqual(restart.call_args_list, [call("1.0.3"), call("1.0.2")])


if __name__ == "__main__":
    unittest.main()
