import copy
import json
import plistlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fuwu_launch_agent import LaunchAgent, LaunchAgentError


class LaunchAgentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.agent = LaunchAgent(self.root / "managed", "com.example.duankou")
        self.agent.plist = self.root / "agent.plist"
        self.legacy = self.root / "legacy" / "server.py"
        release = self.root / "managed" / "releases" / "1.0.2"
        release.mkdir(parents=True)
        (release / "server.py").touch()
        self.agent.server.parent.symlink_to("releases/1.0.2")
        self.legacy.parent.mkdir()
        self.legacy.touch()
        self.pid = 923
        self.actions = []
        self.loaded = None
        self.registry = self.root / "registry.json"
        self._record_pid(self.pid)
        launchctl = patch.object(self.agent, "_launchctl", side_effect=self.launchctl)
        registry = patch("fuwu_launch_agent.default_registry_path", return_value=self.registry)
        self.addCleanup(launchctl.stop)
        self.addCleanup(registry.stop)
        launchctl.start()
        registry.start()

    def _record_pid(self, pid):
        self.registry.write_text(json.dumps({
            "projects": {"local-port-manager": {"pid": pid, "system": True, "ports": [52521]}},
        }))

    def configure(self, server):
        config = {
            "Label": self.agent.label,
            "ProgramArguments": [sys.executable, str(server)],
            "WorkingDirectory": str(server.parent),
            "RunAtLoad": True,
            "KeepAlive": True,
            "EnvironmentVariables": {"PATH": "/usr/bin:/bin"},
            "StandardOutPath": str(self.root / "stdout.log"),
        }
        self.agent.plist.write_bytes(plistlib.dumps(config, fmt=plistlib.FMT_BINARY))
        self.agent.plist.chmod(0o640)
        self.loaded = copy.deepcopy(config)
        return config

    def launchctl(self, action, *arguments, allow_missing=False):
        if action == "print-disabled":
            return ""
        if action == "print":
            if self.loaded is None:
                return None
            arguments = self.loaded["ProgramArguments"]
            return (
                f"{self.agent.target} = {{\n\tpath = {self.agent.plist}\n\ttype = LaunchAgent\n"
                f"\tstate = running\n\tpid = {self.pid}\n\tprogram = {arguments[0]}\n"
                f"\targuments = {{\n\t\t{arguments[0]}\n\t\t{arguments[1]}\n\t}}\n"
                f"\tworking directory = {self.loaded['WorkingDirectory']}\n}}\n"
            )
        self.actions.append((action, *arguments))
        if action == "bootout":
            self.loaded = None
        if action == "bootstrap":
            if self.loaded is not None:
                raise LaunchAgentError("旧任务尚未卸载")
            self.loaded = plistlib.loads(self.agent.plist.read_bytes())
        if action == "kickstart":
            self.pid += 1
            self._record_pid(self.pid)
        return ""

    def test_restart_checks_fresh_registered_pid_and_version(self):
        self.configure(self.agent.server)
        with patch.object(self.agent, "_healthy", return_value=True) as healthy:
            self.agent.restart("1.0.2")
        self.assertEqual(self.actions, [("kickstart", "-k", self.agent.target)])
        self.assertEqual(self.pid, 924)
        healthy.assert_called_once_with(52521, "1.0.2")

    def test_restart_rejects_loaded_job_with_unexpected_entrypoint(self):
        self.configure(self.agent.server)
        self.loaded["ProgramArguments"][1] = str(self.legacy)
        with self.assertRaisesRegex(LaunchAgentError, "未加载与配置匹配"):
            self.agent.restart("1.0.2")
        self.assertEqual(self.actions, [])

    def test_adopt_changes_only_entrypoint_and_working_directory(self):
        original = self.configure(self.legacy)
        with patch.object(self.agent, "_healthy", return_value=True):
            self.agent.adopt(self.legacy, "1.0.2")
        self.assertEqual(plistlib.loads(self.agent.plist.read_bytes()), {
            **original,
            "ProgramArguments": [sys.executable, str(self.agent.server)],
            "WorkingDirectory": str(self.agent.server.parent),
        })
        self.assertEqual(self.agent.plist.stat().st_mode & 0o777, 0o640)
        self.assertEqual([item[0] for item in self.actions], ["bootout", "bootstrap", "kickstart"])

    def test_adopt_restores_exact_plist_and_legacy_job_on_failed_health(self):
        original = self.configure(self.legacy)
        original_body = self.agent.plist.read_bytes()
        clock = [0, 0, 0, 31, 100, 100, 100]
        with patch("fuwu_launch_agent.time.monotonic", side_effect=clock), \
                patch("fuwu_launch_agent.time.sleep"), \
                patch.object(self.agent, "_healthy", side_effect=[True, False, True]) as healthy:
            with self.assertRaisesRegex(LaunchAgentError, "已恢复旧服务"):
                self.agent.adopt(self.legacy, "1.0.2")
        self.assertEqual(self.loaded, original)
        self.assertEqual(self.agent.plist.read_bytes(), original_body)
        self.assertEqual([item[0] for item in self.actions], ["bootout", "bootstrap", "kickstart"] * 2)
        self.assertEqual([call.args for call in healthy.call_args_list], [
            (52521, None), (52521, "1.0.2"), (52521, None),
        ])

    def test_adopt_waits_for_delayed_unload_before_bootstrap(self):
        self.configure(self.legacy)
        unloading = False
        pending_checks = 0

        def launchctl(action, *arguments, allow_missing=False):
            nonlocal unloading, pending_checks
            if action == "bootout":
                self.actions.append((action, *arguments))
                unloading = True
                return ""
            if action == "print" and unloading:
                pending_checks += 1
                if pending_checks == 2:
                    self.loaded = None
                    unloading = False
            return self.launchctl(action, *arguments, allow_missing=allow_missing)

        with patch.object(self.agent, "_launchctl", side_effect=launchctl), \
                patch.object(self.agent, "_healthy", return_value=True), \
                patch("fuwu_launch_agent.time.sleep") as sleep:
            self.agent.adopt(self.legacy, "1.0.2")
        self.assertEqual(pending_checks, 2)
        sleep.assert_called_once_with(0.1)
        self.assertEqual([item[0] for item in self.actions], ["bootout", "bootstrap", "kickstart"])


if __name__ == "__main__":
    unittest.main()
