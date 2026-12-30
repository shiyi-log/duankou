"""Use recorded workflow metadata only, including attempts with no surviving artifact."""

from pathlib import Path
import unittest
from unittest.mock import patch

from scripts import release_history as guard
from scripts.sync_main import SOURCE, IDS


SHA = "a" * 40
TAG = "v1.3.2"
ENV = dict(GITHUB_REPOSITORY=SOURCE, GITHUB_REPOSITORY_ID=str(IDS[SOURCE]),
           GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_REF="refs/heads/main",
           GITHUB_RUN_ID="42", GITHUB_RUN_NUMBER="2", GITHUB_RUN_ATTEMPT="1",
           RELEASE_TAG=TAG, REVISION=SHA, GITHUB_SHA=SHA)
RUN = dict(id=42, run_number=2, run_attempt=1, head_branch="main", event="workflow_dispatch",
           repository=dict(id=IDS[SOURCE]), head_repository=dict(id=IDS[SOURCE]), head_sha=SHA,
           display_title=f"publish {TAG} @ {SHA}", status="in_progress")
PRIOR = dict(RUN, id=41, run_number=1, status="completed")
RUNS = "/actions/workflows/release.yml/runs?per_page=100&page=1"


def jobs(run, attempt, result):
    step = dict(name="从锁定的提交构建并核对正式附件", conclusion=result)
    return dict(total_count=1, jobs=[dict(id=9, name="build", run_id=run, run_attempt=attempt,
                                         status="completed", conclusion="failure", steps=[step])])


def route(run, attempt):
    return f"/actions/runs/{run}/attempts/{attempt}/jobs?per_page=100&page=1"


class BuildHistoryTests(unittest.TestCase):
    def setUp(self):
        self.env = dict(ENV)
        self.current = dict(RUN)
        self.prior = dict(PRIOR)
        self.pages = {RUNS: dict(total_count=2, workflow_runs=[self.current, self.prior]),
                      route(41, 1): jobs(41, 1, "skipped")}
        stub = patch.object(guard, "api", side_effect=self.read)
        stub.start()
        self.addCleanup(stub.stop)

    def read(self, repo, path):
        self.assertEqual(repo, SOURCE)
        return self.pages[path]

    def test_first_build_after_skipped_step_is_allowed(self):
        guard.check(self.env)
        self.pages[route(41, 1)]["jobs"][0].update(conclusion="skipped", steps=[])
        guard.check(self.env)

    def test_empty_bucket_after_build_does_not_allow_rerun(self):
        self.env["GITHUB_RUN_ATTEMPT"] = "2"
        self.current["run_attempt"] = 2
        for outcome in ("success", "failure", "cancelled", None):
            with self.subTest(outcome=outcome), self.assertRaises(RuntimeError):
                self.pages[route(42, 1)] = jobs(42, 1, outcome)
                guard.check(self.env)
            self.pages[route(41, 1)] = jobs(41, 1, outcome)
            with patch.dict(self.current, run_attempt=1), self.assertRaisesRegex(RuntimeError, "正式构建"):
                guard.check(ENV)

    def test_rerun_cannot_prove_no_newer_build_was_deleted(self):
        self.env["GITHUB_RUN_ATTEMPT"] = "2"
        self.current["run_attempt"] = 2
        self.pages[route(42, 1)] = jobs(42, 1, "skipped")
        # Run 3 built this version. Its deletion leaves an apparently contiguous prefix.
        newer = dict(PRIOR, id=43, run_number=3)
        self.pages[route(43, 1)] = jobs(43, 1, "success")
        for runs in ([newer, self.current, self.prior], [self.current, self.prior]):
            self.pages[RUNS] = dict(total_count=len(runs), workflow_runs=runs)
            with self.subTest(count=len(runs)), self.assertRaises(RuntimeError):
                guard.check(self.env)

    def test_first_attempt_must_be_latest_dispatch(self):
        newer = dict(PRIOR, id=43, run_number=3, display_title=f"mirror {TAG} @ {SHA}")
        self.pages[RUNS] = dict(total_count=3, workflow_runs=[newer, self.current, self.prior])
        with self.assertRaises(RuntimeError):
            guard.check(self.env)

    def test_new_run_cannot_rebuild_same_version_on_different_commit(self):
        self.prior.update(run_attempt=2, head_sha="b" * 40, display_title=f"publish {TAG} @ " + "b" * 40)
        self.pages[route(41, 1)] = jobs(41, 1, "success")
        self.pages[route(41, 2)] = jobs(41, 2, "skipped")
        with self.assertRaises(RuntimeError):
            guard.check(self.env)

    def test_unknown_title_or_missing_jobs_cannot_hide_an_earlier_build(self):
        self.prior["display_title"] = "Release"
        for page in (jobs(41, 1, "success"), dict(total_count=0, jobs=[])):
            with self.subTest(page=page), self.assertRaises(RuntimeError):
                self.pages[route(41, 1)] = page
                guard.check(self.env)

    def test_other_versions_and_mirror_do_not_block_first_build(self):
        del self.pages[route(41, 1)]
        for title in (f"publish v1.3.20 @ {SHA}", f"mirror {TAG} @ {SHA}"):
            self.prior.update(display_title=title)
            guard.check(self.env)

    def test_legacy_push_must_identify_a_different_release(self):
        self.prior.update(event="push", head_branch="v1.3.0")
        guard.check(self.env)
        for ref in (TAG, "main", None):
            self.prior.update(head_branch=ref)
            with self.assertRaises(RuntimeError):
                guard.check(self.env)

    def test_missing_or_ambiguous_evidence_stops(self):
        page = self.pages[route(41, 1)]
        for obj, changes in ((self.current, dict(head_sha="c" * 40)),
                             (self.env, dict(GITHUB_REF="refs/heads/dev")),
                             (self.prior, dict(status="in_progress")),
                             (self.prior, dict(run_number=2)),
                             (self.pages[RUNS], dict(total_count=3)),
                             (self.pages[RUNS], dict(total_count=1, workflow_runs=[self.current])),
                             (page, dict(total_count=2)),
                             (page["jobs"][0], dict(run_id=50)),
                             (page["jobs"][0], dict(steps=[]))):
            with self.subTest(changes=changes), patch.dict(obj, changes), self.assertRaises(RuntimeError):
                guard.check(self.env)

    def test_partial_run_identity_cannot_hide_same_version_build(self):
        self.pages[route(41, 1)] = jobs(41, 1, "success")
        with patch.dict(self.prior, head_branch="dev"):
            guard.check(self.env)
        for field in ("event", "head_branch"):
            for value in (None, "", " ", False, []):
                with self.subTest(field=field, value=value), patch.dict(self.prior, {field: value}):
                    with self.assertRaises(RuntimeError):
                        guard.check(self.env)

    def test_malformed_attempt_and_skip_records_are_not_proof(self):
        job = self.pages[route(41, 1)]["jobs"][0]
        for obj, changes in ((self.prior, dict(run_number=True)), (self.current, dict(run_attempt=True)),
                             (job, dict(run_attempt=True)), (job, dict(conclusion=None)),
                             (job, dict(conclusion="skipped", steps=None)),
                             (job, dict(conclusion="skipped", steps={}))):
            with self.subTest(changes=changes), patch.dict(obj, changes), self.assertRaises(RuntimeError):
                guard.check(self.env)

    def test_find_prior_build_on_second_page(self):
        self.current["run_number"] = 101
        self.env["GITHUB_RUN_NUMBER"] = "101"
        filler = [dict(PRIOR, id=i+100, run_number=i, display_title=f"mirror {TAG} @ {SHA}")
                  for i in range(2, 101)]
        self.pages[RUNS] = dict(total_count=101, workflow_runs=filler + [self.current])
        self.pages[RUNS[:-1] + "2"] = dict(total_count=101, workflow_runs=[self.prior])
        self.pages[route(41, 1)] = jobs(41, 1, "success")
        with self.assertRaisesRegex(RuntimeError, "构建"):
            guard.check(self.env)

    def test_guard_runs_before_formal_build(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/release.yml").read_text()
        self.assertNotIn("scripts.release_history", workflow.split("\n  publish:", 1)[1])
        self.assertLess(workflow.index("python3 -m scripts.release_history"),
                        workflow.index("python3 -m scripts.release build"))
