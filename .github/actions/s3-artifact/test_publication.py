"""Exercise the build-to-publisher handoff with in-memory S3 and GitHub."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import test_recovery
from test_recovery import KEY, SHA, TAG

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
try:
    from scripts import release
    from scripts.release import SOURCE
    from tests import test_release_sync
finally:
    sys.path.pop(0)


def files(directory):
    return {p.name: p.read_bytes() for p in directory.iterdir()}


class Publication(unittest.TestCase):
    def fixture(self, case):
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    def test_lost_publication_receipt_retries_read_only(self):
        handoff = self.fixture(test_recovery.Recovery())
        handoff.execute("check")
        store = handoff.store

        # Build the five original files once and verify the upload receipt.
        github = self.fixture(test_release_sync.ReleaseTests())
        original = files(github.dist)
        handoff.env["ARTIFACT_PATH"] = str(github.dist)
        handoff.upload()
        self.assertEqual(store.reads, [KEY])
        github.dist.rename(github.dist.with_name("build-only"))

        def publish(attempt):
            dest = handoff.folder / ("publish-" + attempt)
            handoff.execute("download", GITHUB_RUN_ATTEMPT=attempt, ARTIFACT_PATH=str(dest))
            self.assertEqual(files(dest), original)
            with patch.object(release, "build", side_effect=AssertionError("发布禁止重建")):
                release.run("publish", TAG, SHA, dest)

        def lose_reply(repo, path, method="GET", **data):
            result = github.api(repo, path, method, **data)
            if method == "PATCH":
                raise release.Retry("发布成功后连接中断")
            return result

        with patch.object(release, "api", side_effect=lose_reply), self.assertRaisesRegex(release.Retry, "发布成功"):
            publish("1")
        self.assertFalse(github.records[SOURCE]["draft"])
        self.assertEqual(github.files[SOURCE], original)
        for method, path in (("POST", "/git/refs"), ("POST", "/releases"), ("PATCH", "/releases/1")):
            self.assertEqual(github.writes.count((SOURCE, method, path)), 1)
        self.assertEqual(sum(method == "upload" for _, method, _ in github.writes), 5)
        github.writes.clear()
        github.reads[SOURCE].clear()
        publish("2")
        self.assertEqual(github.reads[SOURCE], release.filenames(TAG))
        self.assertEqual(github.writes, [])
        self.assertEqual(store.reads, [KEY, KEY, KEY])
        self.assertEqual(len(store.puts), 1)
