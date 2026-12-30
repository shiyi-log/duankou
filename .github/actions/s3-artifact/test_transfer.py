"""Offline artifact tests."""
from io import BytesIO, StringIO
from itertools import product
import errno
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zipfile import ZipFile, ZipInfo

import transfer
from artifact_fixture import BAD_SUFFIXES, BUCKET, PREFIX, RUN_PREFIX, Inventory, listing, missing_scope
from test_recovery import scope, ArtifactTest, ClientError, IncompleteReadError, KEY, NAME, offline_sdk, sha


APP = RUN_PREFIX + "1/app.zip"
RETRY_APP = RUN_PREFIX + "2/app.zip"
LEGACY = APP.removeprefix("duankou/")
FOREIGN = APP.replace("duankou/", "other/")
OTHER_ID = APP.replace("/1503368162/", "/43/")
OTHER_RUN = APP.replace("/123/", "/456/")
MERGE_BINS = dict(ARTIFACT_NAME="", ARTIFACT_PATTERN="bin-*", ARTIFACT_MERGE="true")
MARKER = b"-----BEGIN "  # Synthetic prefix only.
NESTED = ("new/sub/first", "new/two/second")


def check_key(bucket, key):
    assert bucket == BUCKET and key.startswith(RUN_PREFIX)


class Store(Inventory):
    upload_failure = None
    partial_key = None
    interrupt = False

    def upload_fileobj(self, file, bucket, key, ExtraArgs):
        check_key(bucket, key)
        if self.upload_failure != "before":
            self.objects[key] = (file.read(), ExtraArgs)
        if self.upload_failure:
            raise TimeoutError("upload result unknown")

    def head_object(self, Bucket, Key):
        check_key(Bucket, Key)
        return self.objects[Key][1]

    def get_object(self, Bucket, Key):
        check_key(Bucket, Key)
        if Key not in self.objects:
            raise FileNotFoundError(Key)
        data, opts = self.objects[Key]
        return dict(Body=BytesIO(data), ContentLength=len(data), Metadata=opts["Metadata"])

    def download_fileobj(self, bucket, key, file):
        check_key(bucket, key)
        if key == self.partial_key:
            file.write(b"partial")
            if self.interrupt:
                raise TimeoutError("download interrupted")
        else:
            file.write(self.objects[key][0])


class Transfer(ArtifactTest):
    def setUp(self):
        super().setUp()
        self.install(transfer, PROJECT=self.folder, sleep=self.sleep)
        self.store = Store()
        self.data = self.store.objects
        self.env.update(ARTIFACT_LEVEL="0", ARTIFACT_MISSING="error", ARTIFACT_NAME="app",
                        ARTIFACT_MERGE="false", ARTIFACT_PATTERN="", ARTIFACT_ID="")

    def input(self, data=b"original", name="file"):
        self.env["APPROVED_INPUTS"] = f"{sha(data)}  build/{name}"
        path = self.source / name
        path.write_bytes(data)
        return path

    def writer(self, effect=None):
        return self.watch("upload_fileobj", effect)

    def send(self, **opts):
        self.env.update(opts)
        self.upload(self.store)

    def no_put(self, error=ValueError, message=None, **opts):
        with self.expect(error, message):
            self.send(**opts)

    def upload(self, store, **errors):
        transfer.upload(store, BUCKET, RUN_PREFIX, self.folder, **errors)

    def receive(self, **opts):
        self.env.update(ARTIFACT_PATH=str(self.dest), **opts)
        transfer.download(self.store, BUCKET, RUN_PREFIX, self.folder)

    def run_op(self, op, *, attempt=None, **opts):
        if op == "download":
            self.env["ARTIFACT_PATH"] = str(self.dest)
        if attempt:
            self.env["GITHUB_RUN_ATTEMPT"] = attempt
        self.env.update(ARTIFACT_OP=op, **opts)
        transfer.run(self.store)

    def new_dir(self, name):
        self.dest = self.folder / name
        self.dest.mkdir()

    def paths(self, *paths):
        self.equal(list(self.dest.iterdir()), list(paths))

    def no_upload(self):
        self.false(self.data or self.outputs.exists())

    def output(self, name, data):
        self.equal((self.dest / name).read_bytes(), data)

    def retry(self, *names):
        self.receive()
        for name in names:
            self.equal((self.dest / name).read_text(), name)

    def receipt(self, key):
        digest = sha(self.data[key][0])
        self.equal(self.outputs.read_text(), f"artifact-id={key}\nartifact-sha256={digest}\n")

    def one_read(self, call, key=APP):
        call.assert_called_once_with(Bucket=BUCKET, Key=key)

    def test_artifact_logs_omit_object_keys(self):
        self.input()
        with patch("sys.stdout", StringIO()) as log:
            self.send()
            self.receive()
        self.receipt(APP)
        self.equal(log.getvalue().splitlines(), ["Upload verified", "Downloaded and verified: 1"])

    def test_missing_upload_redacts_exception_chain(self):
        client = self.client()
        client.upload_fileobj.side_effect = TimeoutError("f" * 64)
        client.get_object.side_effect = FileNotFoundError(APP)
        log = StringIO()
        with offline_sdk(self.env, client, "upload"), patch.multiple("sys", stdout=log, stderr=log):
            self.equal(transfer.cli(), 1)
        self.equal(log.getvalue(), "Artifact transfer failed\n")
        client.upload_fileobj.assert_called_once()
        self.equal(client.get_object.call_count, 3)
        self.no_output()

    def test_download_honors_supplied_digest(self):
        self.input()
        self.send()
        self.no_get(ValueError, "checksum", ARTIFACT_ID=APP, EXPECTED_SHA256="0" * 64)
        stage = transfer.stage_archive

        def replace(*args):
            with ZipFile(self.folder / "artifact.zip", "w") as other:
                other.writestr("other", b"changed")
            stage(*args)

        with patch("transfer.stage_archive", replace):
            self.receive(EXPECTED_SHA256=sha(self.data[APP][0]))
        self.absent((self.dest / "other"))
        self.output("file", b"original")

    def test_approval_binds_every_path_and_byte(self):
        def reject(**opts):
            with self.before_request():
                self.send(**opts)

        file = self.input(b"\x00\xff")
        approved = self.env["APPROVED_INPUTS"]
        other = approved + ".copy"
        for value in ("", approved[:40], approved + "\n" + approved, other, approved + "\n" + other):
            reject(APPROVED_INPUTS=value)
        with patch("transfer.PROJECT", self.dest):
            reject(APPROVED_INPUTS=approved)
        extra = self.source / "other"
        extra.write_bytes(file.read_bytes())
        reject()
        extra.unlink()
        file.write_bytes(b"unapproved")
        reject()
        file.write_bytes(b"\x00\xff")
        self.send()
        self.receipt(APP)

    def test_unapproved_inputs_block_the_whole_upload(self):
        self.input()
        first = self.env["APPROVED_INPUTS"]
        for name in ("id_ecdsa", "identity.PEM", "credentials", "build.log", "local.conf", "config.ini"):
            with self.subTest(name=name):
                path = self.input(b"fixture", name)
                inputs = first + "\n" + self.env["APPROVED_INPUTS"]
                self.no_put(message="private artifact", APPROVED_INPUTS=inputs)
                path.unlink()
        self.check_marker(5, b"CERTIFICATE-----")

    def check_marker(self, before, suffix, message=None):
        self.input(b"." * (1024 * 1024 - before) + MARKER + suffix)
        self.no_put(message=message)
        self.no_upload()

    def test_armored_marker_at_every_read_boundary(self):
        for before in range(len(MARKER) + 1):
            with self.subTest(bytes_before_boundary=before), self.writer(AssertionError):
                self.check_marker(before, b"fixture", "armored input")

    def test_input_changed_after_selection(self):
        src = self.input()
        other = self.folder / "other"
        other.write_bytes(b"unselected")
        files = transfer.files

        def swapped(paths):
            for item in files(paths):
                src.unlink()
                src.symlink_to(other)
                yield item

        with patch("transfer.files", swapped):
            self.no_put((ValueError, OSError))
        self.no_upload()

    def test_temp_zip_inside_source_is_excluded(self):
        self.input(b"ok")
        for level in ("0", "6"):
            self.run_op("upload", ARTIFACT_LEVEL=level, RUNNER_TEMP=str(self.source))
            with ZipFile(BytesIO(self.data[APP][0])) as z:
                self.equal(z.namelist(), ["file"])

    def test_digest_includes_last_partial_block(self):
        data = b"x" * (2 * 1024 * 1024) + b"tail"
        path = self.input(data, "large")
        with path.open("rb") as stream:
            self.equal(transfer.hash_stream(stream), sha(data))

    def test_wrong_scope_rejected_before_any_request(self):
        self.input()
        self.check_scope("check-new", "upload", "download")

    def test_direct_transfers_cannot_override_destination(self):
        self.input()
        cases = (("legacy-bucket", RUN_PREFIX), (BUCKET, RUN_PREFIX.removeprefix("duankou/")),
                 (BUCKET, "other/" + RUN_PREFIX), (BUCKET, PREFIX + "456/"))
        for (bucket, prefix), op in product(cases, (transfer.upload, transfer.download)):
            with self.subTest(op=op.__name__, bucket=bucket, prefix=prefix), self.before_request() as store:
                op(store, bucket, prefix, self.folder)

    def test_invalid_exact_key_rejected_before_listing(self):
        for bad in (LEGACY, FOREIGN, OTHER_ID, OTHER_RUN, RETRY_APP, RUN_PREFIX + "1/../app.zip"):
            with self.subTest(key=bad), self.before_request():
                self.run_op("download", ARTIFACT_NAME="", ARTIFACT_ID=bad)
        self.absent(self.dest)

    def reject_check(self, message=None, error=RuntimeError, **opts):
        with self.expect(error, message):
            self.run_op("check-new", **opts)

    def test_check_new_rejects_same_run(self):
        self.data.update(dict.fromkeys([LEGACY, FOREIGN, OTHER_ID, RUN_PREFIX + "1/other.zip"]))
        self.run_op("check-new", attempt="2")
        self.equal(self.store.listed, [PREFIX])
        for run, key in (("123", APP), ("456", OTHER_RUN)):
            with self.subTest(run=run), patch.dict(self.data, {key: None}):
                self.reject_check(f"run {run}$")

    def test_incomplete_listing_does_not_authorize_build(self):
        def partial_pages(Bucket, Prefix):
            yield listing(Prefix, Prefix + "123/1/unrelated.zip", more="next")
            raise TimeoutError("listing interrupted")

        with self.watch("paginate", partial_pages):
            self.reject_check(error=TimeoutError)
        for pages in missing_scope():
            with self.pages(pages):
                self.reject_check()
        self.false(self.data)

    def test_listing_must_finish_in_scope_before_download(self):
        self.put_zip("first")
        first = listing(RUN_PREFIX, APP, more="next")
        endings = [[], [dict(first)], [dict(listing(RUN_PREFIX), KeyCount=1)]]
        for other in (LEGACY, FOREIGN, OTHER_RUN, *(RUN_PREFIX + suffix for suffix in BAD_SUFFIXES)):
            endings.append([listing(RUN_PREFIX, other)])
        for i, ending in enumerate(endings):
            self.dest = self.folder / str(i)
            if ending:
                ending[0]["ContinuationToken"] = "next"
            with self.subTest(ending=ending), self.pages([first] + ending):
                self.no_get(RuntimeError)

    def no_get(self, error, message=None, *, empty=False, **opts):
        with self.expect(error, message):
            self.run_op("download", **opts)
        if empty:
            self.paths()
        else:
            self.absent(self.dest)

    def test_failed_upload_has_no_receipt(self):
        self.input()
        self.store.upload_failure = "before"
        with self.reader() as read, self.raises(TimeoutError):
            self.run_op("upload")
        self.no_output()
        self.equal(read.call_count, 3)
        self.equal(self.sleep.call_count, 2)
        self.false(self.data)
        self.no_get(FileNotFoundError)

    def test_lost_upload_acknowledgement_blocks_rebuild(self):
        self.input()
        self.store.upload_failure = "after"
        with self.writer() as put:
            self.run_op("upload")
            put.assert_called_once()
        self.receipt(APP)
        self.receive(ARTIFACT_ID=APP)
        self.output("file", b"original")
        self.equal(list(self.data), [APP])
        self.reject_check("run 123", attempt="2")

    def lost_put(self, error, **changes):
        return self.writer(self.disconnect(error, **changes))

    def disconnect(self, error, **changes):
        put = self.store.upload_fileobj

        def disconnect(*args, **kw):
            put(*args, **kw)
            self.env.update(changes)
            raise error

        return disconnect

    def test_receipt_uses_only_the_prepared_identity(self):
        self.input()
        fault = self.lost_put(ConnectionResetError, GITHUB_RUN_ID="456", GITHUB_RUN_ATTEMPT="3",
                                     GITHUB_SHA="b" * 40, ARTIFACT_NAME="other", GITHUB_REPOSITORY_ID="43")
        with self.reader() as read, fault as write, patch.dict(self.env):
            self.run_op("upload", attempt="2")
        write.assert_called_once()
        self.one_read(read, RETRY_APP)
        data, opts = self.data[RETRY_APP]
        metadata = opts["Metadata"].copy()
        self.assertRegex(metadata.pop("upload"), r"^[a-f0-9]{32}$")
        version = (Path(__file__).resolve().parents[3] / "VERSION").read_text().strip()
        self.equal(metadata, dict(repository="1503368162", run="123", attempt="2", version=version,
                                        revision=self.env["GITHUB_SHA"], sha256=sha(data)))
        self.receipt(RETRY_APP)
        self.false(self.store.listed)

    def test_upload_requires_a_valid_checkout_version(self):
        self.input()
        version = self.folder / "VERSION"
        with patch("transfer.scope.VERSION_FILE", version):
            self.no_put(FileNotFoundError)
            for value in ("", "v1.0.0", "1.2.3\n4.5.6"):
                version.write_text(value)
                with self.subTest(value=value):
                    self.no_put()
            version.unlink()
            version.symlink_to(self.input(b"1.0.0"))
            self.no_put()
        self.no_upload()

    def test_permission_and_conflict_never_recover(self):
        self.input()
        for error in (PermissionError(), FileExistsError(), ClientError(403, "AccessDenied"),
                      ClientError(409, "ConditionalRequestConflict"), ClientError(412, "PreconditionFailed")):
            with self.subTest(error=error), self.lost_put(error) as write, self.reader() as read:
                self.no_put(type(error))
                read.assert_not_called()
                write.assert_called_once()
                self.no_output()

    def bad_read(self, change):
        self.input()
        streams = []

        def replace(response):
            change(response)
            streams.append(response["Body"])

        with self.alter_read(replace) as read:
            self.no_put()
        self.one_read(read)
        self.true(streams[0].closed)
        self.no_output()

    def test_metadata_must_match_even_after_timeout(self):
        self.store.upload_failure = "after"
        for field in ("repository", "run", "attempt", "version", "revision", "sha256", "upload"):
            with self.subTest(missing=field):
                self.bad_read(lambda r: r["Metadata"].pop(field))
            with self.subTest(changed=field):
                self.bad_read(lambda r: r["Metadata"].update({field: "other"}))

    def test_readback_must_match_all_uploaded_bytes(self):
        def replace_body(response):
            response["Body"] = BytesIO(change(response["Body"].getvalue()))

        for stage in (None, "after"):
            self.store.upload_failure = stage
            for field in ("Metadata", "ContentLength"):
                with self.subTest(stage=stage, missing=field):
                    self.bad_read(lambda r: r.pop(field))
            self.bad_read(lambda r: r.update(ContentLength=0))
            for change in (lambda raw: b"", lambda raw: raw[:-1], lambda raw: raw + b"x",
                           lambda raw: b"x" + raw[1:]):
                with self.subTest(stage=stage, change=change):
                    self.bad_read(replace_body)

    def test_read_failure_never_repeats_write(self):
        self.input()
        self.store.upload_failure = "after"
        for error, attempts in ((TimeoutError, 3), (PermissionError, 1)):
            with self.subTest(error=error), self.writer() as put:
                with self.reader(error) as read, self.raises(error):
                    self.send()
                put.assert_called_once()
                self.equal(read.call_count, attempts)
                self.no_output()

    def client(self, missing=FileNotFoundError):
        self.input()
        self.env["ARTIFACT_OP"] = "upload"
        return Mock(exceptions=SimpleNamespace(ClientError=ClientError, NoSuchKey=missing))

    def test_wrapped_upload_errors_only_recover_uncertain_writes(self):
        class Wrapped(Exception):
            pass

        client = self.client()

        def disconnect(*args, **kw):
            self.store.upload_fileobj(*args, **kw)
            raise Wrapped from ClientError(status, code, op)

        client.upload_fileobj.side_effect = disconnect
        client.get_object.side_effect = self.store.get_object
        for op, status, code in (("PutObject", 500, "InternalError"), ("CompleteMultipartUpload", 500, "InternalError"),
                                 ("PutObject", 400, "RequestTimeout"), ("CompleteMultipartUpload", 503, "SlowDown"),
                                 ("UploadPart", 500, "InternalError"), ("PutObject", 412, "PreconditionFailed"),
                                 ("PutObject", 403, "AccessDenied")):
            client.reset_mock()
            with self.subTest(op=op, status=status):
                store = transfer.storage(lambda _: client, Wrapped)
                if status in (400, 500, 503) and op != "UploadPart":
                    self.upload(store)
                    self.receipt(APP)
                    self.outputs.unlink()
                    self.one_read(client.get_object)
                else:
                    with self.raises(Wrapped):
                        self.upload(store)
                    client.get_object.assert_not_called()
                client.upload_fileobj.assert_called_once()

    def test_retry_transient_get_without_repeating_generic_upload(self):
        client = self.client()
        client.upload_fileobj.side_effect = self.store.upload_fileobj

        def read(**kw):
            if client.get_object.call_count == 1:
                raise ClientError(503, "SlowDown", "GetObject")
            return self.store.get_object(**kw)

        client.get_object.side_effect = read
        transfer.run(transfer.storage(lambda _: client))
        self.receipt(APP)
        client.upload_fileobj.assert_called_once()
        self.equal(client.get_object.call_count, 2)

    def test_upload_response_interrupted_after_write(self):
        class ResponseStreamingError(Exception):
            pass

        self.input()
        interrupted = ResponseStreamingError, IncompleteReadError
        for failure in (*interrupted, PermissionError, FileExistsError):
            fault = self.lost_put(failure) if failure in interrupted else self.writer(failure)
            with self.subTest(error=failure), fault as send, self.reader() as read:
                if failure in interrupted:
                    self.upload(self.store, uncertain=interrupted)
                    self.one_read(read)
                    self.receipt(APP)
                    self.outputs.unlink()
                else:
                    with self.raises(failure):
                        self.upload(self.store, uncertain=interrupted)
                    read.assert_not_called()
                    self.no_output()
                send.assert_called_once()

        self.data.clear()
        for failure in interrupted:
            with self.writer(failure) as send, self.reader() as read:
                for kind in ("interrupted", "uncertain"):
                    with self.raises(failure):
                        self.upload(self.store, **{kind: interrupted})
                    self.equal(read.call_count, 0 if kind == "interrupted" else 3)
                    self.no_output()
                self.equal(send.call_count, 2)

    def test_upload_uses_hashed_stream(self):
        self.input()
        path = self.folder / "artifact.zip"
        write = self.store.upload_fileobj

        def swap(*args, **kw):
            path.write_bytes(b"unapproved")
            write(*args, **kw)

        with self.writer(swap):
            self.send()
        self.receipt(APP)
        with ZipFile(BytesIO(self.data[APP][0])) as z:
            self.equal(z.read("file"), b"original")

    def test_sdk_timeout_reopens_only_the_original_object(self):
        class ConnectTimeoutError(Exception):
            pass

        class NoSuchKey(Exception):
            pass

        client = self.client(NoSuchKey)
        streams = []

        def read(**request):
            if client.get_object.call_count == 1:
                raise NoSuchKey
            response = self.store.get_object(**request)
            body = response["Body"]
            streams.append(body)
            if len(streams) == 1:
                body.read = Mock(side_effect=[body.read(1), IncompleteReadError])
            return response

        client.upload_fileobj.side_effect = self.disconnect(ConnectTimeoutError)
        client.get_object.side_effect = read
        with offline_sdk(self.env, client, "upload", connect=ConnectTimeoutError, stream=ConnectionError) as config:
            transfer.main()
        config.assert_called_once_with(retries=dict(mode="standard", total_max_attempts=1))
        client.meta.events.register_first.assert_called_once_with("needs-retry.s3", transfer.reject_redirect)
        self.equal(client.meta.events.register.call_count, 2)
        client.upload_fileobj.assert_called_once()
        requests = [call.kwargs for call in client.get_object.call_args_list]
        self.equal(requests, [dict(Bucket=BUCKET, Key=APP)] * 3)
        self.equal([call.args[0] for call in self.sleep.call_args_list], [1, 2])
        self.true(all(body.closed for body in streams))
        self.receipt(APP)

    def partial(self, key, error=TimeoutError):
        return patch.multiple(self.store, partial_key=key, interrupt=error is TimeoutError)

    def test_publish_retry_reuses_upload(self):
        source = self.input(name="manifest.json")
        for name in (NAME, "duankou-v10.20.30-" + "0" * 40):
            with self.before_request():
                self.run_op("upload", ARTIFACT_NAME=name)
        key = KEY.replace(NAME, NAME + "-logs")
        self.run_op("upload", ARTIFACT_DAYS="30", ARTIFACT_LEVEL="6", ARTIFACT_NAME=NAME + "-logs")
        self.equal(self.data[key][1]["Tagging"], "retention=30")
        source.unlink()
        with self.partial(key):
            self.no_get(TimeoutError)
        self.false(list(self.folder.rglob("artifact.zip")))
        self.data[KEY] = None  # Even a HEAD of the release must fail this test.
        self.no_get(FileNotFoundError, ARTIFACT_NAME=NAME)
        self.no_get(FileNotFoundError, ARTIFACT_NAME="", ARTIFACT_ID=KEY)
        with self.writer(AssertionError("unexpected upload")):
            self.run_op("download", attempt="2", ARTIFACT_ID="", ARTIFACT_PATTERN="*", ARTIFACT_MERGE="true")
        self.output("manifest.json", b"original")
        self.equal(list(self.data), [key, KEY])
        self.equal(self.store.listed, [RUN_PREFIX] * 4)

    def test_reject_other_run_or_future_attempt(self):
        self.data.update(dict.fromkeys([OTHER_RUN, RUN_PREFIX + "3/app.zip"]))
        self.no_get(FileNotFoundError, attempt="2")

    def test_no_fallback_on_corruption(self):
        self.input(b"old")
        self.run_op("upload")
        meta = dict(self.data[APP][1]["Metadata"], attempt="2")
        self.data[RETRY_APP] = (b"corrupt", dict(Metadata=meta))
        self.no_get(ValueError, "checksum", attempt="3")

    def test_exact_retry_and_retention(self):
        self.input(b"ok")
        (self.source / ".hidden").write_bytes(b"ignore")
        self.run_op("upload")
        self.receipt(APP)
        self.equal(self.data[APP][1]["Tagging"], "retention=7")
        self.run_op("download", attempt="2", ARTIFACT_NAME="", ARTIFACT_ID=APP)
        self.output("file", b"ok")
        self.absent((self.dest / ".hidden"))

    def test_scope_and_retry(self):
        objects = [LEGACY, PREFIX + "124/1/app.zip", RUN_PREFIX + "3/app.zip", APP, RETRY_APP]
        actual = transfer.select(objects, RUN_PREFIX, 2, "app", "", "")
        self.equal(actual["app"], RETRY_APP)
        with self.raises(FileNotFoundError):
            transfer.select(objects, RUN_PREFIX, 2, "", "", objects[0])

    def test_glob_and_merge(self):
        for arch in ("amd64", "arm64"):
            path = self.input(arch.encode(), arch)
            self.send(ARTIFACT_NAME="bin-" + arch, ARTIFACT_PATH=str(path))
        self.receive(**MERGE_BINS)
        self.equal(sorted(f.name for f in self.dest.iterdir()), ["amd64", "arm64"])

    def test_missing_and_mismatch(self):
        self.no_put(FileNotFoundError)
        self.input(b"fixture", "test")
        self.send()
        meta = self.data[APP][1]["Metadata"]
        for key in ("sha256", "revision", "repository", "run", "attempt", "version", "upload"):
            for missing in (True, False):
                with self.subTest(key=key, missing=missing), patch.dict(meta, {key: "bad"}):
                    if missing:
                        del meta[key]
                    with patch.object(self.store, "download_fileobj", side_effect=AssertionError):
                        self.no_get(ValueError, ARTIFACT_ID=APP, attempt="2")

    def test_reject_paths(self):
        for name in ("../x", "/x", "x/../y", "x\\y", "c:bad"):
            self.put_zip(name)
            self.no_get(ValueError, empty=True)
        self.put_zip("a!b", nul=True)
        self.no_get(ValueError, empty=True)

    def test_dos_attributes(self):
        entry = ZipInfo("file")
        entry.create_system = 0
        for attr in (0x08, 0x10, 0x20):
            entry.external_attr = attr
            self.put_zip(entry)
            if attr == 0x20:
                self.retry("file")
            else:
                self.no_get(ValueError, empty=True)

    def put_zip(self, *names, label="app", nul=False):
        stream = BytesIO()
        with ZipFile(stream, "w") as archive:
            for name in names:
                archive.writestr(name, name if isinstance(name, str) and not nul else b"file")
        data = stream.getvalue()
        if nul:
            data = data.replace(b"a!b", b"a\0b")
        key = RUN_PREFIX + f"1/{label}.zip"
        metadata = dict(sha256=sha(data), revision=self.env["GITHUB_SHA"], version=scope.project_version(),
                        run="123", attempt="1", repository="1503368162", upload="c" * 32)
        self.data[key] = (data, dict(Metadata=metadata))
        return key

    def test_empty_zip_aborts_batch(self):
        self.put_zip()
        self.put_zip("first", label="bin-a")
        self.put_zip(label="bin-b")
        for opts in ({}, MERGE_BINS):
            with self.subTest(options=opts), patch("builtins.print") as log:
                self.no_get(ValueError, "Empty", empty=True, **opts)
                log.assert_not_called()

    def test_existing_file_as_parent(self):
        self.dest.mkdir()
        path = self.dest / "a"
        path.write_text("keep")
        self.put_zip("first", "a/b")
        with patch("transfer.commit_download", side_effect=AssertionError):
            self.reject_get(NotADirectoryError)
        self.equal(path.read_text(), "keep")
        self.paths(path)

    def test_existing_file_as_destination_stops_before_listing(self):
        self.dest.write_bytes(b"keep")
        for target in (self.dest, self.dest / "child"):
            with self.subTest(target=target), self.raises(NotADirectoryError):
                self.run_op("download", ARTIFACT_PATH=str(target))
        self.false(self.store.listed)
        self.equal(self.dest.read_bytes(), b"keep")

    def test_conflicting_archive_paths_leave_no_output(self):
        for names in (("a", "a/b"), ("a/b", "a")):
            with self.subTest(names=names):
                self.new_dir("parent-first" if names[0] == "a" else "child-first")
                self.put_zip("first", *names)
                with patch("transfer.commit_download", side_effect=AssertionError):
                    self.no_get((ValueError, FileExistsError), empty=True)
                    self.put_zip(names[0], label="bin-a")
                    self.put_zip(names[1], label="bin-b")
                    with patch.dict(self.env, MERGE_BINS):
                        self.no_get(ValueError, empty=True)
                self.put_zip("first", "a")
                self.retry("first", "a")

    def fail_link(self, replace_first=False, linked=False, mode="link interrupted"):
        self.put_zip(*NESTED)
        link, mkdir, move = os.link, os.mkdir, scope.rename_exclusive
        first = self.dest / NESTED[0]
        full = False

        def create(*args, **kw):
            if full:
                raise OSError(errno.ENOSPC, "full")
            mkdir(*args, **kw)

        def publish(*args):
            move(*args)
            if mode == "lost" and args[-1] == "two":
                raise TimeoutError("lost")

        def interrupted(*args, **kw):
            nonlocal full
            if not first.exists():
                link(*args, **kw)
                full = mode == "full"
                return
            if linked:
                link(*args, **kw)
            if replace_first:
                self.input(b"other", "replacement").replace(first)
            raise OSError("link interrupted")

        with patch("os.link", interrupted), patch("os.mkdir", create), \
                patch("transfer.scope.rename_exclusive", publish), self.expect(OSError, mode):
            self.receive()
        return first

    def test_parent_swapped_at_link_cannot_redirect_output(self):
        link = os.link

        def swap(*args, **kw):
            parent.rename(moved)
            parent.symlink_to(self.source, target_is_directory=True)
            link(*args, **kw)
            self.false((self.source / "file").exists())

        for name in ("file", "sub/file"):
            self.new_dir("root" if name == "file" else "nested")
            self.put_zip(name)
            parent = (self.dest / name).parent
            moved = parent.with_suffix(".moved")
            with self.subTest(name=name), patch("os.link", swap):
                self.reject_get()
            self.equal(list(moved.iterdir()), [])

    def test_failed_link_rolls_back_files_and_directories(self):
        for mode in ("link interrupted", "full", "lost"):
            self.new_dir(mode)
            keep = self.dest / "keep"
            keep.write_bytes(b"original")
            self.fail_link(mode=mode)
            self.paths(keep)
            self.equal(keep.read_bytes(), b"original")
            self.retry(*NESTED)
            self.equal(keep.read_bytes(), b"original")

    def test_link_receipt_lost_and_rollback_is_private(self):
        unlink = os.unlink
        parents = []

        def remove(name, *, dir_fd=None):
            if dir_fd is None:
                return unlink(name)
            record = os.fstat(dir_fd)
            self.false(record.st_mode & 0o077)
            self.false(any(os.path.samestat(record, info) for info in parents))
            unlink(name, dir_fd=dir_fd)

        self.dest.mkdir()
        for name in NESTED:
            folder = (self.dest / name).parent
            folder.mkdir(parents=True)
            parents.append(folder.stat())
        with patch("os.unlink", remove):
            self.fail_link(linked=True)
        self.false(any((self.dest / name).exists() for name in NESTED))
        self.retry(*NESTED)

    def test_rollback_preserves_concurrent_replacement(self):
        first = self.fail_link(replace_first=True)
        self.equal(first.read_bytes(), b"other")
        self.equal(list(first.parent.iterdir()), [first])
        self.equal(list(first.parent.parent.iterdir()), [first.parent])

    def reject_get(self, error=ValueError):
        with self.raises(error):
            self.receive()

    def keep_edit(self, path, data):
        self.reject_get(FileExistsError)
        self.equal(path.read_bytes(), data)
        path.rename(self.folder / (self.dest.name + ".saved"))

    def test_cleanup_failure_rolls_back_batch(self):
        self.put_zip("one", "two")
        move, remove = scope.rename_exclusive, os.rmdir
        for case in ("link", "directory", "replace", "edit", "extra", "final-lost", "final-edit", "final-replace",
                     "rollback-edit"):
            self.new_dir(case)
            final, _, mode = case.rpartition("-")
            first, second = self.dest / "one", self.dest / "two"
            triggered = False

            def change():
                if mode == "edit":
                    first.write_bytes(b"bad")
                elif mode == "replace":
                    self.input(b"keep").replace(first)

            def interrupt(src, name, dst, held):
                nonlocal triggered
                if final == "rollback" and name == "one":
                    change()
                target = name == "1" if mode == "link" else len(name) == 32
                if not final and target and not triggered and first.exists() and second.exists():
                    triggered = True
                    change()
                    if mode == "extra":
                        (self.dest / name / "concurrent").write_bytes(b"keep")
                    elif mode != "edit":
                        raise OSError("cleanup")
                move(src, name, dst, held)

            def finish(name, *, dir_fd):
                nonlocal triggered
                remove(name, dir_fd=dir_fd)
                if final and not triggered and os.path.samestat(os.fstat(dir_fd), self.dest.stat()):
                    triggered = True
                    if mode == "lost" or final == "rollback":
                        raise TimeoutError("removed")
                    change()

            with self.subTest(case=case):
                error = ValueError if final or mode in ("edit", "extra") else OSError
                if mode == "lost":
                    error = TimeoutError
                with patch("transfer.scope.rename_exclusive", interrupt), patch("os.rmdir", finish), \
                        patch("builtins.print") as log:
                    self.reject_get(error)
                    log.assert_not_called()
                self.true(triggered)
                self.absent(second)
                if mode == "replace":
                    self.paths(first)
                    self.keep_edit(first, b"keep")
                if mode == "extra":
                    self.absent(first)
                    kept, = self.dest.glob("*/concurrent")
                    self.equal(kept.read_bytes(), b"keep")
                else:
                    if mode == "edit":
                        self.keep_edit(first, b"bad")
                    self.paths()
                self.retry("one", "two")

    def test_replacement_after_rollback_stat_survives(self):
        original = os.stat

        def replace(name, *args, **kw):
            info = original(name, *args, **kw)
            if name == victim and "dir_fd" in kw:
                os.replace(self.input(b"other"), name, dst_dir_fd=kw["dir_fd"])
            return info

        for victim in ("first", "0"):  # Output and temporary file.
            self.new_dir(victim)
            with self.subTest(victim=victim), patch("os.stat", replace):
                first = self.fail_link()
                paths = [first] if victim == "first" else self.dest.rglob(victim)
                self.equal([path.read_bytes() for path in paths], [b"other"])

    def test_check_files_around_each_link(self):
        self.put_zip("one", "two")
        link, commit = os.link, transfer.commit_download
        for count, when in enumerate(("before", "after", "second")):
            self.new_dir(when)

            def start(*args):
                if when == "before":
                    next(self.dest.glob("*/0")).write_bytes(b"bad")
                commit(*args)

            def change(src, dst, **kw):
                if when == "second" and dst == "two":
                    os.replace(self.input(b"keep"), "0", dst_dir_fd=kw["src_dir_fd"])
                link(src, dst, **kw)
                if when == "after":
                    (self.dest / dst).write_bytes(b"bad")

            with self.subTest(when=when), patch("transfer.commit_download", start), \
                    patch("os.link", side_effect=change) as calls:
                self.reject_get()
                self.equal(calls.call_count, count)
                if when == "after":
                    self.keep_edit(self.dest / "one", b"bad")
                self.false((self.dest / "one").exists() or (self.dest / "two").exists())
                if when == "second":
                    kept, = self.dest.glob("*/0")
                    self.equal(kept.read_bytes(), b"keep")
            self.retry("one", "two")

    def test_staging_replaced_inside_link(self):
        link = os.link
        self.put_zip("one", "two")
        for symlink, replace, lost in product((False, True), repeat=3):
            self.new_dir(f"out-{symlink}-{replace}-{lost}")
            original = self.input(b"keep")

            def swap(pending, name, **opts):
                if name == "two":
                    replacement = self.source / "swap"
                    if symlink:
                        replacement.symlink_to(original)
                    else:
                        replacement.write_text("wrong")
                    os.replace(replacement, pending, dst_dir_fd=opts["src_dir_fd"])
                link(pending, name, **opts)
                if name == "two" and replace:
                    os.replace(self.input(b"other", "concurrent"), name, dst_dir_fd=opts["dst_dir_fd"])
                if name == "two" and lost:
                    raise TimeoutError("link receipt")

            with self.subTest(symlink=symlink, replace=replace, lost=lost):
                with patch("os.link", swap):
                    self.reject_get(TimeoutError if lost else ValueError)
                self.absent((self.dest / "one"))
                self.equal(original.read_bytes(), b"keep")
                output = self.dest / "two"
                if replace:
                    self.equal(output.read_bytes(), b"other")
                else:
                    self.false(os.path.lexists(output))
                    self.retry("one", "two")

    def test_directory_replaced_before_open_survives_rollback(self):
        self.put_zip("first", "sub/item")
        publish = scope.rename_exclusive

        def swap(src, old, dst, name):
            publish(src, old, dst, name)
            if name == "sub":
                os.rename(name, self.folder / "moved", src_dir_fd=dst)
                os.mkdir(name, dir_fd=dst)

        with patch("transfer.scope.rename_exclusive", swap):
            self.reject_get()
        self.paths(self.dest / "sub")
        self.false(list((self.dest / "sub").iterdir()))

    def test_many_folders_with_low_descriptor_limit(self):
        import resource

        deep = "d/" * 64
        self.dest /= deep
        (self.source / deep).mkdir(parents=True)
        self.input(name=deep + "item")
        names = [f"folder{i}/item" for i in range(100)] + ["nested/" * 60 + "last"]
        self.put_zip(*names)
        link = os.link

        def interrupt(source, name, **opts):
            if name == "last":
                raise OSError("last link")
            link(source, name, **opts)

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (min(48, soft) if soft >= 0 else 48, hard))
            with patch("os.link", interrupt), self.expect(OSError, "last link"):
                self.receive()
            self.paths()
            self.retry(*names)
            self.send(ARTIFACT_PATH=str(self.source / deep), ARTIFACT_NAME="deep")
            self.receipt(RUN_PREFIX + "1/deep.zip")
        finally:
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))

    def test_batch_rechecks_earlier_outputs(self):
        self.put_zip(*NESTED)
        link = os.link
        for action in ("replace", "edit", "move"):
            self.new_dir(action)
            first, second = (self.dest / name for name in NESTED)

            def interfere(pending, name, **opts):
                link(pending, name, **opts)
                if name == second.name:
                    if action == "move":
                        first.parent.rename(first.parent.with_name("moved"))
                        first.parent.mkdir()
                        first.write_bytes(b"keep")
                    elif action == "replace":
                        self.input(b"other").replace(first)
                    else:
                        first.write_bytes(b"x" * len(NESTED[0]))

            with self.subTest(action=action):
                with patch("os.link", interfere):
                    self.reject_get()
                self.absent(second)
                if action == "move":
                    self.absent(first.parent.with_name("moved") / first.name)
                    self.equal(first.read_bytes(), b"keep")
                elif action == "replace":
                    self.equal(first.read_bytes(), b"other")
                else:
                    self.keep_edit(first, b"x" * len(NESTED[0]))
                    self.equal(set(self.dest.rglob("*")), {first.parent, first.parent.parent})
                    self.retry(*NESTED)

    def test_merge_second_failure_allows_clean_retry(self):
        self.put_zip("first", label="bin-a")
        second = self.put_zip("second", label="bin-b")
        self.env.update(MERGE_BINS)
        for error, message in ((TimeoutError, "interrupted"), (ValueError, "checksum")):
            with self.subTest(message=message):
                self.new_dir(message)
                with self.partial(second, error):
                    self.no_get(error, message, empty=True)
                self.retry("first", "second")

    def test_extract_never_overwrites_files_or_hard_links(self):
        self.input(b"new")
        self.send()
        original = self.folder / "original"
        original.write_bytes(b"keep")
        for linked in (False, True):
            with self.subTest(linked=linked):
                self.new_dir("hardlink" if linked else "existing")
                target = self.dest / "file"
                if linked:
                    os.link(original, target)
                else:
                    target.write_bytes(b"keep")
                self.reject_get(FileExistsError)
                self.equal(target.read_bytes(), b"keep")
                self.equal(original.read_bytes(), b"keep")
                self.equal(target.samefile(original), linked)

    def test_extract_discards_partial_file_before_retry(self):
        self.input(b"first", "a")
        first = self.env["APPROVED_INPUTS"]
        self.input(b"complete")
        self.send(APPROVED_INPUTS=first + "\n" + self.env["APPROVED_INPUTS"])

        def interrupt(src, dst):
            if src.name == "file":
                dst.write(src.read(1))
                raise OSError("write interrupted")
            dst.write(src.read())

        with patch("shutil.copyfileobj", interrupt):
            self.no_get(OSError, "interrupted", empty=True)
        self.receive()
        self.output("a", b"first")
        self.output("file", b"complete")

    def test_glob_roots_and_metadata(self):
        for name in ("a.txt", "b.txt", "ignore.log"):
            self.input(b"ok", name)
        inputs = "\n".join(f"{sha(b'ok')}  build/{name}.txt" for name in "ab")
        self.send(ARTIFACT_PATH=str(self.source / "*.txt"), APPROVED_INPUTS=inputs)
        del self.data[APP][1]["Metadata"]
        with self.expect(ValueError, "metadata"):
            self.receive()
        with ZipFile(BytesIO(self.data[APP][0])) as z:
            self.equal(sorted(z.namelist()), ["a.txt", "b.txt"])

    def test_unreadable_directory_prevents_partial_upload(self):
        self.input()
        sub = self.source / "sub"
        sub.mkdir()
        iterdir = Path.iterdir

        def scan(path):
            if path == sub:
                raise PermissionError
            return iterdir(path)

        with patch.object(Path, "iterdir", scan):
            for path in (self.source, sub / "*"):
                self.no_put(PermissionError, ARTIFACT_PATH=str(path), ARTIFACT_MISSING="ignore")
        self.no_upload()

    def test_regular_files_only(self):
        for name in ("dir/", "non:portable", "dir/../file"):
            with self.raises(ValueError):
                transfer.member_parts(name)
        if os.name != "nt":
            self.input()
            link = self.folder / "link"
            link.symlink_to(self.source, target_is_directory=True)
            for path in (link, link / "*", link / "file", link / "sub" / "*", link / ".." / "build"):
                with self.subTest(path=path):
                    self.no_put(ARTIFACT_PATH=str(path))
            self.dest = link / "out"
            self.no_get(ValueError)
            (self.source / "link").symlink_to(link, target_is_directory=True)
            self.no_put(ARTIFACT_PATH=str(self.source))
            self.false(self.data)

    def test_both_writes_are_conditional(self):
        client = Mock()
        transfer.protect_writes(client)
        operations = set()
        for registration in client.meta.events.register.call_args_list:
            event, handler = registration.args
            params = {}
            handler(params)
            self.equal(params["IfNoneMatch"], "*")
            operations.add(event.rsplit(".", 1)[-1])
        self.equal(operations, {"PutObject", "CompleteMultipartUpload"})

    def test_common_directory_root(self):
        other = self.folder / "other"
        other.mkdir()
        for base in (self.source, other):
            (base / "same").write_text(base.name)
        self.equal([name for _, name in transfer.files(str(self.source))], ["same"])
        paths = f"{self.source}\n{other}"
        self.equal(sorted(name for _, name in transfer.files(paths)), ["build/same", "other/same"])

    def test_nonportable_input_is_rejected_before_upload(self):
        if os.name == "nt":
            self.skipTest("Windows rejects these filenames")
        for name in ("report:latest", "report\\data"):
            path = self.input(b"test", name)
            self.no_put()
            self.false(self.data)
            path.unlink()

    def test_retention_tags_and_corrupt_object(self):
        self.input(b"ok", "binary")
        for days in (1, 3, 7, 14, 30, 90):
            label = f"app-{days}"
            self.send(ARTIFACT_NAME=label, ARTIFACT_DAYS=str(days))
            key = RUN_PREFIX + f"1/{label}.zip"
            self.equal(self.data[key][1]["Tagging"], f"retention={days}")
        self.data[key] = (b"corrupted", self.data[key][1])
        self.no_get(ValueError, "checksum")
