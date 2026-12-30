"""Offline artifact tests."""
from io import BytesIO, StringIO
from itertools import product
import errno
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zipfile import ZipFile

import transfer
from artifact_fixture import BAD_SUFFIXES, BUCKET, PREFIX, RUN_PREFIX, Inventory, listing, missing_scope
from test_recovery import ArtifactTest, ClientError, IncompleteReadError, KEY, NAME, offline_sdk, sha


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
        data, options = self.objects[Key]
        return dict(Body=BytesIO(data), ContentLength=len(data), Metadata=options["Metadata"])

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
        self.objects = self.store.objects
        self.env.update(ARTIFACT_LEVEL="0", ARTIFACT_MISSING="error", ARTIFACT_NAME="app",
                        ARTIFACT_MERGE="false", ARTIFACT_PATTERN="", ARTIFACT_ID="")

    def source_file(self, data=b"original", name="file"):
        self.env["APPROVED_INPUTS"] = f"{sha(data)}  build/{name}"
        path = self.source / name
        path.write_bytes(data)
        return path

    def writer(self, effect=None):
        return self.intercept("upload_fileobj", effect)

    def send(self, **options):
        self.env.update(options)
        self.upload(self.store)

    def reject_upload(self, error=ValueError, message=None, **options):
        with self.expect_error(error, message):
            self.send(**options)

    def upload(self, store, **errors):
        transfer.upload(store, BUCKET, self.prefix, self.folder, **errors)

    def receive(self, **options):
        self.env.update(ARTIFACT_PATH=str(self.dest), **options)
        transfer.download(self.store, BUCKET, self.prefix, self.folder)

    def execute(self, op, *, attempt=None, **options):
        if op == "download":
            self.env["ARTIFACT_PATH"] = str(self.dest)
        if attempt:
            self.env["GITHUB_RUN_ATTEMPT"] = attempt
        self.env.update(ARTIFACT_OP=op, **options)
        transfer.run(self.store)

    def new_dest(self, name):
        self.dest = self.folder / name
        self.dest.mkdir()

    def assertPaths(self, *paths):
        self.assertEqual(list(self.dest.iterdir()), list(paths))

    def assertNoUpload(self):
        self.assertFalse(self.objects or self.outputs.exists())

    def assertOutput(self, name, data):
        self.assertEqual((self.dest / name).read_bytes(), data)

    def retry_files(self, *names):
        self.receive()
        for name in names:
            self.assertEqual((self.dest / name).read_text(), name)

    def assertReceipt(self, key):
        digest = sha(self.objects[key][0])
        self.assertEqual(self.outputs.read_text(), f"artifact-id={key}\nartifact-sha256={digest}\n")

    def test_artifact_logs_omit_object_keys(self):
        self.source_file()
        with patch("sys.stdout", StringIO()) as log:
            self.send()
            self.receive()
        self.assertReceipt(APP)
        self.assertEqual(log.getvalue().splitlines(), ["Upload verified", "Downloaded and verified: 1"])

    def test_missing_upload_redacts_exception_chain(self):
        client = self.upload_client()
        client.upload_fileobj.side_effect = TimeoutError("f" * 64)
        client.get_object.side_effect = FileNotFoundError(APP)
        log = StringIO()
        with offline_sdk(self.env, client, "upload"), patch.multiple("sys", stdout=log, stderr=log):
            self.assertEqual(transfer.cli(), 1)
        self.assertEqual(log.getvalue(), "Artifact transfer failed\n")
        client.upload_fileobj.assert_called_once()
        self.assertEqual(client.get_object.call_count, 3)
        self.assertNoReceipt()

    def test_download_honors_supplied_digest(self):
        self.source_file()
        self.send()
        self.assertNoDownload(ValueError, "checksum", ARTIFACT_ID=APP, EXPECTED_SHA256="0" * 64)
        stage = transfer.stage_archive

        def replace(*args):
            with ZipFile(self.folder / "artifact.zip", "w") as other:
                other.writestr("other", b"changed")
            stage(*args)

        with patch("transfer.stage_archive", replace):
            self.receive(EXPECTED_SHA256=sha(self.objects[APP][0]))
        self.assertFalse((self.dest / "other").exists())
        self.assertOutput("file", b"original")

    def test_approval_binds_every_path_and_byte(self):
        def reject(**options):
            with self.rejected_before_request():
                self.send(**options)

        file = self.source_file(b"\x00\xff")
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
        self.assertReceipt(APP)

    def test_unapproved_inputs_block_the_whole_upload(self):
        self.source_file()
        first = self.env["APPROVED_INPUTS"]
        for name in ("id_ecdsa", "identity.PEM", "credentials", "build.log", "local.conf", "config.ini"):
            with self.subTest(name=name):
                path = self.source_file(b"fixture", name)
                inputs = first + "\n" + self.env["APPROVED_INPUTS"]
                self.reject_upload(message="private artifact", APPROVED_INPUTS=inputs)
                path.unlink()
        self.check_marker(5, b"CERTIFICATE-----")

    def check_marker(self, before, suffix, message=None):
        self.source_file(b"." * (1024 * 1024 - before) + MARKER + suffix)
        self.reject_upload(message=message)
        self.assertNoUpload()

    def test_armored_marker_at_every_read_boundary(self):
        for before in range(len(MARKER) + 1):
            with self.subTest(bytes_before_boundary=before), self.writer(AssertionError):
                self.check_marker(before, b"fixture", "armored input")

    def test_input_changed_after_selection(self):
        src = self.source_file()
        other = self.folder / "other"
        other.write_bytes(b"unselected")
        files = transfer.files

        def swapped(paths):
            for item in files(paths):
                src.unlink()
                src.symlink_to(other)
                yield item

        with patch("transfer.files", swapped):
            self.reject_upload((ValueError, OSError))
        self.assertNoUpload()

    def test_temp_zip_inside_source_is_excluded(self):
        self.source_file(b"ok")
        for level in ("0", "6"):
            self.execute("upload", ARTIFACT_LEVEL=level, RUNNER_TEMP=str(self.source))
            with ZipFile(BytesIO(self.objects[APP][0])) as z:
                self.assertEqual(z.namelist(), ["file"])

    def test_digest_includes_last_partial_block(self):
        data = b"x" * (2 * 1024 * 1024) + b"tail"
        path = self.source_file(data, "large")
        with path.open("rb") as stream:
            self.assertEqual(transfer.hash_stream(stream), sha(data))

    def test_wrong_scope_rejected_before_any_request(self):
        self.source_file()
        self.check_scope("check-new", "upload", "download")

    def test_direct_transfers_cannot_override_destination(self):
        self.source_file()
        cases = (("legacy-bucket", self.prefix), (BUCKET, self.prefix.removeprefix("duankou/")),
                 (BUCKET, "other/" + self.prefix), (BUCKET, PREFIX + "456/"))
        for (bucket, prefix), op in product(cases, (transfer.upload, transfer.download)):
            with self.subTest(op=op.__name__, bucket=bucket, prefix=prefix), self.rejected_before_request() as store:
                op(store, bucket, prefix, self.folder)

    def test_invalid_exact_key_rejected_before_listing(self):
        for bad in (LEGACY, FOREIGN, OTHER_ID, OTHER_RUN, RETRY_APP, self.prefix + "1/../app.zip"):
            with self.subTest(key=bad), self.rejected_before_request():
                self.execute("download", ARTIFACT_NAME="", ARTIFACT_ID=bad)
        self.assertFalse(self.dest.exists())

    def reject_check(self, message=None, error=RuntimeError, **options):
        with self.expect_error(error, message):
            self.execute("check-new", **options)

    def test_check_new_rejects_same_run(self):
        self.objects.update(dict.fromkeys([LEGACY, FOREIGN, OTHER_ID, self.prefix + "1/other.zip"]))
        self.execute("check-new", attempt="2")
        self.assertEqual(self.store.listed, [PREFIX])
        for run, key in (("123", APP), ("456", OTHER_RUN)):
            with self.subTest(run=run), patch.dict(self.objects, {key: None}):
                self.reject_check(f"run {run}$")

    def test_incomplete_listing_does_not_authorize_build(self):
        def partial_pages(Bucket, Prefix):
            yield listing(Prefix, Prefix + "123/1/unrelated.zip", more="next")
            raise TimeoutError("listing interrupted")

        with self.intercept("paginate", partial_pages):
            self.reject_check(error=TimeoutError)
        for pages in missing_scope():
            with self.mock_pages(pages):
                self.reject_check()
        self.assertFalse(self.objects)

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
            with self.subTest(ending=ending), self.mock_pages([first] + ending):
                self.assertNoDownload(RuntimeError)

    def assertNoDownload(self, error, message=None, *, empty=False, **options):
        with self.expect_error(error, message):
            self.execute("download", **options)
        if empty:
            self.assertPaths()
        else:
            self.assertFalse(self.dest.exists())

    def test_failed_upload_has_no_receipt(self):
        self.source_file()
        self.store.upload_failure = "before"
        with self.reader() as read, self.assertRaises(TimeoutError):
            self.execute("upload")
        self.assertNoReceipt()
        self.assertEqual(read.call_count, 3)
        self.assertEqual(self.sleep.call_count, 2)
        self.assertFalse(self.objects)
        self.assertNoDownload(FileNotFoundError)

    def test_lost_upload_acknowledgement_blocks_rebuild(self):
        self.source_file()
        self.store.upload_failure = "after"
        with self.writer() as put:
            self.execute("upload")
            put.assert_called_once()
        self.assertReceipt(APP)
        self.receive(ARTIFACT_ID=APP)
        self.assertOutput("file", b"original")
        self.assertEqual(list(self.objects), [APP])
        self.reject_check("run 123", attempt="2")

    def fail_after_write(self, error, **changes):
        return self.writer(self.disconnect(error, **changes))

    def disconnect(self, error, **changes):
        put = self.store.upload_fileobj

        def disconnect(*args, **kwargs):
            put(*args, **kwargs)
            self.env.update(changes)
            raise error

        return disconnect

    def test_receipt_uses_only_the_prepared_identity(self):
        self.source_file()
        fault = self.fail_after_write(ConnectionResetError, GITHUB_RUN_ID="456", GITHUB_RUN_ATTEMPT="3",
                                     GITHUB_SHA="b" * 40, ARTIFACT_NAME="other", GITHUB_REPOSITORY_ID="43")
        with self.reader() as read, fault as write, patch.dict(self.env):
            self.execute("upload", attempt="2")
        write.assert_called_once()
        read.assert_called_once_with(Bucket=BUCKET, Key=RETRY_APP)
        data, options = self.objects[RETRY_APP]
        metadata = options["Metadata"].copy()
        self.assertRegex(metadata.pop("upload"), r"^[a-f0-9]{32}$")
        version = (Path(__file__).resolve().parents[3] / "VERSION").read_text().strip()
        self.assertEqual(metadata, dict(repository="1503368162", run="123", attempt="2", version=version,
                                        revision=self.env["GITHUB_SHA"], sha256=sha(data)))
        self.assertReceipt(RETRY_APP)
        self.assertFalse(self.store.listed)

    def test_upload_requires_a_valid_checkout_version(self):
        self.source_file()
        version = self.folder / "VERSION"
        with patch("transfer.scope.VERSION_FILE", version):
            self.reject_upload(FileNotFoundError)
            for value in ("", "v1.0.0", "1.2.3\n4.5.6"):
                version.write_text(value)
                with self.subTest(value=value):
                    self.reject_upload()
            version.unlink()
            version.symlink_to(self.source_file(b"1.0.0"))
            self.reject_upload()
        self.assertNoUpload()

    def test_permission_and_conflict_never_recover(self):
        self.source_file()
        for error in (PermissionError(), FileExistsError(), ClientError(403, "AccessDenied"),
                      ClientError(409, "ConditionalRequestConflict"), ClientError(412, "PreconditionFailed")):
            with self.subTest(error=error), self.fail_after_write(error) as write, self.reader() as read:
                self.reject_upload(type(error))
                read.assert_not_called()
                write.assert_called_once()
                self.assertNoReceipt()

    def assertInvalidReadback(self, change):
        self.source_file()
        streams = []

        def replace(response):
            change(response)
            streams.append(response["Body"])

        with self.alter_read(replace) as read:
            self.reject_upload()
        read.assert_called_once_with(Bucket=BUCKET, Key=APP)
        self.assertTrue(streams[0].closed)
        self.assertNoReceipt()

    def test_metadata_must_match_even_after_timeout(self):
        self.store.upload_failure = "after"
        for field in ("repository", "run", "attempt", "version", "revision", "sha256", "upload"):
            with self.subTest(missing=field):
                self.assertInvalidReadback(lambda r: r["Metadata"].pop(field))
            with self.subTest(changed=field):
                self.assertInvalidReadback(lambda r: r["Metadata"].update({field: "other"}))

    def test_readback_must_match_all_uploaded_bytes(self):
        def replace_body(response):
            response["Body"] = BytesIO(change(response["Body"].getvalue()))

        for stage in (None, "after"):
            self.store.upload_failure = stage
            for field in ("Metadata", "ContentLength"):
                with self.subTest(stage=stage, missing=field):
                    self.assertInvalidReadback(lambda r: r.pop(field))
            self.assertInvalidReadback(lambda r: r.update(ContentLength=0))
            for change in (lambda raw: b"", lambda raw: raw[:-1], lambda raw: raw + b"x",
                           lambda raw: b"x" + raw[1:]):
                with self.subTest(stage=stage, change=change):
                    self.assertInvalidReadback(replace_body)

    def test_read_failure_never_repeats_write(self):
        self.source_file()
        self.store.upload_failure = "after"
        for error, attempts in ((TimeoutError, 3), (PermissionError, 1)):
            with self.subTest(error=error), self.writer() as put:
                with self.reader(error) as read, self.assertRaises(error):
                    self.send()
                put.assert_called_once()
                self.assertEqual(read.call_count, attempts)
                self.assertNoReceipt()

    def upload_client(self, missing=FileNotFoundError):
        self.source_file()
        self.env["ARTIFACT_OP"] = "upload"
        return Mock(exceptions=SimpleNamespace(ClientError=ClientError, NoSuchKey=missing))

    def test_wrapped_upload_errors_only_recover_uncertain_writes(self):
        class Wrapped(Exception):
            pass

        client = self.upload_client()

        def disconnect(*args, **kwargs):
            self.store.upload_fileobj(*args, **kwargs)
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
                    self.assertReceipt(APP)
                    self.outputs.unlink()
                    client.get_object.assert_called_once_with(Bucket=BUCKET, Key=APP)
                else:
                    with self.assertRaises(Wrapped):
                        self.upload(store)
                    client.get_object.assert_not_called()
                client.upload_fileobj.assert_called_once()

    def test_retry_transient_get_without_repeating_generic_upload(self):
        client = self.upload_client()
        client.upload_fileobj.side_effect = self.store.upload_fileobj

        def read(**kw):
            if client.get_object.call_count == 1:
                raise ClientError(503, "SlowDown", "GetObject")
            return self.store.get_object(**kw)

        client.get_object.side_effect = read
        transfer.run(transfer.storage(lambda _: client))
        self.assertReceipt(APP)
        client.upload_fileobj.assert_called_once()
        self.assertEqual(client.get_object.call_count, 2)

    def test_upload_response_interrupted_after_write(self):
        class ResponseStreamingError(Exception):
            pass

        self.source_file()
        interrupted = ResponseStreamingError, IncompleteReadError
        for failure in (*interrupted, PermissionError, FileExistsError):
            fault = self.fail_after_write(failure) if failure in interrupted else self.writer(failure)
            with self.subTest(error=failure), fault as send, self.reader() as read:
                if failure in interrupted:
                    self.upload(self.store, uncertain=interrupted)
                    read.assert_called_once_with(Bucket=BUCKET, Key=APP)
                    self.assertReceipt(APP)
                    self.outputs.unlink()
                else:
                    with self.assertRaises(failure):
                        self.upload(self.store, uncertain=interrupted)
                    read.assert_not_called()
                    self.assertNoReceipt()
                send.assert_called_once()

        self.objects.clear()
        for failure in interrupted:
            with self.writer(failure) as send, self.reader() as read:
                for kind in ("interrupted", "uncertain"):
                    with self.assertRaises(failure):
                        self.upload(self.store, **{kind: interrupted})
                    self.assertEqual(read.call_count, 0 if kind == "interrupted" else 3)
                    self.assertNoReceipt()
                self.assertEqual(send.call_count, 2)

    def test_upload_uses_hashed_stream(self):
        self.source_file()
        path = self.folder / "artifact.zip"
        write = self.store.upload_fileobj

        def swap(*args, **kwargs):
            path.write_bytes(b"unapproved")
            write(*args, **kwargs)

        with self.writer(swap):
            self.send()
        self.assertReceipt(APP)
        with ZipFile(BytesIO(self.objects[APP][0])) as z:
            self.assertEqual(z.read("file"), b"original")

    def test_sdk_timeout_reopens_only_the_original_object(self):
        class ConnectTimeoutError(Exception):
            pass

        class NoSuchKey(Exception):
            pass

        client = self.upload_client(NoSuchKey)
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
        self.assertEqual(client.meta.events.register.call_count, 2)
        client.upload_fileobj.assert_called_once()
        requests = [call.kwargs for call in client.get_object.call_args_list]
        self.assertEqual(requests, [dict(Bucket=BUCKET, Key=APP)] * 3)
        self.assertEqual([call.args[0] for call in self.sleep.call_args_list], [1, 2])
        self.assertTrue(all(body.closed for body in streams))
        self.assertReceipt(APP)

    def partial_download(self, key, error=TimeoutError):
        return patch.multiple(self.store, partial_key=key, interrupt=error is TimeoutError)

    def test_publish_retry_reuses_upload(self):
        source = self.source_file(name="manifest.json")
        for name in (NAME, "duankou-v10.20.30-" + "0" * 40):
            with self.rejected_before_request():
                self.execute("upload", ARTIFACT_NAME=name)
        key = KEY.replace(NAME, NAME + "-logs")
        self.execute("upload", ARTIFACT_DAYS="30", ARTIFACT_LEVEL="6", ARTIFACT_NAME=NAME + "-logs")
        self.assertEqual(self.objects[key][1]["Tagging"], "retention=30")
        source.unlink()
        with self.partial_download(key):
            self.assertNoDownload(TimeoutError)
        self.assertFalse(list(self.folder.rglob("artifact.zip")))
        self.objects[KEY] = None  # Even a HEAD of the release must fail this test.
        self.assertNoDownload(FileNotFoundError, ARTIFACT_NAME=NAME)
        self.assertNoDownload(FileNotFoundError, ARTIFACT_NAME="", ARTIFACT_ID=KEY)
        with self.writer(AssertionError("unexpected upload")):
            self.execute("download", attempt="2", ARTIFACT_ID="", ARTIFACT_PATTERN="*", ARTIFACT_MERGE="true")
        self.assertOutput("manifest.json", b"original")
        self.assertEqual(list(self.objects), [key, KEY])
        self.assertEqual(self.store.listed, [self.prefix] * 4)

    def test_reject_other_run_or_future_attempt(self):
        self.objects.update(dict.fromkeys([OTHER_RUN, self.prefix + "3/app.zip"]))
        self.assertNoDownload(FileNotFoundError, attempt="2")

    def test_no_fallback_on_corruption(self):
        self.source_file(b"old")
        self.execute("upload")
        meta = dict(self.objects[APP][1]["Metadata"], attempt="2")
        self.objects[RETRY_APP] = (b"corrupt", dict(Metadata=meta))
        self.assertNoDownload(ValueError, "checksum", attempt="3")

    def test_exact_retry_and_retention(self):
        self.source_file(b"ok")
        (self.source / ".hidden").write_bytes(b"ignore")
        self.execute("upload")
        self.assertReceipt(APP)
        self.assertEqual(self.objects[APP][1]["Tagging"], "retention=7")
        self.execute("download", attempt="2", ARTIFACT_NAME="", ARTIFACT_ID=APP)
        self.assertOutput("file", b"ok")
        self.assertFalse((self.dest / ".hidden").exists())

    def test_scope_and_retry(self):
        objects = [LEGACY, PREFIX + "124/1/app.zip", self.prefix + "3/app.zip", APP, RETRY_APP]
        actual = transfer.select(objects, self.prefix, 2, "app", "", "")
        self.assertEqual(actual["app"], RETRY_APP)
        with self.assertRaises(FileNotFoundError):
            transfer.select(objects, self.prefix, 2, "", "", objects[0])

    def test_glob_and_merge(self):
        for arch in ("amd64", "arm64"):
            path = self.source_file(arch.encode(), arch)
            self.send(ARTIFACT_NAME="bin-" + arch, ARTIFACT_PATH=str(path))
        self.receive(**MERGE_BINS)
        self.assertEqual(sorted(f.name for f in self.dest.iterdir()), ["amd64", "arm64"])

    def test_missing_and_mismatch(self):
        self.reject_upload(FileNotFoundError)
        self.source_file(b"fixture", "test")
        self.send()
        meta = self.objects[APP][1]["Metadata"]
        for key in ("sha256", "revision", "repository", "run", "attempt", "version", "upload"):
            for missing in (True, False):
                with self.subTest(key=key, missing=missing), patch.dict(meta, {key: "bad"}):
                    if missing:
                        del meta[key]
                    with patch.object(self.store, "download_fileobj", side_effect=AssertionError):
                        self.assertNoDownload(ValueError, ARTIFACT_ID=APP, attempt="2")

    def test_reject_paths(self):
        for name in ("../x", "/x", "x/../y", "x\\y", "c:bad"):
            self.put_zip(name)
            self.assertNoDownload(ValueError, empty=True)
        self.put_zip("a!b", nul=True)
        self.assertNoDownload(ValueError, empty=True)

    def put_zip(self, *names, label="app", nul=False):
        stream = BytesIO()
        with ZipFile(stream, "w") as archive:
            for name in names:
                archive.writestr(name, "data" if nul else name)
        data = stream.getvalue()
        if nul:
            data = data.replace(b"a!b", b"a\0b")
        key = self.prefix + f"1/{label}.zip"
        metadata = dict(sha256=sha(data), revision=self.env["GITHUB_SHA"], version=transfer.scope.project_version(),
                        run="123", attempt="1", repository="1503368162", upload="c" * 32)
        self.objects[key] = (data, dict(Metadata=metadata))
        return key

    def test_empty_zip_aborts_batch(self):
        self.put_zip()
        self.put_zip("first", label="bin-a")
        self.put_zip(label="bin-b")
        for options in ({}, MERGE_BINS):
            with self.subTest(options=options), patch("builtins.print") as log:
                self.assertNoDownload(ValueError, "Empty", empty=True, **options)
                log.assert_not_called()

    def test_existing_file_as_parent(self):
        self.dest.mkdir()
        path = self.dest / "a"
        path.write_text("keep")
        self.put_zip("first", "a/b")
        with patch("transfer.commit_download", side_effect=AssertionError):
            self.reject_download(NotADirectoryError)
        self.assertEqual(path.read_text(), "keep")
        self.assertPaths(path)

    def test_existing_file_as_destination_stops_before_listing(self):
        self.dest.write_bytes(b"keep")
        for target in (self.dest, self.dest / "child"):
            with self.subTest(target=target), self.assertRaises(NotADirectoryError):
                self.execute("download", ARTIFACT_PATH=str(target))
        self.assertFalse(self.store.listed)
        self.assertEqual(self.dest.read_bytes(), b"keep")

    def test_conflicting_archive_paths_leave_no_output(self):
        for names in (("a", "a/b"), ("a/b", "a")):
            with self.subTest(names=names):
                self.new_dest("parent-first" if names[0] == "a" else "child-first")
                self.put_zip("first", *names)
                with patch("transfer.commit_download", side_effect=AssertionError):
                    self.assertNoDownload((ValueError, FileExistsError), empty=True)
                    self.put_zip(names[0], label="bin-a")
                    self.put_zip(names[1], label="bin-b")
                    with patch.dict(self.env, MERGE_BINS):
                        self.assertNoDownload(ValueError, empty=True)
                self.put_zip("first", "a")
                self.retry_files("first", "a")

    def fail_second_link(self, replace_first=False, linked=False, mode="link interrupted"):
        self.put_zip(*NESTED)
        link, mkdir, move = os.link, os.mkdir, transfer.scope.rename_exclusive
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

        def interrupted(*args, **kwargs):
            nonlocal full
            if not first.exists():
                link(*args, **kwargs)
                full = mode == "full"
                return
            if linked:
                link(*args, **kwargs)
            if replace_first:
                self.source_file(b"other", "replacement").replace(first)
            raise OSError("link interrupted")

        with patch("os.link", interrupted), patch("os.mkdir", create), \
                patch("transfer.scope.rename_exclusive", publish), self.expect_error(OSError, mode):
            self.receive()
        return first

    def test_parent_swapped_at_link_cannot_redirect_output(self):
        link = os.link

        def swap(*args, **kwargs):
            parent.rename(moved)
            parent.symlink_to(self.source, target_is_directory=True)
            link(*args, **kwargs)
            self.assertFalse((self.source / "file").exists())

        for name in ("file", "sub/file"):
            self.new_dest("root" if name == "file" else "nested")
            self.put_zip(name)
            parent = (self.dest / name).parent
            moved = parent.with_suffix(".moved")
            with self.subTest(name=name), patch("os.link", swap):
                self.reject_download()
            self.assertEqual(list(moved.iterdir()), [])

    def test_failed_link_rolls_back_files_and_directories(self):
        for mode in ("link interrupted", "full", "lost"):
            self.new_dest(mode)
            keep = self.dest / "keep"
            keep.write_bytes(b"original")
            self.fail_second_link(mode=mode)
            self.assertPaths(keep)
            self.assertEqual(keep.read_bytes(), b"original")
            self.retry_files(*NESTED)
            self.assertEqual(keep.read_bytes(), b"original")

    def test_link_receipt_lost_and_rollback_is_private(self):
        unlink = os.unlink
        parents = []

        def remove(name, *, dir_fd=None):
            if dir_fd is None:
                return unlink(name)
            record = os.fstat(dir_fd)
            self.assertFalse(record.st_mode & 0o077)
            self.assertFalse(any(os.path.samestat(record, info) for info in parents))
            unlink(name, dir_fd=dir_fd)

        self.dest.mkdir()
        for name in NESTED:
            folder = (self.dest / name).parent
            folder.mkdir(parents=True)
            parents.append(folder.stat())
        with patch("os.unlink", remove):
            self.fail_second_link(linked=True)
        self.assertFalse(any((self.dest / name).exists() for name in NESTED))
        self.retry_files(*NESTED)

    def test_rollback_preserves_concurrent_replacement(self):
        first = self.fail_second_link(replace_first=True)
        self.assertEqual(first.read_bytes(), b"other")
        self.assertEqual(list(first.parent.iterdir()), [first])
        self.assertEqual(list(first.parent.parent.iterdir()), [first.parent])

    def reject_download(self, error=ValueError):
        with self.assertRaises(error):
            self.receive()

    def keep_edit(self, path, data):
        self.reject_download(FileExistsError)
        self.assertEqual(path.read_bytes(), data)
        path.rename(self.folder / (self.dest.name + ".saved"))

    def test_cleanup_failure_rolls_back_batch(self):
        self.put_zip("one", "two")
        move, remove = transfer.scope.rename_exclusive, os.rmdir
        for case in ("link", "directory", "replace", "edit", "extra", "final-lost", "final-edit", "final-replace",
                     "rollback-edit"):
            self.new_dest(case)
            final, _, mode = case.rpartition("-")
            first, second = self.dest / "one", self.dest / "two"
            triggered = False

            def change():
                if mode == "edit":
                    first.write_bytes(b"bad")
                elif mode == "replace":
                    self.source_file(b"keep").replace(first)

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
                    self.reject_download(error)
                    log.assert_not_called()
                self.assertTrue(triggered)
                self.assertFalse(second.exists())
                if mode == "replace":
                    self.assertPaths(first)
                    self.keep_edit(first, b"keep")
                if mode == "extra":
                    self.assertFalse(first.exists())
                    kept, = self.dest.glob("*/concurrent")
                    self.assertEqual(kept.read_bytes(), b"keep")
                else:
                    if mode == "edit":
                        self.keep_edit(first, b"bad")
                    self.assertPaths()
                self.retry_files("one", "two")

    def test_replacement_after_rollback_stat_survives(self):
        original = os.stat

        def replace(name, *args, **kwargs):
            info = original(name, *args, **kwargs)
            if name == victim and "dir_fd" in kwargs:
                os.replace(self.source_file(b"other"), name, dst_dir_fd=kwargs["dir_fd"])
            return info

        for victim in ("first", "0"):  # Output and temporary file.
            self.new_dest(victim)
            with self.subTest(victim=victim), patch("os.stat", replace):
                first = self.fail_second_link()
                paths = [first] if victim == "first" else self.dest.rglob(victim)
                self.assertEqual([path.read_bytes() for path in paths], [b"other"])

    def test_check_files_around_each_link(self):
        self.put_zip("one", "two")
        link, commit = os.link, transfer.commit_download
        for count, when in enumerate(("before", "after", "second")):
            self.new_dest(when)

            def start(*args):
                if when == "before":
                    next(self.dest.glob("*/0")).write_bytes(b"bad")
                commit(*args)

            def change(src, dst, **kw):
                if when == "second" and dst == "two":
                    os.replace(self.source_file(b"keep"), "0", dst_dir_fd=kw["src_dir_fd"])
                link(src, dst, **kw)
                if when == "after":
                    (self.dest / dst).write_bytes(b"bad")

            with self.subTest(when=when), patch("transfer.commit_download", start), \
                    patch("os.link", side_effect=change) as calls:
                self.reject_download()
                self.assertEqual(calls.call_count, count)
                if when == "after":
                    self.keep_edit(self.dest / "one", b"bad")
                self.assertFalse((self.dest / "one").exists() or (self.dest / "two").exists())
                if when == "second":
                    kept, = self.dest.glob("*/0")
                    self.assertEqual(kept.read_bytes(), b"keep")
            self.retry_files("one", "two")

    def test_staging_replaced_inside_link(self):
        link = os.link
        self.put_zip("one", "two")
        for symlink, replace, lost in product((False, True), repeat=3):
            self.new_dest(f"out-{symlink}-{replace}-{lost}")
            original = self.source_file(b"keep")

            def swap(pending, name, **options):
                if name == "two":
                    replacement = self.source / "swap"
                    if symlink:
                        replacement.symlink_to(original)
                    else:
                        replacement.write_text("wrong")
                    os.replace(replacement, pending, dst_dir_fd=options["src_dir_fd"])
                link(pending, name, **options)
                if name == "two" and replace:
                    os.replace(self.source_file(b"other", "concurrent"), name, dst_dir_fd=options["dst_dir_fd"])
                if name == "two" and lost:
                    raise TimeoutError("link receipt")

            with self.subTest(symlink=symlink, replace=replace, lost=lost):
                with patch("os.link", swap):
                    self.reject_download(TimeoutError if lost else ValueError)
                self.assertFalse((self.dest / "one").exists())
                self.assertEqual(original.read_bytes(), b"keep")
                output = self.dest / "two"
                if replace:
                    self.assertEqual(output.read_bytes(), b"other")
                else:
                    self.assertFalse(os.path.lexists(output))
                    self.retry_files("one", "two")

    def test_directory_replaced_before_open_survives_rollback(self):
        self.put_zip("first", "sub/item")
        publish = transfer.scope.rename_exclusive

        def swap(src, old, dst, name):
            publish(src, old, dst, name)
            if name == "sub":
                os.rename(name, self.folder / "moved", src_dir_fd=dst)
                os.mkdir(name, dir_fd=dst)

        with patch("transfer.scope.rename_exclusive", swap):
            self.reject_download()
        self.assertPaths(self.dest / "sub")
        self.assertFalse(list((self.dest / "sub").iterdir()))

    def test_many_folders_with_low_descriptor_limit(self):
        import resource

        deep = "d/" * 64
        self.dest /= deep
        (self.source / deep).mkdir(parents=True)
        self.source_file(name=deep + "item")
        names = [f"folder{i}/item" for i in range(100)] + ["nested/" * 60 + "last"]
        self.put_zip(*names)
        link = os.link

        def interrupt(source, name, **options):
            if name == "last":
                raise OSError("last link")
            link(source, name, **options)

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (min(48, soft) if soft >= 0 else 48, hard))
            with patch("os.link", interrupt), self.expect_error(OSError, "last link"):
                self.receive()
            self.assertPaths()
            self.retry_files(*names)
            self.send(ARTIFACT_PATH=str(self.source / deep), ARTIFACT_NAME="deep")
            self.assertReceipt(self.prefix + "1/deep.zip")
        finally:
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))

    def test_batch_rechecks_earlier_outputs(self):
        self.put_zip(*NESTED)
        link = os.link
        for replace in (True, False):
            self.new_dest(str(replace))
            first, second = (self.dest / name for name in NESTED)

            def interfere(pending, name, **options):
                link(pending, name, **options)
                if name == second.name:
                    if replace:
                        self.source_file(b"other").replace(first)
                    else:
                        first.write_bytes(b"x" * len(NESTED[0]))

            with self.subTest(replace=replace):
                with patch("os.link", interfere):
                    self.reject_download()
                self.assertFalse(second.exists())
                if replace:
                    self.assertEqual(first.read_bytes(), b"other")
                else:
                    self.keep_edit(first, b"x" * len(NESTED[0]))
                    self.assertEqual(set(self.dest.rglob("*")), {first.parent, first.parent.parent})
                    self.retry_files(*NESTED)

    def test_merge_second_failure_allows_clean_retry(self):
        self.put_zip("first", label="bin-a")
        second = self.put_zip("second", label="bin-b")
        self.env.update(MERGE_BINS)
        for error, message in ((TimeoutError, "interrupted"), (ValueError, "checksum")):
            with self.subTest(message=message):
                self.new_dest(message)
                with self.partial_download(second, error):
                    self.assertNoDownload(error, message, empty=True)
                self.retry_files("first", "second")

    def test_extract_never_overwrites_files_or_hard_links(self):
        self.source_file(b"new")
        self.send()
        original = self.folder / "original"
        original.write_bytes(b"keep")
        for linked in (False, True):
            with self.subTest(linked=linked):
                self.new_dest("hardlink" if linked else "existing")
                target = self.dest / "file"
                if linked:
                    os.link(original, target)
                else:
                    target.write_bytes(b"keep")
                self.reject_download(FileExistsError)
                self.assertEqual(target.read_bytes(), b"keep")
                self.assertEqual(original.read_bytes(), b"keep")
                self.assertEqual(target.samefile(original), linked)

    def test_extract_discards_partial_file_before_retry(self):
        self.source_file(b"first", "a")
        first = self.env["APPROVED_INPUTS"]
        self.source_file(b"complete")
        self.send(APPROVED_INPUTS=first + "\n" + self.env["APPROVED_INPUTS"])

        def interrupt(src, dst):
            if src.name == "file":
                dst.write(src.read(1))
                raise OSError("write interrupted")
            dst.write(src.read())

        with patch("shutil.copyfileobj", interrupt):
            self.assertNoDownload(OSError, "interrupted", empty=True)
        self.receive()
        self.assertOutput("a", b"first")
        self.assertOutput("file", b"complete")

    def test_glob_roots_and_metadata(self):
        for name in ("a.txt", "b.txt", "ignore.log"):
            self.source_file(b"ok", name)
        inputs = "\n".join(f"{sha(b'ok')}  build/{name}.txt" for name in "ab")
        self.send(ARTIFACT_PATH=str(self.source / "*.txt"), APPROVED_INPUTS=inputs)
        del self.objects[APP][1]["Metadata"]
        with self.expect_error(ValueError, "metadata"):
            self.receive()
        with ZipFile(BytesIO(self.objects[APP][0])) as z:
            self.assertEqual(sorted(z.namelist()), ["a.txt", "b.txt"])

    def test_unreadable_directory_prevents_partial_upload(self):
        self.source_file()
        sub = self.source / "sub"
        sub.mkdir()
        iterdir = Path.iterdir

        def scan(path):
            if path == sub:
                raise PermissionError
            return iterdir(path)

        with patch.object(Path, "iterdir", scan):
            for path in (self.source, sub / "*"):
                self.reject_upload(PermissionError, ARTIFACT_PATH=str(path), ARTIFACT_MISSING="ignore")
        self.assertNoUpload()

    def test_regular_files_only(self):
        for name in ("dir/", "non:portable", "dir/../file"):
            with self.assertRaises(ValueError):
                transfer.member_parts(name)
        if os.name != "nt":
            self.source_file()
            link = self.folder / "link"
            link.symlink_to(self.source, target_is_directory=True)
            for path in (link, link / "*", link / "file", link / "sub" / "*", link / ".." / "build"):
                with self.subTest(path=path):
                    self.reject_upload(ARTIFACT_PATH=str(path))
            self.dest = link / "out"
            self.assertNoDownload(ValueError)
            (self.source / "link").symlink_to(link, target_is_directory=True)
            self.reject_upload(ARTIFACT_PATH=str(self.source))
            self.assertFalse(self.objects)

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
            path = self.source_file(b"test", name)
            self.reject_upload()
            self.assertFalse(self.objects)
            path.unlink()

    def test_retention_tags_and_corrupt_object(self):
        self.source_file(b"ok", "binary")
        for days in (1, 3, 7, 14, 30, 90):
            label = f"app-{days}"
            self.send(ARTIFACT_NAME=label, ARTIFACT_DAYS=str(days))
            key = self.prefix + f"1/{label}.zip"
            self.assertEqual(self.objects[key][1]["Tagging"], f"retention={days}")
        self.objects[key] = (b"corrupted", self.objects[key][1])
        self.assertNoDownload(ValueError, "checksum")
