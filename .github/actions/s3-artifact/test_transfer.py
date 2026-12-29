"""Offline checks. Run python -m unittest discover -s .github/actions/s3-artifact."""
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import transfer


class Store:
    def __init__(self):
        self.objects = {}

    def upload_file(self, file, bucket, key, ExtraArgs):
        self.objects[key] = (Path(file).read_bytes(), ExtraArgs)

    def get_paginator(self, operation):
        assert operation == "list_objects_v2"
        return self

    def paginate(self, Bucket, Prefix):
        for key in self.objects:
            if key.startswith(Prefix):
                yield {"Contents": [{"Key": key}]}

    def head_object(self, Bucket, Key):
        return self.objects[Key][1]

    def download_file(self, bucket, key, file):
        Path(file).write_bytes(self.objects[key][0])


class Transfer(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.source = self.folder / "build"
        self.source.mkdir()
        self.dest = self.folder / "output"
        self.prefix = "v1/42/123/"
        self.store = Store()
        self.env = dict(
            GITHUB_OUTPUT=str(self.folder / "outputs"), GITHUB_SHA="a" * 40,
            GITHUB_REPOSITORY_ID="42", GITHUB_RUN_ID="123", GITHUB_RUN_ATTEMPT="1",
            RUNNER_TEMP=str(self.folder), ARTIFACT_BUCKET="bucket", ARTIFACT_DAYS="7",
            ARTIFACT_LEVEL="0", ARTIFACT_MISSING="error", ARTIFACT_NAME="app",
            ARTIFACT_MERGE="false", ARTIFACT_PATTERN="", ARTIFACT_ID="",
            ARTIFACT_PATH=str(self.source),
        )
        context = patch.object(transfer, "env", self.env)
        context.start()
        self.addCleanup(context.stop)

    def send(self):
        transfer.upload(self.store, "bucket", self.prefix, self.folder)

    def receive(self):
        self.env["ARTIFACT_PATH"] = str(self.dest)
        transfer.download(self.store, "bucket", self.prefix, self.folder)

    def run_operation(self, op, **kwargs):
        self.env.update(ARTIFACT_OP=op, **kwargs)
        transfer.run(self.store)

    def test_digest_includes_last_partial_block(self):
        path = self.source / "large"
        data = b"x" * (2 * 1024 * 1024) + b"tail"
        path.write_bytes(data)
        self.assertEqual(transfer.digest(path), hashlib.sha256(data).hexdigest())

    def test_check_new_rejects_existing_bundle_even_on_same_run(self):
        # Each key is its own page. Unrelated repositories and names must not block.
        self.store.objects.update({"v1/43/123/1/app.zip": None, "v1/42/123/1/other.zip": None})
        self.run_operation("check-new", GITHUB_RUN_ATTEMPT="2")
        for run in ("123", "456"):
            key = f"v1/42/{run}/1/app.zip"
            with self.subTest(run=run), patch.dict(self.store.objects, {key: None}):
                with self.assertRaisesRegex(RuntimeError, f"run {run}$"):
                    self.run_operation("check-new")

    def test_incomplete_listing_does_not_authorize_build(self):
        def partial_pages(Bucket, Prefix):
            yield {"Contents": [{"Key": Prefix + "123/1/unrelated.zip"}]}
            raise TimeoutError("listing interrupted")

        with patch.object(self.store, "paginate", partial_pages), self.assertRaises(TimeoutError):
            self.run_operation("check-new")
        self.assertFalse(self.store.objects)

    def test_failed_upload_has_no_receipt_or_downloadable_bundle(self):
        (self.source / "file").write_bytes(b"original")
        with patch.object(self.store, "upload_file", side_effect=TimeoutError), self.assertRaises(TimeoutError):
            self.run_operation("upload")
        self.assertFalse(Path(self.env["GITHUB_OUTPUT"]).exists())
        self.assertFalse(self.store.objects)
        with self.assertRaises(FileNotFoundError):
            self.run_operation("download", ARTIFACT_PATH=str(self.dest))
        self.assertFalse(self.dest.exists())

    def test_lost_upload_acknowledgement_blocks_rebuild(self):
        (self.source / "file").write_bytes(b"original")
        write = self.store.upload_file

        def lost_reply(*args, **kwargs):
            write(*args, **kwargs)
            raise TimeoutError("upload result unknown")

        with patch.object(self.store, "upload_file", lost_reply), self.assertRaises(TimeoutError):
            self.run_operation("upload")
        self.assertFalse(Path(self.env["GITHUB_OUTPUT"]).exists())
        self.assertEqual(list(self.store.objects), [self.prefix + "1/app.zip"])
        with self.assertRaisesRegex(RuntimeError, "run 123"):
            self.run_operation("check-new", GITHUB_RUN_ATTEMPT="2")

    def test_publish_retry_after_download_failure_reuses_original_upload(self):
        name = "duankou-v1.3.1-" + self.env["GITHUB_SHA"]
        source = self.source / "manifest.json"
        source.write_bytes(b"original")
        self.run_operation("upload", ARTIFACT_DAYS="30", ARTIFACT_LEVEL="6", ARTIFACT_NAME=name)
        key = self.prefix + "1/" + name + ".zip"
        self.assertEqual(self.store.objects[key][1]["Tagging"], "retention=30")
        source.unlink()

        def interrupted(bucket, key, file):
            Path(file).write_bytes(b"partial")
            raise TimeoutError("download interrupted")

        with patch.object(self.store, "download_file", interrupted), self.assertRaises(TimeoutError):
            self.run_operation("download", ARTIFACT_PATH=str(self.dest))
        self.assertFalse(self.dest.exists())
        self.assertFalse(list(self.folder.rglob("artifact.zip")))
        with patch.object(self.store, "upload_file", side_effect=AssertionError("unexpected upload")):
            self.run_operation("download", GITHUB_RUN_ATTEMPT="2")
        self.assertEqual((self.dest / "manifest.json").read_bytes(), b"original")
        self.assertEqual(list(self.store.objects), [key])

    def test_publish_cannot_use_another_run_or_future_attempt(self):
        self.store.objects.update({"v1/42/456/1/app.zip": None, self.prefix + "3/app.zip": None})
        with self.assertRaises(FileNotFoundError):
            self.run_operation("download", GITHUB_RUN_ATTEMPT="2", ARTIFACT_PATH=str(self.dest))
        self.assertFalse(self.dest.exists())

    def test_corrupt_latest_attempt_never_falls_back_to_previous_bytes(self):
        (self.source / "file").write_bytes(b"old")
        self.run_operation("upload")
        key = self.prefix + "2/app.zip"
        self.store.objects[key] = (b"corrupt", self.store.objects[self.prefix + "1/app.zip"][1])
        with self.assertRaisesRegex(ValueError, "checksum"):
            self.run_operation("download", GITHUB_RUN_ATTEMPT="3", ARTIFACT_PATH=str(self.dest))
        self.assertFalse(self.dest.exists())

    def test_exact_retry_and_retention(self):
        (self.source / "file").write_bytes(b"ok")
        (self.source / ".hidden").write_bytes(b"ignore")
        self.send()
        key = self.prefix + "1/app.zip"
        self.assertEqual(self.store.objects[key][1]["Tagging"], "retention=7")
        self.env.update(GITHUB_RUN_ATTEMPT="2", ARTIFACT_NAME="", ARTIFACT_ID=key)
        self.receive()
        self.assertEqual((self.dest / "file").read_bytes(), b"ok")
        self.assertFalse((self.dest / ".hidden").exists())

    def test_scope_and_retry(self):
        objects = ["v1/11/123/1/app.zip", "v1/42/124/1/app.zip",
                   self.prefix + "3/app.zip", self.prefix + "1/app.zip", self.prefix + "2/app.zip"]
        actual = transfer.select(objects, self.prefix, 2, "app", "", "")
        self.assertEqual(actual["app"], self.prefix + "2/app.zip")
        with self.assertRaises(FileNotFoundError):
            transfer.select(objects, self.prefix, 2, "", "", objects[0])

    def test_glob_and_merge(self):
        for arch in ("amd64", "arm64"):
            (self.source / arch).write_text(arch)
            self.env.update(ARTIFACT_NAME="bin-" + arch, ARTIFACT_PATH=str(self.source / arch))
            self.send()
        self.env.update(ARTIFACT_NAME="", ARTIFACT_PATTERN="bin-*", ARTIFACT_MERGE="true")
        self.receive()
        self.assertEqual(sorted(f.name for f in self.dest.iterdir()), ["amd64", "arm64"])

    def test_missing_and_mismatch(self):
        with self.assertRaises(FileNotFoundError):
            self.send()
        (self.source / "test").write_text("fixture")
        self.send()
        meta = next(iter(self.store.objects.values()))[1]["Metadata"]
        for key in ("sha256", "revision"):
            with patch.dict(meta, {key: "bad"}), self.assertRaises(ValueError):
                self.receive()
            self.assertFalse(self.dest.exists())

    def test_reject_paths(self):
        for name in ("../x", "/x", "x/../y", "x\\y", "c:bad"):
            archive = self.folder / "bad.zip"
            with zipfile.ZipFile(archive, "w") as z:
                z.writestr(name, "fixture")
            with self.assertRaises(ValueError):
                transfer.extract(archive, self.dest, set())

    def test_glob_roots_and_metadata(self):
        for name in ("a.txt", "b.txt", "ignore.log"):
            (self.source / name).write_text("ok")
        self.env["ARTIFACT_PATH"] = str(self.source / "*.txt")
        self.send()
        record = next(iter(self.store.objects.values()))[1]
        del record["Metadata"]
        with self.assertRaisesRegex(ValueError, "metadata"):
            self.receive()
        with zipfile.ZipFile(self.folder / "artifact.zip") as z:
            self.assertEqual(sorted(z.namelist()), ["a.txt", "b.txt"])

    def test_regular_files_only(self):
        for name in ("dir/", "non:portable", "dir/../file"):
            with self.assertRaises(ValueError):
                transfer.member_parts(name)
        if os.name != "nt":
            (self.source / "link").symlink_to(self.folder, target_is_directory=True)
            with self.assertRaises(ValueError):
                self.send()

    def test_both_writes_are_conditional(self):
        from unittest.mock import Mock
        client = Mock()
        transfer.protect_writes(client)
        operations = set()
        for registration in client.meta.events.register.call_args_list:
            event, handler = registration.args
            params = {}
            handler(params)
            self.assertEqual(params["IfNoneMatch"], "*")
            operations.add(event.rsplit(".", 1)[-1])
        self.assertEqual(operations, {"PutObject", "CompleteMultipartUpload"})

    def test_common_directory_root(self):
        other = self.folder / "other"
        other.mkdir()
        for base in (self.source, other):
            (base / "same").write_text(base.name)
        self.assertEqual([name for _, name in transfer.files(str(self.source))], ["same"])
        paths = f"{self.source}\n{other}"
        self.assertEqual(sorted(name for _, name in transfer.files(paths)), ["build/same", "other/same"])

    def test_nonportable_input_is_rejected_before_upload(self):
        if os.name == "nt":
            self.skipTest("Windows rejects these filenames")
        for name in ("report:latest", "report\\data"):
            path = self.source / name
            path.write_bytes(b"test")
            with self.assertRaises(ValueError):
                self.send()
            self.assertFalse(self.store.objects)
            path.unlink()

    def test_retention_tags_and_corrupt_object(self):
        (self.source / "binary").write_bytes(b"ok")
        for days in (1, 3, 7, 14, 30, 90):
            self.env.update(ARTIFACT_NAME=f"app-{days}", ARTIFACT_DAYS=str(days))
            self.send()
            key = self.prefix + f"1/app-{days}.zip"
            meta = self.store.objects[key][1]
            self.assertEqual(meta["Tagging"], f"retention={days}")
        self.store.objects[key] = (b"corrupted", meta)
        with self.assertRaisesRegex(ValueError, "checksum"):
            self.receive()
        self.assertFalse(self.dest.exists())
