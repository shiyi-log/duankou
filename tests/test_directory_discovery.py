import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import directory_discovery as discovery


class DirectoryDiscoveryTests(unittest.TestCase):
    def setUp(self):
        space = tempfile.TemporaryDirectory()
        self.addCleanup(space.cleanup)
        self.home = Path(space.name).resolve()
        self.root = self.home / "Documents"
        self.root.mkdir()
        self.temp = self.home / "tmp"
        self.temp.mkdir()
        for context in (
            patch.object(Path, "home", return_value=self.home),
            patch.object(discovery, "TEMP_ROOT", self.temp),
        ):
            context.start()
            self.addCleanup(context.stop)

    def discover(self, roots=None, **kwargs):
        if roots is None:
            roots = discovery.default_roots()
        return discovery.discover_directories([str(p) for p in roots], **kwargs)

    def project(self, relative, marker="package.json"):
        folder = self.root / relative
        (folder / marker).parent.mkdir(exist_ok=True, parents=True)
        (folder / marker).touch()
        return folder

    def test_shallow_manifest_discovery_skips_dependencies_symlinks_and_nested_packages(self):
        web = self.project("web")
        backend = self.project("ChatGPT/group/后端", "pyproject.toml")
        self.project("ChatGPT/lib", "go.mod")
        self.project("web/nested")
        self.project("group/subgroup/too_deep")
        for name in (".venv", ".git", "node_modules", "target", "dist", "build", "vendor"):
            self.project(name + "/ignored")
        outside = self.project(self.home / "outside")
        (self.root / "alias").symlink_to(outside)
        linked = self.root / "linked"
        linked.mkdir()
        (linked / "package.json").symlink_to(outside / "package.json")
        rows, source = self.discover()
        self.assertEqual(source["status"], "ok")
        self.assertEqual([r["name"] for r in rows], ["后端", "lib", "web"])
        self.assertEqual(rows[0]["path"], str(backend))
        self.assertEqual(rows[-1]["inode"], web.stat().st_ino)
        self.assertIn("package.json", rows[-1]["markers"])

    def test_running_processes_and_mounts_must_be_in_scope_and_not_scanning_roots(self):
        group = self.root / "ChatGPT"
        running = group / "running"
        running.mkdir(parents=True)
        mounted = self.root / "mounted"
        mounted.mkdir()
        self.project(mounted / "api", "go.mod")
        custom = self.home / "projects"
        custom.mkdir()
        outside = self.home / "outside"
        outside.mkdir()
        paths = [self.root, group, custom, running, outside]
        rows, source = self.discover(
            [self.root, custom], process_paths=paths, container_paths=[str(mounted), str(group), str(outside)],
        )
        self.assertEqual(source["status"], "ok")
        self.assertEqual({r["name"] for r in rows}, {"running", "mounted", "api"})
        self.project(custom, "go.mod")
        rows, _ = self.discover([custom, custom], process_paths=paths)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["path"], str(custom))
        self.assertIn("go.mod", rows[0]["markers"])

    def test_worktree_requires_matching_backlink_and_common_repository(self):
        repo = self.project("主仓库", ".git/HEAD")
        admin = repo / ".git/worktrees/linked"
        admin.mkdir(parents=True)
        worktree = self.home / ".codex/worktrees/topic/独立 工作树"
        worktree.mkdir(parents=True)
        marker = worktree / ".git"
        marker.write_text(f"gitdir: {admin}\n")
        backlink = admin / "gitdir"
        backlink.write_text(f"{marker}\n")
        shared = admin / "commondir"
        shared.write_text("../..\n")
        rows, source = self.discover()
        self.assertEqual(source["status"], "ok")
        by_kind = {r["category"]: r for r in rows}
        self.assertEqual(by_kind["main"]["path"], str(repo))
        self.assertEqual(by_kind["worktree"]["main_path"], str(repo))
        marker.write_text("gitdir: " + os.path.relpath(admin, worktree) + "\n")
        backlink.write_text(os.path.relpath(marker, admin) + "\n")
        self.assertEqual(self.discover([worktree])[0][0]["main_path"], str(repo))
        shared.write_text("../../..\n")
        self.assertIsNone(self.discover([worktree])[0][0]["main_path"])
        shared.write_text("../..\n")
        backlink.write_text(str(repo / ".git"))
        self.assertIsNone(self.discover([worktree])[0][0]["main_path"])
        backlink.unlink()
        backlink.symlink_to(marker)
        self.assertIsNone(self.discover([worktree])[0][0]["main_path"])

    def test_unsafe_git_pointers_do_not_disclose_content_or_open_special_files(self):
        git = self.project("huge", ".git") / ".git"
        git.write_bytes(b"gitdir: " + b"x" * 10000)
        pipe = self.root / "pipe"
        pipe.mkdir()
        os.mkfifo(pipe / ".git")
        bad = self.project("bad", ".git")
        (bad / ".git").write_bytes(b"gitdir: /invalid\0outside")
        rows, source = self.discover()
        self.assertEqual(source["status"], "ok")
        self.assertEqual([r["name"] for r in rows], ["bad", "huge"])
        self.assertTrue(all(r["main_path"] is None for r in rows))
        self.assertNotIn("outside", str(rows))

    def test_shared_temp_and_private_area_need_project_evidence_and_limit_depth(self):
        self.project(self.temp / "temporary")
        self.project(self.temp / "unrelated/nested")
        self.project(self.home / ".codex/private/acceptance", "compose.yml")
        rows, source = self.discover()
        self.assertEqual(source["status"], "ok")
        self.assertEqual({r["name"]: r["category"] for r in rows}, {
            "temporary": "temporary", "acceptance": "test",
        })
        with patch.object(discovery.os, "getuid", return_value=-1):
            self.assertEqual(self.discover([self.temp])[0], [])

    def test_known_directory_identity_survives_rename_without_project_markers(self):
        original = self.root / "old"
        original.mkdir()
        info = original.stat()
        renamed = original.rename(self.root / "new")
        rows, source = self.discover(known_identities={(info.st_dev, info.st_ino)})
        self.assertEqual(source["status"], "ok")
        self.assertEqual([r["path"] for r in rows], [str(renamed)])
        self.assertFalse(self.discover()[0])

    def test_missing_custom_root_and_unreadable_folder_preserve_partial_results(self):
        self.project("good")
        blocked = self.root / "blocked"
        blocked.mkdir()
        original = os.scandir

        def limited(path):
            if path == blocked:
                raise PermissionError
            return original(path)

        for invalid in (self.home / "missing", self.home, self.home.parent, "/", "relative"):
            with self.subTest(invalid=invalid):
                rows, source = self.discover([self.root, invalid])
                self.assertEqual(source["status"], "unknown")
                self.assertEqual([r["name"] for r in rows], ["good"])
        with patch.object(discovery.os, "scandir", side_effect=limited):
            rows, source = self.discover()
        self.assertEqual(source["status"], "unknown")
        self.assertEqual([r["name"] for r in rows], ["good"])
        self.assertNotIn(str(self.home), source["error"])

    def test_limits_prevent_full_walk_and_empty_roots_disable_scan(self):
        self.project("sample")
        for setting in ("SCAN_SECONDS", "MAX_ENTRIES", "MAX_DIRECTORIES"):
            with self.subTest(setting=setting), patch.object(discovery, setting, 0):
                rows, source = self.discover()
                self.assertEqual(rows, [])
                self.assertEqual(source["status"], "unknown")
                self.assertIn("上限", source["error"])
        with patch.object(discovery.os, "scandir", side_effect=AssertionError):
            rows, source = self.discover([], process_paths=[self.root])
        self.assertEqual(source["status"], "ok")
        self.assertEqual(rows, [])


if __name__ == "__main__":
    unittest.main()
