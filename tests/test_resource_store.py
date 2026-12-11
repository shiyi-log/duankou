import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

from resource_store import ResourceConflictError, ResourceStore, ResourceValidationError, canonical_disk_path


class ResourceStoreTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.db = self.root / "resources.sqlite3"
        self.now = 1000
        self.store = ResourceStore(self.db, clock=lambda: self.now)

    def register_vm(self, name="虚拟机"):
        return self.store.create_resource({
            "kind": "vm", "provider": "orbstack", "source": "orbstack",
            "native_key": name, "name": name, "metadata": {"vm_id": name},
        })

    def test_imported_directory_preserves_shared_port_ownership_and_manual_links(self):
        directory = self.root / "共享目录"
        directory.mkdir()
        alias = self.root / "同一目录"
        alias.symlink_to(directory, target_is_directory=True)
        port_projects = [
            {"id": "first", "name": "端口项目一", "path": str(directory)},
            {"id": "second", "name": "端口项目二", "path": str(alias)},
            {"id": "local-port-manager", "name": "系统项目", "path": str(directory)},
        ]
        self.store.sync_port_projects(port_projects)
        resource, = self.store.list_resources("directory")
        self.assertEqual(resource["path"], str(directory.resolve()))
        self.assertEqual(resource["project_ids"], ["port:first", "port:second"])
        self.assertEqual(resource["port_project_ids"], resource["project_ids"])
        with self.assertRaisesRegex(ResourceConflictError, "资源已登记"):
            self.store.create_resource({"kind": "directory", "name": "重复目录", "path": str(alias)})

        self.now += 10
        project = self.store.create_project({"name": "无端口项目"})
        updated = self.store.update_resource(resource["id"], {"project_ids": [project["id"], "port:first"]})
        self.assertEqual(set(updated["project_ids"]), {"port:first", "port:second", project["id"]})
        self.store.sync_port_projects(port_projects[:1])
        updated = self.store.get_resource(resource["id"])
        self.assertEqual(set(updated["project_ids"]), {"port:first", project["id"]})
        self.assertEqual(updated["port_project_ids"], ["port:first"])
        self.assertEqual([item["id"] for item in self.store.list_projects() if item["archived"]], ["port:second"])

        audit = self.store.activity(resource["id"])["items"]
        self.assertEqual(len(audit), 3)
        self.assertEqual({item["id"] for item in audit[0]["previous"]}, {"port:first", "port:second", project["id"]})
        self.assertEqual({item["id"] for item in audit[0]["current"]}, {"port:first", project["id"]})

    def test_failed_owner_change_rolls_back_resource_and_casefold_project_conflicts(self):
        self.store.create_project({"name": "Office"})
        with self.assertRaises(ResourceConflictError):
            self.store.create_project({"name": "ＯＦＦＩＣＥ"})
        with self.assertRaises(ResourceValidationError):
            self.store.create_resource({"kind": "vm", "name": "没有归属", "project_ids": ["missing"]})
        self.assertEqual(self.store.list_resources(), [])
        vm = self.register_vm()
        with self.assertRaises(ResourceValidationError):
            self.store.update_resource(vm["id"], {"name": "不会生效", "project_ids": ["missing"]})
        self.assertEqual(self.store.get_resource(vm["id"])["name"], vm["name"])

    def test_active_spans_only_include_consecutive_positive_samples(self):
        vm = self.register_vm()
        resource_id = vm["id"]
        self.assertEqual(os.stat(self.db).st_mode & 0o777, 0o600)
        self.assertEqual(vm["source"], "orbstack")
        self.assertEqual(vm["metadata"], {"vm_id": vm["name"]})
        active = {resource_id: {"state": "active", "signals": ["runtime"]}}
        for self.now in (1000, 1060):
            self.store.apply_observations(active, self.now)
        self.assertEqual(self.store.get_resource(resource_id)["active_seconds_7d"], 60)
        self.now = 1120
        self.store.apply_observations({resource_id: {"state": "unknown"}}, self.now)
        self.assertEqual(self.store.get_resource(resource_id)["state"], "unknown")
        for self.now in (1180, 1240, 5000, 5060):
            self.store.apply_observations(active, self.now)
        self.store.apply_observations(active, 5070, discontinuity=True)
        self.now = 5070
        result = self.store.get_resource(resource_id)
        self.assertEqual(result["active_seconds_7d"], 180)
        self.assertEqual(result["last_active_at"], 5070)
        history = self.store.activity(resource_id)["items"]
        self.assertEqual([(item["start_at"], item["end_at"], item["open"]) for item in history], [
            (5070, 5070, True), (5000, 5060, False), (1180, 1240, False), (1000, 1060, False),
        ])
        self.now = 999999
        self.assertEqual(self.store.get_resource(resource_id)["state"], "unknown")
        self.assertEqual(self.store.get_resource(resource_id)["active_seconds_7d"], 0)

    def test_directory_file_and_runtime_intervals_use_union(self):
        directory = self.root / "项目目录"
        directory.mkdir()
        resource_id = self.store.create_resource({
            "kind": "directory", "name": "项目目录", "path": str(directory),
        })["id"]
        self.store.record_directory_event(resource_id, "created", 1000)
        self.store.apply_observations({resource_id: {"state": "active", "signals": ["process", "container"]}}, 1030)
        self.store.record_directory_event(resource_id, "renamed", 1045)
        self.store.apply_observations({resource_id: {"state": "active", "signals": ["process", "container"]}}, 1090)
        self.now = 1100
        resource = self.store.get_resource(resource_id)
        self.assertEqual(resource["active_seconds_7d"], 90)
        self.assertEqual(set(resource["signals"]), {"process", "container", "file"})
        self.store.end_directory_activity([resource_id])
        self.assertEqual(set(self.store.get_resource(resource_id)["signals"]), {"process", "container"})
        self.store.record_directory_event(resource_id, "modified", 1120)
        self.now = 1125
        history = self.store.activity(resource_id)["items"]
        file_sessions = [item for item in history if item["source"] == "file"]
        self.assertEqual([(item["start_at"], item["end_at"]) for item in file_sessions], [(1120, 1120), (1000, 1045)])

    def test_archive_history_and_restore_same_resource(self):
        vm = self.register_vm()
        self.store.apply_observations({vm["id"]: {"state": "active"}}, self.now)
        archived = self.store.archive_resource(vm["id"])
        self.assertTrue(archived["archived"])
        self.assertEqual(self.store.list_resources(), [])
        self.assertEqual(self.store.list_resources(include_archived=True)[0]["id"], vm["id"])
        history = self.store.activity(vm["id"])["items"]
        self.assertFalse(history[0]["open"])
        self.now += 30
        restored = self.register_vm()
        self.assertEqual(restored["id"], vm["id"])
        self.assertEqual(restored["state"], "unknown")
        self.assertFalse(restored["archived"])
        self.assertEqual(self.store.activity(vm["id"])["items"], history)

    def test_archived_import_is_not_restored_during_port_reconciliation(self):
        projects = [{"id": "first", "name": "端口项目一", "path": str(self.root)}]
        self.store.sync_port_projects(projects)
        resource, = self.store.list_resources("directory")
        self.store.archive_resource(resource["id"])
        self.store.sync_port_projects(projects)
        self.assertEqual(self.store.list_resources(), [])
        restored = self.store.create_resource({"kind": "directory", "name": "恢复资源", "path": str(self.root)})
        self.assertEqual(restored["id"], resource["id"])
        self.assertEqual(restored["project_ids"], ["port:first"])

    def test_disk_can_link_only_to_registered_vm(self):
        vm = self.register_vm()
        path = self.root / "测试软盘.dmg"
        disk = self.store.create_resource({
            "kind": "disk", "name": "测试软盘", "path": str(path), "linked_vm_id": vm["id"],
        })
        self.assertEqual(disk["linked_vm_id"], vm["id"])
        with self.assertRaises(ResourceValidationError):
            self.store.update_resource(disk["id"], {"linked_vm_id": disk["id"]})
        self.assertIsNone(self.store.update_resource(disk["id"], {"linked_vm_id": None})["linked_vm_id"])

    def test_rename_accepts_unchanged_link_to_archived_vm(self):
        vm = self.register_vm()
        disk = self.store.create_resource({"kind": "disk", "name": "工作盘", "linked_vm_id": vm["id"]})
        self.store.archive_resource(vm["id"])
        updated = self.store.update_resource(disk["id"], {"name": "归档虚拟机的盘", "linked_vm_id": vm["id"]})
        self.assertEqual(updated["name"], "归档虚拟机的盘")
        self.assertEqual(updated["linked_vm_id"], vm["id"])
        with self.assertRaises(ResourceValidationError):
            self.store.create_resource({"kind": "disk", "name": "另一个盘", "linked_vm_id": vm["id"]})

    def test_disk_path_deduplicates_manual_and_detected_record_without_changing_provider(self):
        path = self.root / "测试软盘.dmg"
        path.touch()
        alias = self.root / "测试软盘别名.dmg"
        alias.symlink_to(path)
        manual = self.store.create_resource({"kind": "disk", "name": "手工登记", "path": str(path)})
        discovered = {
            "kind": "disk", "name": "已挂载虚拟盘", "path": str(alias),
            "provider": "hdiutil", "native_key": "mounted", "source": "hdiutil",
        }
        with self.assertRaisesRegex(ResourceConflictError, "资源已登记"):
            self.store.create_resource(discovered)
        self.store.archive_resource(manual["id"])
        restored = self.store.create_resource(discovered)
        self.assertEqual(restored["id"], manual["id"])
        self.assertEqual(restored["provider"], "manual")
        self.assertEqual(restored["native_key"], manual["native_key"])

    @unittest.skipUnless(sys.platform == "darwin", "需要 macOS 文件系统路径查询")
    def test_disk_path_casing_reuses_legacy_identity(self):
        path = self.root / "WorkDisk.sparsebundle"
        path.mkdir()
        alias = path.with_name("workdisk.SPARSEBUNDLE")
        if not alias.is_dir():
            self.skipTest("需要大小写不敏感卷")
        self.assertEqual(canonical_disk_path(alias), path.resolve())
        missing_path = self.root / "未创建的映像.dmg"
        self.assertEqual(canonical_disk_path(missing_path), missing_path.resolve())

        manual = self.store.create_resource({"kind": "disk", "name": "手工登记", "path": str(path)})
        legacy_path = str(alias.resolve())
        with sqlite3.connect(self.db) as connection:
            connection.execute(
                "UPDATE resources SET path = ?, native_key = ? WHERE id = ?",
                (legacy_path, legacy_path, manual["id"]),
            )
        detected = {
            "kind": "disk", "name": "已挂载映像", "path": str(path),
            "provider": "hdiutil", "native_key": "mounted", "source": "hdiutil",
        }
        with self.assertRaises(ResourceConflictError):
            self.store.create_resource(detected)
        self.store.archive_resource(manual["id"])
        restored = self.store.create_resource(detected)
        self.assertEqual(restored["id"], manual["id"])
        self.assertEqual(restored["path"], legacy_path)

    def test_activity_paginates_over_tied_events_and_filters_by_overlap(self):
        vm = self.register_vm()
        resource_id = vm["id"]
        signals = [f"signal-{index}" for index in range(56)]
        self.store.apply_observations({resource_id: {"state": "active", "signals": signals}}, 1000)
        self.store.apply_observations({resource_id: {"state": "active", "signals": signals}}, 1060)
        self.now = 1070
        first = self.store.activity(resource_id, "1030", "1040")
        second = self.store.activity(resource_id, "1030", "1040", first["next_cursor"])
        self.assertEqual(len(first["items"]), 50)
        self.assertEqual(len(second["items"]), 6)
        self.assertIsNone(second["next_cursor"])
        self.assertEqual(len({item["id"] for page in (first, second) for item in page["items"]}), 56)
        self.assertEqual(self.store.activity(resource_id, "1061")["items"], [])
        with self.assertRaises(ResourceValidationError):
            self.store.activity(resource_id, "NaN")


if __name__ == "__main__":
    unittest.main()
