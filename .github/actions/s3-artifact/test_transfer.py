"""Offline checks. Run python -m unittest discover -s .github/actions/s3-artifact."""
import hashlib
from io import BytesIO
import os
from pathlib import Path
from unittest.mock import Mock, patch
import zipfile

import transfer
from artifact_fixture import BUCKET, PREFIX, RUN_PREFIX, Inventory, Workflow


class Store(Inventory):
    def upload_file(self, file, bucket, key, ExtraArgs):
        assert bucket == BUCKET and key.startswith(RUN_PREFIX)
        self.objects[key] = (Path(file).read_bytes(), ExtraArgs)

    def head_object(self, Bucket, Key):
        assert Bucket == BUCKET and Key.startswith(RUN_PREFIX)
        return self.objects[Key][1]

    def download_file(self, bucket, key, file):
        assert bucket == BUCKET and key.startswith(RUN_PREFIX)
        Path(file).write_bytes(self.objects[key][0])


class Transfer(Workflow):
    def setUp(self):
        super().setUp()
        self.store = Store()
        self.env.update(ARTIFACT_LEVEL="0", ARTIFACT_MISSING="error", ARTIFACT_NAME="app",
                        ARTIFACT_MERGE="false", ARTIFACT_PATTERN="", ARTIFACT_ID="")

    def send(self):
        transfer.upload(self.store, BUCKET, self.prefix, self.folder)

    def receive(self):
        self.env["ARTIFACT_PATH"] = str(self.dest)
        transfer.download(self.store, BUCKET, self.prefix, self.folder)

    def run_operation(self, op, **kwargs):
        self.env.update(ARTIFACT_OP=op, **kwargs)
        transfer.run(self.store)

    def test_temp_zip_inside_source_is_excluded(self):
        (self.source / "file").write_bytes(b"ok")
        for level in ("0", "6"):
            self.run_operation("upload", ARTIFACT_LEVEL=level, RUNNER_TEMP=str(self.source))
            with zipfile.ZipFile(BytesIO(self.store.objects[RUN_PREFIX + "1/app.zip"][0])) as z:
                self.assertEqual(z.namelist(), ["file"])

    def test_digest_includes_last_partial_block(self):
        path = self.source / "large"
        data = b"x" * (2 * 1024 * 1024) + b"tail"
        path.write_bytes(data)
        self.assertEqual(transfer.digest(path), hashlib.sha256(data).hexdigest())

    def test_wrong_scope_rejected_before_any_request(self):
        (self.source / "file").write_bytes(b"original")
        self.check_scope("check-new", "upload", "download")

    def test_direct_transfers_cannot_override_destination(self):
        (self.source / "file").write_bytes(b"original")
        for bucket, prefix in (("legacy-bucket", self.prefix), (BUCKET, self.prefix.removeprefix("duankou/")),
                               (BUCKET, "other/" + self.prefix), (BUCKET, PREFIX + "456/")):
            for operation in (transfer.upload, transfer.download):
                with self.subTest(op=operation.__name__, bucket=bucket, prefix=prefix):
                    store = Mock(spec=Store)
                    with self.assertRaises(ValueError):
                        operation(store, bucket, prefix, self.folder)
                    self.assertEqual(store.mock_calls, [])

    def test_invalid_exact_key_rejected_before_listing(self):
        key = self.prefix + "1/app.zip"
        for bad in (key.removeprefix("duankou/"), key.replace("duankou/", "other/"),
                    key.replace("/1503368162/", "/43/"), key.replace("/123/", "/456/"),
                    key.replace("/1/", "/2/"), self.prefix + "1/../app.zip"):
            with self.subTest(key=bad), patch.object(self, "store", Mock(spec=Store)) as store:
                with self.assertRaises(ValueError):
                    self.run_operation("download", ARTIFACT_NAME="", ARTIFACT_ID=bad, ARTIFACT_PATH=str(self.dest))
                self.assertEqual(store.mock_calls, [])
        self.assertFalse(self.dest.exists())

    def test_check_new_rejects_existing_bundle_even_on_same_run(self):
        # Each key is its own page. Unrelated repositories and names must not block.
        key = self.prefix + "1/app.zip"
        self.store.objects.update({key.removeprefix("duankou/"): None, key.replace("duankou/", "other/"): None,
                                   key.replace("/1503368162/", "/43/"): None, self.prefix + "1/other.zip": None})
        self.run_operation("check-new", GITHUB_RUN_ATTEMPT="2")
        self.assertEqual(self.store.listed, [PREFIX])
        for run in ("123", "456"):
            key = PREFIX + f"{run}/1/app.zip"
            with self.subTest(run=run), patch.dict(self.store.objects, {key: None}):
                with self.assertRaisesRegex(RuntimeError, f"run {run}$"):
                    self.run_operation("check-new")

    def test_incomplete_listing_does_not_authorize_build(self):
        def partial_pages(Bucket, Prefix):
            yield dict(Contents=[dict(Key=Prefix + "123/1/unrelated.zip")], IsTruncated=True,
                       KeyCount=1, NextContinuationToken="next")
            raise TimeoutError("listing interrupted")

        with patch.object(self.store, "paginate", partial_pages), self.assertRaises(TimeoutError):
            self.run_operation("check-new")
        self.assertFalse(self.store.objects)

    def test_listing_must_finish_in_scope_before_download(self):
        key = self.prefix + "1/app.zip"
        first = dict(Contents=[dict(Key=key)], IsTruncated=True, KeyCount=1, NextContinuationToken="next")
        bad_keys = (key.removeprefix("duankou/"), key.replace("duankou/", "other/"), key.replace("/123/", "/456/"))
        endings = [[], [first], [dict(IsTruncated=False, KeyCount=1)]]
        for other in bad_keys:
            endings.append([dict(Contents=[dict(Key=other)], IsTruncated=False, KeyCount=1)])
        for ending in endings:
            with self.subTest(ending=ending), patch.object(self.store, "paginate", return_value=[first] + ending):
                with self.assertRaises(RuntimeError):
                    self.run_operation("download", ARTIFACT_PATH=str(self.dest))
        self.assertFalse(self.dest.exists())

    def test_failed_upload_has_no_receipt_or_downloadable_bundle(self):
        (self.source / "file").write_bytes(b"original")
        with patch.object(self.store, "upload_file", side_effect=TimeoutError), self.assertRaises(TimeoutError):
            self.run_operation("upload")
        self.assertFalse(self.outputs.exists())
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
        self.assertFalse(self.outputs.exists())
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
        self.assertEqual(self.store.listed, [self.prefix, self.prefix])

    def test_publish_cannot_use_another_run_or_future_attempt(self):
        self.store.objects.update({PREFIX + "456/1/app.zip": None, self.prefix + "3/app.zip": None})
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
        self.run_operation("upload")
        key = self.prefix + "1/app.zip"
        self.assertEqual(self.outputs.read_text(), f"artifact-id={key}\n")
        self.assertEqual(self.store.objects[key][1]["Tagging"], "retention=7")
        self.run_operation("download", GITHUB_RUN_ATTEMPT="2", ARTIFACT_NAME="",
                           ARTIFACT_ID=key, ARTIFACT_PATH=str(self.dest))
        self.assertEqual((self.dest / "file").read_bytes(), b"ok")
        self.assertFalse((self.dest / ".hidden").exists())

    def test_scope_and_retry(self):
        objects = [self.prefix.removeprefix("duankou/") + "1/app.zip", PREFIX + "124/1/app.zip",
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
                transfer.stage_archive(archive, self.dest, self.source, {})

    def put_zip(self, label, *names):
        stream = BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            for name in names:
                archive.writestr(name, name)
        data = stream.getvalue()
        key = self.prefix + "1/" + label + ".zip"
        metadata = dict(sha256=hashlib.sha256(data).hexdigest(), revision=self.env["GITHUB_SHA"])
        self.store.objects[key] = (data, dict(Metadata=metadata))
        return key

    def test_conflicting_archive_paths_leave_no_files_or_directories(self):
        for names in (("a", "a/b"), ("a/b", "a")):
            with self.subTest(names=names):
                self.dest = self.folder / ("parent-first" if names[0] == "a" else "child-first")
                self.dest.mkdir()
                self.put_zip("app", "first", *names)
                with self.assertRaises((ValueError, FileExistsError)):
                    self.receive()
                self.assertEqual(list(self.dest.iterdir()), [])
                self.put_zip("app", "first", "a")
                self.receive()
                for name in ("first", "a"):
                    self.assertEqual((self.dest / name).read_text(), name)

    def fail_second_link(self, replace_first=False):
        self.put_zip("app", "new/sub/first", "new/two/second")
        link = os.link
        linked = []

        def interrupted(src, dst):
            if not linked:
                link(src, dst)
                linked.append(Path(dst))
                return
            if replace_first:
                replacement = self.source / "replacement"
                replacement.write_bytes(b"other")
                replacement.replace(linked[0])
            raise OSError("link interrupted")

        with patch.object(transfer.os, "link", interrupted), self.assertRaisesRegex(OSError, "link interrupted"):
            self.receive()
        return linked[0]

    def test_failed_link_rolls_back_files_and_directories(self):
        self.dest.mkdir()
        keep = self.dest / "keep"
        keep.write_bytes(b"original")
        self.fail_second_link()
        self.assertEqual(list(self.dest.iterdir()), [keep])
        self.assertEqual(keep.read_bytes(), b"original")
        self.receive()
        for name in ("new/sub/first", "new/two/second"):
            self.assertEqual((self.dest / name).read_text(), name)
        self.assertEqual(keep.read_bytes(), b"original")

    def test_rollback_preserves_concurrent_replacement(self):
        first = self.fail_second_link(replace_first=True)
        self.assertEqual(first.read_bytes(), b"other")
        self.assertEqual(list(first.parent.iterdir()), [first])
        self.assertEqual(list(first.parent.parent.iterdir()), [first.parent])

    def test_merge_second_failure_allows_clean_retry(self):
        self.put_zip("bin-a", "first")
        second = self.put_zip("bin-b", "second")
        self.env.update(ARTIFACT_NAME="", ARTIFACT_PATTERN="bin-*", ARTIFACT_MERGE="true")
        download = self.store.download_file

        def fail_second(bucket, key, path):
            if key != second:
                return download(bucket, key, path)
            Path(path).write_bytes(b"partial")
            if error is TimeoutError:
                raise TimeoutError("interrupted")

        for error, message in ((TimeoutError, "interrupted"), (ValueError, "checksum")):
            with self.subTest(message=message):
                self.dest = self.folder / message
                self.dest.mkdir()
                with patch.object(self.store, "download_file", fail_second), self.assertRaisesRegex(error, message):
                    self.receive()
                self.assertEqual(list(self.dest.iterdir()), [])
                self.receive()
                for name in ("first", "second"):
                    self.assertEqual((self.dest / name).read_text(), name)

    def test_extract_never_overwrites_files_or_hard_links(self):
        (self.source / "file").write_bytes(b"new")
        self.send()
        original = self.folder / "original"
        original.write_bytes(b"keep")
        for linked in (False, True):
            with self.subTest(linked=linked):
                self.dest = self.folder / ("hardlink" if linked else "existing")
                self.dest.mkdir()
                target = self.dest / "file"
                if linked:
                    os.link(original, target)
                else:
                    target.write_bytes(b"keep")
                with self.assertRaises(FileExistsError):
                    self.receive()
                self.assertEqual(target.read_bytes(), b"keep")
                self.assertEqual(original.read_bytes(), b"keep")
                self.assertEqual(target.samefile(original), linked)

    def test_extract_discards_partial_file_before_retry(self):
        (self.source / "a").write_bytes(b"first")
        (self.source / "file").write_bytes(b"complete")
        self.send()

        def interrupt(src, dst):
            if src.name == "a":
                dst.write(src.read())
                return
            dst.write(src.read(1))
            raise OSError("write interrupted")

        with patch.object(transfer.shutil, "copyfileobj", interrupt), self.assertRaisesRegex(OSError, "interrupted"):
            self.receive()
        self.assertEqual(list(self.dest.iterdir()), [])
        self.receive()
        self.assertEqual((self.dest / "a").read_bytes(), b"first")
        self.assertEqual((self.dest / "file").read_bytes(), b"complete")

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
