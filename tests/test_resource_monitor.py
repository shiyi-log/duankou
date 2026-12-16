import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from resource_discovery import ResourceDiscoveryError
from local_port_manager import PortRegistry
from resource_monitor import ResourceMonitor
from resource_store import ResourceConflictError, ResourceNotFoundError, ResourceStore, ResourceValidationError
from server import create_server


class Watcher:
    def __init__(self, on_event, on_gap):
        self.on_event = on_event
        self.on_gap = on_gap
        self.roots = {}

    def sync_roots(self, roots):
        self.roots = roots

    def exclude_root(self, _root):
        pass

    def status(self):
        return dict.fromkeys(self.roots, "watching")

    def stop(self):
        pass


class ResourceMonitorTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.folder = self.root / "project"
        self.folder.mkdir()
        self.registry = PortRegistry(self.root / "registry.json", listener_provider=lambda: [])
        self.registry.register("One", [54321], str(self.folder))
        self.registry.register("Two", [54322], str(self.folder))
        self.now = 1_700_000_000
        self.records = []
        self.paths = set()
        self.sources = {
            "docker": {"status": "ok"},
            "docker:local": {"status": "ok"},
            "hdiutil": {"status": "ok"},
        }
        self.store = ResourceStore(self.root / "resources.sqlite3", clock=lambda: self.now)
        self.store.set_directory_roots([str(self.root)])
        self.monitor = ResourceMonitor(
            self.store, self.registry, providers=lambda: (self.records, self.sources), processes=lambda: self.paths,
            watcher_factory=Watcher, wall_clock=lambda: self.now, monotonic=lambda: self.now,
        )

    def test_combines_directory_signals_and_mirrors_shared_directory(self):
        self.paths = {self.folder}
        self.records.append({
            "kind": "container", "provider": "docker", "native_key": "test", "name": "test",
            "state": "active", "source": "docker:local", "metadata": {"bind_paths": [str(self.folder)]},
        })
        self.monitor.scan()
        directory, = self.monitor.list_resources("directory")["items"]
        self.assertEqual(len(directory["project_ids"]), 2)
        self.assertEqual(set(directory["signals"]), {"process", "container"})
        self.assertEqual(directory["directory_watch"], "watching")
        self.monitor.watcher.on_event(directory["id"], "modified", self.now + 30)
        self.monitor.watcher.on_event(directory["id"], "renamed", self.now + 60)
        self.now += 60
        self.monitor.scan()
        self.assertEqual(self.store.get_resource(directory["id"])["active_seconds_7d"], 60)
        self.sources["docker:local"] = {"status": "unknown"}
        self.records.clear()
        self.paths.clear()
        self.now += 120
        self.monitor.scan()
        resource = self.store.get_resource(directory["id"])
        self.assertEqual(resource["state"], "unknown")
        self.assertEqual(resource["active_seconds_7d"], 60)

    def test_detected_disk_registration_and_authoritative_unmount(self):
        image = self.root / "disk.dmg"
        image.touch()
        self.records.append({
            "kind": "disk", "provider": "hdiutil", "native_key": "test-disk", "name": "disk",
            "state": "active", "source": "hdiutil", "location": str(image),
        })
        self.monitor.scan()
        found, = self.monitor.list_resources("disk", "discovered")["items"]
        item = self.monitor.register({key: found[key] for key in ("kind", "provider", "native_key", "name")})
        self.monitor.scan()
        self.assertEqual(self.store.get_resource(item["id"])["state"], "active")
        self.records.clear()
        self.now += 60
        self.monitor.scan()
        self.assertEqual(self.store.get_resource(item["id"])["state"], "inactive")

    def test_failed_directory_watch_is_unknown_until_other_signal_confirms_activity(self):
        self.monitor.watcher.status = lambda: {}
        self.monitor.scan()
        directory, = self.monitor.list_resources("directory")["items"]
        self.assertEqual(directory["state"], "unknown")
        self.paths = {self.folder}
        self.monitor.scan()
        self.assertEqual(self.store.get_resource(directory["id"])["state"], "active")
        self.paths.clear()
        self.monitor.watcher.status = lambda: {directory["id"]: "watching"}
        self.sources["docker:inactive"] = {"status": "unknown", "reason": "socket_missing"}
        self.monitor.scan()
        self.assertEqual(self.store.get_resource(directory["id"])["state"], "inactive")

    def test_manual_disk_relation_requires_attachment_evidence(self):
        image = self.root / "disk.qcow2"
        image.touch()
        self.records.append({
            "kind": "vm", "provider": "lima", "native_key": "vm", "name": "vm",
            "state": "active", "source": "lima",
        })
        self.monitor.scan()
        vm = self.monitor.register({"kind": "vm", "provider": "lima", "native_key": "vm"})
        disk = self.monitor.register({
            "kind": "disk", "provider": "manual", "name": "Disk", "path": str(image), "linked_vm_id": vm["id"],
        })
        self.monitor.scan()
        self.assertEqual(self.store.get_resource(disk["id"])["state"], "unknown")
        self.records.append({
            "kind": "disk", "provider": "lima", "native_key": "disk", "name": "disk",
            "state": "active", "source": "lima-disks", "location": str(image),
        })
        self.monitor.scan()
        self.assertEqual(self.store.get_resource(disk["id"])["signals"], ["attachment"])
        self.assertEqual(self.monitor.list_resources("disk", "discovered")["items"], [])

    def test_collection_failure_cuts_previous_observation(self):
        self.paths = {self.folder}
        self.monitor.scan()
        directory, = self.monitor.list_resources("directory")["items"]
        self.assertEqual(directory["state"], "active")

        def broken():
            raise RuntimeError("探测故障")

        self.now += 1
        self.monitor.providers = broken
        with self.assertLogs(level="WARNING"):
            self.monitor.scan()
        snapshot = self.monitor.list_resources("directory")
        self.assertEqual(snapshot["items"][0]["state"], "unknown")
        self.assertIsNotNone(snapshot["scan"]["error"])

    def test_resource_http_routes_use_existing_local_origin_policy(self):
        server = create_server(registry=self.registry, register_system=False, resource_monitor=self.monitor)
        serving = threading.Thread(target=server.serve_forever, daemon=True)
        serving.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def request(path, method="GET", payload=None, origin=None):
            body = json.dumps(payload).encode() if payload is not None else None
            headers = {"Content-Type": "application/json"}
            if origin is not None:
                headers["Origin"] = origin
            destination = f"http://127.0.0.1:{server.server_port}" + path
            with urlopen(Request(destination, data=body, headers=headers, method=method), timeout=4) as response:
                return response.status, json.load(response)

        with self.assertRaises(HTTPError) as error:
            request("/api/resource-projects", "POST", {"name": "Foreign"}, "https://example.com")
        self.assertEqual(error.exception.code, 403)
        error.exception.close()
        status, project = request("/api/resource-projects", "POST", {"name": "No port"})
        self.assertEqual(status, 201)
        status, item = request("/api/resources", "POST", {
            "kind": "vm", "provider": "manual", "name": "Other VM", "project_ids": [project["id"]],
        })
        self.assertEqual(status, 201)
        self.assertEqual(request("/api/resources?kind=vm&scope=registered")[1]["items"][0]["id"], item["id"])
        endpoint = "/api/resources/" + item["id"]
        self.assertEqual(request(endpoint, "PATCH", {"name": "New name"})[1]["name"], "New name")
        self.assertEqual(request(endpoint + "/activity")[1]["items"][0]["type"], "ownership")
        self.assertEqual(request("/api/resources/scan", "POST")[0], 202)
        self.assertTrue(request(endpoint, "DELETE")[1]["archived"])
        self.assertEqual(request("/api/resources?scope=archived")[1]["items"][0]["id"], item["id"])
        self.assertEqual(request("/api/projects")[0], 200)
        usage = "/api/resources/directories/usage"
        self.assertEqual(request(usage)[1]["scan"]["interval_seconds"], 86400)
        self.assertEqual(request(usage, "POST", {})[0], 202)
        with self.assertRaises(HTTPError) as invalid:
            request(usage, "POST", {"path": str(self.root)})
        self.assertEqual(invalid.exception.code, 400)
        invalid.exception.close()
        settings = "/api/resources/directories/settings"
        batch = "/api/resources/directories/batch"
        for path, method in ((settings, "PATCH"), (batch, "POST"), (usage, "POST")):
            with self.assertRaises(HTTPError) as error:
                request(path, method, {}, "https://example.com")
            self.assertEqual(error.exception.code, 403)
            error.exception.close()
        self.assertEqual(request(settings, "PATCH", {"roots": []})[1]["roots"], [])
        folders = [self.candidate("first"), self.candidate("second")]
        request(settings, "PATCH", {"roots": [str(self.root)]})

        def wait_for_candidates():
            for _ in range(60):
                data = request("/api/resources?scope=discovered&kind=directory")[1]
                if len(data["items"]) == 2:
                    return [{"native_key": row["native_key"]} for row in data["items"]]
                threading.Event().wait(0.05)
            self.fail("未取得完整目录快照")

        keys = wait_for_candidates()
        self.assertEqual(request(batch, "POST", {"action": "ignore", "items": keys})[1]["count"], 2)
        ignored = request("/api/resources")[1]["directory_settings"]["ignored"]
        self.assertEqual(ignored, list(map(str, folders)))
        request(batch, "POST", {"action": "unignore", "items": [{"path": p} for p in ignored]})
        keys = wait_for_candidates()
        result = request(batch, "POST", {"action": "register", "items": keys})[1]
        self.assertEqual((result["count"], len(result["ids"])), (2, 2))
        edited = request("/api/resources/" + result["ids"][0], "PATCH", {"category": "backup"})[1]
        self.assertEqual(edited["category"], "backup")
        self.assertEqual(request("/api/resources?scope=discovered&kind=directory")[1]["items"], [])

    def candidate(self, name):
        folder = self.root / name
        folder.mkdir()
        (folder / "pyproject.toml").touch()
        return folder

    def test_discovered_directory_uses_snapshot_identity_and_preserves_manual_category(self):
        found = self.candidate("candidate")
        self.monitor.scan()
        candidate, = self.monitor.list_resources("directory", "discovered")["items"]
        self.assertEqual(candidate["path"], str(found))
        self.assertFalse({"device", "inode"}.intersection(candidate))
        payload = {key: candidate[key] for key in ("kind", "provider", "native_key")}
        with self.assertRaises(ResourceValidationError):
            self.monitor.register({**payload, "path": str(self.folder)})
        created = self.monitor.register({**payload, "category": "copy"})
        self.assertEqual(created["category"], "copy")
        self.monitor.scan()
        self.assertEqual(self.monitor.list_resources("directory", "discovered")["items"], [])
        row = next(r for r in self.monitor.list_resources("directory")["items"] if r["id"] == created["id"])
        self.assertEqual(row["category"], "copy")
        self.assertIn("pyproject.toml", row["markers"])
        self.store.archive_resource(created["id"])
        self.monitor.scan()
        self.assertEqual(self.monitor.list_resources("directory", "discovered")["items"], [])

    def test_worktree_suggestion_only_for_a_unique_active_owner(self):
        main = self.folder
        admin = main / ".git/worktrees/preview"
        admin.mkdir(parents=True)
        (main / ".git/HEAD").touch()
        preview = self.root / "preview"
        preview.mkdir()
        (preview / ".git").write_text(f"gitdir: {admin}\n")
        (admin / "commondir").write_text("../..\n")
        (admin / "gitdir").write_text(str(preview / ".git"))
        self.monitor.scan()
        first, = self.monitor.list_resources("directory", "discovered")["items"]
        self.assertEqual(first["main_path"], str(main))
        self.assertEqual(first["suggested_project_ids"], [])
        project = self.registry.list_projects()["projects"][0]
        self.registry.delete_project(project["id"])
        self.monitor.scan()
        second, = self.monitor.list_resources("directory", "discovered")["items"]
        self.assertEqual(len(second["suggested_project_ids"]), 1)
        self.assertNotEqual(first["native_key"], second["native_key"])
        with self.assertRaises(ResourceNotFoundError):
            self.monitor.register({"kind": "directory", "native_key": first["native_key"]})
        (admin / "gitdir").write_text(str(main / ".git"))
        with self.assertRaisesRegex(ResourceConflictError, "工作树关联"):
            self.monitor.register({"kind": "directory", "native_key": second["native_key"]})
        (admin / "gitdir").write_text(str(preview / ".git"))
        saved = self.monitor.register({"kind": "directory", "native_key": second["native_key"]})
        self.assertEqual(saved["project_ids"], second["suggested_project_ids"])
        self.assertEqual(saved["category"], "worktree")

    def test_moved_replaced_and_missing_directories_never_adopt_replacement_activity(self):
        self.monitor.scan()
        original, = self.monitor.list_resources("directory")["items"]
        key = original["id"]
        self.monitor.watcher.on_event(key, "created", self.now)
        moved = self.folder.rename(self.root / "moved")
        self.monitor.scan()
        item, = self.monitor.list_resources("directory")["items"]
        self.assertEqual((item["directory_status"], item["moved_to"]), ("moved", str(moved)))
        self.assertEqual(item["path"], str(self.folder))
        self.assertEqual(item["project_ids"], original["project_ids"])
        self.assertEqual(item["state"], "unknown")
        self.folder.mkdir()
        self.paths = {self.folder}
        self.monitor.scan()
        self.monitor.watcher.on_event(key, "modified", self.now + 1)
        item, = self.monitor.list_resources("directory")["items"]
        self.assertEqual(item["directory_status"], "replaced")
        self.assertEqual(item["moved_to"], str(moved))
        self.assertEqual(item["state"], "unknown")
        self.assertNotIn(key, self.monitor.watcher.roots)
        self.folder.rmdir()
        moved.rmdir()
        self.monitor.scan()
        item, = self.monitor.list_resources("directory")["items"]
        self.assertEqual((item["directory_status"], item["moved_to"]), ("missing", None))

    def test_changed_roots_invalidate_candidates_even_during_an_ongoing_scan(self):
        self.candidate("found")
        self.monitor.scan()
        entry, = self.monitor.list_resources("directory", "discovered")["items"]
        discover = self.monitor.directories

        def update_roots(roots, **kwargs):
            self.monitor.set_directory_roots({"roots": []})
            return discover(roots, **kwargs)

        self.monitor.directories = update_roots
        self.monitor.scan()
        self.assertEqual(self.monitor.list_resources("directory", "discovered")["items"], [])
        with self.assertRaises(ResourceNotFoundError):
            self.monitor.directory_batch({"action": "ignore", "items": [{"native_key": entry["native_key"]}]})
        self.monitor.directories = discover
        self.monitor.scan()
        self.assertEqual(len(self.monitor.watcher.roots), 1)
        self.assertEqual(self.monitor.directory_settings()["roots"], [])

    def test_batch_fails_atomically_for_reused_path(self):
        self.candidate("a")
        other = self.candidate("b")
        self.monitor.scan()
        items = [{"native_key": item["native_key"]} for item in self.monitor.list_resources("directory", "discovered")["items"]]
        self.assertEqual(len(items), 2)
        other.rename(self.root / "old")
        other.mkdir()
        with self.assertRaises(ResourceConflictError):
            self.monitor.directory_batch({"action": "register", "items": items})
        self.assertEqual(len(self.store.list_resources()), 1)

    def test_partial_probe_failures_do_not_erase_confirmed_activity(self):
        def failed_process():
            raise ResourceDiscoveryError("采集命令超时", reason="timeout")

        def failed_discovery(*args, **kwargs):
            raise OSError("临时故障")

        self.monitor.processes = failed_process
        self.monitor.directories = failed_discovery
        self.sources["docker:local"] = {"status": "unknown", "containers_ok": True}
        with self.assertLogs(level="WARNING"):
            self.monitor.scan()
        result = self.monitor.list_resources("directory")
        self.assertEqual(result["sources"]["processes"]["reason"], "timeout")
        self.assertEqual(result["sources"]["directories"]["status"], "unknown")
        self.assertEqual(result["items"][0]["state"], "unknown")
        self.monitor.processes = lambda: set()
        with self.assertLogs(level="WARNING"):
            self.monitor.scan()
        self.assertEqual(self.monitor.list_resources("directory")["items"][0]["state"], "inactive")
        self.paths = {self.folder}
        self.monitor.processes = lambda: self.paths
        with self.assertLogs(level="WARNING"):
            self.monitor.scan()
        self.assertEqual(self.monitor.list_resources("directory")["items"][0]["signals"], ["process"])

    def test_watcher_is_running_before_slow_external_discovery(self):
        def slow_provider():
            resource_id, = self.monitor.watcher.roots
            self.monitor.watcher.on_event(resource_id, "created", self.now)
            return [], self.sources

        self.monitor.providers = slow_provider
        self.monitor.scan()
        item, = self.monitor.list_resources("directory")["items"]
        self.assertEqual(item["signals"], ["file"])

    def test_missing_at_import_does_not_adopt_new_symlink_target(self):
        self.folder.rmdir()
        self.monitor.scan()
        first, = self.monitor.list_resources("directory", "registered")["items"]
        self.assertEqual(first["directory_status"], "missing")
        target = self.root / "other"
        target.mkdir()
        self.folder.symlink_to(target, target_is_directory=True)
        self.paths = {target}
        self.monitor.scan()
        linked, = self.monitor.list_resources("directory", "registered")["items"]
        self.assertEqual(linked["directory_status"], "replaced")
        self.assertEqual(linked["state"], "unknown")
        self.assertNotIn(first["id"], self.monitor.watcher.roots)
        self.folder.unlink()
        self.folder.mkdir()
        self.paths = {self.folder}
        self.monitor.scan()
        restored, = self.monitor.list_resources("directory", "registered")["items"]
        self.assertEqual(restored["id"], first["id"])
        self.assertEqual(restored["directory_status"], "ok")
        self.assertEqual(restored["signals"], ["process"])
