"""Offline, independent build and recovery steps."""
from itertools import chain, product, repeat
from pathlib import Path
from unittest.mock import DEFAULT, patch

from test_recovery import ClientError, KEY, OTHER_RUN, OTHER_ATTEMPT, OTHER_SHA, ReleaseTest, sha


class Preparation(ReleaseTest):
    single_job = False

    def setUp(self):
        super().setUp()
        self.prepare()
        self.archive, = Path(self.env["RUNNER_TEMP"]).glob("*.zip")
        self.assertEqual((self.env["ARTIFACT_ID"], self.env["EXPECTED_SHA256"]), (KEY, sha(self.archive.read_bytes())))
        del self.env["ARTIFACT_PATH"]

    def assertTimeout(self, method, op):
        with self.intercept(method, TimeoutError) as calls:
            self.rejected(op, error=TimeoutError)
            self.assertEqual(calls.call_count, 3)

    def stage(self):
        self.execute("stage", GITHUB_OUTPUT=str(self.archive.parent))
        self.assertNoReceipt()
        self.env["WRITE_STATE"] = "success"
        self.assertOnePut(reads=0)

    def test_exhausted_readback_and_lost_output_retry_without_build_runner(self):
        self.store.put_error = ClientError(503, "SlowDown")
        self.stage()
        self.archive.unlink()
        del self.env["RUNNER_TEMP"]
        self.assertTimeout("get_object", "recover")
        self.assertNoReceipt()
        for attempt in ("2", "3"):
            self.execute("recover", GITHUB_RUN_ATTEMPT=attempt)
            self.consume_receipt(self.env["EXPECTED_SHA256"])
        self.assertOnePut(reads=2)

    def assertConflict(self, op):
        with patch.dict(self.store.objects, {OTHER_RUN: None}):
            self.rejected(op, "冲突")

    def test_preflight_retry_does_not_consume_write(self):
        self.assertTimeout("paginate", "stage")
        self.assertConflict("stage")
        self.assertFalse(self.store.puts or self.store.reads)
        self.stage()
        self.execute("recover")
        self.assertOnePut()

    def assertNoWrite(self):
        self.assertFalse(self.store.listed or self.store.puts or self.outputs.exists())

    def test_proof_required_before_storage(self):
        cases = dict(EXPECTED_SHA256=["", "1" * 63], ARTIFACT_ID=["", OTHER_RUN, OTHER_ATTEMPT],
                     GITHUB_SHA=[OTHER_SHA], RELEASE_TAG=["v2.0.0"])
        write = dict(GITHUB_RUN_ATTEMPT=["2"], ARTIFACT_DAYS=["7"])
        read = dict(WRITE_STATE=["", "failure", "skipped", "accepted", "uncertain"])
        for op, extra in (("stage", write), ("upload", write), ("recover", read)):
            for field, values in (cases | extra).items():
                for value in values:
                    with self.subTest(op=op, field=field):
                        self.rejected(op, error=(RuntimeError, ValueError), **{"WRITE_STATE": "success", field: value})
        self.assertNoWrite()

    def test_prepared_zip_is_exclusive_and_immutable(self):
        self.rejected("prepare", error=FileExistsError, ARTIFACT_PATH=str(self.source))
        self.rejected("stage", "摘要", EXPECTED_SHA256="0" * 64)
        self.archive.write_bytes(b"changed")
        self.rejected("stage", "摘要")
        self.assertNoWrite()

    def test_definite_failure_has_no_recovery_state(self):
        self.env["ARTIFACT_PATH"] = str(self.source)
        for code, name in [(403, "AccessDenied"), (412, "PreconditionFailed"), (503, "Unknown")]:
            self.prepare()
            with self.intercept("put_object", ClientError(code, name)):
                self.rejected("stage", error=ClientError)
            self.assertNoReceipt()
            self.rejected("recover", "状态")
        self.assertFalse(self.store.reads)

    def test_read_only_conflict_and_missing_object_cannot_reissue_write(self):
        self.stage()
        self.assertConflict("recover")
        self.rejected("recover", "元数据", EXPECTED_SHA256="0" * 64)
        self.store.objects.clear()
        self.rejected("recover", "缺失")
        self.rejected("stage", error=FileExistsError)
        self.assertNoReceipt()
        self.assertOnePut()

    def test_recovery_and_download_classify_read_errors(self):
        self.stage()
        for op, (method, api) in product(("recover", "download"), self.read_apis.items()):
            limit = 4 if op == "recover" and method == "paginate" else 3
            for failures, code, expected in ((1, 503, None), (limit, 503, ConnectionError), (1, 403, ClientError)):
                dest = self.folder / f"{op}-{method}-{failures}-{code}"
                name = "SlowDown" if code == 503 else "AccessDenied"
                errors = (ClientError(code, name, api) for _ in range(failures))
                fault = self.intercept(method, chain(errors, repeat(DEFAULT)))
                with self.subTest(op=op, method=method, code=code, failures=failures), fault as calls:
                    if expected:
                        self.rejected(op, error=expected, ARTIFACT_PATH=str(dest))
                        self.assertEqual(calls.call_count, failures)
                        self.assertFalse(dest.exists() or self.outputs.exists())
                    else:
                        self.execute(op, ARTIFACT_PATH=str(dest))
                        self.assertEqual(calls.call_count, 2 if api == "GetObject" else 3)
                        self.assertEqual(dest.exists(), op == "download")
                        self.assertEqual(self.outputs.exists(), op == "recover")
                        self.outputs.unlink(missing_ok=True)
                    self.assertOnePut()
