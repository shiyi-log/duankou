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
from transfer import scope, release_handoff as handoff
from artifact_fixture import BAD_SUFFIXES, BUCKET, PREFIX, SHA, Inventory, ArtifactTest, listing, missing_scope

UPLOAD, DOWNLOAD = "upload", "download"


TAG = "v1.3.1"
NAME = "duankou-" + TAG + "-" + SHA
KEY = PREFIX + "123/1/" + NAME + ".zip"
OTHER_RUN = KEY.replace("/123/", "/456/")
OTHER_ATTEMPT = KEY.replace("/1/", "/2/")
OTHER_SHA = "b" * 40
OUTSIDE = (KEY.removeprefix("duankou/"), KEY.replace("duankou/", "other/"))


def sha(data):
    return hashlib.sha256(data).hexdigest()


def assets(payload=b"package"):
    package, archive = "duankou-python-1.3.1.tar.gz", "duankou-v1.3.1-source.zip"
    digest = sha(payload)
    sums = f"{digest}  {package}\n".encode()
    manifest = dict(project="duankou", repository="shiyi-log/duankou", tag=TAG, revision=SHA,
                    schemaVersion=1, releaseId="duankou-" + TAG, publishedAt="2026-01-01T00:00:00Z",
                    channel="stable", verificationSource="heyue-release-storage",
                    version="1.3.1", draft=False, prerelease=False,
                    assets=dict(python=dict(name=package, path=package, size=len(payload), sha256=digest)),
                    checksums=dict(name="SHA256SUMS", entries={package: digest}, sha256=sha(sums)))
    return {package: payload, archive: b"source", "SHA256SUMS": sums,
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
    if operation == UPLOAD:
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

    def replace(self, data, meta):
        self.objects[KEY] = data, dict(meta, sha256=sha(data))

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


def two_pages(first, last):
    return [listing(PREFIX, first, more="next"), listing(PREFIX, last, ContinuationToken="next")]


def variants(fields):
    return ((field, value) for field, values in fields.items() for value in values)


class ReleaseTest(ArtifactTest):
    read_apis = {"get_object": "GetObject", "paginate": "ListObjectsV2"}

    def setUp(self):
        super().setUp()
        self.version = self.folder / "fixture-version"
        self.version.write_text(TAG[1:])
        self.install(scope, VERSION_FILE=self.version)
        self.install(handoff, sleep=self.sleep)
        for name, data in assets().items():
            (self.source / name).write_bytes(data)
        self.store = Store()
        self.env.update(GITHUB_EVENT_NAME="workflow_dispatch", RELEASE_TAG=TAG, REVISION=SHA,
                        BUILD_ASSETS_SHA256=handoff.assets_digest(assets(), TAG, SHA),
                        ARTIFACT_NAME=NAME, ARTIFACT_DAYS="30")

    @property
    def objects(self):
        return self.store.objects

    def prepare(self):
        # Each simulated build has its own runner. Only step outputs cross jobs.
        self.env["RUNNER_TEMP"] = tempfile.mkdtemp(dir=self.folder)
        result = self.folder / "preparation"
        result.unlink(missing_ok=True)
        self.run_op("prepare", GITHUB_OUTPUT=str(result))
        self.pin(result)

    def pin(self, result):
        pinned = dict(line.split("=", 1) for line in result.read_text().splitlines())
        self.env.update(ARTIFACT_ID=pinned["artifact-id"], EXPECTED_SHA256=pinned["artifact-sha256"])
        return pinned

    def run_op(self, op, **values):
        with patch.dict(self.env, ARTIFACT_OP="release-" + op, **values):
            if op == "prepare":
                return transfer.main()
            if self.single_job:
                if op != UPLOAD:
                    return transfer.run(self.store)
                self.prepare()
            store = transfer.storage(lambda _: self.store)
            if op in ("recover", DOWNLOAD):
                self.false(hasattr(store, "put_object"))
            transfer.run(store)

    def upload(self):
        self.run_op(UPLOAD)
        self.equal(self.pin(self.outputs), {"artifact-id": KEY, "artifact-sha256": self.store.digest})
        self.env["ARTIFACT_PATH"] = str(self.dest)
        return self.objects[KEY]

    def reject(self, op, reason=None, *, error=RuntimeError, **values):
        with self.expect(error, reason):
            self.run_op(op, **values)

    def check_assets(self, directory=None):
        self.equal({p.name: p.read_bytes() for p in (directory or self.dest).iterdir()}, assets())

    def conflict(self, *ops, key=OTHER_RUN):
        with patch.dict(self.objects, {key: None}):
            for op in ops:
                self.reject(op, "冲突")

    def one_put(self, reads=None):
        self.equal(len(self.store.puts), 1)
        if reads is not None:
            self.equal(self.store.reads, [KEY] * reads)

    def consume_receipt(self, digest):
        self.equal(self.outputs.read_text(), f"artifact-id={KEY}\nartifact-sha256={digest}\n")
        self.outputs.unlink()


class Recovery(ReleaseTest):
    single_job = True

    def test_lost_receipt_same_run_publish(self):
        for run in (121, 122):
            self.objects[f"{PREFIX}{run}/1/other.zip"] = None
        self.run_op("check")
        self.store.put_error = TimeoutError()
        self.upload()
        self.source.rename(self.folder / "gone")
        self.run_op(DOWNLOAD, GITHUB_RUN_ATTEMPT="2")
        self.check_assets()
        self.false(any(self.folder.glob(".duankou-*")))
        self.one_put(2)
        self.reject("check", "冲突", GITHUB_RUN_ATTEMPT="2")

    def test_no_receipt_on_definite_failure(self):
        for error in (TimeoutError(), ConnectionError(), FileExistsError(), PermissionError(),
                      ClientError(403, "AccessDenied"), ClientError(412, "PreconditionFailed")):
            with self.case(error), self.watch("put_object", error) as put:
                expected = RuntimeError if isinstance(error, (TimeoutError, ConnectionError)) else type(error)
                self.reject(UPLOAD, error=expected)
                put.assert_called_once()
                self.false(self.outputs.exists() or self.store.reads)

    def competing_put(self, replacement, error):
        def disconnect(**request):
            data = replacement(request["Body"])
            self.store.replace(data, request["Metadata"])
            raise error

        with self.watch("put_object", disconnect) as put:
            self.reject(UPLOAD, "元数据")
        put.assert_called_once()
        self.no_output()

    def test_server_metadata_alone_is_not_proof_of_upload(self):
        self.competing_put(lambda _: b"other bytes", ConnectionResetError)

    def test_ambiguous_put_cannot_claim_an_identical_concurrent_write(self):
        def competing(original):
            data = handoff.pack(self.source, handoff.identity(self.env), self.env["BUILD_ASSETS_SHA256"])
            for blob, mark in ((original, b"1"), (data, b"2")):
                with ZipFile(io.BytesIO(blob)) as archive:
                    self.equal(archive.comment, mark * 32)
                    self.equal({k: archive.read(k) for k in archive.namelist()}, assets())
            return data

        with patch("secrets.token_hex", side_effect=("1" * 32, "2" * 32)):
            self.competing_put(competing, TimeoutError)
        self.equal(self.store.reads, [KEY])

    def test_retries_cannot_build_even_when_inventory_is_empty(self):
        for op in ("check", UPLOAD):
            with self.case(op):
                self.reject(op, GITHUB_RUN_ATTEMPT="2")
        self.false(self.store.puts or self.store.listed or self.outputs.exists())

    def test_ambiguous_put_waits_for_empty_page(self):
        self.store.put_error = ClientError(500, "InternalError")

        def delayed(**kw):
            return [listing()] if self.store.puts and calls.call_count <= 3 else DEFAULT

        with self.watch("paginate", delayed) as calls:
            self.upload()
        self.equal([c.args[0] for c in self.sleep.call_args_list], [1, 2])
        self.one_put(1)

    def test_ambiguous_put_rejects_partial_listing(self):
        def lost(**request):
            store.puts.append(request)
            if case == "conflict":
                store.objects[KEY.replace("/123/", "/124/")] = None
            if case == "partial":
                store.paginate = Mock(return_value=[dict(listing(), IsTruncated=True)])
            raise TimeoutError

        for case in ("missing", "conflict", "partial"):
            store = self.store = Store()
            self.sleep.reset_mock()
            with self.case(case), self.watch("put_object", lost):
                self.reject(UPLOAD)
                self.calls(self.sleep, 3 if case == "missing" else 0)
                self.one_put()
                self.false(store.reads or self.outputs.exists())

    def check_stream(self, error, upload):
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
            with self.case(failures), self.alter_read(interrupted):
                if failures == 3:
                    with self.raises(error):
                        upload()
                    self.no_output()
                else:
                    upload()
                    self.assertIn("artifact-sha256=" + store.digest, self.outputs.read_text())
                self.one_put(min(3, failures + 1))
                self.calls(self.sleep, min(2, failures))
                self.true(all(body.closed for body in streams))

    def test_reopen_exact_stream_and_close_bodies(self):
        self.check_stream(ConnectionResetError, self.upload)

    def test_sdk_incomplete_read_retries_only_get(self):
        def upload():
            self.prepare()
            transfer.main()

        self.store.meta = Mock()
        with offline_sdk(self.env, self.store, "release-upload") as config:
            self.check_stream(IncompleteReadError, upload)
        self.equal([c.kwargs["retries"]["total_max_attempts"] for c in config.call_args_list], [5, 1, 5, 1])
        hooks = self.store.meta.events.register_first
        self.calls(hooks, 4)
        hooks.assert_called_with("needs-retry.s3", transfer.reject_redirect)

    def test_no_sdk_redirect(self):
        def check(status, code="", region="ap-southeast-1"):
            http = Mock(status_code=status, headers={"x-amz-bucket-region": region})
            transfer.reject_redirect((http, dict(Error=dict(Code=code))))

        for args in [(301,), (307,), (400, "PermanentRedirect"), (400, "AuthorizationHeaderMalformed"),
                     (503, "", "us-east-1")]:
            with self.raises(ValueError):
                check(*args)
        check(503)

    def test_validation_failure_stops_retries(self):
        with self.alter_read(lambda r: r["Metadata"].update(revision=OTHER_SHA)):
            self.reject(UPLOAD, "元数据")
        self.one_put(1)
        self.sleep.assert_not_called()
        self.no_output()

    def test_read_retries_do_not_repeat_put(self):
        def get(**kw):
            for i in range(5):
                tries.append(i)
                if i >= failures:
                    return writer.get_object(**kw)
            raise OSError("503 SlowDown")

        self.env["ARTIFACT_OP"] = "release-upload"
        for failures in (1, 5):
            self.prepare()
            writer = self.store = Store()
            tries = []
            reader = Mock(get_object=get, get_paginator=writer.get_paginator, exceptions=Store.exceptions)
            store = transfer.storage({1: writer, 5: reader}.__getitem__)
            if failures == 1:
                transfer.run(store)
                self.consume_receipt(writer.digest)
            else:
                with self.assertRaisesRegex(OSError, "503"):
                    transfer.run(store)
                self.no_output()
            self.equal(len(tries), min(5, failures + 1))
            self.one_put()

    def failed_get(self, error, count, expected):
        self.store = Store(TimeoutError())
        self.sleep.reset_mock()
        with self.reader(error) as get:
            self.reject(UPLOAD, error=expected)
        self.calls(get, count)
        self.calls(self.sleep, count - 1)
        self.no_output()
        for op in ("check", UPLOAD):
            self.reject(op, "冲突", GITHUB_RUN_ATTEMPT="2")
        self.one_put()

    def test_failed_readback_never_rebuilds(self):
        self.failed_get(TimeoutError, 3, TimeoutError)
        self.failed_get(ClientError(503, "SlowDown", "GetObject"), 3, ConnectionError)

    def test_no_retry_of_unknown_get_errors(self):
        self.failed_get(ClientError(503, "SlowDown", "PutObject"), 1, ClientError)
        self.failed_get(ClientError(403, "AccessDenied", "GetObject"), 1, ClientError)

    def test_readback_retries_do_not_repeat_write(self):
        for method, fail_at in variants({"get_object": [1], "paginate": [2, 3]}):
            api = self.read_apis[method]
            get = method == "get_object"
            errors = [ConnectionResetError(), ClientError(503, "SlowDown", api)]
            if get:
                errors.append(ClientError(404, "NoSuchKey", api))
            for error in errors:
                self.store = Store(TimeoutError())
                results = [DEFAULT] * 4
                results[fail_at - 1] = error
                case = self.case(at=fail_at, error=error)
                with case, patch.dict(self.env), self.watch(method, results) as calls:
                    self.upload()
                    self.one_put(1)
                    self.calls(calls, 2 if get else 4)
                    if get:
                        self.equal([c.kwargs for c in calls.call_args_list], [dict(Bucket=BUCKET, Key=KEY)] * 2)
                    self.outputs.unlink()

    def test_truncated_put_response_can_only_recover_the_original(self):
        class Interrupted(Exception):
            pass

        self.store.put_error = Interrupted()
        self.env["ARTIFACT_OP"] = "release-upload"
        self.prepare()
        transfer.run(self.store, interrupted=(Interrupted,))
        self.one_put(1)
        self.assertIn(self.store.digest, self.outputs.read_text())

    def test_repeated_partial_post_read_inventory_cannot_issue_receipt(self):
        def partial():
            yield listing(PREFIX, KEY, more="next")
            raise ConnectionResetError

        with self.watch("paginate", lambda **kw: partial() if self.store.reads else DEFAULT) as pages:
            self.reject(UPLOAD, error=ConnectionResetError)
        self.calls(pages, 5)
        self.calls(self.sleep, 2)
        self.no_output()
        self.one_put(1)

    def test_check_scope_before_requests(self):
        self.env.update(ARTIFACT_ID=KEY, EXPECTED_SHA256="f" * 64)
        self.check_scope("release-check", "release-upload", "release-download")

    def test_formal_operations_require_checked_out_version(self):
        self.upload()
        self.version.write_text("1.3.2")
        for op, path in (("check", self.source), (UPLOAD, self.source), (DOWNLOAD, self.dest)):
            with self.case(op), self.before_request(RuntimeError, "版本"):
                self.run_op(op, ARTIFACT_PATH=str(path))

    def test_check_outputs_before_listing(self):
        self.upload()
        link = self.folder / "alias"
        link.symlink_to(self.folder, target_is_directory=True)
        stale = dict(GITHUB_EVENT_NAME=["push"], RELEASE_TAG=["v1.3.2"], REVISION=[OTHER_SHA], GITHUB_SHA=[OTHER_SHA],
                     ARTIFACT_NAME=["other"], EXPECTED_SHA256=["f" * 63, ""], ARTIFACT_ID=[KEY.replace(SHA, OTHER_SHA)])
        keys = ["", *OUTSIDE, "other/" + KEY, OTHER_ATTEMPT, OTHER_RUN, KEY.replace("/1503368162/", "/43/")]
        invalid = dict(GITHUB_RUN_ID=["456"], ARTIFACT_ID=keys, ARTIFACT_PATH=[str(link), str(link / self.dest.name)])
        for error, cases in ((RuntimeError, stale), (ValueError, invalid)):
            for k, value in variants(cases):
                with self.case((k, value)), self.before_request(error):
                    self.run_op(DOWNLOAD, **{k: value})
        self.absent(self.dest)

    def test_replaced_download_directory(self):
        self.upload()
        create = scope.new_file

        def fail(fd, name):
            if name != sorted(assets())[1]:
                return create(fd, name)
            if race == "open":
                raise OSError
            stream = create(fd, name)
            if race == "swap":
                self.dest.mkdir()
            else:
                stream.write = lambda data: os.write(stream.fileno(), data[:2])
            return stream

        for race, error in (("open", OSError), ("short", RuntimeError), ("swap", FileExistsError)):
            with patch.object(scope, "new_file", fail):
                self.reject(DOWNLOAD, error=error)
            self.false(list(self.dest.iterdir()) if race == "swap" else self.dest.exists())
            self.false(any(self.folder.glob(".duankou-*")))

    def test_handoff_rollback(self):
        self.upload()
        move, names = scope.rename_exclusive, assets()
        reads = ("read", "move", "gone", None)
        first, last = min(names), max(names)
        edit = b"x" * len(names[first])

        def replace():
            dest.rename(old)
            dest.mkdir()
            (dest / "keep").write_bytes(b"new")

        def fail(name, *args, **kw):
            if race == "open" and name == "bundle":
                raise OSError("read")
            if dest.exists() and name in names:
                if race == "read" or (race == "swap" and name == last):
                    replace()
                if race == "gone":
                    dest.rename(old)
                if race == name:
                    vault.rmdir()
                if race in (*reads, name, "file"):
                    raise OSError("read")
                if name == last and race == "extra":
                    (dest / "extra").touch()
                if name == last and race == "edit":
                    (dest / first).write_bytes(edit)
                    os.utime(dest / first, (1, 1))
            return DEFAULT

        def rename(src, a, dst, b):
            if b == dest.name and race == "stage":
                vault.rename(old)
                vault.mkdir()
                (vault / "keep").touch()
            if a == dest.name and race == "move":
                replace()
            if race == "file" and a == first:
                os.rename(a, "old", src_dir_fd=src, dst_dir_fd=src)
                os.mkdir(a, dir_fd=src)
            move(src, a, dst, b)
            if race == "gc" and a == vault.name and dest.exists():
                raise KeyboardInterrupt("moved")
            if race == "lost" and b == dest.name:
                raise KeyboardInterrupt("moved")

        errors = {(OSError, "read"): ("open", *reads, *names),
                  (RuntimeError, "已变"): ("swap", "extra", "edit", "stage", "file"),
                  (KeyboardInterrupt, "moved"): ("lost", "gc")}
        for (error, reason), race in variants(errors):
            root = self.folder / str(race)
            root.mkdir()
            dest = self.dest = root / "out"
            old, vault = root / "old", root / ".duankou-fixed"
            self.env["ARTIFACT_PATH"] = str(dest)
            with patch("os.open", wraps=os.open, side_effect=fail), patch.object(scope, "rename_exclusive", rename), \
                    patch("secrets.token_hex", return_value="fixed"):
                self.reject(DOWNLOAD, reason, error=error)
            if race in ("read", "move", "swap"):
                self.equal((dest / "keep").read_bytes(), b"new")
                continue
            self.absent(dest)
            if race == "stage":
                self.true((vault / "keep").is_file())
                self.check_assets(old / "bundle")
                continue
            self.false(list(root.glob(".gc-*")))
            if race == "file":
                self.true((vault / "bundle" / first).is_dir())
                continue
            if race == "gone":
                self.check_assets(old)
            elif race == "extra":
                self.true((vault / "bundle/extra").exists())
            elif race == "edit":
                self.equal((vault / "bundle" / first).read_bytes(), edit)
            else:
                self.false(list(root.iterdir()), race)
            self.run_op(DOWNLOAD)
            self.check_assets()
        self.one_put()

    def test_all_source_metadata_must_match(self):
        data, meta = self.upload()
        self.equal(set(meta), {"repository", "run", "attempt", "tag", "revision", "sha256"})
        for k, missing in product(meta, (True, False)):
            changed = meta | {k: "mismatch"}
            if missing:
                del changed[k]
            self.objects[KEY] = data, changed
            with self.case((k, missing)):
                self.reject(DOWNLOAD, "元数据")
            self.absent(self.dest)

    def test_unrelated_objects_can_coexist(self):
        unrelated = (KEY.replace(NAME, "other"), KEY.replace(SHA, "source"),
                     OTHER_RUN.replace(SHA, SHA + "-logs"), OTHER_RUN.replace(TAG, TAG + "0"))
        self.objects.update(dict.fromkeys(unrelated))
        self.run_op("check")
        self.upload()
        self.run_op(DOWNLOAD)
        self.one_put(2)

    def test_reject_conflicts_before_writing(self):
        for conflict in (KEY, OTHER_ATTEMPT, OTHER_RUN, OTHER_RUN.replace(SHA, OTHER_SHA),
                         KEY.replace(TAG, "v1.3.2"), KEY.replace(SHA, OTHER_SHA)):
            with self.case(key=conflict):
                self.conflict("check", UPLOAD, key=conflict)
        self.false(self.store.puts)
        self.no_output()

    def test_competing_object_appears_during_readback(self):
        with self.alter_read(lambda _: self.objects.update({OTHER_RUN: None})):
            self.reject(UPLOAD, "冲突")
        self.no_output()
        self.one_put()

    def test_partial_listing_does_not_mean_absence(self):
        page, end = listing(more="same"), listing()
        bad = dict(KeyCount=[1, False], StartAfter=[KEY], NextContinuationToken=["x"],
                   Prefix=["other/"], Name=["other"], CommonPrefixes=[[{}]])
        cases = [[], [page], [page, dict(page, ContinuationToken="same")], *missing_scope(),
                 [page, end], [page, dict(end, ContinuationToken="other")],
                 [dict(page, NextContinuationToken=1), end], [listing(PREFIX, KEY, KEY)]]
        cases.extend([end | {k: v}] for k, v in variants(bad))
        keys = ["0/1/other.zip"] + ["456/" + suffix for suffix in BAD_SUFFIXES]
        cases.extend(two_pages(PREFIX + "122/1/other.zip", PREFIX + key) for key in keys)
        for pages, op in product(cases, ("check", UPLOAD)):
            self.store = Store()
            with self.case((op, pages)), self.pages(pages):
                self.reject(op)
                self.false(self.store.puts)

    def test_reject_later_prefix_change(self):
        self.upload()
        for key in OUTSIDE:
            with self.case(key), self.pages(two_pages(KEY, key)):
                self.reject(DOWNLOAD, "范围", GITHUB_RUN_ATTEMPT="2")
        self.one_put(1)
        self.absent(self.dest)

    def test_reject_digest_or_path_conflict(self):
        data, meta = self.upload()
        self.objects[KEY] = data + b"changed", meta
        self.reject(DOWNLOAD, "摘要")
        self.objects[KEY] = data, meta
        self.reject(DOWNLOAD, "元数据", EXPECTED_SHA256="0" * 64)
        self.absent(self.dest)
        self.dest.mkdir()
        path = self.dest / "manifest.json"
        path.write_bytes(b"keep")
        self.reject(DOWNLOAD, error=FileExistsError)
        self.equal(path.read_bytes(), b"keep")
        self.one_put()

    def test_verify_inner_files_too(self):
        _, meta = self.upload()
        files = assets()
        for name in (*files, "unexpected"):
            bundle = io.BytesIO()
            bad = b"{}" if name != "manifest.json" else files[name].replace(SHA.encode(), OTHER_SHA.encode())
            with ZipFile(bundle, "w") as archive:
                for label, data in (files | {name: bad}).items():
                    archive.writestr(label, data)
            raw = bundle.getvalue()
            self.store.replace(raw, meta)
            with self.case(name):
                self.reject(DOWNLOAD, EXPECTED_SHA256=sha(raw))
            self.absent(self.dest)

    def no_upload(self, reason=None):
        self.reject(UPLOAD, reason)
        self.false(self.store.puts)

    def test_build_proof_before_prepare(self):
        for proof in ("", "a" * 63, OTHER_SHA, "f" * 64):
            with patch.dict(self.env, BUILD_ASSETS_SHA256=proof), self.case(proof):
                self.no_upload("构建摘要")
        name = "duankou-v1.3.1-source.zip"
        (self.source / name).write_bytes(b"other")
        (self.source / (name + ".sha256")).write_text(f"{sha(b'other')}  {name}\n")
        self.no_upload("构建摘要")
        for name, content in assets(b"replacement").items():
            (self.source / name).write_bytes(content)
        self.no_upload("构建摘要")
        self.false(self.store.listed or self.outputs.exists())

    def test_unknown_manifest_fields(self):
        path = self.source / "manifest.json"
        path.write_text(json.dumps(dict(json.loads(path.read_bytes()), extra="fixture")))
        self.no_upload("清单")

    def test_reject_duplicate_manifest(self):
        path = self.source / "manifest.json"
        path.write_text('{"revision":"' + OTHER_SHA + '",' + path.read_text()[1:])
        self.no_upload("重复字段")

    def test_precondition_race_never_replaces_an_object(self):
        def competing_write(**kw):
            self.objects[KEY] = (b"keep", {})
            return DEFAULT

        with self.watch("put_object", competing_write):
            self.reject(UPLOAD, error=FileExistsError)
        self.equal(self.objects[KEY], (b"keep", {}))
        self.one_put()
        self.no_output()
        self.false(self.store.reads)

    def test_read_failures_deny_publish(self):
        self.upload()
        with self.alter_read(lambda r: r.update(ContentLength=r["ContentLength"] + 1)):
            self.reject(DOWNLOAD)
        self.objects.clear()
        self.reject(DOWNLOAD, "缺失")
        self.absent(self.dest)
        self.one_put()

    def test_request_timeout_reconciles_once(self):
        self.store.put_error = ClientError(400, "RequestTimeout")
        self.upload()
        self.one_put()

    def test_extra_links_rejected_before_packaging(self):
        os.link(self.source / "SHA256SUMS", self.folder / "other")
        self.reject(UPLOAD)
        self.false(self.store.puts or self.outputs.exists())

    def test_unknown_names_never_opened(self):
        (self.source / "unknown").write_text("fixture")

        def directory_only(name, flags, **kw):
            self.true(flags & os.O_DIRECTORY)
            return DEFAULT

        with patch("os.open", wraps=os.open, side_effect=directory_only), \
                patch.object(type(self.source), "read_bytes", side_effect=AssertionError("unapproved read")):
            self.no_upload()

    def test_missing_attachment_stops_before_upload(self):
        (self.source / "SHA256SUMS").unlink()
        self.no_upload()
