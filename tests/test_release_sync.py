"""用内存中的两端发行记录验证发布顺序与故障补跑，不访问真实仓库。"""

from copy import deepcopy
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import package_release, release
from scripts.release import SOURCE, TARGET


TAG, SHA, OTHER = "v1.3.1", "a" * 40, "b" * 40


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dist = Path(temp.name) / "dist"
        self.mirror = Path(temp.name) / "mirror"
        self.tags, self.records, self.writes = {}, {}, []
        self.peeled = {}
        self.latest = {}
        self.other_releases = {SOURCE: [], TARGET: []}
        self.files = {SOURCE: {}, TARGET: {}}
        self.reads = {SOURCE: set(), TARGET: set()}
        for stub in (
            patch.dict(os.environ, GITHUB_REPOSITORY=SOURCE, GITHUB_REF="refs/heads/main",
                       GITHUB_SHA=SHA, OPERATION="publish"),
            patch("subprocess.run", side_effect=AssertionError("禁止外部调用")),
            patch.object(release, "git", side_effect=self.git),
            patch.object(release, "tip", return_value=SHA),
            patch.object(release, "check_main", return_value=SHA),
            patch.object(release, "api", side_effect=self.api),
            patch.object(release, "gh", side_effect=self.gh),
            patch.object(release, "print", create=True),
        ):
            stub.start()
            self.addCleanup(stub.stop)
        with patch.object(package_release, "git", return_value=b"0"), \
                patch.object(package_release, "source_files", return_value={"VERSION": b"1.3.1\n"}):
            release.run("build", TAG, SHA, self.dist)

    def git(self, command, *args):
        if command == "rev-parse":
            return SHA
        if command == "merge-base":
            self.assertEqual(args, ("--is-ancestor", SHA, "HEAD"))
            return ""
        if command == "show":
            return {f"{SHA}:VERSION": "1.3.1", f"{SHA}:CHANGELOG.md": f"## {TAG} - date\n\n修复\n"}[args[0]]
        if command == "archive":
            Path(args[args.index("-o") + 1]).write_bytes(b"source archive")
            return ""
        self.assertEqual(command, "ls-remote")
        url, ref, peeled = args
        repo = url.removeprefix("https://github.com/").removesuffix(".git")
        if repo not in self.tags:
            return ""
        oid = self.tags[repo]
        return f"{oid}\t{ref}" + (f"\n{self.peeled.get(repo, SHA)}\t{peeled}" if oid != SHA else "")

    def api(self, repo, path, method="GET", **data):
        if method == "GET" and path == "/releases/latest":
            return {"tag_name": self.latest[repo]}
        if method == "GET" and path.startswith("/releases?"):
            return deepcopy(self.other_releases[repo] + ([self.records[repo]] if repo in self.records else []))
        self.assertEqual(repo, SOURCE, "禁止写入个人仓库")
        self.writes.append((repo, method, path))
        if method == "POST" and path == "/git/refs":
            self.assertNotIn(repo, self.tags)
            self.assertEqual(data["ref"], "refs/tags/" + TAG)
            self.tags[repo] = data["sha"]
        elif method == "POST" and path == "/releases":
            self.assertIn(repo, self.tags)
            self.assertNotIn(repo, self.records)
            self.assertTrue(data["draft"])
            self.records[repo] = dict(data, id=1, html_url="test", assets=[])
        elif method == "PATCH" and path == "/releases/1":
            self.assertIn(data["make_latest"], ("true", "false"))
            if data.pop("make_latest") == "true":
                self.latest[repo] = TAG
            self.assertEqual(data, {"draft": False})
            self.assertEqual(self.reads[repo], release.filenames(TAG))
            self.records[repo].update(data, published_at="2026-12-29")
        elif method == "DELETE" and path == "/releases/assets/100":
            self.assertTrue(self.records[repo]["draft"])
            asset = self.records[repo]["assets"].pop()
            self.assertEqual((asset["id"], asset["size"], asset["state"]), (100, 0, "starter"))
            return None
        else:
            self.fail((method, path))
        return deepcopy(self.records.get(repo))

    def gh(self, repo, *args):
        assets = self.records[repo]["assets"]
        if args[0] == "api":
            name = assets[int(args[1].split("/")[-1])]["name"]
            self.reads[repo].add(name)
            item = assets[int(args[1].split("/")[-1])]
            item["download_count"] = item.get("download_count", 0) + 1
            return self.files[repo][name]
        self.assertEqual(repo, SOURCE, "禁止向个人仓库上传附件")
        self.assertEqual(args[:3], ("release", "upload", TAG))
        self.assertTrue(self.records[repo]["draft"])
        path = Path(args[3])
        self.assertNotIn(path.name, self.files[repo])
        self.files[repo][path.name] = path.read_bytes()
        self.writes.append((repo, "upload", path.name))
        assets.append(dict(id=len(assets), name=path.name, state="uploaded", size=path.stat().st_size))

    def controller_finished(self):
        self.tags[TARGET] = self.tags[SOURCE]
        self.latest[TARGET] = self.latest[SOURCE]
        self.records[TARGET] = deepcopy(self.records[SOURCE])
        self.records[TARGET].update(id=2, published_at="2026-12-30")
        self.files[TARGET] = dict(self.files[SOURCE])

    def test_publish_then_wait_for_controller_and_verify_without_writing(self):
        release.run("gate", TAG, SHA, self.dist)
        release.run("publish", TAG, SHA, self.dist)
        self.assertFalse(self.records[SOURCE]["draft"])
        self.assertEqual(self.tags, {SOURCE: SHA})
        self.tags[SOURCE] = OTHER  # 附注标签，剥离附注后仍为 SHA。
        self.writes.clear()
        with patch.object(release, "build", side_effect=AssertionError("镜像禁止重建")), \
                patch.object(release.time, "sleep", side_effect=lambda _: self.controller_finished()) as sleep:
            release.wait_for(lambda: release.run("mirror", TAG, SHA, self.mirror))
            sleep.assert_called_once()
            self.assertEqual(self.reads[TARGET], release.filenames(TAG))
            self.assertFalse(self.mirror.exists())
            release.run("mirror", TAG, SHA, self.mirror)
            self.assertEqual(self.writes, [])

    def test_notes_read_version_only_from_heading(self):
        for suffix in ("", " - 2026-12-27", "\t更新记录"):
            with patch.object(release, "git", return_value=f"# 历史\n## {TAG}{suffix}\n修复\n## v1.3.0\n旧版"):
                self.assertEqual(release.notes(TAG, SHA)["body"], "修复")
        for text in (f"## {TAG}\n", f"## {TAG}\n说明\n## {TAG}\n重复", f"## {TAG}0\n相似"):
            with patch.object(release, "git", return_value=text), self.assertRaises(RuntimeError):
                release.notes(TAG, SHA)

    def test_publish_and_mirror_recheck_main_history_after_ci(self):
        lookup = self.api

        def compare(repo, path, *args, **kwargs):
            if path.startswith("/compare/"):
                self.assertEqual((repo, path), (SOURCE, f"/compare/{SHA}...{OTHER}?per_page=1"))
                return {"status": self.relation, "merge_base_commit": {"sha": SHA}}
            return lookup(repo, path, *args, **kwargs)

        with patch.object(release, "tip", return_value=OTHER), patch.object(release, "check_main", return_value=OTHER), \
                patch.object(release, "api", side_effect=compare):
            self.relation = "diverged"
            with self.assertRaisesRegex(RuntimeError, "已不在组织 main 历史中"):
                release.run("publish", TAG, SHA, self.dist)
            self.assertFalse(self.writes)
            self.relation = "ahead"
            release.run("publish", TAG, SHA, self.dist)
            self.assertEqual(self.tags, {SOURCE: SHA})
            self.writes.clear()
            self.relation = "diverged"
            with self.assertRaisesRegex(RuntimeError, "已不在组织 main 历史中"):
                release.run("mirror", TAG, SHA, self.mirror)
            self.assertFalse(self.writes)
            self.assertNotIn(TARGET, self.tags)
            self.relation = "ahead"
            self.controller_finished()
            release.run("mirror", TAG, SHA, self.mirror)
            self.assertEqual(self.tags[TARGET], SHA)

    def test_lost_publication_receipt_retries_read_only(self):
        def lose_reply(repo, path, method="GET", **data):
            result = self.api(repo, path, method, **data)
            if method == "PATCH":
                raise release.Retry("发布成功后连接中断")
            return result

        with patch.object(release, "api", side_effect=lose_reply), self.assertRaises(release.Retry):
            release.run("publish", TAG, SHA, self.dist)
        self.assertFalse(self.records[SOURCE]["draft"])
        for method, path in (("POST", "/git/refs"), ("POST", "/releases"), ("PATCH", "/releases/1")):
            self.assertEqual(self.writes.count((SOURCE, method, path)), 1)
        self.assertEqual(sum(method == "upload" for _, method, _ in self.writes), 5)
        self.writes.clear()
        self.reads[SOURCE].clear()
        release.run("publish", TAG, SHA, self.dist)
        self.assertEqual(self.reads[SOURCE], release.filenames(TAG))
        self.assertEqual(self.writes, [])

    def test_resume_draft_after_interrupted_upload(self):
        with patch.object(release, "gh", side_effect=release.Retry):
            with self.assertRaises(release.Retry):
                release.run("publish", TAG, SHA, self.dist)
        self.assertTrue(self.records[SOURCE]["draft"])
        with self.assertRaises(RuntimeError):
            release.run("mirror", TAG, SHA, self.mirror)
        self.assertNotIn(TARGET, self.tags)
        self.gh(SOURCE, "release", "upload", TAG, str(self.dist / "manifest.json"))
        self.records[SOURCE]["assets"].append(dict(id=100, name="SHA256SUMS", state="starter", size=0))
        release.run("publish", TAG, SHA, self.dist)
        self.assertFalse(self.records[SOURCE]["draft"])
        self.assertEqual(len(self.files[SOURCE]), 5)
        self.assertEqual(self.writes.count((SOURCE, "DELETE", "/releases/assets/100")), 1)
        self.assertEqual(self.writes.count((SOURCE, "upload", "manifest.json")), 1)

    def test_early_publication_after_first_upload_stops_all_writes(self):
        def publish_early(repo, *args):
            result = self.gh(repo, *args)
            if args[0] == "release":
                self.records[repo].update(draft=False, published_at="2026-12-29")
            return result

        with patch.object(release, "gh", side_effect=publish_early), self.assertRaisesRegex(RuntimeError, "已发布"):
            release.run("publish", TAG, SHA, self.dist)
        self.assertEqual([action for _, action, _ in self.writes], ["POST", "POST", "upload"])

    def test_recheck_draft_before_upload_after_reading_existing_assets(self):
        with patch.object(release, "gh", side_effect=release.Retry), self.assertRaises(release.Retry):
            release.run("publish", TAG, SHA, self.dist)
        self.gh(SOURCE, "release", "upload", TAG, str(self.dist / "manifest.json"))
        self.writes.clear()
        draft = deepcopy(self.records[SOURCE])
        existing = draft["assets"][0]
        changes = (
            dict(draft=False), dict(id=2), dict(body="新说明"), dict(prerelease=True),
            dict(assets=[dict(existing, id=2)]), dict(assets=[dict(existing, state="starter")]),
            dict(assets=[existing, dict(existing, id=2, name="SHA256SUMS")]),
        )
        for change in changes:
            self.records[SOURCE] = deepcopy(draft)

            def change_while_reading(repo, *args):
                data = self.gh(repo, *args)
                self.records[repo].update(change)
                return data

            with self.subTest(change=change), patch.object(release, "gh", side_effect=change_while_reading), \
                    self.assertRaisesRegex(RuntimeError, "草稿"):
                release.run("publish", TAG, SHA, self.dist)
            self.assertFalse(self.writes)

    def test_target_tag_conflict_after_gate_stops_before_first_write(self):
        release.run("gate", TAG, SHA, self.dist)
        self.tags[TARGET] = OTHER
        for commit in (OTHER, SHA):
            self.peeled[TARGET] = commit
            with self.subTest(commit=commit), self.assertRaisesRegex(RuntimeError, "标签"):
                release.run("publish", TAG, SHA, self.dist)
            self.assertFalse(self.writes)
        self.tags[TARGET] = SHA
        release.run("publish", TAG, SHA, self.dist)
        self.assertFalse(self.records[SOURCE]["draft"])

    def test_target_tag_conflict_during_readback_preserves_draft(self):
        original = release.fetch

        def conflict(repo, record, tag):
            files = original(repo, record, tag)
            if record["draft"] and files.keys() == release.filenames(tag):
                self.tags[TARGET] = OTHER
            return files

        with patch.object(release, "fetch", side_effect=conflict), self.assertRaisesRegex(RuntimeError, "标签对象"):
            release.run("publish", TAG, SHA, self.dist)
        self.assertTrue(self.records[SOURCE]["draft"])
        self.assertNotIn((SOURCE, "PATCH", "/releases/1"), self.writes)
        self.writes.clear()
        with self.assertRaisesRegex(RuntimeError, "标签对象"):
            release.run("publish", TAG, SHA, self.dist)
        self.assertFalse(self.writes)
        del self.tags[TARGET]
        release.run("publish", TAG, SHA, self.dist)
        self.assertEqual(self.writes, [(SOURCE, "PATCH", "/releases/1")])

    def test_changed_draft_during_readback_is_not_published(self):
        original = release.fetch

        def change_draft(repo, record, tag):
            files = original(repo, record, tag)
            if record["draft"] and files:
                self.records[repo]["assets"][0]["id"] = 404
            return files

        with patch.object(release, "fetch", side_effect=change_draft), self.assertRaisesRegex(RuntimeError, "附件发生变化"):
            release.run("publish", TAG, SHA, self.dist)
        self.assertTrue(self.records[SOURCE]["draft"])
        self.assertNotIn((SOURCE, "PATCH", "/releases/1"), self.writes)

    def test_main_changes_after_draft_readback_stop_publication(self):
        original = release.fetch

        def read_draft(repo, record, tag):
            files = original(repo, record, tag)
            if record["draft"] and len(files) == 5:
                release.tip.return_value = OTHER
            return files

        def compare(repo, path, *args, **kwargs):
            if path == f"/compare/{SHA}...{OTHER}?per_page=1":
                return {"status": "diverged"}
            return self.api(repo, path, *args, **kwargs)

        with patch.object(release, "fetch", side_effect=read_draft), \
                patch.object(release, "api", side_effect=compare), self.assertRaisesRegex(RuntimeError, "已不在组织 main 历史中"):
            release.run("publish", TAG, SHA, self.dist)
        self.assertTrue(self.records[SOURCE]["draft"])
        self.assertNotIn((SOURCE, "PATCH", "/releases/1"), self.writes)
        release.tip.return_value = SHA
        release.run("publish", TAG, SHA, self.dist)
        self.assertFalse(self.records[SOURCE]["draft"])

    def test_detect_changes_during_download_on_either_side(self):
        release.run("publish", TAG, SHA, self.dist)
        self.controller_finished()
        self.writes.clear()

        for changed in (SOURCE, TARGET):
            def change_notes(repo, *args):
                if repo == TARGET:
                    self.records[changed]["body"] = "更新的说明"
                return self.gh(repo, *args)

            with patch.object(release, "gh", side_effect=change_notes), self.assertRaisesRegex(RuntimeError, "发行已变化"):
                release.run("mirror", TAG, SHA, self.mirror)
            self.records[changed]["body"] = "修复"
        self.assertFalse(self.writes)

    def test_never_delete_nonempty_unknown_or_published_starter(self):
        with patch.object(release, "gh", side_effect=release.Retry), self.assertRaises(release.Retry):
            release.run("publish", TAG, SHA, self.dist)
        record = self.records[SOURCE]
        self.writes.clear()
        for draft, name, size in ((True, "SHA256SUMS", 2), (True, "extra", 0), (False, "SHA256SUMS", 0)):
            record.update(draft=draft, assets=[dict(id=100, name=name, state="starter", size=size)])
            with self.assertRaises(RuntimeError):
                release.run("publish", TAG, SHA, self.dist)
            self.assertFalse(self.writes)

    def test_older_backfill_does_not_move_latest_on_either_side(self):
        for repo in (SOURCE, TARGET):
            self.latest[repo] = "v1.4.0"
            self.other_releases[repo].append(dict(tag_name="1.0.0", draft=False, prerelease=False))
            self.other_releases[repo].append(dict(tag_name="v1.4.0", draft=False, prerelease=False))
        release.run("publish", TAG, SHA, self.dist)
        self.controller_finished()
        self.writes.clear()
        self.latest[TARGET] = TAG
        with self.assertRaisesRegex(release.Retry, "Latest"):
            release.run("mirror", TAG, SHA, self.mirror)
        self.latest[TARGET] = "v1.4.0"
        release.run("mirror", TAG, SHA, self.mirror)
        self.assertEqual(self.latest, {SOURCE: "v1.4.0", TARGET: "v1.4.0"})
        self.assertFalse(self.records[TARGET]["draft"])
        self.assertFalse(self.writes)

    def test_nonstandard_history_allows_advancing_standard_latest(self):
        self.other_releases[SOURCE] = [
            dict(tag_name=tag, draft=False, prerelease=False) for tag in ("1.0.0", "v1.3.0")
        ]
        self.latest[SOURCE] = "v1.3.0"
        release.run("publish", TAG, SHA, self.dist)
        self.assertEqual(self.latest[SOURCE], TAG)

    def test_unknown_latest_is_preserved(self):
        self.other_releases[SOURCE] = [
            dict(tag_name=tag, draft=False, prerelease=False) for tag in ("1.0.0", "v1.3.0")
        ]
        self.latest[SOURCE] = "1.0.0"
        release.run("publish", TAG, SHA, self.dist)
        self.assertEqual(self.latest[SOURCE], "1.0.0")

    def test_latest_changes_between_reads_require_retry(self):
        release.run("publish", TAG, SHA, self.dist)
        self.controller_finished()

        def advance(repo, path, *args, **kwargs):
            if repo == TARGET and path == "/releases/latest":
                self.latest[SOURCE] = "v1.4.0"
            return self.api(repo, path, *args, **kwargs)

        with patch.object(release, "api", side_effect=advance), self.assertRaisesRegex(release.Retry, "Latest"):
            release.run("mirror", TAG, SHA, self.mirror)

    def test_draft_is_pending_but_published_mismatches_stop(self):
        release.run("publish", TAG, SHA, self.dist)
        self.controller_finished()
        self.writes.clear()
        with patch.dict(self.records[TARGET], draft=True), self.assertRaises(release.Retry):
            release.run("mirror", TAG, SHA, self.mirror)
        for change in ({"name": "旧标题"}, {"body": "错误说明"}, {"prerelease": True}, {"published_at": None},
                       {"assets": self.records[TARGET]["assets"][:-1]}):
            with patch.dict(self.records[TARGET], change), self.assertRaises(RuntimeError):
                release.run("mirror", TAG, SHA, self.mirror)
        self.assertFalse(self.writes)

    def test_tag_conflict_and_corrupt_published_asset_stop_without_writes(self):
        release.run("publish", TAG, SHA, self.dist)
        self.writes.clear()
        self.tags[TARGET] = OTHER
        with self.assertRaisesRegex(RuntimeError, "标签对象"):
            release.run("mirror", TAG, SHA, self.mirror)
        self.assertFalse(self.writes)
        self.controller_finished()
        release.run("mirror", TAG, SHA, self.mirror)
        self.files[TARGET]["manifest.json"] = b"damaged"
        self.writes.clear()
        with self.assertRaisesRegex(RuntimeError, "校验"):
            release.run("mirror", TAG, SHA, self.mirror)
        self.assertFalse(self.writes)

    def test_reject_wrong_role_revision_and_corrupt_build_before_writes(self):
        for key, value in (("GITHUB_REPOSITORY", TARGET), ("GITHUB_REF", "refs/heads/dev"),
                           ("GITHUB_SHA", OTHER)):
            with patch.dict(os.environ, {key: value}), self.assertRaises(RuntimeError):
                release.run("publish", TAG, SHA, self.dist)
        for revision in (SHA[:7], OTHER):
            with self.assertRaises(RuntimeError):
                release.run("publish", TAG, revision, self.dist)
        (self.dist / "SHA256SUMS").write_bytes(b"bad")
        with self.assertRaisesRegex(RuntimeError, "校验"):
            release.run("publish", TAG, SHA, self.dist)
        self.assertFalse(self.writes)
