import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from local_port_manager import PortRegistry
from resource_monitor import ResourceMonitor
from resource_store import ResourceStore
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
