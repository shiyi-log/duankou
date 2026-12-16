import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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

    def candidate(self, folder, **fields):
        path = self.root.resolve() / folder
        path.mkdir()
        info = path.stat()
        return {"path": str(path), "device": info.st_dev, "inode": info.st_ino, **fields}

    def test_directory_category_edit_clear_and_restore(self):
        item = self.candidate("目录")
        payload = {"kind": "directory", "path": item["path"], "name": "目录"}
        saved = self.store.create_resource({**payload, "category": "test", "metadata": {"note": 1}})
        resource_id = saved["id"]
        self.assertEqual(saved["category"], "test")
        updated = self.store.update_resource(resource_id, {"category": "worktree"})
        self.assertEqual(updated["metadata"], {"note": 1, "category": "worktree"})
        self.store.archive_resource(resource_id)
        restored = self.store.create_resource(payload)
        self.assertEqual(restored["id"], resource_id)
        self.assertEqual(restored["category"], "worktree")
        for invalid in ["", "invalid", {}, True]:
            with self.assertRaises(ResourceValidationError):
                self.store.update_resource(resource_id, {"category": invalid})
        self.assertEqual(self.store.get_resource(resource_id)["category"], "worktree")
        cleared = self.store.update_resource(resource_id, {"category": None})
        self.assertEqual(cleared["metadata"], {"note": 1})
        self.assertIsNone(cleared["category"])
        with self.assertRaises(ResourceValidationError):
            self.store.create_resource({"kind": "vm", "name": "无效分类", "category": "other"})
        vm = self.register_vm()
        with self.assertRaises(ResourceValidationError):
            self.store.update_resource(vm["id"], {"category": None})

    def test_port_import_backfills_but_never_overwrites_directory_identity(self):
        path = self.root / "稍后创建"
        projects = [{"id": "a", "name": "项目", "path": str(path)}]
        self.store.sync_port_projects(projects)
        item, = self.store.list_resources("directory")
        self.assertIsNone(item["category"])
        self.assertEqual(self.store.directory_identities(), {item["id"]: (None, None)})
        path.mkdir()
        self.store.sync_port_projects(projects)
        identity = (path.stat().st_dev, path.stat().st_ino)
        self.assertEqual(self.store.directory_identities(), {item["id"]: identity})
        moved = path.rename(self.root / "移动后")
        path.mkdir()
        self.store.sync_port_projects(projects)
        self.assertEqual(self.store.directory_identities(), {item["id"]: identity})
        self.store.archive_resource(item["id"])
        self.assertEqual(self.store.directory_identities(), {item["id"]: identity})
        with self.assertRaises(ResourceConflictError):
            self.store.directory_batch("register", [{
                "path": str(moved), "device": identity[0], "inode": identity[1],
            }])
        self.assertEqual(self.store.list_resources("directory"), [])

    def test_scan_roots_validate_deduplicate_and_persist_empty_override(self):
        self.assertEqual(self.store.directory_settings(), {"roots": None, "ignored": []})
        directory = self.candidate("项目")["path"]
        alias = self.root / "别名"
        alias.symlink_to(directory, target_is_directory=True)
        missing = str(self.root.resolve() / "待建")
        self.store.set_directory_roots([directory, str(alias), missing, missing])
        self.assertEqual(ResourceStore(self.db).directory_settings()["roots"], [directory, missing])
        for invalid in ["非列表", [None], ["/"], [str(Path.home())], ["."], ["~/Documents"],
                        [directory] * 33, [str(self.db)], [str(self.db / "子目录")]]:
            with self.subTest(invalid=invalid), self.assertRaises(ResourceValidationError):
                self.store.set_directory_roots(invalid)
        self.assertEqual(self.store.directory_settings()["roots"], [directory, missing])
        self.store.set_directory_roots([])
        self.assertEqual(ResourceStore(self.db).directory_settings()["roots"], [])
        self.store.set_directory_roots(None)
        self.assertIsNone(self.store.directory_settings()["roots"])

    def test_retargeted_symlinks_keep_port_binding_until_registry_path_changes(self):
        source = Path(self.candidate("原目录")["path"])
        destination = Path(self.candidate("其他目录")["path"])
        alias = self.root / "别名"
        alias.symlink_to(source, target_is_directory=True)
        ports = [
            {"id": "one", "name": "一", "path": str(source)},
            {"id": "two", "name": "二", "path": str(alias)},
            {"id": "three", "name": "三", "path": str(destination)},
        ]
        self.store.sync_port_projects(ports)
        original = {row["path"]: row for row in self.store.list_resources("directory")}
        self.assertEqual(original[str(source)]["port_project_ids"], ["port:one", "port:two"])
        identities = self.store.directory_identities()
        source.rename(self.root / "已移动")
        for target in (destination, Path.home()):
            source.symlink_to(target, target_is_directory=True)
            ResourceStore(self.db).sync_port_projects(ports)
            self.assertEqual(self.store.directory_identities(), identities)
            self.assertEqual({r["path"]: r for r in self.store.list_resources("directory")}, original)
            source.unlink()
        ports[0]["path"] = str(destination)
        self.store.sync_port_projects(ports)
        changed = {row["path"]: row for row in self.store.list_resources("directory")}
        self.assertEqual(changed[str(destination)]["port_project_ids"], ["port:one", "port:three"])
        self.assertEqual(changed[str(source)]["port_project_ids"], ["port:two"])

    def test_unsigned_inode_round_trip_and_out_of_range_batch_rollback(self):
        first = self.candidate("一")
        last = self.candidate("二")
        with self.assertRaises(ResourceValidationError):
            self.store.directory_batch("register", [first, {**last, "inode": 2 ** 64}])
        self.assertEqual(self.store.list_resources(), [])
        original_stat = Path.stat
        last["inode"] = 2 ** 64 - 1

        def large_inode(path, *args, **kwargs):
            result = original_stat(path, *args, **kwargs)
            if str(path) == last["path"]:
                return os.stat_result((result.st_mode, last["inode"], *result[2:]))
            return result

        with patch.object(Path, "stat", large_inode):
            resource_id, = self.store.directory_batch("register", [last])
            self.assertEqual(self.store.directory_identities()[resource_id], (last["device"], last["inode"]))
            with self.assertRaises(ResourceConflictError):
                self.store.directory_batch("ignore", [last])

    def test_worktree_suggestion_checks_main_identity_and_current_ownership_in_transaction(self):
        project = self.store.create_project({"name": "主项目"})
        main = self.candidate("主仓库", project_ids=[project["id"]])
        main_id, = self.store.directory_batch("register", [main])
        alias = self.root / "仓库别名"
        alias.symlink_to(main["path"], target_is_directory=True)
        worktree = self.candidate("工作树", main_path=str(alias), suggested_project_ids=[project["id"]])
        first = self.candidate("另一个目录")
        self.store.update_resource(main_id, {"project_ids": []})
        with self.assertRaisesRegex(ResourceConflictError, "主仓库归属已变化"):
            self.store.directory_batch("register", [first, worktree])
        self.assertEqual(len(self.store.list_resources()), 1)
        self.store.update_resource(main_id, {"project_ids": [project["id"]]})
        recorded = Path(main["path"])
        moved = recorded.rename(self.root / "移动后")
        recorded.mkdir()
        with self.assertRaisesRegex(ResourceConflictError, "主仓库归属已变化"):
            self.store.directory_batch("register", [{**worktree, "main_path": str(moved)}])
        recorded.rmdir()
        moved.rename(recorded)
        self.assertEqual(len(self.store.directory_batch("register", [worktree])), 1)

    def test_directory_batch_detects_replaced_directory_and_symlink_to_moved_target(self):
        first = self.candidate("目录一")
        last = self.candidate("目录二")
        original = Path(last["path"])
        moved = original.rename(self.root / "已改名")
        for action in ("register", "ignore"):
            with self.assertRaises(ResourceConflictError):
                self.store.directory_batch(action, [first, last])
        original.mkdir()
        with self.assertRaises(ResourceConflictError):
            self.store.directory_batch("register", [first, last])
        original.rmdir()
        original.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(ResourceConflictError):
            self.store.directory_batch("register", [first, last])
        self.assertEqual(self.store.list_resources(), [])
        self.assertEqual(self.store.directory_settings()["ignored"], [])

    def test_directory_batch_checks_snapshot_and_rolls_back_ownership(self):
        project = self.store.create_project({"name": "已有项目"})
        first = self.candidate("主目录", category="main", project_ids=[project["id"]])
        last = self.candidate("测试目录", name="测试环境", category="test")
        for invalid in [first, {**last, "project_ids": ["missing"]}, {**last, "category": "bad"},
                        {**last, "inode": last["inode"] + 1}, {**last, "device": True}]:
            with self.assertRaises(ResourceValidationError):
                self.store.directory_batch("register", [first, invalid])
            self.assertEqual(self.store.list_resources(), [])
            with sqlite3.connect(self.db) as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM resource_history").fetchone()[0], 0)
        created = self.store.directory_batch("register", [first, last])
        main, test = map(self.store.get_resource, created)
        self.assertEqual(main["name"], "主目录")
        self.assertEqual(main["project_ids"], [project["id"]])
        self.assertEqual(self.store.activity(main["id"])["items"][0]["type"], "ownership")
        self.assertEqual(test["name"], "测试环境")
        self.assertEqual(test["category"], "test")
        self.store.archive_resource(test["id"])
        for action in ["register", "ignore"]:
            for existing in [first, last]:
                with self.assertRaises(ResourceConflictError):
                    self.store.directory_batch(action, [existing])
        self.assertTrue(self.store.get_resource(test["id"])["archived"])

    def test_directory_ignore_is_reversible_transactional_and_does_not_block_manual_or_port(self):
        first = self.candidate("甲")
        last = self.candidate("乙")
        for invalid in [[], [first] * 101, [None], [first, first]]:
            with self.assertRaises(ResourceValidationError):
                self.store.directory_batch("ignore", invalid)
        self.assertEqual(self.store.directory_settings()["ignored"], [])
        self.store.directory_batch("ignore", [first, last])
        paths = sorted([first["path"], last["path"]])
        self.assertEqual(ResourceStore(self.db).directory_settings()["ignored"], paths)
        with self.assertRaises(ResourceConflictError):
            self.store.directory_batch("register", [last])
        Path(first["path"]).rmdir()
        with self.assertRaises(ResourceConflictError):
            self.store.directory_batch("unignore", [{"path": first["path"]}, {"path": "未忽略"}])
        self.assertEqual(self.store.directory_settings()["ignored"], paths)
        self.store.directory_batch("unignore", [{"path": first["path"]}])
        self.store.create_resource({"kind": "directory", "name": "手动登记", "path": last["path"]})
        self.assertEqual(self.store.directory_settings()["ignored"], [])
        other = self.candidate("端口")
        self.store.directory_batch("ignore", [other])
        self.store.sync_port_projects([{"id": "web", "name": "端口项目", "path": other["path"]}])
        self.assertEqual(self.store.directory_settings()["ignored"], [])
        self.assertEqual(len(self.store.list_resources("directory")), 2)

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
