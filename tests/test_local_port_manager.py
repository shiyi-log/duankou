import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from local_port_manager import PortRegistry, _read_process_paths, build_port_report, scan_listening_ports


class PortRegistryTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.registry_path = Path(self.temp_dir.name) / "registry.json"
        self.registry = PortRegistry(self.registry_path, listener_provider=lambda: [])

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_registration_persists_project_port_assignment(self):
        project = self.registry.register("quant-dashboard", [5173, 8000])

        self.assertEqual(project["name"], "quant-dashboard")
        self.assertEqual(project["ports"], [5173, 8000])
        stored = json.loads(self.registry_path.read_text())
        self.assertEqual(stored["projects"][project["id"]]["ports"], [5173, 8000])

    def test_another_project_cannot_claim_an_assigned_port(self):
        self.registry.register("api", [8000])

        with self.assertRaisesRegex(ValueError, "已分配"):
            self.registry.register("web", [8000])

    def test_project_cannot_claim_a_port_that_is_already_listening(self):
        registry = PortRegistry(
            self.registry_path,
            listener_provider=lambda: [
                {"port": 9000, "protocol": "tcp", "pid": 44, "process": "node"}
            ],
        )

        with self.assertRaisesRegex(ValueError, "正在被监听"):
            registry.register("web", [9000])

    def test_project_can_register_its_own_existing_listener_by_path(self):
        project_path = Path(self.temp_dir.name) / "running-project"
        project_path.mkdir()
        registry = PortRegistry(
            self.registry_path,
            listener_provider=lambda: [
                {"port": 9001, "protocol": "tcp", "pid": 44, "process": "node", "path": str(project_path)}
            ],
        )

        project = registry.register("running-project", [9001], path=str(project_path))

        self.assertEqual(project["path"], str(project_path.resolve()))

    def test_project_cannot_claim_a_listener_outside_its_path(self):
        project_path = Path(self.temp_dir.name) / "web"
        project_path.mkdir()
        registry = PortRegistry(
            self.registry_path,
            listener_provider=lambda: [
                {"port": 9002, "protocol": "tcp", "pid": 44, "process": "node", "path": "/tmp/other-project"}
            ],
        )

        with self.assertRaisesRegex(ValueError, "正在被监听"):
            registry.register("web", [9002], path=str(project_path))

    def test_broad_parent_or_root_path_cannot_claim_a_child_project_listener(self):
        listener_path = Path(self.temp_dir.name) / "other-project"
        listener_path.mkdir()
        broad_paths = [Path(self.temp_dir.name), Path("/")]

        for index, broad_path in enumerate(broad_paths):
            with self.subTest(path=str(broad_path)):
                registry = PortRegistry(
                    Path(self.temp_dir.name) / "registry-{}.json".format(index),
                    listener_provider=lambda: [
                        {
                            "port": 9010 + index,
                            "protocol": "tcp",
                            "pid": 44,
                            "process": "node",
                            "path": str(listener_path),
                        }
                    ],
                )

                with self.assertRaisesRegex(ValueError, "正在被监听"):
                    registry.register("unrelated-project", [9010 + index], path=str(broad_path))

    def test_filesystem_root_and_user_home_cannot_claim_existing_listeners(self):
        for index, broad_path in enumerate((Path("/"), Path.home())):
            with self.subTest(path=str(broad_path)):
                registry = PortRegistry(
                    Path(self.temp_dir.name) / "broad-registry-{}.json".format(index),
                    listener_provider=lambda path=broad_path, port=9020 + index: [
                        {
                            "port": port,
                            "protocol": "tcp",
                            "pid": 45,
                            "process": "node",
                            "path": str(path),
                        }
                    ],
                )

                with self.assertRaisesRegex(ValueError, "正在被监听"):
                    registry.register("broad-project", [9020 + index], path=str(broad_path))

    def test_project_path_must_be_a_real_directory(self):
        with self.assertRaisesRegex(ValueError, "项目目录必须是已存在的目录"):
            self.registry.register("web", [9003], path=" ")

    def test_project_can_only_validate_its_registered_port(self):
        project = self.registry.register("api", [8000])

        self.assertTrue(self.registry.validate_port(project["id"], 8000)["allowed"])
        with self.assertRaises(PermissionError):
            self.registry.validate_port(project["id"], 8001)

    def test_boolean_is_not_accepted_as_a_port(self):
        project = self.registry.register("one", [1])

        with self.assertRaises(ValueError):
            self.registry.validate_port(project["id"], True)

    def test_manager_assignment_cannot_be_deleted(self):
        self.registry.register_system_port(62000, 123)

        with self.assertRaises(PermissionError):
            self.registry.delete_project("local-port-manager")

        self.assertEqual(self.registry.list_projects()["projects"][0]["ports"], [62000])

    def test_port_report_merges_registered_and_listening_ports(self):
        project = self.registry.register("api", [8000])

        report = build_port_report(
            self.registry,
            listeners=[
                {"port": 8000, "protocol": "tcp", "pid": 31, "process": "uvicorn"},
                {"port": 9000, "protocol": "tcp", "pid": 32, "process": "node", "family": "IPv4", "address": "127.0.0.1:9000", "path": "/tmp/node"},
            ],
        )

        self.assertEqual(report["summary"], {"registered": 1, "listening": 2, "conflicts": 2})
        rows = {row["port"]: row for row in report["ports"]}
        self.assertEqual(rows[8000]["project"], "api")
        self.assertEqual(rows[8000]["status"], "conflict")
        self.assertEqual(rows[8000]["ownership"], "unverified")
        self.assertEqual(rows[9000]["status"], "conflict")
        self.assertEqual(rows[9000]["family"], "IPv4")
        self.assertEqual(rows[9000]["address"], "127.0.0.1:9000")
        self.assertEqual(rows[8000]["pid"], 31)

    def test_legacy_project_without_path_reports_listener_for_verification(self):
        project = self.registry.register("legacy-api", [8003])

        report = build_port_report(
            self.registry,
            listeners=[
                {
                    "port": 8003,
                    "protocol": "tcp",
                    "pid": 35,
                    "process": "uvicorn",
                    "path": "/tmp/legacy-api",
                }
            ],
        )

        self.assertEqual(report["ports"][0]["project"], project["name"])
        self.assertEqual(report["ports"][0]["status"], "conflict")
        self.assertEqual(report["ports"][0]["ownership"], "unverified")
        self.assertEqual(report["summary"]["conflicts"], 1)

    def test_listener_outside_registered_project_path_is_a_conflict(self):
        project_path = Path(self.temp_dir.name) / "owned-project"
        project_path.mkdir()
        self.registry.register("owned", [8001], path=str(project_path))

        report = build_port_report(
            self.registry,
            listeners=[{"port": 8001, "protocol": "tcp", "pid": 33, "process": "node", "path": "/tmp/other"}],
        )

        self.assertEqual(report["ports"][0]["status"], "conflict")
        self.assertEqual(report["ports"][0]["ownership"], "mismatch")
        self.assertEqual(report["summary"]["conflicts"], 1)

    def test_multiple_unregistered_listeners_on_one_port_remain_a_conflict(self):
        report = build_port_report(
            self.registry,
            listeners=[
                {"port": 8002, "protocol": "tcp", "pid": 34, "process": "node", "path": "/tmp/one"},
                {"port": 8002, "protocol": "tcp", "pid": 35, "process": "node", "path": "/tmp/two"},
            ],
        )

        self.assertEqual(report["ports"][0]["status"], "conflict")
        self.assertEqual(len(report["ports"][0]["listeners"]), 2)
        self.assertEqual(report["summary"]["conflicts"], 1)

    def test_port_report_reuses_ownership_lookup_for_repeated_listener_path(self):
        project_path = Path(self.temp_dir.name) / "owned-project"
        project_path.mkdir()
        self.registry.register("owned", [8004], path=str(project_path))
        listeners = [
            {"port": 8004, "protocol": "tcp", "pid": 41, "process": "node", "path": str(project_path)},
            {"port": 8004, "protocol": "tcp", "pid": 42, "process": "node", "path": str(project_path)},
        ]

        with patch("local_port_manager._listener_matches_project", side_effect=[True, False]) as matches:
            report = build_port_report(self.registry, listeners=listeners)
            matches.assert_called_once_with(str(project_path), str(project_path.resolve()))
            next_report = build_port_report(self.registry, listeners=listeners)
            self.assertEqual(matches.call_count, 2)
        self.assertEqual(report["ports"][0]["status"], "listening")
        self.assertEqual(next_report["ports"][0]["ownership"], "mismatch")

    def test_listener_scan_batches_process_working_directory_lookup(self):
        listener_output = (
            "COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME\n"
            "python 100 user 3u IPv4 0x 0t0 TCP 127.0.0.1:8000 (LISTEN)\n"
            "python 100 user 4u IPv6 0x 0t0 TCP *:8000 (LISTEN)\n"
            "node 200 user 3u IPv4 0x 0t0 TCP *:9000 (LISTEN)\n"
            "node 300 user 3u IPv4 0x 0t0 TCP *:9001 (LISTEN)\n"
        )
        cwd_output = (
            "p200\0\nfcwd\0n/tmp/另一个 project\0\n"
            "p100\0\nfcwd\0n/tmp/project\0\n"
        ).encode()
        responses = [
            subprocess.CompletedProcess([], 0, listener_output, ""),
            subprocess.CompletedProcess([], 1, cwd_output, b""),
        ]

        with patch("local_port_manager.subprocess.run", side_effect=responses) as run, \
                patch("local_port_manager.enrich_listeners_with_containers", side_effect=lambda rows: rows), \
                patch("local_port_manager.enrich_listeners_with_projects", side_effect=lambda rows: rows):
            listeners = scan_listening_ports()

        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[1].args[0], [
            "lsof", "-nP", "-a", "-d", "cwd", "-p", "100,200,300", "-F0pfDin",
        ])
        self.assertEqual(
            [(item["pid"], item.get("path")) for item in listeners],
            [(100, "/tmp/project"), (100, "/tmp/project"), (200, "/tmp/另一个 project"), (300, None)],
        )

    def test_malformed_registry_path_does_not_interrupt_other_ownership_checks(self):
        root = str(Path(self.temp_dir.name).resolve())
        self.registry.register("valid", [8000], path=root)
        bad = self.registry.register("invalid", [8001], path=root)
        data = json.loads(self.registry_path.read_text())
        listeners = [{"port": port, "path": root} for port in (8000, 8001)]
        for value in ([root], {"path": root}, root + "\0bad"):
            with self.subTest(value=value):
                data["projects"][bad["id"]]["path"] = value
                self.registry_path.write_text(json.dumps(data))
                report = build_port_report(self.registry, listeners)
                self.assertEqual([row["ownership"] for row in report["ports"]], ["verified", "mismatch"])

    def test_cwd_lookup_distinguishes_escaped_paths_and_verifies_ambiguous_names(self):
        literal = Path(self.temp_dir.name).resolve() / "^A"
        literal.mkdir()
        info = literal.stat()
        output = (
            b"p1\0\nfcwd\0n/tmp/line\\nfeed\0\np2\0\nfcwd\0n/tmp/line\\\\nfeed\0\n"
            b"p3\0\nfcwd\0n/tmp/\\xe7\\xab\\xaf\\xe5\\x8f\\xa3\0\n"
            + f"p4\0\nfcwd\0D{info.st_dev:#x}\0i{info.st_ino}\0n{literal}\0\n".encode()
            + f"p5\0\nfcwd\0D{info.st_dev:#x}\0i{info.st_ino + 1}\0n{literal}\0\n".encode()
            + f"p6\0\nfcwd\0n{literal}\0\n".encode()
        )
        with patch("local_port_manager.subprocess.run", return_value=subprocess.CompletedProcess([], 0, output)):
            paths = _read_process_paths({1, 2, 3, 4, 5, 6})
        self.assertEqual(paths, {1: "/tmp/line\nfeed", 2: r"/tmp/line\nfeed", 3: "/tmp/端口", 4: str(literal)})

    def test_cwd_lookup_checks_identity_when_caret_overlaps_a_backslash_escape(self):
        root = Path(self.temp_dir.name).resolve()
        # lsof 对这两个不同的目录名都输出同一串字节。
        first, second = root / "s\x1cn", root / "s^\n"
        output = b""
        for pid, directory in enumerate((first, second), 1):
            directory.mkdir()
            info = directory.stat()
            output += f"p{pid}\0\nfcwd\0D{info.st_dev:#x}\0i{info.st_ino}\0n{root}/s^\\n\0\n".encode()
        with patch("local_port_manager.subprocess.run", return_value=subprocess.CompletedProcess([], 0, output)):
            self.assertEqual(_read_process_paths({1, 2}), {1: str(first), 2: str(second)})

    def test_cwd_lookup_distinguishes_caret_control_bytes_and_literal_names(self):
        root = Path(self.temp_dir.name).resolve()
        names = ("^A^B", "\x01^B", "^A\x02", "\x01\x02", "^\x01", "\x1eA")
        output = b""
        expected = {}
        for pid, name in enumerate(names, 1):
            directory = root / name
            directory.mkdir()
            expected[pid] = str(directory)
            info = directory.stat()
            raw = "^A^B" if pid <= 4 else "^^A"
            output += f"p{pid}\0\nfcwd\0D{info.st_dev:#x}\0i{info.st_ino}\0n{root}/{raw}\0\n".encode()
        with patch("local_port_manager.subprocess.run", return_value=subprocess.CompletedProcess([], 0, output)):
            self.assertEqual(_read_process_paths(set(expected)), expected)

    def test_cwd_lookup_bounds_ambiguous_path_probes(self):
        output = b"p1\0\nfcwd\0D0x1\0i123\0n/tmp/" + b"^A" * 4096 + b"\0\np2\0\nfcwd\0n/tmp/next\0\n"
        with patch("local_port_manager.subprocess.run", return_value=subprocess.CompletedProcess([], 0, output)), \
                patch("local_port_manager.os.stat", side_effect=FileNotFoundError) as stat:
            self.assertEqual(_read_process_paths({1, 2}), {2: "/tmp/next"})
            self.assertEqual(stat.call_count, 16)

    def test_cwd_lookup_distinguishes_del_and_literal_caret_question(self):
        root = Path(self.temp_dir.name).resolve()
        literal, control = root / "^?", root / "\x7f"
        literal.mkdir()
        control.mkdir()
        output = b""
        for pid, directory, raw in ((1, literal, "^?"), (2, control, "^?"), (3, control, r"\x7f")):
            info = directory.stat()
            output += f"p{pid}\0\nfcwd\0D{info.st_dev:#x}\0i{info.st_ino}\0n{root}/{raw}\0\n".encode()
        output += f"p4\0\nfcwd\0n{root}/^?\0\n".encode()
        with patch("local_port_manager.subprocess.run", return_value=subprocess.CompletedProcess([], 0, output)):
            self.assertEqual(_read_process_paths({1, 2, 3, 4}), {1: str(literal), 2: str(control), 3: str(control)})

    def test_cwd_lookup_accepts_literal_unknown_escapes_only_with_matching_identity(self):
        literal = Path(self.temp_dir.name).resolve() / r"test\0\q"
        literal.mkdir()
        info = literal.stat()
        output = (
            f"p1\0\nfcwd\0D{info.st_dev:#x}\0i{info.st_ino}\0n{literal}\0\n"
            f"p2\0\nfcwd\0D{info.st_dev:#x}\0i{info.st_ino + 1}\0n{literal}\0\n"
            f"p3\0\nfcwd\0n{literal}\0\n"
        ).encode()
        with patch("local_port_manager.subprocess.run", return_value=subprocess.CompletedProcess([], 0, output)):
            self.assertEqual(_read_process_paths({1, 2, 3}), {1: str(literal)})

    def test_cwd_lookup_handles_explicit_hex_inode_and_rejects_malformed_identity(self):
        literal = Path(self.temp_dir.name).resolve() / "^name"
        literal.mkdir()
        info = literal.stat()
        device = f"{info.st_dev:#x}"
        output = (
            f"p1\0\nfcwd\0D{device}\0i{info.st_ino:#x}\0n{literal}\0\n"
            f"p2\0\nfcwd\0Dinvalid\0i{info.st_ino}\0n{literal}\0\n"
            f"p3\0\nfcwd\0D{device}\0i0xnotanumber\0n{literal}\0\n"
            f"p4\0\nfcwd\0D{device}\0i{info.st_ino}\0n{literal}\0\n"
        ).encode()
        with patch("local_port_manager.subprocess.run", return_value=subprocess.CompletedProcess([], 0, output)):
            self.assertEqual(_read_process_paths({1, 2, 3, 4}), {1: str(literal), 4: str(literal)})

    def test_cwd_lookup_keeps_batches_independent_on_timeout(self):
        responses = [
            subprocess.TimeoutExpired("lsof", 2, output=b"p1\0\nfcwd\0n/partial\0\n"),
            subprocess.CompletedProcess([], 0, b"p1\0\nfcwd\0n/other\0\np129\0\nfcwd\0n/ok\0\n"),
        ]
        with patch("local_port_manager.subprocess.run", side_effect=responses) as run:
            self.assertEqual(_read_process_paths(set()), {})
            self.assertEqual(_read_process_paths(set(range(1, 130))), {129: "/ok"})
        batches = [call.args[0][-2].split(",") for call in run.call_args_list]
        self.assertEqual(batches, [list(map(str, range(1, 129))), ["129"]])

    def test_cwd_lookup_rejects_failed_or_incomplete_records(self):
        output = (
            b"p1\0\nfcwd\0n(unavailable)\0\np2\0\nfcwd\0n/\xff\0\n"
            b"p3\0\nf3\0n/file\0\np4\0\nfcwd\0n/ok\0\np5\0\nfcwd\0n/truncated"
        )
        with patch("local_port_manager.subprocess.run", side_effect=[
            subprocess.CompletedProcess([], 0, output),
            subprocess.CompletedProcess([], 2, output),
            OSError("lsof"),
        ]):
            self.assertEqual(_read_process_paths({1, 2, 3, 4, 5}), {4: "/ok"})
            self.assertEqual(_read_process_paths({4}), {})
            self.assertEqual(_read_process_paths({4}), {})


if __name__ == "__main__":
    unittest.main()
