"""验证等待私有控制器期间的只读约束及主线竞态。"""

import json
import os
import subprocess
import unittest
from unittest.mock import patch

from scripts import sync_main as mirror


SOURCE, TARGET = mirror.SOURCE, mirror.TARGET
OLD, NEW, NEXT = "a" * 40, "b" * 40, "c" * 40


class SyncMainTests(unittest.TestCase):
    def setUp(self):
        self.refs = {SOURCE: NEW, TARGET: OLD}
        self.compare = "ahead"
        self.errors = []
        self.info = {name: {"full_name": name, "id": repo_id, "default_branch": "main",
                            "visibility": "public"} for name, repo_id in mirror.IDS.items()}
        self.info[SOURCE]["parent"] = {"id": mirror.IDS[TARGET]}
        for stub in (
            patch.dict(os.environ, GITHUB_REPOSITORY=SOURCE, GITHUB_REF="refs/heads/main",
                       GITHUB_TOKEN="read-only", GH_TOKEN="ignored"),
            patch.object(mirror.subprocess, "run", side_effect=self.github),
            patch.object(mirror.time, "sleep"),
            patch.object(mirror.time, "monotonic", side_effect=lambda: 30 * mirror.time.sleep.call_count),
            patch.object(mirror, "WAIT_SECONDS", 60),
            patch("builtins.print"),
        ):
            stub.start()
            self.addCleanup(stub.stop)

    def github(self, args, *, env, input, **kwargs):
        method, url = args[5:7]
        _, owner, project, *rest = url.split("/", 3)
        name = f"{owner}/{project}"
        path = rest[0] if rest else ""
        self.assertEqual(env["GH_TOKEN"], "read-only")
        self.assertIsNone(input)
        self.assertEqual(method, "GET")
        if self.errors:
            return subprocess.CompletedProcess(args, 1, "", self.errors.pop(0))
        if not path:
            value = self.info[name]
        elif path == "git/ref/heads/main":
            value = {"ref": "refs/heads/main", "object": {"type": "commit", "sha": self.refs[name]}}
        else:
            self.assertEqual(name, SOURCE)
            self.assertEqual(path, f"compare/{self.refs[TARGET]}...{self.refs[SOURCE]}?per_page=1")
            value = {"status": self.compare, "merge_base_commit": {"sha": self.refs[TARGET]}}
        return subprocess.CompletedProcess(args, 0, json.dumps(value), "")

    def test_wait_for_controller_and_follow_new_merge(self):
        def advance(_):
            self.refs[TARGET] = self.refs[SOURCE]
            self.refs[SOURCE] = NEXT

        mirror.time.sleep.side_effect = advance
        self.assertEqual(mirror.sync(), NEXT)
        self.assertEqual(mirror.time.sleep.call_count, 2)
        self.assertEqual(mirror.sync(), NEXT)
        self.assertEqual(mirror.time.sleep.call_count, 2)

    def test_recheck_equal_refs_before_accepting(self):
        with patch.object(mirror, "tip", side_effect=[NEW, NEW, NEW, NEXT, NEXT, NEXT, NEXT, NEXT]):
            self.assertEqual(mirror.sync(), NEXT)
            mirror.time.sleep.assert_called_once()

    def test_lag_times_out_without_writing(self):
        with self.assertRaisesRegex(RuntimeError, "等待镜像超时"):
            mirror.sync()
        self.assertEqual(self.refs[TARGET], OLD)
        self.assertEqual(mirror.time.sleep.call_count, 2)

    def test_retry_transient_errors_only(self):
        self.refs[TARGET] = NEW
        self.errors = ["retry (HTTP 503)"]
        self.assertEqual(mirror.sync(), NEW)
        self.errors = ["forbidden private detail (HTTP 403)"]
        with self.assertRaisesRegex(RuntimeError, "HTTP 403") as error:
            mirror.sync()
        self.assertNotIn("private detail", str(error.exception))
        mirror.time.sleep.assert_called_once()

    def test_reject_target_writes_even_if_called_by_mistake(self):
        for method in ("POST", "PATCH", "DELETE", "PUT"):
            with self.assertRaisesRegex(RuntimeError, "组织仓库写入"):
                mirror.api(TARGET, "/anything", method)
        mirror.subprocess.run.assert_not_called()

    def test_source_draft_delete_accepts_empty_response(self):
        mirror.subprocess.run.side_effect = None
        mirror.subprocess.run.return_value = subprocess.CompletedProcess([], 0, "", "")
        self.assertIsNone(mirror.api(SOURCE, "/releases/assets/7", "DELETE"))

    def test_stop_immediately_on_divergence_or_identity_mismatch(self):
        for self.compare in ("behind", "diverged"):
            with self.assertRaisesRegex(RuntimeError, "无法快进"):
                mirror.sync()
        for repo, field, bad in ((TARGET, "id", 0), (SOURCE, "parent", None),
                                 (SOURCE, "visibility", "private"), (TARGET, "visibility", "private")):
            with patch.dict(self.info[repo], {field: bad}), self.assertRaisesRegex(RuntimeError, "身份"):
                mirror.sync()
        with patch.dict(os.environ, GITHUB_REPOSITORY=TARGET), self.assertRaises(RuntimeError):
            mirror.sync()
        mirror.time.sleep.assert_not_called()
