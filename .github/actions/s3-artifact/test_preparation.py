"""Offline, independent build and recovery steps."""
from pathlib import Path
import unittest
from unittest.mock import patch

import test_recovery as fixture
from test_recovery import ClientError, KEY, OTHER_RUN, OTHER_ATTEMPT, OTHER_SHA, sha
import transfer


class Preparation(unittest.TestCase):
    def setUp(self):
        case = fixture.Recovery()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.prepare()
        self.case, self.env, self.store = case, case.env, case.store
        self.archive, = Path(self.env["RUNNER_TEMP"]).glob("*.zip")
        self.assertEqual((self.env["ARTIFACT_ID"], self.env["EXPECTED_SHA256"]), (KEY, sha(self.archive.read_bytes())))
        del self.env["ARTIFACT_PATH"]

    def step(self, op, **values):
        with patch.dict(self.env, ARTIFACT_OP="release-" + op, **values):
            if op == "prepare":
                return transfer.main()
            store = transfer.storage(lambda _: self.store)
            if op in ("recover", "download"):
                self.assertFalse(hasattr(store, "put_object"))
            transfer.run(store)

    def stage(self):
        self.step("stage", GITHUB_OUTPUT=str(self.archive.parent))
        self.assertFalse(self.case.outputs.exists())
        self.env["WRITE_STATE"] = "success"
        self.assertEqual(self.store.reads, [])
        self.case.assertOnePut()

    def test_exhausted_readback_and_lost_output_retry_without_build_runner(self):
        self.store.put_error = ClientError(503, "SlowDown")
        self.stage()
        self.archive.unlink()
        del self.env["RUNNER_TEMP"]
        with patch.object(self.store, "get_object", side_effect=TimeoutError) as get:
            with self.assertRaises(TimeoutError):
                self.step("recover")
            self.assertEqual(get.call_count, 3)
        self.assertFalse(self.case.outputs.exists())
        for attempt in ("2", "3"):
            self.step("recover", GITHUB_RUN_ATTEMPT=attempt)
            self.assertEqual(self.case.outputs.read_text(), f"artifact-id={KEY}\nartifact-sha256={self.env['EXPECTED_SHA256']}\n")
            self.case.outputs.unlink()
        self.assertEqual(self.store.reads, [KEY, KEY])
        self.case.assertOnePut()

    def test_preflight_retry_does_not_consume_write(self):
        with patch.object(self.store, "paginate", side_effect=TimeoutError) as pages:
            with self.assertRaises(TimeoutError):
                self.step("stage")
            self.assertEqual(pages.call_count, 3)
        with patch.dict(self.store.objects, {OTHER_RUN: None}), self.assertRaisesRegex(RuntimeError, "冲突"):
            self.step("stage")
        self.assertFalse(self.store.puts or self.store.reads)
        self.stage()
        self.step("recover")
        self.case.assertOnePut()

    def test_proof_required_before_storage(self):
        for op in ("stage", "upload", "recover"):
            bad = dict(EXPECTED_SHA256=["", "1" * 63], ARTIFACT_ID=["", OTHER_RUN, OTHER_ATTEMPT],
                       GITHUB_SHA=[OTHER_SHA], RELEASE_TAG=["v2.0.0"])
            if op == "recover":
                bad.update(WRITE_STATE=["", "failure", "skipped", "accepted", "uncertain"])
            else:
                bad.update(GITHUB_RUN_ATTEMPT=["2"], ARTIFACT_DAYS=["7"])
            for field, values in bad.items():
                for value in values:
                    with self.subTest(op=op, field=field), self.assertRaises((RuntimeError, ValueError)):
                        self.step(op, **{"WRITE_STATE": "success", field: value})
        self.assertFalse(self.store.listed or self.store.puts or self.case.outputs.exists())

    def test_prepared_zip_is_exclusive_and_immutable(self):
        with self.assertRaises(FileExistsError):
            self.step("prepare", ARTIFACT_PATH=str(self.case.source))
        with self.assertRaisesRegex(RuntimeError, "摘要"):
            self.step("stage", EXPECTED_SHA256="0" * 64)
        self.archive.write_bytes(b"changed")
        with self.assertRaisesRegex(RuntimeError, "摘要"):
            self.step("stage")
        self.assertFalse(self.store.listed or self.store.puts or self.case.outputs.exists())

    def test_definite_failure_has_no_recovery_state(self):
        self.env["ARTIFACT_PATH"] = str(self.case.source)
        for code, name in [(403, "AccessDenied"), (412, "PreconditionFailed"), (503, "Unknown")]:
            self.case.prepare()
            with patch.object(self.store, "put_object", side_effect=ClientError(code, name)):
                with self.assertRaises(ClientError):
                    self.step("stage")
            self.assertFalse(self.case.outputs.exists())
            with self.assertRaisesRegex(RuntimeError, "状态"):
                self.step("recover")
        self.assertFalse(self.store.reads)

    def test_read_only_conflict_and_missing_object_cannot_reissue_write(self):
        self.stage()
        with patch.dict(self.store.objects, {OTHER_RUN: None}):
            with self.assertRaisesRegex(RuntimeError, "冲突"):
                self.step("recover")
        with self.assertRaisesRegex(RuntimeError, "元数据"):
            self.step("recover", EXPECTED_SHA256="0" * 64)
        self.store.objects.clear()
        with self.assertRaisesRegex(RuntimeError, "缺失"):
            self.step("recover")
        with self.assertRaises(FileExistsError):
            self.step("stage")
        self.assertFalse(self.case.outputs.exists())
        self.case.assertOnePut()

    def test_recovery_and_download_classify_read_errors(self):
        self.stage()
        for op in ("recover", "download"):
            for method, api in (("get_object", "GetObject"), ("paginate", "ListObjectsV2")):
                limit = 4 if op == "recover" and method == "paginate" else 3
                for failures, code, expected in ((1, 503, None), (limit, 503, ConnectionError), (1, 403, ClientError)):
                    dest = self.case.folder / f"{op}-{method}-{failures}-{code}"
                    name = "SlowDown" if code == 503 else "AccessDenied"
                    original = getattr(self.store, method)
                    calls = []

                    def read(*args, **kwargs):
                        calls.append(api)
                        if len(calls) <= failures:
                            raise ClientError(code, name, api)
                        return original(*args, **kwargs)

                    with self.subTest(op=op, method=method, code=code, failures=failures), \
                            patch.object(self.store, method, side_effect=read):
                        if expected:
                            with self.assertRaises(expected):
                                self.step(op, ARTIFACT_PATH=str(dest))
                            self.assertEqual(len(calls), failures)
                            self.assertFalse(dest.exists() or self.case.outputs.exists())
                        else:
                            self.step(op, ARTIFACT_PATH=str(dest))
                            self.assertEqual(len(calls), 2 if api == "GetObject" else 3)
                            self.assertEqual(dest.exists(), op == "download")
                            self.assertEqual(self.case.outputs.exists(), op == "recover")
                            self.case.outputs.unlink(missing_ok=True)
                        self.case.assertOnePut()
