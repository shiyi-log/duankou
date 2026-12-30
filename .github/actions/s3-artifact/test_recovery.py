"""Offline artifact tests."""

from contextlib import contextmanager
import hashlib
import io
from itertools import product
import os
import json
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import DEFAULT, Mock, patch
from zipfile import ZipFile

import transfer
from artifact_fixture import BAD_SUFFIXES, BUCKET, PREFIX, SHA, Inventory, Workflow, listing, missing_scope


TAG = "v1.3.1"
NAME = "duankou-" + TAG + "-" + SHA
KEY = PREFIX + "123/1/" + NAME + ".zip"
OTHER_RUN = KEY.replace("/123/", "/456/")
OTHER_ATTEMPT = KEY.replace("/1/", "/2/")
OTHER_SHA = "b" * 40
OUTSIDE = (KEY.removeprefix("duankou/"), KEY.replace("duankou/", "other/"))


def sha(data):
    return hashlib.sha256(data).hexdigest()


def assets():
    package, archive = "duankou-python-1.3.1.tar.gz", "duankou-v1.3.1-source.zip"
    digest = sha(b"package")
    sums = f"{digest}  {package}\n".encode()
    manifest = dict(project="duankou", repository="shiyi-log/duankou", tag=TAG, revision=SHA,
                    version="1.3.1", draft=False, prerelease=False,
                    assets=dict(python=dict(name=package, size=7, sha256=digest)),
                    checksums=dict(entries={package: digest}, sha256=sha(sums)))
    return {package: b"package", archive: b"source", "SHA256SUMS": sums,
            archive + ".sha256": f"{sha(b'source')}  {archive}\n".encode(),
            "manifest.json": json.dumps(manifest).encode()}


class ClientError(Exception):
    def __init__(self, status, code, operation="PutObject"):
        self.operation_name = operation
        self.response = dict(Error=dict(Code=code), ResponseMetadata=dict(HTTPStatusCode=status))


class IncompleteReadError(Exception):
    pass


@contextmanager
def offline_sdk(env, client, operation, *, connect=TimeoutError, stream=OSError):
    errors = SimpleNamespace(ConnectTimeoutError=connect, EndpointConnectionError=ConnectionError,
                             ConnectionClosedError=ConnectionError, ReadTimeoutError=TimeoutError,
                             ResponseStreamingError=stream, IncompleteReadError=IncompleteReadError)
    sdk = {"boto3": Mock(), "botocore.config": Mock(), "botocore.exceptions": errors}
    if operation == "upload":
        sdk["boto3.exceptions"] = SimpleNamespace(S3UploadFailedError=RuntimeError)
    sdk["boto3"].client.return_value = client
    env.update(ARTIFACT_LIB="offline", ARTIFACT_OP=operation,
               AWS_ACCESS_KEY_ID="mock", AWS_SECRET_ACCESS_KEY="mock", AWS_SESSION_TOKEN="mock")
    with patch.dict(sys.modules, sdk), patch.object(sys, "path", sys.path[:]):
        yield sdk["botocore.config"].Config


class Store(Inventory):
    prefixes = (PREFIX,)
    exceptions = SimpleNamespace(ClientError=ClientError)

    def __init__(self, error=None):
        super().__init__()
        self.puts = []
        self.reads = []
        self.put_error = error

    @property
    def digest(self):
        return sha(self.objects[KEY][0])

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


class ArtifactTest(Workflow):
    def install(self, target, **changes):
        patcher = patch.multiple(target, **changes)
        patcher.start()
        self.addCleanup(patcher.stop)

    def setUp(self):
        super().setUp()
        self.sleep = Mock()

    def intercept(self, method, effect):
        return patch.object(self.store, method, wraps=getattr(self.store, method), side_effect=effect)

    def reader(self, effect=None):
        return self.intercept("get_object", effect)

    def alter_read(self, change):
        get = self.store.get_object

        def changed(**kw):
            result = get(**kw)
            change(result)
            return result

        return self.reader(changed)

    def assertNoReceipt(self):
        self.assertFalse(self.outputs.exists())

    def expect_error(self, error, reason=None):
        return self.assertRaisesRegex(error, reason) if reason else self.assertRaises(error)

    def mock_pages(self, pages):
        return patch.object(self.store, "paginate", return_value=pages)

    @contextmanager
    def rejected_before_request(self, error=ValueError, reason=None):
        store = Mock(spec=type(self.store))
        with patch.object(self, "store", store), self.expect_error(error, reason):
            yield store
        self.assertEqual(store.mock_calls, [])


class ReleaseTest(ArtifactTest):
    read_apis = {"get_object": "GetObject", "paginate": "ListObjectsV2"}

    def setUp(self):
        super().setUp()
        fixture = self.folder / "fixture-version"
        fixture.write_text(TAG[1:])
        self.install(transfer.scope, VERSION_FILE=fixture)
        self.install(transfer.release_handoff, sleep=self.sleep)
        for name, data in assets().items():
            (self.source / name).write_bytes(data)
        self.store = Store()
        self.env.update(GITHUB_EVENT_NAME="workflow_dispatch", RELEASE_TAG=TAG, REVISION=SHA,
                        ARTIFACT_NAME=NAME, ARTIFACT_DAYS="30")

    def prepare(self):
        # Each simulated build has its own runner. Only step outputs cross jobs.
        self.env["RUNNER_TEMP"] = tempfile.mkdtemp(dir=self.folder)
        result = self.folder / "preparation"
        result.unlink(missing_ok=True)
        self.execute("prepare", GITHUB_OUTPUT=str(result))
        self.pin(result)

    def pin(self, result):
        pinned = dict(line.split("=", 1) for line in result.read_text().splitlines())
        self.env.update(ARTIFACT_ID=pinned["artifact-id"], EXPECTED_SHA256=pinned["artifact-sha256"])
        return pinned

    def execute(self, op, **values):
        with patch.dict(self.env, ARTIFACT_OP="release-" + op, **values):
            if op == "prepare":
                return transfer.main()
            if self.single_job:
                if op != "upload":
                    return transfer.run(self.store)
                self.prepare()
            store = transfer.storage(lambda _: self.store)
            if op in ("recover", "download"):
                self.assertFalse(hasattr(store, "put_object"))
            transfer.run(store)

    def upload(self):
        self.execute("upload")
        output = self.pin(self.outputs)
        self.assertEqual(output, {"artifact-id": KEY, "artifact-sha256": self.store.digest})
        self.env.update(ARTIFACT_PATH=str(self.dest))

    def rejected(self, op, reason=None, *, error=RuntimeError, **values):
        with self.expect_error(error, reason):
            self.execute(op, **values)

    def assertAssets(self):
        self.assertEqual({p.name: p.read_bytes() for p in self.dest.iterdir()}, assets())

    def assertOnePut(self, reads=None):
        self.assertEqual(len(self.store.puts), 1)
        if reads is not None:
            self.assertEqual(self.store.reads, [KEY] * reads)

    def consume_receipt(self, digest):
        self.assertEqual(self.outputs.read_text(), f"artifact-id={KEY}\nartifact-sha256={digest}\n")
        self.outputs.unlink()


class Recovery(ReleaseTest):
    single_job = True

    def test_lost_receipt_same_run_publish(self):
        for run in (121, 122):
            self.store.objects[f"{PREFIX}{run}/1/other.zip"] = None
        self.execute("check")
        self.store.put_error = TimeoutError()
        self.upload()
        self.source.rename(self.folder / "gone")
        self.execute("download", GITHUB_RUN_ATTEMPT="2")
        self.assertAssets()
        self.assertOnePut(reads=2)
        self.rejected("check", "冲突", GITHUB_RUN_ATTEMPT="2")

    def test_no_receipt_on_definite_failure(self):
        for error in (TimeoutError(), ConnectionError(), FileExistsError(), PermissionError(),
                      ClientError(403, "AccessDenied"), ClientError(412, "PreconditionFailed")):
            with self.subTest(error=error), self.intercept("put_object", error) as put:
                expected = RuntimeError if isinstance(error, (TimeoutError, ConnectionError)) else type(error)
                self.rejected("upload", error=expected)
                put.assert_called_once()
                self.assertFalse(self.outputs.exists() or self.store.reads)

    def assertConcurrentWriteRejected(self, replacement, error):
        def disconnect(**request):
            data = replacement(request["Body"])
            self.store.objects[KEY] = data, dict(request["Metadata"], sha256=sha(data))
            raise error

        with self.intercept("put_object", disconnect) as put:
            self.rejected("upload", "元数据")
        put.assert_called_once()
        self.assertNoReceipt()

    def test_server_metadata_alone_is_not_proof_of_upload(self):
        self.assertConcurrentWriteRejected(lambda _: b"other bytes", ConnectionResetError)

    def test_ambiguous_put_cannot_claim_an_identical_concurrent_write(self):
        handoff = transfer.release_handoff

        def competing(original):
            data = handoff.pack(self.source, handoff.identity(self.env))
            for blob, mark in ((original, b"1"), (data, b"2")):
                with ZipFile(io.BytesIO(blob)) as archive:
                    self.assertEqual(archive.comment, mark * 32)
                    self.assertEqual({k: archive.read(k) for k in archive.namelist()}, assets())
            return data

        with patch.object(handoff.secrets, "token_hex", side_effect=("1" * 32, "2" * 32)):
            self.assertConcurrentWriteRejected(competing, TimeoutError)
        self.assertEqual(self.store.reads, [KEY])

    def test_retries_cannot_build_even_when_inventory_is_empty(self):
        for op in ("check", "upload"):
            with self.subTest(op=op):
                self.rejected(op, GITHUB_RUN_ATTEMPT="2")
        self.assertEqual(len(self.store.puts), 0)
        self.assertFalse(self.store.listed or self.outputs.exists())

    def test_ambiguous_put_waits_for_empty_page(self):
        self.store.put_error = ClientError(500, "InternalError")

        def delayed(**kw):
            return [listing()] if self.store.puts and calls.call_count <= 3 else DEFAULT

        with self.intercept("paginate", delayed) as calls:
            self.upload()
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [1, 2])
        self.assertOnePut(reads=1)

    def test_ambiguous_put_rejects_partial_listing(self):
        for case in ("missing", "conflict", "partial"):
            store = self.store = Store()
            self.sleep.reset_mock()

            def lost(**request):
                store.puts.append(request)
                if case == "conflict":
                    store.objects[KEY.replace("/123/", "/124/")] = None
                if case == "partial":
                    store.paginate = Mock(return_value=[dict(listing(), IsTruncated=True)])
                raise TimeoutError

            with self.subTest(case=case), self.intercept("put_object", lost):
                self.rejected("upload")
                self.assertEqual(self.sleep.call_count, 3 if case == "missing" else 0)
                self.assertOnePut()
                self.assertFalse(store.reads or self.outputs.exists())

    def check_interrupted_stream(self, error, upload):
        def interrupted(response):
            body = response["Body"]
            streams.append(body)
            if len(streams) <= failures:
                body.read(2)
                body.read = Mock(side_effect=error)

        store = self.store
        for failures in (3, 1):
            store.objects.clear()
            store.puts.clear()
            store.reads.clear()
            streams = []
            self.sleep.reset_mock()
            with self.subTest(failures=failures), self.alter_read(interrupted):
                if failures == 3:
                    with self.assertRaises(error):
                        upload()
                    self.assertNoReceipt()
                else:
                    upload()
                    self.assertIn("artifact-sha256=" + store.digest, self.outputs.read_text())
                self.assertOnePut(reads=min(3, failures + 1))
                self.assertEqual(self.sleep.call_count, min(2, failures))
                self.assertTrue(all(body.closed for body in streams))

    def test_reopen_exact_stream_and_close_bodies(self):
        self.check_interrupted_stream(ConnectionResetError, self.upload)

    def test_sdk_incomplete_read_retries_only_get(self):
        def upload():
            self.prepare()
            transfer.main()

        self.store.meta = Mock()
        with offline_sdk(self.env, self.store, "release-upload") as config:
            self.check_interrupted_stream(IncompleteReadError, upload)
        configs = config.call_args_list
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

    def test_validation_failure_stops_retries(self):
        with self.alter_read(lambda r: r["Metadata"].update(revision=OTHER_SHA)):
            self.rejected("upload", "元数据")
        self.assertOnePut(reads=1)
        self.sleep.assert_not_called()
        self.assertNoReceipt()

    def test_read_retries_do_not_repeat_put(self):
        self.env["ARTIFACT_OP"] = "release-upload"
        for failures in (1, 5):
            self.prepare()
            writer = self.store = Store()
            tries = []

            def get(**kw):
                for i in range(5):
                    tries.append(i)
                    if i >= failures:
                        return writer.get_object(**kw)
                raise OSError("503 SlowDown")

            reader = Mock(get_object=get, get_paginator=writer.get_paginator, exceptions=Store.exceptions)
            store = transfer.storage({1: writer, 5: reader}.__getitem__)
            if failures == 1:
                transfer.run(store)
                self.consume_receipt(writer.digest)
            else:
                with self.assertRaisesRegex(OSError, "503"):
                    transfer.run(store)
                self.assertNoReceipt()
            self.assertEqual(len(tries), min(5, failures + 1))
            self.assertOnePut()

    def failed_get(self, error, count, expected):
        self.store = Store(TimeoutError())
        self.sleep.reset_mock()
        with self.reader(error) as get:
            self.rejected("upload", error=expected)
        self.assertEqual(get.call_count, count)
        self.assertEqual(self.sleep.call_count, count - 1)
        self.assertNoReceipt()
        for op in ("check", "upload"):
            self.rejected(op, "冲突", GITHUB_RUN_ATTEMPT="2")
        self.assertOnePut()

    def test_failed_readback_never_rebuilds(self):
        self.failed_get(TimeoutError, 3, TimeoutError)
        self.failed_get(ClientError(503, "SlowDown", "GetObject"), 3, ConnectionError)

    def test_no_retry_of_unknown_get_errors(self):
        self.failed_get(ClientError(503, "SlowDown", "PutObject"), 1, ClientError)
        self.failed_get(ClientError(403, "AccessDenied", "GetObject"), 1, ClientError)

    def test_readback_retries_do_not_repeat_write(self):
        for method, fail_at in (("get_object", 1), ("paginate", 2), ("paginate", 3)):
            api = self.read_apis[method]
            get = method == "get_object"
            errors = [ConnectionResetError(), ClientError(503, "SlowDown", api)]
            if get:
                errors.append(ClientError(404, "NoSuchKey", api))
            for error in errors:
                self.store = Store(TimeoutError())
                results = [DEFAULT] * 4
                results[fail_at - 1] = error
                case = self.subTest(at=fail_at, error=error)
                with case, patch.dict(self.env), self.intercept(method, results) as calls:
                    self.upload()
                    self.assertOnePut(reads=1)
                    self.assertEqual(calls.call_count, 2 if get else 4)
                    if get:
                        self.assertEqual([c.kwargs for c in calls.call_args_list], [dict(Bucket=BUCKET, Key=KEY)] * 2)
                    self.outputs.unlink()

    def test_truncated_put_response_can_only_recover_the_original(self):
        class Interrupted(Exception):
            pass

        self.store.put_error = Interrupted()
        self.env["ARTIFACT_OP"] = "release-upload"
        self.prepare()
        transfer.run(self.store, interrupted=(Interrupted,))
        self.assertOnePut(reads=1)
        self.assertIn(self.store.digest, self.outputs.read_text())

    def test_repeated_partial_post_read_inventory_cannot_issue_receipt(self):
        def partial():
            yield listing(PREFIX, KEY, more="next")
            raise ConnectionResetError

        def interrupted(**request):
            return partial() if self.store.reads else DEFAULT

        with self.intercept("paginate", interrupted) as pages:
            self.rejected("upload", error=ConnectionResetError)
        self.assertEqual(pages.call_count, 5)
        self.assertEqual(self.sleep.call_count, 2)
        self.assertNoReceipt()
        self.assertOnePut(reads=1)

    def test_check_scope_before_requests(self):
        self.env.update(ARTIFACT_ID=KEY, EXPECTED_SHA256="f" * 64)
        self.check_scope("release-check", "release-upload", "release-download")

    def test_formal_operations_require_checked_out_version(self):
        self.upload()
        version = self.folder / "VERSION"
        version.write_text("1.3.2")
        with patch.object(transfer.scope, "VERSION_FILE", version):
            for op in ("check", "upload", "download"):
                path = self.dest if op == "download" else self.source
                with self.subTest(op=op), self.rejected_before_request(RuntimeError, "版本"):
                    self.execute(op, ARTIFACT_PATH=str(path))

    def test_check_outputs_before_listing(self):
        self.upload()
        changes = dict(GITHUB_EVENT_NAME="push", RELEASE_TAG="v1.3.2", REVISION=OTHER_SHA, GITHUB_SHA=OTHER_SHA,
                       ARTIFACT_NAME="other", EXPECTED_SHA256="f" * 63, ARTIFACT_ID=KEY.replace(SHA, OTHER_SHA))
        bad_keys = ("", OUTSIDE[0], "other/" + KEY, OUTSIDE[1], OTHER_ATTEMPT, OTHER_RUN,
                    KEY.replace("/1503368162/", "/43/"))
        cases = [(k, v, RuntimeError) for k, v in changes.items()]
        cases.extend([("EXPECTED_SHA256", "", RuntimeError), ("GITHUB_RUN_ID", "456", ValueError)])
        cases.extend(("ARTIFACT_ID", key, ValueError) for key in bad_keys)
        link = self.folder / "alias"
        link.symlink_to(self.folder, target_is_directory=True)
        cases.extend(("ARTIFACT_PATH", str(path), ValueError) for path in (link, link / self.dest.name))
        for k, value, error in cases:
            with self.subTest(field=k, value=value), self.rejected_before_request(error):
                self.execute("download", **{k: value})
        self.assertFalse(self.dest.exists())

    def test_replaced_download_directory(self):
        self.upload()
        create = transfer.scope.new_file

        def interrupted(fd, name):
            if name == sorted(assets())[1]:
                raise OSError("full")
            return create(fd, name)

        with patch.object(transfer.scope, "new_file", interrupted), self.assertRaises(OSError):
            self.execute("download")
        self.assertFalse(self.dest.exists())

        def swap(fd, name):
            self.dest.mkdir(exist_ok=True)
            return create(fd, name)

        with patch.object(transfer.scope, "new_file", swap), self.assertRaises(FileExistsError):
            self.execute("download")
        self.assertFalse(list(self.dest.iterdir()))

    def test_handoff_rollback(self):
        self.upload()
        move = transfer.scope.rename_exclusive
        real_open = os.open

        def replace():
            self.dest.rename(self.folder / "old")
            self.dest.mkdir()
            (self.dest / "keep").write_bytes(b"new")

        def fail(name, flags, *args, **kw):
            if self.dest.exists() and name in assets():
                if race == "read" or (race == "swap" and name == max(assets())):
                    replace()
                if race == "gone":
                    self.dest.rename(self.folder / "gone-private")
                if race in ("read", "move", "gone", None):
                    raise OSError("read")
                if name == max(assets()) and race != "swap":
                    path = self.dest / min(assets())
                    if race == "extra":
                        (self.dest / "extra").touch()
                    else:
                        path.write_bytes(b"x" * path.stat().st_size)
                        os.utime(path, (1, 1))  # Also model a coarse filesystem clock.
            return real_open(name, flags, *args, **kw)

        def rename(src, a, dst, b):
            if b == self.dest.name and not staged:
                staged.append(self.folder / a)
            if a == self.dest.name and race == "move":
                replace()
            move(src, a, dst, b)
            if race == "lost" and b == self.dest.name:
                raise KeyboardInterrupt("moved")

        for race in ("read", "move", "swap", "extra", "gone", "edit", "lost", None):
            staged = []
            self.dest = self.folder / str(race)
            self.env["ARTIFACT_PATH"] = str(self.dest)
            error = OSError if race in ("read", "move", "gone", None) else RuntimeError
            check = (self.assertRaisesRegex(KeyboardInterrupt, "moved") if race == "lost" else
                     self.assertRaisesRegex(error, "read" if error is OSError else "已变"))
            with patch.object(os, "open", fail), patch.object(transfer.scope, "rename_exclusive", rename), check:
                self.execute("download")
            if race in ("read", "move", "swap"):
                self.assertEqual((self.dest / "keep").read_bytes(), b"new")
                (self.folder / "old").rename(self.folder / ("old-" + race))
            else:
                self.assertFalse(self.dest.exists())
                private = self.folder / "gone-private" if race == "gone" else staged[0]
                self.assertTrue(private.is_dir())
                if race == "lost":
                    self.assertEqual({p.name: p.read_bytes() for p in private.iterdir()}, assets())
                if race == "extra":
                    self.assertTrue((private / "extra").exists())
                self.execute("download")
                self.assertAssets()
        self.assertOnePut()

    def test_all_source_metadata_must_match(self):
        self.upload()
        data, meta = self.store.objects[KEY]
        self.assertEqual(set(meta), {"repository", "run", "attempt", "tag", "revision", "sha256"})
        for k, missing in product(meta, (True, False)):
            changed = dict(meta)
            if missing:
                del changed[k]
            else:
                changed[k] = "mismatch"
            self.store.objects[KEY] = data, changed
            with self.subTest(field=k, missing=missing):
                self.rejected("download", "元数据")
            self.assertFalse(self.dest.exists())

    def test_unrelated_objects_can_coexist(self):
        unrelated = (KEY.replace(NAME, "other"), KEY.replace(SHA, "source"),
                     OTHER_RUN.replace(SHA, SHA + "-logs"), OTHER_RUN.replace(TAG, TAG + "0"))
        self.store.objects.update(dict.fromkeys(unrelated))
        self.execute("check")
        self.upload()
        self.execute("download")
        self.assertOnePut(reads=2)

    def test_reject_conflicts_before_writing(self):
        for conflict in (KEY, OTHER_ATTEMPT, OTHER_RUN, OTHER_RUN.replace(SHA, OTHER_SHA),
                         KEY.replace(TAG, "v1.3.2"), KEY.replace(SHA, OTHER_SHA)):
            with self.subTest(key=conflict), patch.dict(self.store.objects, {conflict: None}):
                for op in ("check", "upload"):
                    self.rejected(op, "冲突")
        self.assertFalse(self.store.puts)
        self.assertNoReceipt()

    def test_competing_object_appears_during_readback(self):
        with self.alter_read(lambda _: self.store.objects.update({OTHER_RUN: None})):
            self.rejected("upload", "冲突")
        self.assertNoReceipt()
        self.assertOnePut()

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
        for pages, op in product(cases, ("check", "upload")):
            self.store = Store()
            with self.subTest(op=op, pages=pages), self.mock_pages(pages):
                self.rejected(op)
                self.assertFalse(self.store.puts)

    def test_reject_later_prefix_change(self):
        self.upload()
        for key in OUTSIDE:
            pages = [listing(PREFIX, KEY, more="next"), listing(PREFIX, key, ContinuationToken="next")]
            with self.subTest(key=key), self.mock_pages(pages):
                self.rejected("download", "范围", GITHUB_RUN_ATTEMPT="2")
        self.assertEqual(self.store.reads, [KEY])
        self.assertFalse(self.dest.exists())

    def test_reject_digest_or_path_conflict(self):
        self.upload()
        data, meta = self.store.objects[KEY]
        self.store.objects[KEY] = data + b"changed", meta
        self.rejected("download", "摘要")
        self.store.objects[KEY] = data, meta
        self.rejected("download", "元数据", EXPECTED_SHA256="0" * 64)
        self.assertFalse(self.dest.exists())
        self.dest.mkdir()
        path = self.dest / "manifest.json"
        path.write_bytes(b"keep")
        with self.assertRaises(FileExistsError):
            self.execute("download")
        self.assertEqual(path.read_bytes(), b"keep")
        self.assertOnePut()

    def test_verify_inner_files_too(self):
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
            with self.subTest(name=name):
                self.rejected("download", EXPECTED_SHA256=sha(raw))
            self.assertFalse(self.dest.exists())

    def test_reject_duplicate_manifest(self):
        path = self.source / "manifest.json"
        original = path.read_text()
        path.write_text('{"revision":"' + "b" * 40 + '",' + original[1:])
        self.rejected("upload", "重复字段")
        self.assertFalse(self.store.puts)

    def test_precondition_race_never_replaces_an_object(self):
        put = self.store.put_object

        def competing_write(**kwargs):
            self.store.objects[KEY] = (b"keep", {})
            put(**kwargs)

        with patch.object(self.store, "put_object", side_effect=competing_write), self.assertRaises(FileExistsError):
            self.execute("upload")
        self.assertEqual(self.store.objects[KEY], (b"keep", {}))
        self.assertOnePut()
        self.assertFalse(self.outputs.exists())
        self.assertFalse(self.store.reads)

    def test_read_failures_deny_publish(self):
        self.upload()

        def truncated(response):
            response["ContentLength"] += 1

        with self.alter_read(truncated):
            self.rejected("download")
        self.store.objects.clear()
        self.rejected("download", "缺失")
        self.assertFalse(self.dest.exists())
        self.assertOnePut()

    def test_request_timeout_reconciles_once(self):
        self.store.put_error = ClientError(400, "RequestTimeout")
        self.upload()
        self.assertOnePut()

    def test_extra_links_rejected_before_packaging(self):
        path = self.source / "SHA256SUMS"
        os.link(path, self.folder / "other")
        self.rejected("upload")
        self.assertFalse(self.store.puts or self.outputs.exists())

    def test_unknown_names_never_opened(self):
        (self.source / "unknown").write_text("fixture")
        open_fd = os.open

        def directory_only(name, flags, **kw):
            self.assertTrue(flags & os.O_DIRECTORY)
            return open_fd(name, flags, **kw)

        with patch.object(os, "open", directory_only), patch.object(type(self.source), "read_bytes",
                                                                  side_effect=AssertionError("unapproved read")):
            self.rejected("upload")
        self.assertFalse(self.store.puts)

    def test_missing_attachment_stops_before_upload(self):
        (self.source / "SHA256SUMS").unlink()
        self.rejected("upload")
        self.assertFalse(self.store.puts)
