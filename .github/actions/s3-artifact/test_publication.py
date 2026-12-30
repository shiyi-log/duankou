"""Exercise the build-to-publisher handoff with in-memory S3 and GitHub."""
from pathlib import Path
import sys
from unittest.mock import patch

import artifact_fixture
from test_recovery import KEY, NAME, SHA, TAG, Store, sha
import transfer

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
try:
    from scripts import release
    from scripts.release import SOURCE
    from tests import test_release_sync
finally:
    sys.path.pop(0)


class Publication(artifact_fixture.Workflow):
    def test_lost_publication_receipt_retries_read_only(self):
        store = Store()
        self.env.update(GITHUB_EVENT_NAME="workflow_dispatch", RELEASE_TAG=TAG, REVISION=SHA,
                        ARTIFACT_NAME=NAME, ARTIFACT_DAYS="30", ARTIFACT_OP="release-check")
        transfer.run(store)

        # The GitHub fixture builds all five original files once with local inputs.
        github = test_release_sync.ReleaseTests()
        self.addCleanup(github.doCleanups)
        github.setUp()
        original = {p.name: p.read_bytes() for p in github.dist.iterdir()}
        self.env.update(ARTIFACT_OP="release-upload", ARTIFACT_PATH=str(github.dist))
        transfer.run(store)
        output = dict(line.split("=", 1) for line in self.outputs.read_text().splitlines())
        self.assertEqual(output, {"artifact-id": KEY, "artifact-sha256": sha(store.objects[KEY][0])})
        self.assertEqual(store.reads, [KEY])
        github.dist.rename(github.dist.with_name("build-only"))

        def publish(attempt):
            # Each publisher starts in a fresh directory with the original build outputs.
            dest = self.folder / ("publish-" + attempt)
            self.env.update(ARTIFACT_OP="release-download", GITHUB_RUN_ATTEMPT=attempt,
                            ARTIFACT_PATH=str(dest), ARTIFACT_ID=output["artifact-id"],
                            EXPECTED_SHA256=output["artifact-sha256"])
            transfer.run(store)
            self.assertEqual({p.name: p.read_bytes() for p in dest.iterdir()}, original)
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
