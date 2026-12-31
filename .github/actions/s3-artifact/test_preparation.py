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
        self.eq((self.env["ARTIFACT_ID"], self.env["EXPECTED_SHA256"]), (KEY, sha(self.archive.read_bytes())))
        del self.env["ARTIFACT_PATH"]

    def timeout(self, method, op):
        with self.watch(method, TimeoutError) as calls:
            self.reject(op, error=TimeoutError)
            self.calls(calls, 3)

    def stage(self):
        self.op("stage", GITHUB_OUTPUT=str(self.archive.parent))
        self.silent()
        self.env["WRITE_STATE"] = "success"
        self.wrote(0)

    def test_new_runner(self):
        self.s3.put_error = ClientError(503, "SlowDown")
        self.stage()
        self.archive.unlink()
        del self.env["RUNNER_TEMP"]
        self.timeout("get_object", "recover")
        self.silent()
        for attempt in ("2", "3"):
            self.op("recover", GITHUB_RUN_ATTEMPT=attempt)
            self.consume(self.env["EXPECTED_SHA256"])
        self.wrote(2)

    def test_preflight_retry(self):
        self.timeout("paginate", "stage")
        self.conflict("stage")
        self.false(self.s3.puts or self.s3.reads)
        self.stage()
        self.op("recover")
        self.wrote()

    def test_missing_proof(self):
        cases = dict(EXPECTED_SHA256=["", "1" * 63], ARTIFACT_ID=["", OTHER_RUN, OTHER_ATTEMPT],
                GITHUB_SHA=[OTHER_SHA], RELEASE_TAG=["v2.0.0"])
        write = dict(GITHUB_RUN_ATTEMPT=["2"], ARTIFACT_DAYS=["7"])
        read = dict(WRITE_STATE=["", "failure", "skipped", "accepted", "uncertain"])
        for op, extra in (("stage", write), ("upload", write), ("recover", read)):
            for field, value in variants(cases | extra):
                with self.case((op, field)):
                    self.reject(op, error=(RuntimeError, ValueError), **{"WRITE_STATE": "success", field: value})
        self.no_write()

    def test_context(self):
        fields = "GITHUB_JOB GITHUB_WORKFLOW_REF GITHUB_WORKFLOW_SHA".split()
        for field, op in product(fields, ("check", "prepare", "stage", "upload")):
            self.reject(op, "串行", **{field: "other"})
        self.no_write()

    def test_pinned_zip(self):
        self.reject("prepare", error=FileExistsError, ARTIFACT_PATH=str(self.src))
        self.reject("stage", "摘要", EXPECTED_SHA256="0" * 64)
        self.archive.write_bytes(b"changed")
        self.reject("stage", "摘要")
        self.no_write()

    def test_definite_failure(self):
        self.env["ARTIFACT_PATH"] = str(self.src)
        for code, name in [(403, "AccessDenied"), (409, "ConditionalRequestConflict"),
                (412, "PreconditionFailed"), (503, "Unknown")]:
            self.prepare()
            with self.watch("put_object", ClientError(code, name)):
                if code in (409, 412):
                    self.reject("stage", "缺失")
                else:
                    self.reject("stage", error=ClientError)
            self.silent()
            self.reject("recover", "状态")
        self.false(self.s3.reads)

    def test_contended(self):
        self.s3.put_error = ClientError(412, "PreconditionFailed")
        self.op("stage")
        self.wrote(1)
        self.silent()
        self.op("recover", WRITE_STATE="success")
        self.consume(self.s3.digest)
        self.wrote(2)

    def test_wrong_bytes(self):
        self.s3.put_error = ClientError(409, "ConditionalRequestConflict")

        def corrupt(r):
            r["Body"].getbuffer()[0] = 0

        with self.alter(corrupt):
            self.reject("stage", "摘要")
        self.wrote(1)
        self.silent()

    def test_read_conflict(self):
        self.stage()
        self.conflict("recover")
        self.reject("recover", "元数据", EXPECTED_SHA256="0" * 64)
        self.objects.clear()
        self.reject("recover", "缺失")
        self.reject("stage", error=FileExistsError)
        self.silent()
        self.wrote()

    def test_late_put(self):
        self.s3.put_error = TimeoutError()
        self.stage()
        data = self.objects.pop(KEY)
        self.reject("recover", "缺失")
        for run in ("123", "456"):
            self.reject("check", error=FileNotFoundError, GITHUB_RUN_ID=run)
        self.reject("stage", error=FileExistsError)
        self.silent()
        self.objects[KEY] = data
        self.op("recover", GITHUB_RUN_ATTEMPT="2")
        self.consume(self.s3.digest)
        self.wrote(1)

    def test_history(self):
        proof = self.permit("ready")
        proof.write_text(OTHER_RUN)
        self.reject("check", "历史")
        proof.unlink()
        self.reject("check", error=FileNotFoundError)
        self.no_write()

    def test_read_errors(self):
        self.stage()
        for op, (method, api) in product(("recover", "download"), self.read_apis.items()):
            limit = 4 if op == "recover" and method == "paginate" else 3
            for n, code, error in ((1, 503, None), (limit, 503, ConnectionError), (1, 403, ClientError)):
                dest = self.root / f"{op}-{method}-{n}-{code}"
                name = "SlowDown" if code == 503 else "AccessDenied"
                fault = self.watch(method, chain(repeat(ClientError(code, name, api), n), repeat(DEFAULT)))
                with self.case((op, method, code, n)), fault as calls:
                    if error:
                        self.reject(op, error=error, ARTIFACT_PATH=str(dest))
                        self.calls(calls, n)
                        self.false(dest.exists() or self.out.exists())
                    else:
                        self.op(op, ARTIFACT_PATH=str(dest))
                        self.calls(calls, 2 if api == "GetObject" else 3)
                        self.eq(dest.exists(), op == "download")
                        self.eq(self.out.exists(), op == "recover")
                        self.out.unlink(missing_ok=True)
                    self.wrote()
