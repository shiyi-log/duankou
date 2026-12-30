"""Offline build history checks, independent of artifact retention."""

from itertools import product
from pathlib import Path
import unittest
from unittest.mock import patch

from scripts import release_history as guard
from scripts.sync_main import SOURCE, IDS


SHA = "a" * 40
TAG = "v1.3.2"
MIRROR = f"mirror {TAG} @ {SHA}"
ENV = dict(GITHUB_REPOSITORY=SOURCE, GITHUB_REPOSITORY_ID=str(IDS[SOURCE]),
           GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_REF="refs/heads/main",
           GITHUB_RUN_ID="42", GITHUB_RUN_NUMBER="2", GITHUB_RUN_ATTEMPT="1",
           RELEASE_TAG=TAG, REVISION=SHA, GITHUB_SHA=SHA)
RUN = dict(id=42, run_number=2, run_attempt=1, head_branch="main", event="workflow_dispatch",
           repository=dict(id=IDS[SOURCE]), head_repository=dict(id=IDS[SOURCE]), head_sha=SHA,
           display_title=f"publish {TAG} @ {SHA}", status="in_progress")
PRIOR = dict(RUN, id=41, run_number=1, status="completed")
NEWER = dict(PRIOR, id=43, run_number=3)
RUNS = "/actions/workflows/release.yml/runs?per_page=100&page="
JOBS = "/actions/runs/{}/attempts/{}/jobs?per_page=100&page=1"
PRIOR_JOBS = JOBS.format(41, 1)


class BuildHistoryTests(unittest.TestCase):
    def setUp(self):
        self.env, self.current, self.prior = dict(ENV), dict(RUN), dict(PRIOR)
        self.pages = {}
        self.list_runs()
        self.record(41, "skipped")
        stub = patch.object(guard, "api", self.read)
        stub.start()
        self.addCleanup(stub.stop)

    def read(self, repo, path):
        self.assertEqual(repo, SOURCE)
        return self.pages[path]

    def list_runs(self, extra=()):
        runs = [*extra, self.current, self.prior]
        for start in range(0, len(runs), 100):
            page = RUNS + str(1 + start // 100)
            self.pages[page] = dict(total_count=len(runs), workflow_runs=runs[start:start + 100])
        return len(runs)

    def record(self, run, result, attempt=1):
        step = dict(name="从锁定的提交构建并核对正式附件", conclusion=result)
        job = dict(id=9, name="build", run_id=run, run_attempt=attempt,
                   status="completed", conclusion="failure", steps=[step])
        page = dict(total_count=1, jobs=[job])
        self.pages[JOBS.format(run, attempt)] = page
        return page

    def rerun(self):
        self.env["GITHUB_RUN_ATTEMPT"] = "2"
        self.current["run_attempt"] = 2

    def assertBlocked(self):
        with self.assertRaises(RuntimeError):
            guard.check(self.env)

    def reject_changes(self, obj, *cases):
        for changes in cases:
            with self.subTest(changes=changes), patch.dict(obj, changes):
                self.assertBlocked()

    def test_first_build_after_skipped_step_is_allowed(self):
        guard.check(self.env)
        self.pages[PRIOR_JOBS]["jobs"][0].update(conclusion="skipped", steps=[])
        guard.check(self.env)

    def test_empty_bucket_after_build_does_not_allow_rerun(self):
        self.rerun()
        for outcome in ("success", "failure", "cancelled", None):
            with self.subTest(outcome=outcome):
                self.record(42, outcome)
                self.assertBlocked()
            self.record(41, outcome)
            with patch.dict(self.current, run_attempt=1), self.assertRaisesRegex(RuntimeError, "正式构建"):
                guard.check(ENV)

    def test_rerun_cannot_prove_no_newer_build_was_deleted(self):
        self.rerun()
        self.record(42, "skipped")
        # Deleting run 3 hides its build without leaving a gap.
        self.record(43, "success")
        for extra in ([NEWER], []):
            count = self.list_runs(extra)
            with self.subTest(count=count):
                self.assertBlocked()

    def test_first_attempt_must_be_latest_dispatch(self):
        self.list_runs([dict(NEWER, display_title=MIRROR)])
        self.assertBlocked()

    def test_new_run_cannot_rebuild_same_version_on_different_commit(self):
        self.prior.update(run_attempt=2, head_sha="b" * 40, display_title=f"publish {TAG} @ " + "b" * 40)
        self.record(41, "success")
        self.record(41, "skipped", attempt=2)
        self.assertBlocked()

    def test_unknown_title_or_missing_jobs_cannot_hide_an_earlier_build(self):
        self.prior["display_title"] = "Release"
        for page in (self.record(41, "success"), dict(total_count=0, jobs=[])):
            with self.subTest(page=page):
                self.pages[PRIOR_JOBS] = page
                self.assertBlocked()

    def test_other_versions_and_mirror_do_not_block_first_build(self):
        del self.pages[PRIOR_JOBS]
        for title in (f"publish v1.3.20 @ {SHA}", MIRROR):
            self.prior.update(display_title=title)
            guard.check(self.env)

    def test_legacy_push_must_identify_a_different_release(self):
        self.prior.update(event="push", head_branch="v1.3.0")
        guard.check(self.env)
        for ref in (TAG, "main", None):
            self.prior.update(head_branch=ref)
            self.assertBlocked()

    def test_missing_or_ambiguous_evidence_stops(self):
        self.reject_changes(self.current, dict(head_sha="c" * 40))
        self.reject_changes(self.env, dict(GITHUB_REF="refs/heads/dev"))
        self.reject_changes(self.prior, dict(status="in_progress"), dict(run_number=2))
        self.reject_changes(self.pages[RUNS + "1"], dict(total_count=3),
                            dict(total_count=1, workflow_runs=[self.current]))
        page = self.pages[PRIOR_JOBS]
        self.reject_changes(page, dict(total_count=2))
        self.reject_changes(page["jobs"][0], dict(run_id=50), dict(steps=[]))

    def test_partial_run_identity_cannot_hide_same_version_build(self):
        self.record(41, "success")
        with patch.dict(self.prior, head_branch="dev"):
            guard.check(self.env)
        for field, value in product(("event", "head_branch"), (None, "", " ", False, [])):
            with self.subTest(field=field, value=value), patch.dict(self.prior, {field: value}):
                self.assertBlocked()

    def test_malformed_attempt_and_skip_records_are_not_proof(self):
        self.reject_changes(self.prior, dict(run_number=True))
        self.reject_changes(self.current, dict(run_attempt=True))
        self.reject_changes(self.pages[PRIOR_JOBS]["jobs"][0], dict(run_attempt=True), dict(conclusion=None),
                            dict(conclusion="skipped", steps=None), dict(conclusion="skipped", steps={}))

    def test_find_prior_build_on_second_page(self):
        self.current["run_number"] = 101
        self.env["GITHUB_RUN_NUMBER"] = "101"
        self.list_runs(dict(PRIOR, id=i + 100, run_number=i, display_title=MIRROR) for i in range(2, 101))
        self.record(41, "success")
        with self.assertRaisesRegex(RuntimeError, "构建"):
            guard.check(self.env)

    def test_guard_runs_before_formal_build(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/release.yml").read_text()
        self.assertNotIn("scripts.release_history", workflow.split("\n  publish:", 1)[1])
        self.assertLess(workflow.index("python3 -m scripts.release_history"),
                        workflow.index("python3 -m scripts.release build"))
