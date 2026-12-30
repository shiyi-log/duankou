"""Exercise the release operations with byte-for-byte local objects. No SDK or network."""

import hashlib
import io
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zipfile import ZipFile

import transfer
from artifact_fixture import BAD_SUFFIXES, BUCKET, PREFIX, SHA, Inventory, Workflow, listing, missing_scope


TAG = "v1.3.1"
NAME = "duankou-" + TAG + "-" + SHA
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


class ClientError(Exception):
    operation_name = "PutObject"

    def __init__(self, status, code):
        self.response = dict(Error=dict(Code=code), ResponseMetadata=dict(HTTPStatusCode=status))


class Store(Inventory):
    prefixes = (PREFIX,)
    exceptions = SimpleNamespace(ClientError=ClientError)

    def __init__(self):
        super().__init__()
        self.puts = []
        self.reads = []
        self.put_error = None

    def put_object(self, **request):
        self.puts.append(request)
        key = request["Key"]
        assert (request["Bucket"], key) == (BUCKET, KEY)
        assert request["IfNoneMatch"] == "*" and request["Tagging"] == "retention=30"
        if key in self.objects:
            raise FileExistsError(key)
        self.objects[key] = request["Body"], request["Metadata"]
        if self.put_error:
            raise self.put_error

    def get_object(self, Bucket, Key):
        assert (Bucket, Key) == (BUCKET, KEY)
        self.reads.append(Key)
        data, meta = self.objects[Key]
        return dict(Body=io.BytesIO(data), Metadata=meta, ContentLength=len(data))


class Recovery(Workflow):
    def setUp(self):
        super().setUp()
        pause = patch.object(transfer.release_handoff, "sleep")
        self.sleep = pause.start()
        self.addCleanup(pause.stop)
        for name, data in assets().items():
            (self.source / name).write_bytes(data)
        self.store = Store()
        self.env.update(GITHUB_EVENT_NAME="workflow_dispatch", RELEASE_TAG=TAG, REVISION=SHA,
                        ARTIFACT_NAME=NAME, ARTIFACT_DAYS="30")

    def execute(self, op, **values):
        with patch.dict(self.env, ARTIFACT_OP="release-" + op, **values):
            transfer.run(transfer.storage(lambda _: self.store) if op == "upload" else self.store)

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
        self.store.put_error = TimeoutError()
        self.upload()
        self.source.rename(self.folder / "gone")
        self.execute("download", GITHUB_RUN_ATTEMPT="2")
        self.assertEqual({p.name: p.read_bytes() for p in self.dest.iterdir()}, assets())
        self.assertEqual(self.store.reads, [KEY, KEY])
        self.assertEqual(len(self.store.puts), 1)
        with self.assertRaisesRegex(RuntimeError, "冲突"):
            self.execute("check", GITHUB_RUN_ATTEMPT="2")

    def test_missing_object_or_definite_failure_cannot_issue_receipt(self):
        for error in (TimeoutError(), ConnectionError(), FileExistsError(), PermissionError(),
                      ClientError(403, "AccessDenied"), ClientError(412, "PreconditionFailed")):
            with self.subTest(error=error), patch.object(self.store, "put_object", side_effect=error) as put:
                expected = RuntimeError if isinstance(error, (TimeoutError, ConnectionError)) else type(error)
                with self.assertRaises(expected):
                    self.execute("upload")
                put.assert_called_once()
                self.assertFalse(self.outputs.exists() or self.store.reads)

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

    def test_ambiguous_put_waits_only_for_a_complete_empty_listing(self):
        paginate = self.store.paginate
        self.store.put_error = ClientError(500, "InternalError")

        def delayed(**kw):
            if self.store.puts and calls.call_count <= 3:
                return [listing()]
            return paginate(**kw)

        with patch.object(self.store, "paginate", side_effect=delayed) as calls:
            self.upload()
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [1, 2])
        self.assertEqual(len(self.store.puts), 1)
        self.assertEqual(self.store.reads, [KEY])

    def test_ambiguous_put_cannot_outwait_a_conflict_or_partial_page(self):
        for case in ("missing", "conflict", "partial"):
            self.store = Store()
            self.sleep.reset_mock()

            def lost(**request):
                self.store.puts.append(request)
                if case == "conflict":
                    self.store.objects[KEY.replace("/123/", "/124/")] = None
                if case == "partial":
                    self.store.paginate = Mock(return_value=[dict(listing(), IsTruncated=True)])
                raise TimeoutError

            with self.subTest(case=case), patch.object(self.store, "put_object", lost):
                with self.assertRaises(RuntimeError):
                    self.execute("upload")
                self.assertEqual(self.sleep.call_count, 3 if case == "missing" else 0)
                self.assertEqual(len(self.store.puts), 1)
                self.assertFalse(self.store.reads or self.outputs.exists())

    def check_interrupted_stream(self, error, upload):
        get = self.store.get_object
        streams = []

        def interrupted(**kw):
            response = get(**kw)
            body = response["Body"]
            streams.append(body)
            if len(streams) <= failures:
                body.read(2)
                body.read = Mock(side_effect=error)
            return response

        for failures in (3, 1):
            self.store.objects.clear()
            self.store.puts.clear()
            self.store.reads.clear()
            streams.clear()
            self.sleep.reset_mock()
            with self.subTest(failures=failures), patch.object(self.store, "get_object", interrupted):
                if failures == 3:
                    with self.assertRaises(error):
                        upload()
                    self.assertFalse(self.outputs.exists())
                else:
                    upload()
                    self.assertIn("artifact-sha256=" + sha(self.store.objects[KEY][0]), self.outputs.read_text())
                self.assertEqual(self.store.reads, [KEY] * min(3, failures + 1))
                self.assertEqual(self.sleep.call_count, min(2, failures))
                self.assertTrue(all(body.closed for body in streams))
                self.assertEqual(len(self.store.puts), 1)

    def test_interrupted_stream_reopens_only_the_exact_object_and_closes_each_body(self):
        self.check_interrupted_stream(ConnectionResetError, self.upload)

    def test_sdk_incomplete_read_retries_only_get(self):
        # botocore raises a distinct exception on EOF before Content-Length.
        class IncompleteReadError(Exception):
            pass

        errors = SimpleNamespace(ConnectionClosedError=ConnectionError, ReadTimeoutError=TimeoutError,
                                 ResponseStreamingError=OSError, IncompleteReadError=IncompleteReadError)
        sdk = {"boto3": Mock(), "botocore.config": Mock(), "botocore.exceptions": errors}
        sdk["boto3"].client.return_value = self.store
        self.store.meta = Mock()
        self.env.update(ARTIFACT_LIB="offline", ARTIFACT_OP="release-upload",
                        AWS_ACCESS_KEY_ID="mock", AWS_SECRET_ACCESS_KEY="mock", AWS_SESSION_TOKEN="mock")
        with patch.dict(sys.modules, sdk), patch.object(sys, "path", sys.path[:]):
            self.check_interrupted_stream(IncompleteReadError, transfer.main)
        configs = sdk["botocore.config"].Config.call_args_list
        self.assertEqual([c.kwargs["retries"]["total_max_attempts"] for c in configs], [5, 1, 5, 1])
        hooks = self.store.meta.events.register_first
        self.assertEqual(hooks.call_count, 4)
        hooks.assert_called_with("needs-retry.s3", transfer.reject_redirect)

    def test_no_sdk_redirect(self):
        def check(status, code="", region="ap-southeast-1"):
            http = Mock(status_code=status, headers={"x-amz-bucket-region": region})
            transfer.reject_redirect((http, dict(Error=dict(Code=code))))

        for args in [(301,), (307,), (400, "PermanentRedirect"), (400, "AuthorizationHeaderMalformed"),
                     (503, "", "us-east-1")]:
            with self.assertRaises(ValueError):
                check(*args)
        check(503)

    def test_validation_error_never_retries_or_emits_a_receipt(self):
        get = self.store.get_object

        def mismatch(**kw):
            result = get(**kw)
            result["Metadata"]["revision"] = "b" * 40
            return result

        with patch.object(self.store, "get_object", mismatch), self.assertRaisesRegex(RuntimeError, "元数据"):
            self.execute("upload")
        self.assertEqual(self.store.reads, [KEY])
        self.assertEqual(len(self.store.puts), 1)
        self.sleep.assert_not_called()
        self.assertFalse(self.outputs.exists())

    def test_read_retries_do_not_repeat_put(self):
        self.env["ARTIFACT_OP"] = "release-upload"
        for failures in (1, 5):
            self.store = Store()

            read_attempt = Mock(side_effect=[OSError("503 SlowDown")] * failures + [None])

            def get(**kw):
                # Simulate SDK retries.
                for attempt in range(5):
                    try:
                        read_attempt()
                    except OSError:
                        if attempt == 4:
                            raise
                    else:
                        return self.store.get_object(**kw)

            clients = {1: self.store, 5: Mock(get_paginator=self.store.get_paginator, get_object=get)}
            store = transfer.storage(clients.__getitem__)
            if failures == 1:
                transfer.run(store)
                data = self.store.objects[KEY][0]
                self.assertEqual(self.outputs.read_text(), f"artifact-id={KEY}\nartifact-sha256={sha(data)}\n")
                self.outputs.unlink()
            else:
                with self.assertRaisesRegex(OSError, "503"):
                    transfer.run(store)
                self.assertFalse(self.outputs.exists())
            self.assertEqual(read_attempt.call_count, min(5, failures + 1))
            self.assertEqual(len(self.store.puts), 1)

    def test_failed_readback_never_completes_upload_or_rebuilds(self):
        self.store.put_error = TimeoutError()
        with patch.object(self.store, "get_object", side_effect=TimeoutError), self.assertRaises(TimeoutError):
            self.execute("upload")
        self.assertFalse(self.outputs.exists())
        for op in ("check", "upload"):
            with self.assertRaisesRegex(RuntimeError, "冲突"):
                self.execute(op, GITHUB_RUN_ATTEMPT="2")
        self.assertEqual(len(self.store.puts), 1)

    def test_wrong_storage_or_repository_rejected_before_any_request(self):
        self.env.update(ARTIFACT_ID=KEY, EXPECTED_SHA256="f" * 64)
        self.check_scope("release-check", "release-upload", "release-download")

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
        page, end = listing(more="same"), listing()
        first = listing(PREFIX, PREFIX + "122/1/other.zip", more="next")
        bad = ["0/1/other.zip"] + ["456/" + suffix for suffix in BAD_SUFFIXES]
        cases = [[], [page], [page, dict(page, ContinuationToken="same")],
                 [dict(end, KeyCount=1)], [dict(end, KeyCount=False)], *missing_scope(),
                 [page, end], [dict(end, StartAfter=KEY)], [page, dict(end, ContinuationToken="other")],
                 [dict(end, NextContinuationToken="x")], [dict(end, Prefix="other/")], [dict(end, Name="other")],
                 [dict(end, CommonPrefixes=[{}])], [dict(page, NextContinuationToken=1), end],
                 [listing(PREFIX, KEY, KEY)]]
        cases.extend([first, listing(PREFIX, PREFIX + key, ContinuationToken="next")] for key in bad)
        for pages in cases:
            for op in ("check", "upload"):
                self.store = Store()
                with self.subTest(op=op, pages=pages), patch.object(self.store, "paginate", return_value=pages):
                    with self.assertRaises(RuntimeError):
                        self.execute(op)
                    self.assertFalse(self.store.puts)

    def test_unexpected_prefix_on_later_page_stops_readback(self):
        self.upload()
        for key in (KEY.removeprefix("duankou/"), KEY.replace("duankou/", "other/")):
            pages = [listing(PREFIX, KEY, more="next"), listing(PREFIX, key, ContinuationToken="next")]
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
