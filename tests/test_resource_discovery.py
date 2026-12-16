import errno
import json
import os
from pathlib import Path
import plistlib
import socket
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import resource_discovery as discovery


def json_lines(*items):
    return "\n".join(json.dumps(item) for item in items).encode("utf-8")


class ResourceDiscoveryTests(unittest.TestCase):
    def test_vm_and_disk_activity_and_source_isolation(self):
        def run(command, **options):
            binary, *args = command
            if binary == "orbctl":
                if args == ["status"]:
                    return b"Running\n"
                return b"[invalid"
            if binary == "colima":
                return json_lines({"name": "default", "status": "Stopped", "runtime": "docker"})
            if binary == "limactl":
                if args[0] == "list":
                    return json_lines(
                        {"name": "dev", "dir": "/instances/dev", "status": "Running"},
                        {"name": "off", "dir": "/instances/off", "status": "Stopped"},
                    )
                return json_lines(
                    {"name": "busy", "dir": "/disk/busy", "instanceDir": "/instances/dev", "format": "raw"},
                    {"name": "free", "dir": "/disk/free"},
                    {"name": "stale", "dir": "/disk/stale", "instanceDir": "/instances/off"},
                    {"name": "unseen", "dir": "/disk/unseen", "instanceDir": "/instances/unseen"},
                )
            if binary == "hdiutil":
                return plistlib.dumps({"images": [
                    {"image-path": "/pictures/Active Image.dmg", "system-entities": [
                        {"dev-entry": "/dev/disk104"},
                        {"mount-point": "/Volumes/Active Image"},
                    ]},
                    {"image-path": "/pictures/Attached Image.dmg", "system-entities": [
                        {"dev-entry": "/dev/disk105"},
                    ]},
                ]})
            if args[:2] == ["context", "ls"]:
                return b""
            raise AssertionError(command)

        with patch.dict(os.environ, {}, clear=True):
            records, sources = discovery.discover_resources(run)
        data = {row["name"]: row for row in records}
        self.assertEqual(sources["orbstack"]["status"], "unknown")
        self.assertEqual(sources["lima"]["status"], "ok")
        self.assertEqual(sources["lima-disks"]["status"], "ok")
        self.assertEqual({
            name: row["state"] for name, row in data.items()
        }, {
            "dev": "active", "off": "inactive", "default": "inactive",
            "busy": "active", "stale": "inactive", "unseen": "unknown", "free": "inactive",
            "Active Image.dmg": "active", "Attached Image.dmg": "inactive",
        })
        self.assertEqual(data["busy"]["metadata"]["attached_vm"], {
            "provider": "lima", "native_key": data["dev"]["native_key"],
        })
        self.assertEqual(data["busy"]["location"], "/disk/busy/datadisk")
        self.assertEqual(data["Active Image.dmg"]["metadata"]["mount_paths"], ["/Volumes/Active Image"])

    def test_orbstack_is_not_started_by_discovery(self):
        commands = []

        def run(command):
            commands.append(command)
            return b"Stopped\n"

        with self.assertRaisesRegex(discovery.ResourceDiscoveryError, "未运行"):
            discovery._orbstack(run)
        self.assertEqual(commands, [["orbctl", "status"]])

    def test_docker_scopes_ignore_network_and_deduplicate_local_aliases(self):
        with tempfile.TemporaryDirectory(prefix="res-", dir="/tmp") as temporary:
            folder = Path(temporary)
            original = folder / "docker.sock"
            alias = folder / "alias.sock"
            alias.symlink_to(original)
            with socket.socket(socket.AF_UNIX) as endpoint:
                endpoint.bind(str(original))
                self._check_docker_snapshot(original, alias, folder / "missing.sock")

    def _check_docker_snapshot(self, original, alias, missing):
        ids = ("a" * 64, "b" * 64, "c" * 64)
        calls = []
        commands = []

        def run(command, *, env):
            calls.append(env)
            commands.append(command)
            args = command[1:]
            if args[:2] == ["context", "ls"]:
                return json_lines(
                    {"name": "local", "endpoint": f"unix://{original}"},
                    {"name": "alias", "endpoint": f"unix://{alias}"},
                    {"name": "offline", "endpoint": f"unix://{missing}"},
                    {"name": "remote", "endpoint": "ssh://example.com"},
                    {"name": "malformed", "endpoint": "unix://example.com/path"},
                    {"name": "tcp", "endpoint": "tcp://127.0.0.1:2375"},
                )
            self.assertEqual(args[:2], ["--host", f"unix://{original.resolve()}"])
            if args[2] == "ps":
                return ("\n".join(ids) + "\n").encode()
            if args[2] == "inspect":
                return json_lines(
                    {"id": ids[0], "name": "/web", "state": "running", "compose_project": "app",
                     "compose_service": "web", "working_dir": "/work",
                     "mounts": [{"type": "volume", "name": "busy"}, {"type": "bind", "source": "/work/src"}]},
                    {"id": ids[1], "name": "/db", "state": "paused", "compose_project": "app",
                     "working_dir": "/work", "mounts": [{"type": "volume", "name": "inactive"}]},
                    {"id": ids[2], "name": "/worker", "state": "restarting", "compose_project": "other",
                     "working_dir": "/other", "mounts": [{"type": "volume", "name": "unknown"}]},
                )
            if args[2:4] == ["volume", "ls"]:
                return b"busy\ninactive\nunknown\n"
            if args[2:4] == ["volume", "inspect"]:
                return json_lines(*({"name": name, "created_at": "2026-12-12T00:00:00Z"}
                                    for name in ("busy", "inactive", "unknown")))
            raise AssertionError(command)

        with patch.dict(os.environ, {"DOCKER_HOST": "tcp://127.0.0.1:2375", "DOCKER_CONTEXT": "remote",
                                     "DOCKER_TLS_VERIFY": "1"}, clear=True):
            sources = discovery._docker(run)
        self.assertEqual(len(sources), 3)
        self.assertEqual(len(commands), 5)
        self.assertTrue(all(not any(key.startswith("DOCKER_") for key in env) for env in calls))
        diagnostic = {item.label: item.summary()["status"] for item in sources.values()}
        self.assertEqual(diagnostic, {"Docker": "ok", "Docker · alias / local": "ok",
                                      "Docker · offline": "unknown"})
        offline = next(item for item in sources.values() if item.label == "Docker · offline")
        self.assertEqual(offline.summary()["reason"], "socket_missing")
        rows = {row["name"]: row for item in sources.values() for row in item.records}
        self.assertEqual(rows["app"]["state"], "active")
        self.assertEqual(rows["other"]["state"], "unknown")
        self.assertEqual(rows["busy"]["state"], "active")
        self.assertEqual(rows["inactive"]["state"], "inactive")
        self.assertEqual(rows["unknown"]["state"], "unknown")
        self.assertEqual(rows["busy"]["metadata"]["container_keys"], [rows["web"]["native_key"]])
        self.assertEqual(rows["web"]["metadata"]["bind_paths"], ["/work/src"])
        self.assertEqual(rows["web"]["metadata"]["working_dir"], "/work")
        self.assertEqual(rows["web"]["source"], rows["busy"]["source"])

    def test_incomplete_docker_snapshot_is_unknown(self):
        identifier = "d" * 64

        def run(command, **options):
            if command[:3] == ["docker", "context", "ls"]:
                return json_lines({"name": "local", "endpoint": "unix:///socket"})
            if command[3] == "ps":
                return identifier.encode() + b"\n"
            if command[3] == "inspect":
                return b""
            raise AssertionError(command)

        with patch.object(discovery, "_check_docker_socket"), patch.dict(os.environ, {}, clear=True):
            source = next(item for key, item in discovery._docker(run).items() if key != "docker")
        self.assertEqual(source.summary()["status"], "unknown")
        self.assertNotIn("reason", source.summary())
        self.assertNotIn("containers_ok", source.summary())
        self.assertEqual(source.records, [])

    def test_docker_timeout_budget_and_volume_failure_keep_valid_container_signals(self):
        identifier = "e" * 64
        calls = []

        def run(command, **options):
            if command[:3] == ["docker", "context", "ls"]:
                return json_lines({"name": "local", "endpoint": "unix:///socket"})
            calls.append(command[3])
            if len(calls) == 1 or command[3] == "volume":
                raise discovery.ResourceDiscoveryError("采集命令超时", reason="timeout")
            if command[3] == "ps":
                return identifier.encode() + b"\n"
            if command[3] == "inspect":
                return json_lines({"id": identifier, "name": "/web", "state": "running",
                                   "compose_project": "app", "working_dir": "/work",
                                   "mounts": [{"type": "bind", "source": "/work/src"}]})
            raise AssertionError(command)

        with patch.object(discovery, "_check_docker_socket"), patch.dict(os.environ, {}, clear=True):
            source = next(item for key, item in discovery._docker(run).items() if key != "docker")
        self.assertEqual(calls, ["ps", "ps", "inspect", "volume"])
        self.assertEqual(source.summary()["status"], "unknown")
        self.assertEqual(source.summary()["reason"], "timeout")
        self.assertTrue(source.summary()["containers_ok"])
        self.assertEqual([record["kind"] for record in source.records], ["container", "compose"])
        self.assertEqual(source.records[0]["metadata"]["bind_paths"], ["/work/src"])

    def test_docker_context_timeout_remains_unknown_after_retry(self):
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("docker", 6)) as run:
            sources = discovery._docker(discovery._run)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(list(sources), ["docker"])
        self.assertEqual(sources["docker"].summary()["reason"], "timeout")
        self.assertEqual(sources["docker"].summary()["status"], "unknown")

    def test_process_timeout_retries_once_without_returning_partial_output(self):
        timeout = subprocess.TimeoutExpired("lsof", 6, output=b"p812346\0cnode\0\nfcwd\0n/partial\0\n")
        success = subprocess.CompletedProcess(["lsof"], 0, b"p812346\0cnode\0\nfcwd\0n/current\0\n", b"")
        with patch.object(subprocess, "run", side_effect=[timeout, success]) as run:
            self.assertEqual(discovery.discover_project_processes(), {"/current"})
            self.assertEqual(run.call_count, 2)
            self.assertEqual(run.call_args_list[0], run.call_args_list[1])
            self.assertEqual(run.call_args.kwargs["timeout"], 6)
        with patch.object(subprocess, "run", side_effect=timeout) as run:
            with self.assertRaises(discovery.ResourceDiscoveryError) as error:
                discovery.discover_project_processes()
            self.assertEqual(error.exception.reason, "timeout")
            self.assertEqual(run.call_count, 2)

    def test_process_incomplete_or_denied_does_not_retry_or_expose_details(self):
        incomplete = subprocess.CompletedProcess(["lsof"], 0, b"", b"internal detail")
        for failure, reason in [(PermissionError("internal detail"), "permission_denied"),
                                (FileNotFoundError("internal detail"), "missing_command"),
                                (incomplete, "incomplete")]:
            with self.subTest(reason=reason), patch.object(subprocess, "run", side_effect=[failure]) as run:
                with self.assertRaises(discovery.ResourceDiscoveryError) as error:
                    discovery.discover_project_processes()
                self.assertEqual(error.exception.reason, reason)
                self.assertNotIn("internal detail", str(error.exception))
                self.assertEqual(run.call_count, 1)

    def test_stale_unix_socket_and_probe_permission_error_are_distinct(self):
        def failed_listing(command, **options):
            raise discovery.ResourceDiscoveryError("无法读取 Docker")

        with tempfile.TemporaryDirectory(prefix="res-", dir="/tmp") as temporary:
            location = str(Path(temporary) / "stale.sock")
            with socket.socket(socket.AF_UNIX) as endpoint:
                endpoint.bind(location)
            with self.assertRaises(discovery.ResourceDiscoveryError) as missing:
                discovery._docker_inventory(failed_listing, location, "docker:stale", {})
            self.assertEqual(missing.exception.reason, "socket_missing")
            with patch.object(discovery.socket, "socket") as create_probe:
                probe = create_probe.return_value.__enter__.return_value
                probe.connect.side_effect = PermissionError(errno.EACCES, "无权访问")
                with self.assertRaises(discovery.ResourceDiscoveryError) as denied:
                    discovery._docker_inventory(failed_listing, location, "docker:stale", {})
            self.assertIsNone(denied.exception.reason)

    def test_process_cwd_filters_shell_and_self_and_preserves_spaces(self):
        raw = (
            f"p{os.getpid()}\0cpython\0\nfcwd\0n/manager\0\n"
            f"p{os.getppid()}\0cpython\0\nfcwd\0n/supervisor\0\n"
            "p812345\0c-zsh\0\nfcwd\0n/idle project\0\n"
            "p812346\0cnode\0\nfcwd\0n/run project/subdir\0\n"
            "p812347\0cjava\0\nfcwd\0n/run project/with\nnewline\0\n"
            "p812348\0cdaemon\0\nfcwd\0n/\0\n"
        ).encode("utf-8")

        def run(command, **options):
            self.assertEqual(command, ["lsof", "-nPl", "-a", "-d", "cwd", "-u", str(os.getuid()), "-F0pcn"])
            self.assertEqual(options, {"allow_empty": True, "require_complete": True})
            return raw

        self.assertEqual(discovery.discover_project_processes(run),
                         {"/run project/subdir", "/run project/with\nnewline"})


if __name__ == "__main__":
    unittest.main()
