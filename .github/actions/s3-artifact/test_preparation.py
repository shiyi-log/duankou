"""Offline, independent build and recovery steps."""
from itertools import chain, product, repeat
from pathlib import Path
from unittest.mock import DEFAULT

from test_recovery import ClientError, KEY, OTHER_RUN, OTHER_ATTEMPT, OTHER_SHA, ReleaseTest, sha, variants


class Preparation(ReleaseTest):
    single_job = False

    def setUp(self):
        super().setUp()
        self.prepare()
        self.archive, = Path(self.env["RUNNER_TEMP"]).glob("*.zip")
        self.equal((self.env["ARTIFACT_ID"], self.env["EXPECTED_SHA256"]), (KEY, sha(self.archive.read_bytes())))
        del self.env["ARTIFACT_PATH"]

    def timeout(self, method, op):
        with self.watch(method, TimeoutError) as calls:
            self.reject(op, error=TimeoutError)
            self.equal(calls.call_count, 3)

    def stage(self):
        self.run_op("stage", GITHUB_OUTPUT=str(self.archive.parent))
        self.no_output()
        self.env["WRITE_STATE"] = "success"
        self.one_put(reads=0)

    def test_exhausted_readback_and_lost_output_retry_without_build_runner(self):
        self.store.put_error = ClientError(503, "SlowDown")
        self.stage()
        self.archive.unlink()
        del self.env["RUNNER_TEMP"]
        self.timeout("get_object", "recover")
        self.no_output()
        for attempt in ("2", "3"):
            self.run_op("recover", GITHUB_RUN_ATTEMPT=attempt)
            self.consume_receipt(self.env["EXPECTED_SHA256"])
        self.one_put(reads=2)

    def test_preflight_retry_does_not_consume_write(self):
        self.timeout("paginate", "stage")
        self.conflict("stage")
        self.false(self.store.puts or self.store.reads)
        self.stage()
        self.run_op("recover")
        self.one_put()

    def no_write(self):
        self.false(self.store.listed or self.store.puts or self.outputs.exists())

    def test_proof_required_before_storage(self):
        cases = dict(EXPECTED_SHA256=["", "1" * 63], ARTIFACT_ID=["", OTHER_RUN, OTHER_ATTEMPT],
                     GITHUB_SHA=[OTHER_SHA], RELEASE_TAG=["v2.0.0"])
        write = dict(GITHUB_RUN_ATTEMPT=["2"], ARTIFACT_DAYS=["7"])
        read = dict(WRITE_STATE=["", "failure", "skipped", "accepted", "uncertain"])
        for op, extra in (("stage", write), ("upload", write), ("recover", read)):
            for field, value in variants(cases | extra):
                with self.subTest(op=op, field=field):
                    self.reject(op, error=(RuntimeError, ValueError), **{"WRITE_STATE": "success", field: value})
        self.no_write()

    def test_prepared_zip_is_exclusive_and_immutable(self):
        self.reject("prepare", error=FileExistsError, ARTIFACT_PATH=str(self.source))
        self.reject("stage", "摘要", EXPECTED_SHA256="0" * 64)
        self.archive.write_bytes(b"changed")
        self.reject("stage", "摘要")
        self.no_write()

    def test_definite_failure_has_no_recovery_state(self):
        self.env["ARTIFACT_PATH"] = str(self.source)
        for code, name in [(403, "AccessDenied"), (412, "PreconditionFailed"), (503, "Unknown")]:
            self.prepare()
            with self.watch("put_object", ClientError(code, name)):
                self.reject("stage", error=ClientError)
            self.no_output()
            self.reject("recover", "状态")
        self.false(self.store.reads)

    def test_read_only_conflict_and_missing_object_cannot_reissue_write(self):
        self.stage()
        self.conflict("recover")
        self.reject("recover", "元数据", EXPECTED_SHA256="0" * 64)
        self.store.objects.clear()
        self.reject("recover", "缺失")
        self.reject("stage", error=FileExistsError)
        self.no_output()
        self.one_put()

    def test_recovery_and_download_classify_read_errors(self):
        self.stage()
        for op, (method, api) in product(("recover", "download"), self.read_apis.items()):
            limit = 4 if op == "recover" and method == "paginate" else 3
            for failures, code, expected in ((1, 503, None), (limit, 503, ConnectionError), (1, 403, ClientError)):
                dest = self.folder / f"{op}-{method}-{failures}-{code}"
                name = "SlowDown" if code == 503 else "AccessDenied"
                errors = (ClientError(code, name, api) for _ in range(failures))
                fault = self.watch(method, chain(errors, repeat(DEFAULT)))
                with self.subTest(op=op, method=method, code=code, failures=failures), fault as calls:
                    if expected:
                        self.reject(op, error=expected, ARTIFACT_PATH=str(dest))
                        self.equal(calls.call_count, failures)
                        self.false(dest.exists() or self.outputs.exists())
                    else:
                        self.run_op(op, ARTIFACT_PATH=str(dest))
                        self.equal(calls.call_count, 2 if api == "GetObject" else 3)
                        self.equal(dest.exists(), op == "download")
                        self.equal(self.outputs.exists(), op == "recover")
                        self.outputs.unlink(missing_ok=True)
                    self.one_put()
