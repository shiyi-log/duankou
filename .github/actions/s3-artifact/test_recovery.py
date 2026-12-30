"""Exercise the release operations with byte-for-byte local objects. No SDK or network."""

import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

import transfer


TAG = "v1.3.1"
SHA = "a" * 40
NAME = "duankou-" + TAG + "-" + SHA
BUCKET = "shiyi-work-repos-apse1"
PREFIX = "duankou/v1/1503368162/"
KEY = PREFIX + "123/1/" + NAME + ".zip"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def assets():
    package, archive = "duankou-python-1.3.1.tar.gz", "duankou-v1.3.1-source.zip"
    sums = f"{sha(b'package')}  {package}\n".encode()
    manifest = dict(project="duankou", repository="shiyi-log/duankou", tag=TAG, revision=SHA,
                    version="1.3.1", draft=False, prerelease=False,
                    assets=dict(python=dict(name=package, size=7, sha256=sha(b"package"))),
                    checksums=dict(entries={package: sha(b"package")}, sha256=sha(sums)))
    return {package: b"package", archive: b"source", "SHA256SUMS": sums,
            archive + ".sha256": f"{sha(b'source')}  {archive}\n".encode(),
            "manifest.json": json.dumps(manifest).encode()}


class Store:
    def __init__(self):
        self.objects = {}
        self.puts = []
        self.reads = []
        self.lose_receipt = False

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return self

    def paginate(self, Bucket, Prefix):
        assert (Bucket, Prefix) == (BUCKET, PREFIX)
        keys = [key for key in self.objects if key.startswith(Prefix)]
        if not keys:
            yield dict(IsTruncated=False, KeyCount=0)
        for i, key in enumerate(keys):
            page = dict(Contents=[dict(Key=key)], IsTruncated=i + 1 < len(keys), KeyCount=1)
            if page["IsTruncated"]:
                page["NextContinuationToken"] = str(i + 1)
            yield page

    def put_object(self, **request):
        self.puts.append(request)
        key = request["Key"]
        assert (request["Bucket"], key) == (BUCKET, KEY)
        assert request["IfNoneMatch"] == "*" and request["Tagging"] == "retention=30"
        if key in self.objects:
            raise FileExistsError(key)
        self.objects[key] = request["Body"], request["Metadata"]
        if self.lose_receipt:
            raise TimeoutError("lost acknowledgement")

    def get_object(self, Bucket, Key):
        assert (Bucket, Key) == (BUCKET, KEY)
        self.reads.append(Key)
        data, meta = self.objects[Key]
        return dict(Body=io.BytesIO(data), Metadata=meta, ContentLength=len(data))


class Recovery(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "build"
        self.source.mkdir()
        for name, data in assets().items():
            (self.source / name).write_bytes(data)
        self.dest = self.root / "publish"
        self.outputs = self.root / "outputs"
        self.store = Store()
        self.env = dict(GITHUB_REPOSITORY="shiyi-work/duankou", GITHUB_REPOSITORY_ID="1503368162",
                        GITHUB_RUN_ID="123", GITHUB_RUN_ATTEMPT="1", GITHUB_REF="refs/heads/main",
                        GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_SHA=SHA, RELEASE_TAG=TAG, REVISION=SHA,
                        ARTIFACT_NAME=NAME, ARTIFACT_BUCKET=BUCKET, ARTIFACT_REGION="ap-southeast-1",
                        ARTIFACT_DAYS="30", ARTIFACT_PATH=str(self.source), GITHUB_OUTPUT=str(self.outputs))

    def execute(self, op, **values):
        env = dict(self.env, ARTIFACT_OP="release-" + op)
        env.update(values)
        with patch.object(transfer, "env", env):
            transfer.run(self.store)

    def upload(self):
        self.execute("upload")
        output = dict(line.split("=", 1) for line in self.outputs.read_text().splitlines())
        self.assertEqual(output, {"artifact-id": KEY, "artifact-sha256": sha(self.store.objects[KEY][0])})
        self.env.update(ARTIFACT_ID=output["artifact-id"], EXPECTED_SHA256=output["artifact-sha256"],
                        ARTIFACT_PATH=str(self.dest))

    def test_recover_lost_receipt_then_retry_publish_from_same_run(self):
        # Existing objects from unrelated releases occupy the first two pages.
        self.store.objects.update({PREFIX + "121/1/other.zip": None, PREFIX + "122/1/other.zip": None})
        self.execute("check")
        self.store.lose_receipt = True
        self.upload()
        self.source.rename(self.root / "gone")
        self.execute("download", GITHUB_RUN_ATTEMPT="2")
        self.assertEqual({p.name: p.read_bytes() for p in self.dest.iterdir()}, assets())
        self.assertEqual(self.store.reads, [KEY, KEY])
        self.assertEqual(len(self.store.puts), 1)
        with self.assertRaisesRegex(RuntimeError, "冲突"):
            self.execute("check", GITHUB_RUN_ATTEMPT="2")

    def test_missing_object_or_definite_failure_cannot_issue_receipt(self):
        for error in (TimeoutError(), ConnectionError(), FileExistsError(), PermissionError()):
            with self.subTest(error=error), patch.object(self.store, "put_object", side_effect=error) as put:
                expected = RuntimeError if isinstance(error, (TimeoutError, ConnectionError)) else type(error)
                with self.assertRaises(expected):
                    self.execute("upload")
                put.assert_called_once()
                self.assertFalse(self.outputs.exists())
                self.assertFalse(self.store.reads)

    def test_server_metadata_alone_is_not_proof_of_upload(self):
        def replace_and_disconnect(**request):
            changed = b"other bytes"
            self.store.objects[KEY] = changed, dict(request["Metadata"], sha256=sha(changed))
            raise ConnectionResetError()

        with patch.object(self.store, "put_object", side_effect=replace_and_disconnect) as put:
            with self.assertRaisesRegex(RuntimeError, "元数据"):
                self.execute("upload")
            put.assert_called_once()
        self.assertFalse(self.outputs.exists())

    def test_failed_readback_never_completes_upload_or_rebuilds(self):
        self.store.lose_receipt = True
        with patch.object(self.store, "get_object", side_effect=TimeoutError), self.assertRaises(TimeoutError):
            self.execute("upload")
        self.assertFalse(self.outputs.exists())
        for op in ("check", "upload"):
            with self.assertRaisesRegex(RuntimeError, "冲突"):
                self.execute(op, GITHUB_RUN_ATTEMPT="2")
        self.assertEqual(len(self.store.puts), 1)

    def test_wrong_storage_or_repository_rejected_before_any_request(self):
        changes = dict(ARTIFACT_BUCKET="legacy-bucket", ARTIFACT_REGION="us-east-1",
                       GITHUB_REPOSITORY="shiyi-log/duankou", GITHUB_REPOSITORY_ID="1447253309",
                       GITHUB_REF="refs/heads/other", GITHUB_EVENT_NAME="pull_request", GITHUB_RUN_ATTEMPT="0")
        self.env.update(ARTIFACT_ID=KEY, EXPECTED_SHA256="f" * 64)
        for op in ("check", "upload", "download"):
            for k, value in changes.items():
                with self.subTest(op=op, field=k), patch.object(self, "store", Mock(spec=Store)) as store:
                    with self.assertRaises(ValueError):
                        self.execute(op, **{k: value})
                    self.assertEqual(store.mock_calls, [])
        self.assertFalse(self.outputs.exists())

    def test_wrong_context_or_missing_job_outputs_rejected_before_listing(self):
        self.upload()
        changes = dict(GITHUB_EVENT_NAME="push", RELEASE_TAG="v1.3.2", REVISION="b" * 40,
                       GITHUB_SHA="b" * 40, ARTIFACT_NAME="other", EXPECTED_SHA256="f" * 63,
                       ARTIFACT_ID=KEY.replace(SHA, "b" * 40))
        bad_keys = ("", KEY.removeprefix("duankou/"), "other/" + KEY, KEY.replace("duankou/", "other/"),
                    KEY.replace("/1/", "/2/"), KEY.replace("/123/", "/456/"), KEY.replace("/1503368162/", "/43/"))
        cases = [(k, v, RuntimeError) for k, v in changes.items()]
        cases.extend([("EXPECTED_SHA256", "", RuntimeError), ("GITHUB_RUN_ID", "456", ValueError)])
        cases.extend(("ARTIFACT_ID", key, ValueError) for key in bad_keys)
        for k, value, error in cases:
            with self.subTest(field=k, value=value), patch.object(self, "store", Mock(spec=Store)) as store:
                with self.assertRaises(error):
                    self.execute("download", **{k: value})
                self.assertEqual(store.mock_calls, [])
        self.assertFalse(self.dest.exists())

    def test_all_source_metadata_must_match(self):
        self.upload()
        data, meta = self.store.objects[KEY]
        self.assertEqual(set(meta), {"repository", "run", "attempt", "tag", "revision", "sha256"})
        for k in meta:
            for missing in (True, False):
                changed = dict(meta)
                if missing:
                    del changed[k]
                else:
                    changed[k] = "mismatch"
                self.store.objects[KEY] = data, changed
                with self.subTest(field=k, missing=missing), self.assertRaisesRegex(RuntimeError, "元数据"):
                    self.execute("download")
                self.assertFalse(self.dest.exists())

    def test_conflicts_across_attempt_run_or_revision_stop_before_write(self):
        for conflict in (KEY, KEY.replace("/1/", "/2/"), KEY.replace("/123/", "/456/"),
                         KEY.replace(TAG, "v1.3.2"), KEY.replace(SHA, "b" * 40)):
            with self.subTest(key=conflict), patch.dict(self.store.objects, {conflict: None}):
                for op in ("check", "upload"):
                    with self.assertRaisesRegex(RuntimeError, "冲突"):
                        self.execute(op)
        self.assertFalse(self.store.puts)
        self.assertFalse(self.outputs.exists())

    def test_competing_object_appears_during_readback(self):
        get = self.store.get_object

        def race(**kwargs):
            result = get(**kwargs)
            self.store.objects[KEY.replace("/123/", "/456/")] = None
            return result

        with patch.object(self.store, "get_object", side_effect=race), self.assertRaisesRegex(RuntimeError, "冲突"):
            self.execute("upload")
        self.assertFalse(self.outputs.exists())
        self.assertEqual(len(self.store.puts), 1)

    def test_partial_listing_does_not_mean_absence(self):
        page = dict(IsTruncated=True, KeyCount=0, NextContinuationToken="same")
        for pages in ([], [page], [page, page], [dict(IsTruncated=False, KeyCount=1)]):
            with patch.object(self.store, "paginate", return_value=pages), self.assertRaises(RuntimeError):
                self.execute("upload")
        self.assertFalse(self.store.puts)

    def test_unexpected_prefix_on_later_page_stops_readback(self):
        self.upload()
        for key in (KEY.removeprefix("duankou/"), KEY.replace("duankou/", "other/")):
            pages = [dict(IsTruncated=True, KeyCount=1, Contents=[dict(Key=KEY)], NextContinuationToken="next"),
                     dict(IsTruncated=False, KeyCount=1, Contents=[dict(Key=key)])]
            with self.subTest(key=key), patch.object(self.store, "paginate", return_value=pages):
                with self.assertRaisesRegex(RuntimeError, "范围"):
                    self.execute("download", GITHUB_RUN_ATTEMPT="2")
        self.assertEqual(self.store.reads, [KEY])
        self.assertFalse(self.dest.exists())

    def test_corruption_pinned_digest_and_destination_conflict(self):
        self.upload()
        data, meta = self.store.objects[KEY]
        self.store.objects[KEY] = data + b"changed", meta
        with self.assertRaisesRegex(RuntimeError, "摘要"):
            self.execute("download")
        self.store.objects[KEY] = data, meta
        with self.assertRaisesRegex(RuntimeError, "元数据"):
            self.execute("download", EXPECTED_SHA256="0" * 64)
        self.assertFalse(self.dest.exists())
        self.dest.mkdir()
        path = self.dest / "manifest.json"
        path.write_bytes(b"keep")
        with self.assertRaises(FileExistsError):
            self.execute("download")
        self.assertEqual(path.read_bytes(), b"keep")
        self.assertEqual(len(self.store.puts), 1)

    def test_matching_outer_digest_does_not_excuse_invalid_inner_files(self):
        self.upload()
        _, meta = self.store.objects[KEY]
        for name in list(assets()) + ["unexpected"]:
            bundle = io.BytesIO()
            with ZipFile(bundle, "w") as archive:
                bad = assets()
                bad[name] = b"{}" if name != "manifest.json" else bad[name].replace(SHA.encode(), b"b" * 40)
                for label, data in bad.items():
                    archive.writestr(label, data)
            raw = bundle.getvalue()
            self.store.objects[KEY] = raw, dict(meta, sha256=sha(raw))
            with self.subTest(name=name), self.assertRaises(RuntimeError):
                self.execute("download", EXPECTED_SHA256=sha(raw))
            self.assertFalse(self.dest.exists())

    def test_duplicate_manifest_identity_stops_before_upload(self):
        path = self.source / "manifest.json"
        original = path.read_text()
        path.write_text('{"revision":"' + "b" * 40 + '",' + original[1:])
        with self.assertRaisesRegex(RuntimeError, "重复字段"):
            self.execute("upload")
        self.assertFalse(self.store.puts)

    def test_precondition_race_never_replaces_an_object(self):
        put = self.store.put_object

        def competing_write(**kwargs):
            self.store.objects[KEY] = (b"keep", {})
            put(**kwargs)

        with patch.object(self.store, "put_object", side_effect=competing_write), self.assertRaises(FileExistsError):
            self.execute("upload")
        self.assertEqual(self.store.objects[KEY], (b"keep", {}))
        self.assertEqual(len(self.store.puts), 1)
        self.assertFalse(self.outputs.exists())
        self.assertFalse(self.store.reads)

    def test_incomplete_read_and_missing_object_deny_publish(self):
        self.upload()
        get = self.store.get_object

        def truncated(**kwargs):
            response = get(**kwargs)
            response["ContentLength"] += 1
            return response

        with patch.object(self.store, "get_object", side_effect=truncated), self.assertRaises(RuntimeError):
            self.execute("download")
        self.store.objects.clear()
        with self.assertRaisesRegex(RuntimeError, "缺失"):
            self.execute("download")
        self.assertFalse(self.dest.exists())
        self.assertEqual(len(self.store.puts), 1)

    def test_missing_attachment_stops_before_upload(self):
        (self.source / "SHA256SUMS").unlink()
        with self.assertRaises(RuntimeError):
            self.execute("upload")
        self.assertFalse(self.store.puts)
