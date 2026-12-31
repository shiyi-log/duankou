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

PUT, GET = "upload", "download"
RETRY = dict(GITHUB_RUN_ATTEMPT="2")
DOC = "manifest.json"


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
            DOC: json.dumps(manifest).encode()}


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
    if operation == PUT:
        sdk["boto3.exceptions"] = SimpleNamespace(S3UploadFailedError=RuntimeError)
    sdk["boto3"].client.return_value = client
    env.update(ARTIFACT_LIB="offline", ARTIFACT_OP=operation,
            AWS_ACCESS_KEY_ID="mock", AWS_SECRET_ACCESS_KEY="mock", AWS_SESSION_TOKEN="mock")
    with patch.dict(sys.modules, sdk), patch.object(sys, "path", sys.path[:]):
        yield sdk["botocore.config"].Config


class Fragments(io.BytesIO):
    def read(self, size):
        return super().read(min(size, 53))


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
        return dict(Body=Fragments(data), Metadata=meta, ContentLength=len(data))


def two_pages(first, last):
    return [listing(PREFIX, first, more="next"), listing(PREFIX, last, ContinuationToken="next")]


def variants(fields):
    return ((field, value) for field, values in fields.items() for value in values)


class ReleaseTest(ArtifactTest):
    read_apis = {"get_object": "GetObject", "paginate": "ListObjectsV2"}

    def setUp(t):
        super().setUp()
        t.version = t.root / "fixture-version"
        t.version.write_text(TAG[1:])
        t.install(scope, VERSION_FILE=t.version)
        t.install(handoff, sleep=t.sleep)
        for name, data in assets().items():
            (t.src / name).write_bytes(data)
        t.s3 = Store()
        t.env.update(GITHUB_EVENT_NAME="workflow_dispatch", RELEASE_TAG=TAG, REVISION=SHA,
                GITHUB_WORKFLOW_REF="shiyi-work/duankou/.github/workflows/release.yml@refs/heads/main",
                GITHUB_WORKFLOW_SHA=SHA, GITHUB_JOB="build",
                BUILD_ASSETS_SHA256=handoff.assets_digest(assets(), TAG, SHA),
                ARTIFACT_NAME=NAME, ARTIFACT_DAYS="30")

        t.permit()

    def permit(t, state="ready"):
        name = "123-1.zip.ready" if state == "ready" else TAG + ".checked"
        file = t.root / t.env["RUNNER_TEMP"] / ("duankou-" + name)
        file.write_text(KEY)
        return file

    @property
    def objects(t):
        return t.s3.objects

    def prepare(t):
        t.env["RUNNER_TEMP"] = tempfile.mkdtemp(dir=t.root)
        t.permit("checked")
        result = t.root / t.env["RUNNER_TEMP"] / "prep"
        t.op("prepare", GITHUB_OUTPUT=str(result))
        t.pin(result)

    def pin(t, result):
        pins = dict(line.split("=", 1) for line in result.read_text().splitlines())
        t.env.update(ARTIFACT_ID=pins["artifact-id"], EXPECTED_SHA256=pins["artifact-sha256"])
        return pins

    def op(t, op, **values):
        with patch.dict(t.env, ARTIFACT_OP="release-" + op, **values):
            if op == "prepare":
                return transfer.main()
            if t.single_job or op == "check":
                if op != PUT:
                    return transfer.run(t.s3)
                t.prepare()
            store = transfer.storage(lambda _: t.s3)
            if op in ("recover", GET):
                t.false(hasattr(store, "put_object"))
            transfer.run(store)

    def upload(t):
        t.op(PUT)
        t.eq(t.pin(t.out), {"artifact-id": KEY, "artifact-sha256": t.s3.digest})
        t.env["ARTIFACT_PATH"] = str(t.dest)
        return t.objects[KEY]

    def reject(t, op, reason=None, *, error=RuntimeError, **values):
        with t.expect(error, reason):
            t.op(op, **values)

    def check_assets(t, directory=None):
        t.eq({p.name: p.read_bytes() for p in (directory or t.dest).iterdir()}, assets())

    def conflict(t, *ops, key=OTHER_RUN):
        with patch.dict(t.objects, {key: None}):
            for op in ops:
                t.reject(op, "冲突")

    def no_write(t):
        t.false(t.s3.listed or t.s3.puts or t.out.exists())

    def wrote(t, reads=None):
        t.eq(len(t.s3.puts), 1)
        if reads is not None:
            t.eq(t.s3.reads, [KEY] * reads)

    def consume(t, digest):
        t.eq(t.out.read_text(), f"artifact-id={KEY}\nartifact-sha256={digest}\n")
        t.out.unlink()


class Recovery(ReleaseTest):
    single_job = True

    def test_lost_receipt(t):
        for run in (121, 122):
            t.objects[f"{PREFIX}{run}/1/other.zip"] = None
        t.op("check")
        t.s3.put_error = TimeoutError()
        t.upload()
        t.src.rename(t.root / "gone")
        t.op(GET, **RETRY)
        t.check_assets()
        t.false(any(t.root.glob(".duankou-*")))
        t.wrote(2)
        t.reject("check", "冲突", **RETRY)

    def test_serial(t):
        workflow = (transfer.PROJECT / ".github/workflows/release.yml").read_text()
        t.assertRegex(workflow, r"\nconcurrency:\n(?:  #.*\n)*  group: duankou-release\n  cancel-in-progress: false\n")
        (t.root / "duankou-456-1.zip.ready").write_text(OTHER_RUN)

        def race(**kw):
            if calls.call_count == 1:
                t.op("check", GITHUB_RUN_ID="123")
            return DEFAULT

        with t.watch("paginate", race) as calls:
            t.reject("check", error=FileExistsError, GITHUB_RUN_ID="456")
        t.calls(calls, 2)
        t.reject("prepare", "历史", GITHUB_RUN_ID="456")
        t.false(t.s3.puts)

    def test_rejected_put(t):
        errors = [TimeoutError(), ConnectionError(), ClientError(412, "PreconditionFailed"),
                FileExistsError(), PermissionError(), ClientError(403, "AccessDenied")]
        for i, err in enumerate(errors):
            with t.case(err), t.watch("put_object", err) as put:
                t.reject(PUT, error=RuntimeError if i < 3 else type(err))
                t.calls(put, 1)
                t.false(t.out.exists() or t.s3.reads)

    def competing_put(t, replacement, error):
        def disconnect(**request):
            data = replacement(request["Body"])
            t.s3.replace(data, request["Metadata"])
            raise error

        with t.watch("put_object", disconnect) as put:
            t.reject(PUT, "元数据")
        t.calls(put, 1)
        t.silent()

    def test_metadata_is_not_proof(t):
        t.competing_put(lambda _: b"other bytes", ConnectionResetError)

    def test_identical_concurrent_put(t):
        def competing(original):
            other = handoff.pack(t.src, handoff.identity(t.env), t.env["BUILD_ASSETS_SHA256"])
            for blob, mark in ((original, b"1"), (other, b"2")):
                with ZipFile(io.BytesIO(blob)) as z:
                    t.eq(z.comment, mark * 32)
                    t.eq({k: z.read(k) for k in z.namelist()}, assets())
            return other

        with patch("secrets.token_hex", side_effect=("1" * 32, "2" * 32)):
            t.competing_put(competing, TimeoutError)
        t.eq(t.s3.reads, [KEY])

    def test_no_build_on_retry(t):
        for op in ("check", PUT):
            with t.case(op):
                t.reject(op, **RETRY)
        t.no_write()

    def test_delayed_visibility(t):
        t.s3.put_error = ClientError(500, "InternalError")

        def delayed(**kw):
            return [listing()] if t.s3.puts and calls.call_count <= 3 else DEFAULT

        with t.watch("paginate", delayed) as calls:
            t.upload()
        t.eq([c.args[0] for c in t.sleep.call_args_list], [1, 2])
        t.wrote(1)

    def test_incomplete_list(t):
        def lost(**request):
            store.puts.append(request)
            if case == "conflict":
                store.objects[KEY.replace("/123/", "/124/")] = None
            if case == "partial":
                store.paginate = Mock(return_value=[dict(listing(), IsTruncated=True)])
            raise TimeoutError

        for case in ("missing", "conflict", "partial"):
            store = t.s3 = Store()
            t.sleep.reset_mock()
            with t.case(case), t.watch("put_object", lost):
                t.reject(PUT)
                t.calls(t.sleep, 3 if case == "missing" else 0)
                t.wrote()
                t.false(store.reads or t.out.exists())

    def check_stream(t, error, upload):
        def interrupted(response):
            body = response["Body"]
            streams.append(body)
            if len(streams) <= failures:
                body.read(2)
                body.read = Mock(side_effect=error)

        store = t.s3
        for failures in (3, 1):
            store.objects.clear()
            store.puts.clear()
            store.reads.clear()
            streams = []
            t.sleep.reset_mock()
            with t.case(failures), t.alter(interrupted):
                if failures == 3:
                    with t.raises(error):
                        upload()
                    t.silent()
                else:
                    upload()
                    t.assertIn("artifact-sha256=" + store.digest, t.out.read_text())
                t.wrote(min(3, failures + 1))
                t.calls(t.sleep, min(2, failures))
                t.true(all(body.closed for body in streams))

    def test_reopen_body(t):
        t.check_stream(ConnectionResetError, t.upload)

    def test_sdk_read_retry(t):
        def upload():
            t.prepare()
            transfer.main()

        t.s3.meta = Mock()
        with offline_sdk(t.env, t.s3, "release-upload") as config:
            t.check_stream(IncompleteReadError, upload)
        t.eq([c.kwargs["retries"]["total_max_attempts"] for c in config.call_args_list], [5, 1, 5, 1])
        hooks = t.s3.meta.events.register_first
        t.calls(hooks, 4)
        hooks.assert_called_with("needs-retry.s3", transfer.reject_redirect)

    def test_no_sdk_redirect(t):
        def check(status, code="", region="ap-southeast-1"):
            http = Mock(status_code=status, headers={"x-amz-bucket-region": region})
            transfer.reject_redirect((http, dict(Error=dict(Code=code))))

        for args in [(301,), (307,), (400, "PermanentRedirect"), (400, "AuthorizationHeaderMalformed"),
                (503, "", "us-east-1")]:
            with t.raises(ValueError):
                check(*args)
        check(503)

    def test_stop_on_mismatch(t):
        with t.alter(lambda r: r["Metadata"].update(revision=OTHER_SHA)):
            t.reject(PUT, "元数据")
        t.wrote(1)
        t.calls(t.sleep, 0)
        t.silent()

    def test_get_retry(t):
        def get(**kw):
            for i in range(5):
                tries.append(i)
                if i >= failures:
                    return writer.get_object(**kw)
            raise OSError("503 SlowDown")

        t.env["ARTIFACT_OP"] = "release-upload"
        for failures in (1, 5):
            t.prepare()
            writer = t.s3 = Store()
            tries = []
            reader = Mock(get_object=get, get_paginator=writer.get_paginator, exceptions=Store.exceptions)
            store = transfer.storage({1: writer, 5: reader}.__getitem__)
            if failures == 1:
                transfer.run(store)
                t.consume(writer.digest)
            else:
                with t.expect(OSError, "503"):
                    transfer.run(store)
                t.silent()
            t.eq(len(tries), min(5, failures + 1))
            t.wrote()

    def failed_get(t, error, count, expected):
        t.s3 = Store(TimeoutError())
        t.sleep.reset_mock()
        with t.reader(error) as get:
            t.reject(PUT, error=expected)
        t.calls(get, count)
        t.calls(t.sleep, count - 1)
        t.silent()
        for op in ("check", PUT):
            t.reject(op, "冲突", **RETRY)
        t.wrote()

    def test_failed_readback(t):
        t.failed_get(TimeoutError, 3, TimeoutError)
        t.failed_get(ClientError(503, "SlowDown", "GetObject"), 3, ConnectionError)

    def test_unknown_get(t):
        t.failed_get(ClientError(503, "SlowDown", "PutObject"), 1, ClientError)
        t.failed_get(ClientError(403, "AccessDenied", "GetObject"), 1, ClientError)

    def test_readback_retry(t):
        for method, fail_at in variants({"get_object": [1], "paginate": [2, 3]}):
            api = t.read_apis[method]
            get = method == "get_object"
            errors = [ConnectionResetError(), ClientError(503, "SlowDown", api)]
            if get:
                errors.append(ClientError(404, "NoSuchKey", api))
            for error in errors:
                t.s3 = Store(TimeoutError())
                results = [DEFAULT] * 4
                results[fail_at - 1] = error
                case = t.case(at=fail_at, error=error)
                with case, patch.dict(t.env), t.watch(method, results) as calls:
                    t.upload()
                    t.wrote(1)
                    t.calls(calls, 2 if get else 4)
                    if get:
                        t.eq([c.kwargs for c in calls.call_args_list], [dict(Bucket=BUCKET, Key=KEY)] * 2)
                    t.out.unlink()

    def test_truncated_put_reply(t):
        t.s3.put_error = IncompleteReadError()
        t.env["ARTIFACT_OP"] = "release-upload"
        t.prepare()
        transfer.run(t.s3, interrupted=(IncompleteReadError,))
        t.wrote(1)
        t.assertIn(t.s3.digest, t.out.read_text())

    def test_final_list(t):
        def partial():
            yield listing(PREFIX, KEY, more="next")
            raise ConnectionResetError

        with t.watch("paginate", lambda **kw: partial() if t.s3.reads else DEFAULT) as pages:
            t.reject(PUT, error=ConnectionResetError)
        t.calls(pages, 5)
        t.calls(t.sleep, 2)
        t.silent()
        t.wrote(1)

    def test_check_scope(t):
        t.env.update(ARTIFACT_ID=KEY, EXPECTED_SHA256="f" * 64)
        t.check_scope("release-check", "release-upload", "release-download")

    def test_version(t):
        t.upload()
        t.version.write_text("1.3.2")
        for op, path in (("check", t.src), (PUT, t.src), (GET, t.dest)):
            with t.case(op), t.offline(RuntimeError, "版本"):
                t.op(op, ARTIFACT_PATH=str(path))

    def test_outputs(t):
        t.upload()
        link = t.root / "alias"
        link.symlink_to(t.root, target_is_directory=True)
        stale = dict(GITHUB_EVENT_NAME=["push"], RELEASE_TAG=["v1.3.2"], REVISION=[OTHER_SHA], GITHUB_SHA=[OTHER_SHA],
                ARTIFACT_NAME=["other"], EXPECTED_SHA256=["f" * 63, ""], ARTIFACT_ID=[KEY.replace(SHA, OTHER_SHA)])
        keys = ["", *OUTSIDE, "other/" + KEY, OTHER_ATTEMPT, OTHER_RUN, KEY.replace("/1503368162/", "/43/")]
        invalid = dict(GITHUB_RUN_ID=["456"], ARTIFACT_ID=keys, ARTIFACT_PATH=[str(link), str(link / t.dest.name)])
        for error, cases in ((RuntimeError, stale), (ValueError, invalid)):
            for k, value in variants(cases):
                with t.case((k, value)), t.offline(error):
                    t.op(GET, **{k: value})
        t.absent(t.dest)

    def test_replaced_download_directory(t):
        t.upload()
        create = scope.new_file

        def fail(fd, name):
            if name != sorted(assets())[1]:
                return create(fd, name)
            if race == "open":
                raise OSError
            stream = create(fd, name)
            if race == "swap":
                t.dest.mkdir()
            else:
                stream.write = lambda data: os.write(stream.fileno(), data[:2])
            return stream

        for race, error in (("open", OSError), ("short", RuntimeError), ("swap", FileExistsError)):
            with patch.object(scope, "new_file", fail):
                t.reject(GET, error=error)
            t.false(list(t.dest.iterdir()) if race == "swap" else t.dest.exists())
            t.false(any(t.root.glob(".duankou-*")))

    def test_handoff_rollback(t):
        t.upload()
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
            root = t.root / str(race)
            root.mkdir()
            dest = t.dest = root / "out"
            old, vault = root / "old", root / ".duankou-fixed"
            t.env["ARTIFACT_PATH"] = str(dest)
            with patch("os.open", wraps=os.open, side_effect=fail), patch.object(scope, "rename_exclusive", rename), \
                    patch("secrets.token_hex", return_value="fixed"):
                t.reject(GET, reason, error=error)
            if race in ("read", "move", "swap"):
                t.eq((dest / "keep").read_bytes(), b"new")
                continue
            t.absent(dest)
            if race == "stage":
                t.true((vault / "keep").is_file())
                t.check_assets(old / "bundle")
                continue
            t.false(list(root.glob(".gc-*")))
            if race == "file":
                t.true((vault / "bundle" / first).is_dir())
                continue
            if race == "gone":
                t.check_assets(old)
            elif race == "extra":
                t.true((vault / "bundle/extra").exists())
            elif race == "edit":
                t.eq((vault / "bundle" / first).read_bytes(), edit)
            else:
                t.false(list(root.iterdir()), race)
            t.op(GET)
            t.check_assets()
        t.wrote()

    def test_exact_metadata(t):
        data, meta = t.upload()
        t.eq(set(meta), {"repository", "run", "attempt", "tag", "revision", "sha256"})
        for k, missing in product(meta, (True, False)):
            changed = meta | {k: "mismatch"}
            if missing:
                del changed[k]
            t.objects[KEY] = data, changed
            with t.case((k, missing)):
                t.reject(GET, "元数据")
            t.absent(t.dest)

    def test_unrelated(t):
        unrelated = (KEY.replace(NAME, "other"), KEY.replace(SHA, "source"),
                OTHER_RUN.replace(SHA, SHA + "-logs"), OTHER_RUN.replace(TAG, TAG + "0"))
        t.objects.update(dict.fromkeys(unrelated))
        t.op("check")
        t.upload()
        t.op(GET)
        t.wrote(2)

    def test_reject_conflicts(t):
        for conflict in (KEY, OTHER_ATTEMPT, OTHER_RUN, OTHER_RUN.replace(SHA, OTHER_SHA),
                KEY.replace(TAG, "v1.3.2"), KEY.replace(SHA, OTHER_SHA)):
            with t.case(key=conflict):
                t.conflict("check", PUT, key=conflict)
        t.false(t.s3.puts)
        t.silent()

    def test_readback_race(t):
        with t.alter(lambda _: t.objects.update({OTHER_RUN: None})):
            t.reject(PUT, "冲突")
        t.silent()
        t.wrote()

    def test_partial_inventory(t):
        page, end = listing(more="same"), listing()
        bad = dict(KeyCount=[1, False], StartAfter=[KEY], NextContinuationToken=["x"],
                Prefix=["other/"], Name=["other"], CommonPrefixes=[[{}]])
        cases = [[], [page], [page, dict(page, ContinuationToken="same")], *missing_scope(),
                [page, end], [page, dict(end, ContinuationToken="other")],
                [dict(page, NextContinuationToken=1), end], [listing(PREFIX, KEY, KEY)]]
        cases.extend([end | {k: v}] for k, v in variants(bad))
        keys = ["0/1/other.zip"] + ["456/" + suffix for suffix in BAD_SUFFIXES]
        cases.extend(two_pages(PREFIX + "122/1/other.zip", PREFIX + key) for key in keys)
        for pages, op in product(cases, ("check", PUT)):
            t.s3 = Store()
            with t.case((op, pages)), t.pages(pages):
                t.reject(op)
                t.false(t.s3.puts)

    def test_prefix_change(t):
        t.upload()
        for key in OUTSIDE:
            with t.case(key), t.pages(two_pages(KEY, key)):
                t.reject(GET, "范围", **RETRY)
        t.wrote(1)
        t.absent(t.dest)

    def test_digest_and_path(t):
        data, meta = t.upload()
        t.objects[KEY] = data + b"changed", meta
        t.reject(GET, "摘要")
        t.objects[KEY] = data, meta
        t.reject(GET, "元数据", EXPECTED_SHA256="0" * 64)
        t.absent(t.dest)
        t.dest.mkdir()
        path = t.dest / DOC
        path.write_bytes(b"keep")
        t.reject(GET, error=FileExistsError)
        t.eq(path.read_bytes(), b"keep")
        t.wrote()

    def test_inner_files(t):
        _, meta = t.upload()
        files = assets()
        for name in (*files, "unexpected"):
            bundle = io.BytesIO()
            bad = b"{}" if name != DOC else files[name].replace(SHA.encode(), OTHER_SHA.encode())
            with ZipFile(bundle, "w") as archive:
                for label, data in (files | {name: bad}).items():
                    archive.writestr(label, data)
            raw = bundle.getvalue()
            t.s3.replace(raw, meta)
            with t.case(name):
                t.reject(GET, EXPECTED_SHA256=sha(raw))
            t.absent(t.dest)

    def no_put(t, reason=None):
        t.reject(PUT, reason)
        t.false(t.s3.puts)

    def test_build_proof(t):
        for proof in ("", "a" * 63, OTHER_SHA, "f" * 64):
            with patch.dict(t.env, BUILD_ASSETS_SHA256=proof), t.case(proof):
                t.no_put("构建摘要")
        name = "duankou-v1.3.1-source.zip"
        (t.src / name).write_bytes(b"other")
        (t.src / (name + ".sha256")).write_text(f"{sha(b'other')}  {name}\n")
        t.no_put("构建摘要")
        for name, content in assets(b"replacement").items():
            (t.src / name).write_bytes(content)
        t.no_put("构建摘要")
        t.no_write()

    def test_manifest_fields(t):
        path = t.src / DOC
        path.write_text(json.dumps(dict(json.loads(path.read_bytes()), extra="fixture")))
        t.no_put("清单")

    def test_duplicate_fields(t):
        path = t.src / DOC
        path.write_text('{"revision":"' + OTHER_SHA + '",' + path.read_text()[1:])
        t.no_put("重复字段")

    def test_put_conflict(t):
        def competing_write(**kw):
            t.objects[KEY] = (b"keep", {})
            return DEFAULT

        with t.watch("put_object", competing_write):
            t.reject(PUT, error=FileExistsError)
        t.eq(t.objects[KEY], (b"keep", {}))
        t.wrote()
        t.silent()
        t.false(t.s3.reads)

    def test_bundle_limits(t):
        with patch.object(scope, "MAX_BYTES", 8):
            t.no_put()
        data, _ = t.upload()
        with patch.object(scope, "MAX_BYTES", len(data) - 1):
            t.reject(GET, error=ValueError)
        with patch.object(scope, "MAX_BYTES", 8), t.raises(ValueError):
            handoff.unpack(data, SimpleNamespace(tag=TAG))
        t.op(GET)
        t.check_assets()
        t.wrote()

    def test_bad_read(t):
        t.upload()
        with t.alter(lambda r: r.update(ContentLength=r["ContentLength"] + 1)):
            t.reject(GET)
        t.objects.clear()
        t.reject(GET, "缺失")
        t.absent(t.dest)
        t.wrote()

    def test_timeout(t):
        t.s3.put_error = ClientError(400, "RequestTimeout")
        t.upload()
        t.wrote()

    def test_links(t):
        os.link(t.src / "SHA256SUMS", t.root / "other")
        t.no_put()
        t.silent()

    def test_extra_files(t):
        (t.src / "unknown").write_text("fixture")

        def directory_only(name, flags, **kw):
            if name != f"duankou-{TAG}.checked":
                t.true(flags & os.O_DIRECTORY)
            return DEFAULT

        with patch("os.open", wraps=os.open, side_effect=directory_only), \
                patch.object(type(t.src), "read_bytes", side_effect=AssertionError("unapproved read")):
            t.no_put()

    def test_missing(t):
        (t.src / "SHA256SUMS").unlink()
        t.no_put()
