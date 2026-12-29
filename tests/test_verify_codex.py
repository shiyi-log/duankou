"""离线模拟官方 Codex 摘要、合并候选与提交状态。"""

import copy
import json
import os
import unittest
from unittest.mock import patch

from scripts import verify_codex as review


C = review.Candidate(7, "a" * 40, "b" * 40, "c" * 40)
OWNER = dict(id=304774077, login="shiyi-log", type="User")
WRITER = dict(id=41898282, login="github-actions[bot]", type="Bot")
CLEAN = dict(commit_sha=C.head, status="completed", has_any_findings=False, has_unresolved_findings=False)
DISABLED = dict(commit_sha=None, status=None, has_any_findings=None, has_unresolved_findings=None)
OMITTED = object()


def summary(code=CLEAN, security=DISABLED):
    payload = {"code_review": code}
    if security is not OMITTED:
        payload["security_review"] = security
    data = json.dumps(payload, separators=(",", ":"))
    return ("<!-- codex-pull-request-review-summary -->\n"
            f"<!-- codex-review-state:v1 {data} -->\n\n<details>Codex Review Summary</details>")


class GitHubTests(unittest.TestCase):
    def test_cli_receives_only_required_environment(self):
        with patch.dict(os.environ, GH_TOKEN="offline", OTHER="unrelated"), \
                patch("subprocess.run") as run:
            run.return_value.stdout = "{}"
            self.assertEqual(review.read("/pulls/7"), {})
            env = run.call_args.kwargs["env"]
            self.assertEqual(env["GH_TOKEN"], "offline")
            self.assertEqual(set(env), {"PATH", "HOME", "GH_TOKEN"})


class VerifyCodexTests(unittest.TestCase):
    def setUp(self):
        fork = dict(id=1447253309, full_name="shiyi-log/duankou", private=False, owner=OWNER)
        repo = dict(id=1503368162, full_name="shiyi-work/duankou", private=False,
                    fork=True, default_branch="main", parent=fork)
        self.pr = dict(number=7, state="open", draft=False, user=OWNER, mergeable=True, merge_commit_sha=C.merge,
                       head=dict(ref="codex/task", repo=fork, sha=C.head), base=dict(ref="main", repo=repo, sha=C.base))
        self.report = dict(id=5, node_id="summary", updated_at="2026-12-18T14:38:05Z", body=summary(),
                           user=dict(id=199175422, login="chatgpt-codex-connector[bot]", type="Bot"),
                           performed_via_github_app=dict(id=1144995, slug="chatgpt-codex-connector"))
        self.node = dict(body=self.report["body"], isMinimized=False, lastEditedAt=self.report["updated_at"],
                         author=dict(databaseId=199175422), editor=dict(databaseId=199175422))
        self.timeline = dict(headRefOid=C.head, baseRefOid=C.base, isDraft=False, state="OPEN",
                             timelineItems=dict(nodes=[]), lastForce=dict(nodes=[]))
        self.writes, self.statuses = [], []
        empty = dict(pageInfo=dict(hasNextPage=False), nodes=[])
        self.past = dict(baseRefOid=C.base, headRefOid=C.head, commits=empty, pushes=empty)
        self.delta = dict(status="ahead", merge_base_commit=dict(sha=C.base))
        self.merge = dict(sha=C.merge, parents=[dict(sha=C.base), dict(sha=C.head)], tree=dict(sha="d" * 40))
        self.data = {
            "": repo, "/pulls?state=open&base=main&per_page=100": [self.pr], "/pulls/7": self.pr,
            "/git/ref/heads/main": dict(object=dict(sha=C.base)),
            f"/compare/{C.base}...{C.head}?per_page=1": self.delta,
            f"/git/commits/{C.merge}": self.merge, f"/git/commits/{C.head}": dict(sha=C.head, tree=dict(sha="d" * 40)),
            "/issues/7/comments?per_page=100": [self.report], f"/commits/{C.head}/statuses?per_page=100": self.statuses,
        }
        for stub in (patch.object(review, "call", side_effect=self.github), patch("builtins.print"),
                     patch.dict(os.environ, GITHUB_REPOSITORY=review.ORG, GITHUB_REF="refs/heads/main",
                                GITHUB_REPOSITORY_ID="1503368162", GITHUB_SHA=C.base,
                                GITHUB_EVENT_NAME="issue_comment", GH_TOKEN="offline")):
            stub.start()
            self.addCleanup(stub.stop)

    def github(self, route, payload=None):
        if route == "graphql":
            if "beforeCommit" in payload["query"]:
                return {"data": {"repository": {"pullRequest": self.past}}}
            report = "id" in payload["variables"]
            self.assertEqual(payload["variables"], {"id": "summary", "number": 7} if report else {"number": 7})
            self.assertIn("lastForce:", payload["query"])
            self.assertEqual("node(id:$id)" in payload["query"], report)
            pr = dict(potentialMergeCommit=dict(oid=self.pr.get("merge_commit_sha")))
            pr.update(copy.deepcopy(self.timeline))
            return {"data": {"node": copy.deepcopy(self.node) if report else None, "repository": {"pullRequest": pr}}}
        path = route.removeprefix("repos/shiyi-work/duankou")
        if payload is None:
            return copy.deepcopy(self.data[path])
        self.assertEqual(route, f"repos/shiyi-work/duankou/statuses/{C.head}")
        self.writes.append(payload)
        self.statuses.insert(0, dict(payload, id=len(self.writes), creator=WRITER))
        if len(self.statuses) > 100:
            self.data.setdefault(f"/commits/{C.head}/statuses?per_page=100&page=2", []).insert(0, self.statuses.pop())
        return self.statuses[0]

    def test_verified_once_and_revoked_when_hidden(self):
        self.assertEqual(review.main(), 0)
        self.assertEqual(review.reconcile(7, C.head), "unchanged")
        self.assertEqual(self.writes, [C.status("success")])
        self.node["isMinimized"] = True
        self.assertEqual(review.reconcile(7, C.head), "pending")
        self.assertEqual(self.writes[-1], C.status("pending"))

    def test_wrong_source_or_event(self):
        for obj, change in [(self.pr, dict(draft=True)), (self.pr, dict(user=dict(OWNER, id=1))),
                            (self.pr["head"], dict(ref="main")), (self.pr["head"], dict(repo=None)),
                            (self.pr["base"], dict(ref="other")), (self.pr, dict(state="closed"))]:
            with patch.dict(obj, change):
                self.assertFalse(review.eligible(self.pr))
        for change in [dict(GITHUB_EVENT_NAME="pull_request"), dict(GITHUB_REPOSITORY=review.PERSONAL),
                       dict(GITHUB_REF="refs/heads/other")]:
            with patch.dict(os.environ, change), self.assertRaises(ValueError):
                review.main()
        self.assertFalse(self.writes)

    def test_tampered_or_missing_report(self):
        for obj, change in [(self.report["user"], dict(id=1)), (self.report["performed_via_github_app"], dict(id=1)),
                            (self.node, dict(body="edited")), (self.node, dict(editor=None)),
                            (self.node, dict(editor=dict(databaseId=1))), (self.node, dict(isMinimized=True)),
                            (self.node, dict(author=dict(databaseId=1)))]:
            with patch.dict(obj, change):
                self.assertIn(review.reconcile(7, C.head), ("pending", "unchanged"))
        for count in (0, 2):
            self.data["/issues/7/comments?per_page=100"] = [self.report] * count
            self.assertIn(review.reconcile(7, C.head), ("pending", "unchanged"))
        self.assertEqual(self.writes, [C.status("pending")])

    def test_verdict_requires_current_unambiguous_completion(self):
        for body in ("👍", summary() * 2, summary().replace("v1 ", "v2 "), summary({}),
                     summary().replace('"status":', '"status":"failed","status":'),
                     summary(dict(CLEAN, commit_sha=C.base)), summary(dict(CLEAN, status="failed")),
                     summary(dict(CLEAN, status="in_progress")), summary(dict(CLEAN, has_any_findings=0))):
            self.assertEqual(review.verdict(body, C.head), "pending")
        self.assertEqual(review.verdict(summary(dict(CLEAN, has_any_findings=True)), C.head), "failure")
        self.assertEqual(review.verdict(summary(CLEAN, dict(CLEAN, has_unresolved_findings=True)), C.head), "pending")

    def test_local_failure_preserved_and_official_blocker_wins(self):
        self.statuses.append(dict(C.status("failure"), creator=OWNER))
        self.assertEqual(review.reconcile(7, C.head), "local")
        self.assertFalse(self.writes)
        self.statuses[:] = [dict(C.status("success"), creator=OWNER)]
        self.report["body"] = self.node["body"] = summary(dict(CLEAN, has_unresolved_findings=True))
        self.assertEqual(review.reconcile(7, C.head), "failure")
        self.assertEqual(self.writes, [C.status("failure")])

    def test_candidate_and_list_must_be_complete(self):
        for obj, change in [(self.delta, dict(status="diverged")), (self.merge, dict(parents=[])),
                            (self.merge, dict(tree=dict(sha=C.base))), (self.pr, dict(mergeable=None)),
                            (os.environ, dict(GITHUB_SHA=C.head)),
                            (self.data, {"/issues/7/comments?per_page=100": None})]:
            with patch.dict(obj, change), self.assertRaises(ValueError):
                review.reconcile(7, C.head)
        self.assertFalse(self.writes)

    def test_old_success_does_not_cover_another_candidate(self):
        self.data["/issues/7/comments?per_page=100"] = []
        for base, merge in (("d" * 40, C.merge), (C.base, "e" * 40)):
            old = review.Candidate(C.number, base, C.head, merge)
            self.statuses[:] = [dict(old.status("success"), creator=WRITER)]
            self.assertEqual(review.reconcile(7, C.head), "pending")
            self.assertEqual(self.writes[-1], C.status("pending", renew=True))
        legacy = dict(C.status("failure"), creator=OWNER,
                      description=f"Codex failure on PR #7, candidate {C.merge}")
        self.assertTrue(review.matches(C, legacy))
        self.assertFalse(review.matches(C, dict(legacy, creator=WRITER)))

    def test_missing_evidence_invalidates_legacy_success(self):
        self.statuses.append(dict(C.status("success"), creator=OWNER))
        self.data["/issues/7/comments?per_page=100"] = []
        self.assertEqual(review.reconcile(7, C.head), "pending")

    def test_same_head_requires_new_evidence_after_base_change(self):
        other = review.Candidate(8, C.base, C.head, C.merge)
        self.statuses[:] = [dict(other.status("success"), creator=WRITER)]
        self.assertEqual(review.reconcile(7, C.head), "pending")
        self.statuses[0]["created_at"] = self.report["updated_at"]
        self.assertEqual(review.reconcile(7, C.head), "unchanged")
        self.report["updated_at"] = "2026-12-18T15:00:00Z"
        self.assertEqual(review.reconcile(7, C.head), "unchanged")
        self.report["body"] = self.node["body"] = summary(CLEAN, CLEAN)
        self.assertEqual(review.reconcile(7, C.head), "unchanged")
        when = "2026-12-18T14:59:50.133700Z"
        row = (f'| 📝 **Code Review** | ✅ **Completed** <relative-time datetime="{when}">{when}'
               f'</relative-time> | `{C.head[:7]}` | Manual request |')
        self.report["body"] = self.node["body"] = summary() + "\n" + row
        self.assertEqual(review.reconcile(7, C.head), "success")

    def test_error_or_shared_head_withdraws_old_success(self):
        for path, data in [("/issues/7/comments?per_page=100", None),
                           ("/pulls?state=open&base=main&per_page=100", [self.pr, dict(self.pr, number=8)])]:
            self.statuses[:] = [dict(C.status("success"), creator=WRITER)]
            with patch.dict(self.data, {path: data}):
                self.assertEqual(review.main(), 1)
                self.assertEqual(self.statuses[0]["state"], "pending")

    def test_trusted_failures_cannot_be_overwritten(self):
        for writer in (WRITER, OWNER):
            candidates = [C]
            if writer == OWNER:
                candidates.append(review.Candidate(8, C.base, C.head, "a" * 40))
            for candidate in candidates:
                self.statuses[:] = [dict(candidate.status("failure"), creator=writer)]
                for count in (0, 1):
                    self.data["/issues/7/comments?per_page=100"] = [self.report] * count
                    self.assertIn(review.reconcile(7, C.head), ("blocked", "local"))
        self.assertFalse(self.writes)

    def completed(self, code=CLEAN, when="2026-12-18T15:11:04.122000Z"):
        self.report["body"] = self.node["body"] = summary(code) + (
            f'\n| 📝 **Code Review** | ✅ **Completed** <relative-time datetime="{when}">{when}'
            f'</relative-time> | `{C.head[:7]}` | PR opened |')

    def switch_candidate(self):
        new = review.Candidate(7, C.base, C.head, "f" * 40)
        self.pr["merge_commit_sha"] = new.merge
        self.data[f"/git/commits/{new.merge}"] = dict(self.merge, sha=new.merge)
        return new

    def test_first_wait_records_candidate_before_a_late_summary(self):
        with patch.dict(self.data, {"/issues/7/comments?per_page=100": []}):
            self.assertEqual(review.reconcile(7, C.head), "pending")
            self.assertEqual(self.writes, [C.status("pending")])
        new = self.switch_candidate()
        self.assertEqual(review.reconcile(7, C.head), "pending")
        self.assertEqual(self.writes[-1], new.status("pending", renew=True))
        self.statuses[0]["created_at"] = "2026-12-18T15:12:00Z"
        self.completed()
        self.assertEqual(review.reconcile(7, C.head), "unchanged")

    def test_renewal_survives_success_withdrawal_and_replayed_findings(self):
        self.statuses.append(dict(C.status("success"), creator=WRITER))
        new = self.switch_candidate()
        self.completed(when="2026-12-18T13:00:00Z")
        self.assertEqual(review.reconcile(7, C.head), "pending")
        self.statuses[0]["created_at"] = "2026-12-18T14:00:00Z"
        self.completed()
        self.assertEqual(review.reconcile(7, C.head), "success")
        self.completed(when="2026-12-18T13:00:00Z")
        self.assertEqual(review.reconcile(7, C.head), "pending")
        self.assertEqual(self.writes[-1], new.status("pending"))
        self.statuses[0]["created_at"] = "2026-12-18T16:00:00Z"
        self.assertEqual(review.reconcile(7, C.head), "unchanged")
        self.completed(dict(CLEAN, has_any_findings=True), when="2026-12-18T13:00:00Z")
        self.assertEqual(review.reconcile(7, C.head), "unchanged")
        self.completed()
        self.assertEqual(review.reconcile(7, C.head), "success")
        with patch.object(review, "receipt", side_effect=TimeoutError):
            self.assertEqual(review.main(), 1)
        self.assertEqual(self.writes[-1], new.status("pending"))
        self.completed(when="2026-12-18T13:00:00Z")
        self.assertEqual(review.reconcile(7, C.head), "unchanged")
        self.completed(dict(CLEAN, has_any_findings=True))
        self.assertEqual(review.reconcile(7, C.head), "failure")
        self.assertEqual(review.reconcile(7, C.head), "blocked")

    def test_latest_trusted_renewal_across_pages(self):
        other = review.Candidate(8, C.base, C.head, C.merge)
        marker = dict(C.status("pending", renew=True), creator=WRITER, created_at="2026-12-18T14:00:00Z")
        self.statuses[:] = [dict(C.status("pending"), creator=WRITER),
                            dict(marker, creator=OWNER, created_at="2026-12-18T17:00:00Z"),
                            dict(marker, **other.status("pending", renew=True), created_at="2026-12-18T17:00:00Z")]
        self.statuses.extend([dict(context="other")] * 97)
        self.data[f"/commits/{C.head}/statuses?per_page=100&page=2"] = [
            marker, dict(marker, created_at="2026-12-18T11:00:00Z")]
        for when in ("bad", "2026-12-18T13:00:00Z", "2026-12-18T14:00:00.999000Z"):
            self.completed(when=when)
            self.assertEqual(review.reconcile(7, C.head), "unchanged")
        self.completed()
        with patch.dict(marker, created_at=None):
            self.assertEqual(review.reconcile(7, C.head), "unchanged")
        self.assertEqual(review.reconcile(7, C.head), "success")

    def test_first_error_records_candidate_and_rejects_late_summary_after_switch(self):
        with patch.dict(self.data, {"/issues/7/comments?per_page=100": None}):
            self.assertEqual(review.main(), 1)
            self.assertEqual(review.main(), 1)
        self.assertEqual(self.writes, [C.status("pending")])
        new = self.switch_candidate()
        self.completed(when="2026-12-18T13:00:00Z")
        self.assertEqual(review.main(), 0)
        self.assertEqual(self.writes[-1], new.status("pending", renew=True))
        self.statuses[0]["created_at"] = "2026-12-18T14:00:00Z"
        self.assertEqual(review.reconcile(7, C.head), "unchanged")
        self.completed()
        self.assertEqual(review.reconcile(7, C.head), "success")

    def test_first_tree_timeout_recovers_on_same_candidate(self):
        with patch.object(review, "verify_tree", side_effect=TimeoutError):
            self.assertEqual(review.main(), 1)
        self.assertEqual(self.writes, [C.status("pending")])
        self.assertEqual(review.reconcile(7, C.head), "success")

    def test_candidate_changes_during_first_error(self):
        def timeout(c):
            self.switch_candidate()
            raise TimeoutError

        with patch.object(review, "receipt", side_effect=timeout):
            self.assertEqual(review.main(), 1)
        self.assertEqual(self.writes, [review.candidate(7).status("pending", renew=True)])
        self.statuses[0]["created_at"] = "2026-12-18T16:00:00Z"
        self.completed()
        self.assertEqual(review.reconcile(7, C.head), "unchanged")

    def test_first_unknown_candidate_requires_review_after_recovery(self):
        with patch.dict(self.pr, mergeable=None, merge_commit_sha=None):
            self.assertEqual(review.main(), 1)
        self.assertEqual([s["state"] for s in self.writes], ["pending"])
        self.assertEqual(review.reconcile(7, C.head), "pending")
        self.assertEqual(self.writes[-1], C.status("pending", renew=True))

    def test_candidate_lost_during_error_cannot_revive_earlier_success(self):
        self.statuses.append(dict(C.status("success"), creator=WRITER))
        self.switch_candidate()

        def timeout(c):
            self.pr.update(mergeable=None, merge_commit_sha=None)
            raise TimeoutError

        with patch.object(review, "verify_tree", side_effect=timeout):
            self.assertEqual(review.main(), 1)
        self.pr.update(mergeable=True, merge_commit_sha=C.merge)
        self.assertEqual(review.reconcile(7, C.head), "pending")
        self.assertEqual(self.writes[-1], C.status("pending", renew=True))

    def check_candidate_seen_only_on_retry(self, findings):
        self.statuses.append(dict(C.status("pending"), creator=WRITER))
        new = self.switch_candidate()
        self.completed(dict(CLEAN, has_any_findings=findings), when="2026-12-18T13:00:00Z")
        with patch.object(review, "candidate", side_effect=TimeoutError):
            self.assertEqual(review.main(), 1)
            self.assertEqual(review.main(), 1)
        self.assertEqual(self.writes, [new.status("pending", renew=True)])
        self.pr["merge_commit_sha"] = C.merge
        self.assertEqual(review.reconcile(7, C.head), "pending")
        self.assertEqual(self.writes[-1], C.status("pending", renew=True))
        self.statuses[0]["created_at"] = "2026-12-18T14:00:00Z"
        self.assertEqual(review.reconcile(7, C.head), "unchanged")
        self.completed()
        self.assertEqual(review.reconcile(7, C.head), "success")

    def test_candidate_seen_only_on_retry_rejects_old_success_on_return(self):
        self.check_candidate_seen_only_on_retry(False)

    def test_candidate_seen_only_on_retry_rejects_old_failure_on_return(self):
        self.check_candidate_seen_only_on_retry(True)

    def test_unavailable_merge_on_different_pr_does_not_revive_prior_receipt(self):
        other = dict(self.pr, number=8, mergeable=None, merge_commit_sha=None)
        for findings in (False, True):
            with self.subTest(findings=findings):
                self.writes.clear()
                self.statuses[:] = [dict(C.status("pending"), creator=WRITER)]
                self.completed(dict(CLEAN, has_any_findings=findings), when="2026-12-18T13:00:00Z")
                with patch.dict(self.data, {"/pulls/8": other, "/pulls?state=open&base=main&per_page=100": [other]}):
                    self.assertEqual(review.main(), 1)
                    self.assertEqual(review.main(), 1)
                self.assertEqual(self.writes, [review.suspended(8, C.head, C.base, {})])
                self.assertEqual(review.reconcile(7, C.head), "pending")
                self.assertEqual(self.writes[-1], C.status("pending", renew=True))
                self.statuses[0]["created_at"] = "2026-12-18T14:00:00Z"
                self.assertEqual(review.reconcile(7, C.head), "unchanged")
                self.completed()
                self.assertEqual(review.reconcile(7, C.head), "success")

    def test_temporary_unknown_merge_preserves_same_pr_pending_and_renewal(self):
        for renew in (False, True):
            self.statuses[:] = [dict(C.status("pending", renew=renew), creator=WRITER,
                                    created_at="2026-12-18T14:00:00Z")]
            with patch.dict(self.pr, mergeable=None, merge_commit_sha=None):
                self.assertEqual(review.main(), 1)
            self.assertFalse(self.writes)
            self.completed(when="2026-12-18T13:00:00Z")
            self.assertEqual(review.reconcile(7, C.head), "unchanged" if renew else "success")
            self.writes.clear()

    def test_unknown_merge_does_not_restore_pending_from_another_base(self):
        old = review.Candidate(C.number, "e" * 40, C.head, C.merge)
        self.statuses[:] = [dict(old.status("pending"), creator=WRITER)]
        with patch.dict(self.pr, mergeable=None, merge_commit_sha=None):
            self.assertEqual(review.main(), 1)
        self.assertEqual(self.writes, [review.suspended(7, C.head, C.base, {})])

    def share_head(self):
        other = dict(self.pr, number=8)
        self.data["/pulls?state=open&base=main&per_page=100"].append(other)
        self.data["/pulls/8"] = other

    def test_shared_head_never_binds_either_pr_or_repeats_marker(self):
        self.share_head()
        for prior in (None, "pending", "success"):
            with self.subTest(prior=prior):
                self.writes.clear()
                self.statuses[:] = [dict(C.status(prior), creator=WRITER)] if prior else []
                self.assertEqual(review.main(), 1)
                self.assertEqual(review.main(), 1)
                self.assertEqual(self.writes, [review.shared_pending(C.head)])
                self.assertFalse(review.matches(C, self.statuses[0]))

    def test_shared_head_switch_cannot_revive_previous_receipt(self):
        self.statuses.append(dict(C.status("success"), creator=WRITER))
        self.share_head()
        self.assertEqual(review.main(), 1)
        self.switch_candidate()
        self.assertEqual(review.main(), 1)
        self.data["/pulls?state=open&base=main&per_page=100"].pop()
        self.pr["merge_commit_sha"] = C.merge
        self.completed(when="2026-12-18T13:00:00Z")
        self.assertEqual(review.reconcile(7, C.head), "pending")
        self.assertEqual(self.writes[-1], C.status("pending", renew=True))
        self.statuses[0]["created_at"] = "2026-12-18T14:00:00Z"
        self.assertEqual(review.reconcile(7, C.head), "unchanged")
        self.completed(dict(CLEAN, has_any_findings=True), when="2026-12-18T13:00:00Z")
        self.assertEqual(review.reconcile(7, C.head), "unchanged")
        self.completed()
        self.assertEqual(review.reconcile(7, C.head), "success")

    def test_first_or_pending_candidate_survives_unavailable_ownership_check(self):
        for prior in (None, "pending"):
            with self.subTest(prior=prior):
                self.writes.clear()
                self.statuses[:] = [dict(C.status(prior), creator=WRITER)] if prior else []
                self.switch_candidate()
                with patch.object(review, "unique_head", side_effect=TimeoutError):
                    self.assertEqual(review.main(), 1)
                self.assertEqual(self.writes, [review.shared_pending(C.head)])
                self.pr["merge_commit_sha"] = C.merge
                self.assertEqual(review.reconcile(7, C.head), "pending")
                self.assertEqual(self.writes[-1], C.status("pending", renew=True))

    def test_switch_seen_before_main_read_timeout_is_retained(self):
        for prior in ("pending", "success", None):
            with self.subTest(prior=prior):
                self.writes.clear()
                self.statuses[:] = [dict(C.status(prior), creator=WRITER)] if prior else []
                self.switch_candidate()
                read = review.read

                def timeout(path):
                    if path == "/git/ref/heads/main" and self.pr["merge_commit_sha"] != C.merge:
                        self.pr["merge_commit_sha"] = C.merge
                        raise TimeoutError
                    return read(path)

                with patch.object(review, "read", side_effect=timeout):
                    self.assertEqual(review.main(), 1)
                self.assertEqual(self.writes, [C.status("pending", renew=True)])
                self.statuses[0]["created_at"] = "2026-12-18T16:00:00Z"
                self.completed()
                self.assertEqual(review.reconcile(7, C.head), "unchanged")

    def test_unavailable_pr_details_require_fresh_list_and_neutral_marker(self):
        self.statuses.append(dict(C.status("success"), creator=WRITER))
        read = review.read

        def timeout(path):
            if path == "/pulls/7":
                raise TimeoutError
            return read(path)

        with patch.object(review, "read", side_effect=timeout):
            self.assertEqual(review.main(), 1)
        self.assertEqual(self.writes, [review.shared_pending(C.head)])
        self.assertEqual(review.reconcile(7, C.head), "pending")
        self.assertEqual(self.writes[-1], C.status("pending", renew=True))

    def test_merge_sha_seen_while_mergeability_unknown_survives_retry(self):
        read = review.read
        for switched_at in (1, 2, 3):
            with self.subTest(switched_at=switched_at):
                self.writes.clear()
                self.statuses[:] = [dict(C.status("success" if switched_at < 3 else "pending"), creator=WRITER)]
                self.completed(when="2026-12-18T13:00:00Z")
                reads = 0

                def transient(path):
                    nonlocal reads
                    if path == "/pulls/7":
                        reads += 1
                        if reads == switched_at:
                            return dict(self.pr, mergeable=None, merge_commit_sha="f" * 40)
                    return read(path)

                with patch.object(review, "read", side_effect=transient):
                    self.assertEqual(review.main(), 1)
                self.assertEqual(self.writes[-1], C.status("pending", renew=True))
                self.statuses[0]["created_at"] = "2026-12-18T14:00:00Z"
                for findings in (False, True):
                    self.completed(dict(CLEAN, has_any_findings=findings), when="2026-12-18T13:00:00Z")
                    self.assertEqual(review.reconcile(7, C.head), "unchanged")
                self.completed()
                self.assertEqual(review.reconcile(7, C.head), "success")

    def test_unavailable_details_compare_retry_listing_with_trusted_prior(self):
        read = review.read
        for merge in (C.merge, "f" * 40):
            with self.subTest(merge=merge):
                self.writes.clear()
                self.statuses[:] = [dict(C.status("pending"), creator=WRITER)]
                listed = dict(self.pr, merge_commit_sha=merge)
                lists = 0

                def transient(path):
                    nonlocal lists
                    if path == "/pulls?state=open&base=main&per_page=100":
                        lists += 1
                        if lists == 2:
                            return [listed]
                    return read(path)

                with patch.dict(self.pr, mergeable=None, merge_commit_sha=None), patch.object(
                        review, "read", side_effect=transient):
                    self.assertEqual(review.main(), 1)
                self.assertEqual(lists, 2)
                self.assertEqual(self.writes, [] if merge == C.merge else [review.shared_pending(C.head)])
                self.assertEqual(review.reconcile(7, C.head), "success" if merge == C.merge else "pending")

    def test_switch_only_visible_in_pr_list_requires_review(self):
        self.statuses[:] = [dict(C.status("success"), creator=WRITER)]
        listed = dict(self.pr, merge_commit_sha="f" * 40)
        with patch.dict(self.data, {"/pulls?state=open&base=main&per_page=100": [listed]}):
            self.assertEqual(review.main(), 1)
        self.assertEqual(self.writes[-1]["state"], "pending")
        self.assertNotEqual(self.writes[-1], C.status("pending"))
        self.assertIn(review.reconcile(7, C.head), ("pending", "unchanged"))
        self.assertEqual(self.writes[-1], C.status("pending", renew=True))

    def test_withdrawal_does_not_assume_ownership_after_list_error(self):
        self.statuses.append(dict(C.status("success"), creator=WRITER))
        with patch.object(review, "receipt", side_effect=TimeoutError), patch.object(
                review, "unique_head", side_effect=TimeoutError):
            self.assertEqual(review.main(), 1)
        self.assertEqual(self.writes, [review.shared_pending(C.head)])
        self.assertEqual(review.reconcile(7, C.head), "pending")
        self.assertEqual(self.writes[-1], C.status("pending", renew=True))

    def test_context_case_cannot_hide_failures_or_renewals(self):
        for creator in (WRITER, OWNER):
            self.statuses[:] = [dict(C.status("failure"), creator=creator, context=review.CONTEXT.lower())]
            self.assertIn(review.reconcile(7, C.head), ("blocked", "local"))
        self.statuses[:] = [dict(C.status("pending", renew=True), creator=WRITER,
                                 context=review.CONTEXT.upper(), created_at="2026-12-18T16:00:00Z")]
        self.completed()
        self.assertEqual(review.reconcile(7, C.head), "unchanged")
        self.assertFalse(self.writes)

    def test_prior_head_between_scans_is_retired_only_for_its_own_pr(self):
        former = "e" * 40
        old = dict(oid=former, status=dict(contexts=[dict(context=review.CONTEXT.lower(), state="SUCCESS")]))
        for field, node in (("commits", dict(commit=old)), ("pushes", dict(beforeCommit=old))):
            for number, state in ((7, "success"), (8, "success"), (7, "failure")):
                with self.subTest(field=field, number=number, state=state):
                    binding = review.Candidate(number, C.base, former, "f" * 40)
                    records = [dict(binding.status(state), creator=WRITER)]
                    writes = []

                    def api(route, payload=None):
                        if route == "graphql" and "beforeCommit" in payload["query"]:
                            cursor = payload["variables"].get(field)
                            if not cursor:
                                page = dict(nodes=[], pageInfo=dict(hasNextPage=True, endCursor="more"))
                                return {"data": {"repository": {"pullRequest": {**self.past, field: page}}}}
                            self.assertEqual(cursor, "more")
                        if route.endswith("/statuses/" + former):
                            writes.append(payload)
                            records.insert(0, dict(payload, id=88, creator=WRITER))
                            return records[0]
                        return self.github(route, payload)

                    with patch.dict(self.past, {field: dict(nodes=[node], pageInfo=dict(hasNextPage=False))}), patch.dict(
                            self.data, {f"/commits/{former}/statuses?per_page=100": records}), patch.object(
                            review, "call", side_effect=api):
                        self.assertEqual(review.main(), 0)
                        self.assertEqual(review.main(), 0)
                    self.assertEqual(writes, [review.shared_pending(former)] if number == 7 and state == "success" else [])

    def test_shared_head_does_not_overwrite_failure(self):
        self.share_head()
        for creator in (WRITER, OWNER):
            self.statuses[:] = [dict(C.status("failure"), creator=creator)]
            self.assertEqual(review.main(), 1)
        self.assertFalse(self.writes)

    def test_first_error_never_overwrites_concurrent_status_or_stale_run(self):
        with patch.dict(os.environ, GITHUB_SHA="e" * 40):
            self.assertEqual(review.main(), 1)
        with patch.object(review, "verify_tree", side_effect=TimeoutError), patch.object(
                review, "latest", side_effect=[None, dict(C.status("failure"), creator=OWNER)]):
            self.assertEqual(review.main(), 1)
        self.assertFalse(self.writes)

    def test_old_actions_failure_requires_fresh_review_not_permanent_block(self):
        old = review.Candidate(8, C.base, C.head, "a" * 40)
        for dirty in (False, True):
            self.statuses[:] = [dict(old.status("failure"), creator=WRITER)]
            self.completed(dict(CLEAN, has_any_findings=dirty))
            self.assertEqual(review.reconcile(7, C.head), "pending")
            self.assertEqual(self.writes[-1], C.status("pending", renew=True))
            self.statuses[0]["created_at"] = "2026-12-18T15:12:00Z"
            self.assertEqual(review.reconcile(7, C.head), "unchanged")
            self.statuses[0]["created_at"] = "2026-12-18T15:00:00Z"
            self.completed()
            self.assertEqual(review.reconcile(7, C.head), "success")

    def test_failure_survives_round_trip_across_pages(self):
        other = review.Candidate(7, C.base, C.head, "a" * 40)
        self.statuses[:] = [dict(other.status("success"), creator=WRITER)] + [dict(context="other")] * 99
        self.data[f"/commits/{C.head}/statuses?per_page=100&page=2"] = [dict(C.status("failure"), creator=WRITER)]
        self.completed()
        self.assertEqual(review.reconcile(7, C.head), "failure")
        self.assertEqual(self.writes, [C.status("failure")])
        self.assertEqual(review.reconcile(7, C.head), "blocked")

    def test_temporary_unknown_merge_preserves_only_trusted_previous_candidate(self):
        for merge in (C.merge, "f" * 40):
            prior = review.Candidate(7, C.base, C.head, merge)
            self.statuses[:] = [dict(prior.status("success"), creator=WRITER)]
            with patch.dict(self.pr, mergeable=None, merge_commit_sha=None):
                self.assertEqual(review.main(), 1)
            self.assertEqual(self.writes[-1], prior.status("pending"))
            self.assertEqual(review.reconcile(7, C.head), "success" if merge == C.merge else "pending")
        bad = dict(C.status("success"), creator=dict(WRITER, id=5))
        self.assertNotEqual(review.suspended(7, C.head, C.base, bad), C.status("pending"))

    def check_security_status(self, security, expected):
        body = summary(security=security)
        self.report["body"] = self.node["body"] = body
        self.assertEqual(review.verdict(body, C.head), expected)
        self.assertEqual(review.reconcile(7, C.head), expected)
        self.assertEqual(self.writes, [C.status(expected)])

    def test_security_review_omitted(self):
        self.check_security_status(OMITTED, "pending")

    def test_security_review_null_revokes_previous_success(self):
        self.statuses.append(dict(C.status("success"), creator=WRITER))
        self.check_security_status(None, "pending")

    def test_security_review_explicitly_disabled(self):
        self.check_security_status(DISABLED, "success")

    def test_security_review_completed_on_current_commit(self):
        self.check_security_status(CLEAN, "success")

    def test_malformed_or_unfinished_security_review_stays_pending(self):
        for bad in ({}, dict(DISABLED, extra=None), {"status": None}, [], False,
                    dict(CLEAN, status=None), dict(DISABLED, has_unresolved_findings=True),
                    dict(CLEAN, status=""), dict(CLEAN, status=1), dict(CLEAN, status="running")):
            self.assertEqual(review.verdict(summary(CLEAN, bad), C.head), "pending")

    def test_temporary_error_can_recover_without_buying_another_review(self):
        self.statuses.append(dict(C.status("success"), creator=WRITER))
        with patch.dict(self.data, {"/issues/7/comments?per_page=100": None}):
            self.assertEqual(review.main(), 1)
        self.assertEqual(self.statuses[0]["state"], "pending")
        self.assertEqual(review.reconcile(7, C.head), "success")

    def test_any_missing_or_incomplete_summary_withdraws_same_candidate_success(self):
        for body in ("", summary(dict(CLEAN, status="running")), summary({})):
            self.report["body"] = self.node["body"] = body
            self.statuses[:] = [dict(C.status("success"), creator=WRITER)]
            self.assertEqual(review.reconcile(7, C.head), "pending")
            self.assertEqual(self.writes[-1], C.status("pending"))

    def test_repeated_full_page_stops(self):
        with patch.object(review, "read", return_value=[self.report] * 100) as read:
            with self.assertRaises(ValueError):
                list(review.pages("/test"))
            self.assertEqual(read.call_count, 2)

    def test_invalid_security_cannot_permanently_block_code_findings(self):
        dirty = dict(CLEAN, has_any_findings=True)
        for security in (OMITTED, None, {}, dict(status=None), dict(CLEAN, status=None),
                         dict(CLEAN, has_any_findings=0), dict(CLEAN, commit_sha=C.base)):
            with self.subTest(security=security):
                self.writes.clear()
                self.statuses.clear()
                self.report["body"] = self.node["body"] = summary(dirty, security)
                self.assertEqual(review.reconcile(7, C.head), "pending")
                self.report["body"] = self.node["body"] = summary()
                self.assertEqual(review.reconcile(7, C.head), "success")
                self.assertEqual(self.writes, [C.status("pending"), C.status("success")])
        for security in (DISABLED, CLEAN):
            self.assertEqual(review.verdict(summary(dirty, security), C.head), "failure")

    def test_security_flag_must_be_boolean(self):
        for flag in (0, "true", None):
            self.assertEqual(review.verdict(summary(CLEAN, dict(CLEAN, has_unresolved_findings=flag)),
                                            C.head), "pending")
        malformed = dict(CLEAN)
        del malformed["has_unresolved_findings"]
        self.assertEqual(review.verdict(summary(CLEAN, malformed), C.head), "pending")
        self.assertEqual(review.verdict(summary(CLEAN, CLEAN), C.head), "success")

    def test_stale_run_never_withdraws_new_success(self):
        self.statuses.append(dict(C.status("success"), creator=WRITER))
        with patch.dict(os.environ, GITHUB_SHA="e" * 40):
            self.assertEqual(review.main(), 1)
        self.assertFalse(self.writes)

    def test_paginate_open_prs_and_statuses_before_withdrawal(self):
        route = "/pulls?state=open&base=main&per_page=100"
        self.data[route] = [dict(self.pr, draft=True, head=dict(self.pr["head"], sha="f" * 40))] * 100
        self.data[route + "&page=2"] = [self.pr]
        self.data[f"/commits/{'f' * 40}/statuses?per_page=100"] = []
        self.statuses[:] = [dict(context="other")] * 100
        self.data[f"/commits/{C.head}/statuses?per_page=100&page=2"] = [dict(C.status("success"), creator=WRITER)]
        self.data["/issues/7/comments?per_page=100"] = None
        self.assertEqual(review.main(), 1)
        self.assertEqual(self.writes[-1]["state"], "pending")

    def test_unchanged_success_rechecks_deleted_receipt(self):
        self.statuses.append(dict(C.status("success"), creator=WRITER))
        receipt = review.receipt

        def delete_after_read(c):
            result = receipt(c)
            self.data["/issues/7/comments?per_page=100"] = []
            return result

        with patch.object(review, "receipt", side_effect=delete_after_read):
            self.assertEqual(review.main(), 1)
        self.assertEqual(self.writes, [C.status("pending")])

    def test_unchanged_success_rechecks_candidate_and_unique_head(self):
        self.statuses.append(dict(C.status("success"), creator=WRITER))
        receipt = review.receipt

        def switch_after_read(c):
            result = receipt(c)
            self.switch_candidate()
            return result

        with patch.object(review, "receipt", side_effect=switch_after_read):
            self.assertEqual(review.main(), 1)
        self.assertEqual(self.writes, [review.candidate(7).status("pending", renew=True)])
        self.pr["merge_commit_sha"] = C.merge
        self.statuses[:] = [dict(C.status("success"), creator=WRITER)]
        with patch.object(review, "unique_head", return_value=False):
            self.assertEqual(review.main(), 1)
        self.assertEqual(self.writes[-1], review.shared_pending(C.head))

    def test_recheck_switch_survives_return_before_withdrawal(self):
        other = review.Candidate(7, C.base, C.head, "f" * 40)
        for prior, sequence in (("success", [C, other]), ("pending", [C, other]),
                                ("pending", [C, C, other]), (None, [C, other])):
            with self.subTest(prior=prior, reads=len(sequence)):
                self.writes.clear()
                self.statuses[:] = [dict(C.status(prior), creator=WRITER)] if prior else []
                self.completed(when="2026-12-18T13:00:00Z")
                with patch.object(review, "candidate", side_effect=sequence):
                    self.assertEqual(review.main(), 1)
                expected = [C.status("success")] if len(sequence) == 3 else []
                self.assertEqual(self.writes, expected + [C.status("pending", renew=True)])
                self.statuses[0]["created_at"] = "2026-12-18T14:00:00Z"
                for findings in (False, True):
                    self.completed(dict(CLEAN, has_any_findings=findings), when="2026-12-18T13:00:00Z")
                    self.assertEqual(review.reconcile(7, C.head), "unchanged")
                self.completed()
                self.assertEqual(review.reconcile(7, C.head), "success")

    def test_recheck_switch_then_unavailable_merge_needs_review(self):
        other = review.Candidate(7, C.base, C.head, "f" * 40)
        self.statuses.append(dict(C.status("success"), creator=WRITER))
        with patch.object(review, "candidate", side_effect=[C, other]), patch.dict(
                self.pr, mergeable=None, merge_commit_sha=None):
            self.assertEqual(review.main(), 1)
        self.assertEqual(self.writes, [review.suspended(7, C.head, C.base, {})])
        self.assertEqual(review.reconcile(7, C.head), "pending")
        self.assertEqual(self.writes[-1], C.status("pending", renew=True))

    def test_evidence_changed_after_write(self):
        valid = review.receipt(C)
        with patch.object(review, "receipt", side_effect=[valid, valid, ("failure", None)]):
            self.assertEqual(review.main(), 1)
        self.assertEqual([s["state"] for s in self.writes], ["success", "pending"])

    def test_paginated_comments_require_one_report(self):
        route = "/issues/7/comments?per_page=100"
        normal = dict(user=OWNER, body="ordinary")
        for first, second, expected in ((0, 1, "success"), (1, 0, "success"), (1, 1, "pending")):
            self.data[route] = [normal] * (100 - first) + [self.report] * first
            self.data[route + "&page=2"] = [self.report] * second
            self.assertEqual(review.receipt(C)[0], expected)

    def test_ineligible_pr_cannot_inherit_another_pr_success(self):
        other = dict(self.pr, number=8, head=dict(self.pr["head"], ref="main"))
        self.statuses.append(dict(C.status("success"), creator=WRITER))
        with patch.dict(self.data, {"/pulls/8": other, "/pulls?state=open&base=main&per_page=100": [other]}):
            self.assertEqual(review.main(), 0)
            self.assertEqual(review.main(), 0)
        self.assertEqual(self.writes, [review.shared_pending(C.head)])
        self.assertEqual(review.reconcile(7, C.head), "pending")
        self.assertEqual(self.writes[-1], C.status("pending", renew=True))

    def test_draft_detail_timeout_rechecks_list_and_only_retires_old_success(self):
        draft = dict(self.pr, number=8, draft=True)
        read = review.read
        route = "/pulls?state=open&base=main&per_page=100"
        for state in ("success", "failure", None):
            with self.subTest(state=state):
                self.writes.clear()
                self.statuses[:] = [dict(C.status(state), creator=WRITER)] if state else []
                lists = 0

                def timeout(path):
                    nonlocal lists
                    if path == "/pulls/8":
                        raise TimeoutError
                    if path == route:
                        lists += 1
                        return [draft]
                    return read(path)

                with patch.object(review, "read", side_effect=timeout):
                    review.main()
                    review.main()
                self.assertGreaterEqual(lists, 4)
                self.assertEqual(self.writes, [review.shared_pending(C.head)] if state == "success" else [])

    def test_draft_fallback_must_confirm_same_pr_source_and_base(self):
        draft = dict(self.pr, draft=True)
        read = review.read
        self.statuses[:] = [dict(C.status("success"), creator=WRITER)]
        for change in (dict(number=8), dict(head=dict(draft["head"], sha="f" * 40)),
                       dict(base=dict(draft["base"], sha="e" * 40))):
            with self.subTest(change=change):
                lists = iter([[draft], [dict(draft, **change)]])

                def timeout(path):
                    if path == "/pulls/7":
                        raise TimeoutError
                    if path == "/pulls?state=open&base=main&per_page=100":
                        return next(lists)
                    return read(path)

                with patch.object(review, "read", side_effect=timeout):
                    self.assertEqual(review.main(), 1)
                self.assertFalse(self.writes)

    def test_ineligible_pr_only_retires_verified_project_records(self):
        self.pr["draft"] = True
        for records in ([], [dict(C.status("failure"), creator=OWNER)],
                        [dict(C.status("success"), creator=dict(WRITER, id=5))],
                        [dict(C.status("success"), creator=WRITER, target_url="other")]):
            self.statuses[:] = records
            self.assertEqual(review.main(), 0)
        self.statuses[:] = [dict(C.status("success"), creator=WRITER)]
        with patch.dict(os.environ, GITHUB_SHA="e" * 40):
            self.assertEqual(review.main(), 1)
        self.assertFalse(self.writes)

    def test_source_change_during_confirmation_retires_only_original_success(self):
        self.statuses.append(dict(C.status("success"), creator=WRITER))
        read = review.read
        details = 0

        def move(path):
            nonlocal details
            if path == "/pulls/7":
                details += 1
                if details == 2:
                    self.pr["head"]["sha"] = "e" * 40
            return read(path)

        with patch.object(review, "read", side_effect=move):
            self.assertEqual(review.main(), 1)
        self.assertEqual(self.writes, [review.shared_pending(C.head)])
        self.pr["head"]["sha"] = C.head
        self.assertEqual(review.reconcile(7, C.head), "pending")
        self.assertEqual(self.writes[-1], C.status("pending", renew=True))

    def test_transient_ownership_changes_in_uniqueness_check_force_renewal(self):
        read = review.read
        for changed in ([], [dict(self.pr, draft=True)],
                        [dict(self.pr, head=dict(self.pr["head"], sha="e" * 40))]):
            with self.subTest(change=changed):
                self.writes.clear()
                self.statuses[:] = [dict(C.status("success"), creator=WRITER)]
                lists = 0

                def transient(path):
                    nonlocal lists
                    if path == "/pulls?state=open&base=main&per_page=100":
                        lists += 1
                        if lists == 2:
                            return changed
                    return read(path)

                with patch.object(review, "read", side_effect=transient):
                    self.assertEqual(review.main(), 1)
                self.assertEqual(self.writes, [review.shared_pending(C.head)])
                self.assertEqual(review.reconcile(7, C.head), "pending")
                self.assertEqual(self.writes[-1], C.status("pending", renew=True))

    def test_draft_transition_never_inherits_another_pr_success(self):
        for draft in (False, True):
            with self.subTest(listed_draft=draft):
                self.writes.clear()
                self.statuses[:] = [dict(C.status("success"), creator=WRITER)]
                listed = dict(self.pr, number=8, draft=draft)
                current = dict(listed, draft=not draft)
                with patch.dict(self.data, {"/pulls/8": current, "/pulls?state=open&base=main&per_page=100": [listed]}):
                    self.assertEqual(review.main(), 0 if draft else 1)
                self.assertEqual(self.writes, [review.shared_pending(C.head)])

    def test_moved_draft_does_not_hide_other_pr_using_same_head(self):
        self.statuses.append(dict(C.status("success"), creator=WRITER))
        first, other = (dict(self.pr, draft=True, number=n) for n in (8, 9))
        moved = dict(first, head=dict(first["head"], sha="e" * 40))
        with patch.dict(self.data, {"/pulls/8": moved, "/pulls/9": other,
                                    f"/commits/{'e' * 40}/statuses?per_page=100": [],
                                    "/pulls?state=open&base=main&per_page=100": [first, other]}):
            self.assertEqual(review.main(), 0)
        self.assertEqual(self.writes, [review.shared_pending(C.head)])

    def test_retirement_uses_latest_source_after_round_trip(self):
        self.statuses.append(dict(C.status("success"), creator=WRITER))
        other = dict(self.pr, number=8)
        moved = dict(other, head=dict(other["head"], sha="e" * 40), merge_commit_sha="f" * 40)
        details = iter([moved, moved, other])
        read = review.read

        def change_source(path):
            return next(details) if path == "/pulls/8" else read(path)

        with patch.dict(self.data, {"/pulls?state=open&base=main&per_page=100": [other]}), patch.object(
                review, "read", side_effect=change_source):
            self.assertEqual(review.main(), 1)
        self.assertEqual(self.writes, [review.shared_pending(C.head)])

    def test_concurrent_failure_between_final_read_and_post_wins(self):
        for writer in (OWNER, WRITER):
            for lost in (False, True):
                with self.subTest(writer=writer["login"], lost=lost):
                    self.writes.clear()
                    self.statuses.clear()

                    def insert_failure(route, payload=None):
                        if payload and payload.get("state") == "success":
                            self.statuses.insert(0, dict(C.status("failure"), id=44, creator=writer))
                            saved = self.github(route, payload)
                            if lost:
                                raise TimeoutError
                            return saved
                        return self.github(route, payload)

                    with patch.object(review, "call", side_effect=insert_failure):
                        self.assertEqual(review.main(), 1)
                    self.assertEqual([s["state"] for s in self.writes], ["success", "failure"])
                    self.assertIn(review.reconcile(7, C.head), ("local", "blocked"))

    def test_concurrent_renewal_cannot_be_hidden_by_success(self):
        def insert_marker(route, payload=None):
            if payload and payload.get("state") == "success":
                self.statuses.insert(0, dict(C.status("pending", renew=True), id=44, creator=WRITER,
                                             created_at="2026-12-18T16:00:00Z"))
            return self.github(route, payload)

        self.completed()
        with patch.object(review, "call", side_effect=insert_marker):
            self.assertEqual(review.main(), 1)
        self.assertEqual(self.writes[-1], C.status("pending", renew=True))
        self.assertEqual(review.reconcile(7, C.head), "unchanged")

    def test_unconfirmed_new_source_cannot_replace_first_confirmed_candidate(self):
        read = review.read
        moved = dict(self.pr, head=dict(self.pr["head"], sha="e" * 40),
                     mergeable=None, merge_commit_sha="f" * 40)
        details = 0

        def swap(path):
            nonlocal details
            if path == "/pulls/7":
                details += 1
                if details > 1:
                    return moved
            return read(path)

        with patch.object(review, "read", side_effect=swap):
            self.assertEqual(review.main(), 1)
        self.assertEqual(self.writes, [review.shared_pending(C.head)])
        self.switch_candidate()
        self.assertEqual(review.reconcile(7, C.head), "pending")
        self.assertEqual(self.writes[-1], review.candidate(7).status("pending", renew=True))

    def test_first_unconfirmed_candidate_recovers_during_withdrawal(self):
        read = review.read
        for merge in (None, C.merge):
            with self.subTest(merge=merge):
                self.writes.clear()
                self.statuses.clear()
                details = 0

                def recover(path):
                    nonlocal details
                    if path == "/pulls/7":
                        details += 1
                        if details == 1:
                            return dict(self.pr, mergeable=None, merge_commit_sha=merge)
                    return read(path)

                with patch.object(review, "read", side_effect=recover):
                    self.assertEqual(review.main(), 1)
                self.assertEqual(self.writes, [C.status("pending", renew=True)])
                self.statuses[0]["created_at"] = "2026-12-18T14:00:00Z"
                for findings in (False, True):
                    self.completed(dict(CLEAN, has_any_findings=findings), when="2026-12-18T13:00:00Z")
                    self.assertEqual(review.reconcile(7, C.head), "unchanged")
                self.completed()
                self.assertEqual(review.reconcile(7, C.head), "success")

    def test_first_error_then_source_moves_retains_unbound_review_requirement(self):
        def timeout(c):
            self.pr["head"]["sha"] = "e" * 40
            raise TimeoutError

        with patch.object(review, "receipt", side_effect=timeout):
            self.assertEqual(review.main(), 1)
        self.assertEqual(self.writes, [review.shared_pending(C.head)])
        self.pr["head"]["sha"] = C.head
        new = self.switch_candidate()
        self.completed(when="2026-12-18T13:00:00Z")
        self.assertEqual(review.reconcile(7, C.head), "pending")
        self.assertEqual(self.writes[-1], new.status("pending", renew=True))
        self.statuses[0]["created_at"] = "2026-12-18T14:00:00Z"
        for findings in (False, True):
            self.completed(dict(CLEAN, has_any_findings=findings), when="2026-12-18T13:00:00Z")
            self.assertEqual(review.reconcile(7, C.head), "unchanged")
        self.completed()
        self.assertEqual(review.reconcile(7, C.head), "success")

    def test_return_to_same_commit_between_scans_uses_pr_timeline(self):
        self.completed(when="2026-12-18T13:00:00Z")
        self.assertEqual(review.reconcile(7, C.head), "success")
        # The branch moved away and back while this commit's status history did not change.
        self.timeline["timelineItems"]["nodes"] = [dict(createdAt="2026-12-18T14:00:00Z")]
        self.assertEqual(review.reconcile(7, C.head), "pending")
        self.completed(dict(CLEAN, has_any_findings=True), when="2026-12-18T13:00:00Z")
        self.assertEqual(review.reconcile(7, C.head), "unchanged")
        self.completed()
        self.assertEqual(review.reconcile(7, C.head), "success")

    def test_force_away_and_fast_forward_back_needs_review_after_return(self):
        for target in (None, dict(oid="e" * 40)):
            for prior in ("success", "pending", None):
                for finding in (False, True):
                    with self.subTest(target=target, prior=prior, finding=finding):
                        self.statuses.clear()
                        if prior:
                            self.statuses.append(dict(C.status(prior, renew=prior == "pending"), creator=WRITER,
                                                      created_at="2026-12-18T13:00:00Z"))
                        # Rewind at 14:00, old review completes at 14:05, fast-forward back at 14:10.
                        self.timeline["lastForce"]["nodes"] = [
                            dict(createdAt="2026-12-18T14:00:00Z", afterCommit=target)]
                        self.timeline["timelineItems"]["nodes"] = [dict(createdAt="2026-12-18T14:01:00Z")]
                        self.completed(dict(CLEAN, has_any_findings=finding), when="2026-12-18T14:05:00Z")
                        self.assertEqual(review.reconcile(7, C.head), "pending")
                        self.assertEqual(self.writes[-1], C.status("pending", renew=True))
                        self.statuses[0]["created_at"] = "2026-12-18T14:11:00Z"
                        self.assertEqual(review.reconcile(7, C.head), "unchanged")
                        self.completed()
                        self.assertEqual(review.reconcile(7, C.head), "success")
                        self.assertEqual(review.reconcile(7, C.head), "unchanged")

    def test_return_marker_precedes_first_available_summary(self):
        self.timeline["lastForce"]["nodes"] = [dict(createdAt="2026-12-18T14:00:00Z", afterCommit=dict(oid=C.base))]
        self.timeline["timelineItems"]["nodes"] = [dict(createdAt="2026-12-18T14:00:00Z")]
        for reports in ([], [self.report] * 2, [dict(self.report, performed_via_github_app=None)]):
            with self.subTest(count=len(reports)):
                self.statuses.clear()
                self.writes.clear()
                with patch.dict(self.data, {"/issues/7/comments?per_page=100": reports}):
                    self.assertEqual(review.reconcile(7, C.head), "pending")
                    self.assertEqual(self.writes, [C.status("pending", renew=True)])
                    self.statuses[0]["created_at"] = "2026-12-18T14:10:00Z"
                    self.assertEqual(review.reconcile(7, C.head), "unchanged")
                self.completed(when="2026-12-18T14:15:00Z")
                self.assertEqual(review.reconcile(7, C.head), "success")
                self.assertEqual(len(self.writes), 2)

    def test_force_to_current_head_has_known_return_time(self):
        self.timeline["lastForce"]["nodes"] = [
            dict(createdAt="2026-12-18T14:00:00Z", afterCommit=dict(oid=C.head))]
        self.completed(when="2026-12-18T13:59:59Z")
        self.assertEqual(review.reconcile(7, C.head), "pending")
        self.assertEqual(self.writes[-1], C.status("pending"))
        self.completed()
        self.assertEqual(review.reconcile(7, C.head), "success")

    def test_timeline_and_candidate_markers_both_apply(self):
        self.statuses.append(dict(C.status("pending", renew=True), creator=WRITER,
                                  created_at="2026-12-18T16:00:00Z"))
        self.timeline["timelineItems"]["nodes"] = [dict(createdAt="2026-12-18T14:00:00Z")]
        self.completed()
        self.assertEqual(review.reconcile(7, C.head), "unchanged")
        self.completed(when="2026-12-18T16:00:01Z")
        self.assertEqual(review.reconcile(7, C.head), "success")

    def test_graphql_temporary_unknown_does_not_move_renewal_or_require_extra_review(self):
        for renewed in (False, True):
            with self.subTest(renewed=renewed):
                self.writes.clear()
                previous = C.status("pending", renew=True) if renewed else C.status("success")
                self.statuses[:] = [dict(previous, creator=WRITER, created_at="2026-12-18T14:00:00Z")]
                self.completed()
                with patch.dict(self.timeline, potentialMergeCommit=None):
                    self.assertEqual(review.main(), 0)
                    self.assertEqual(review.main(), 0)
                self.assertEqual(self.writes, [] if renewed else [C.status("pending")])
                self.assertEqual(review.reconcile(7, C.head), "success")

    def test_conflicting_candidate_apis_do_not_repeat_renewals(self):
        self.statuses[:] = [dict(C.status("success"), creator=WRITER)]
        with patch.dict(self.timeline, potentialMergeCommit=dict(oid="f" * 40)):
            self.assertEqual(review.main(), 1)
            self.assertEqual(review.main(), 1)
        self.assertEqual(self.writes, [review.shared_pending(C.head)])
        self.assertEqual(review.reconcile(7, C.head), "pending")
        self.assertEqual(self.writes[-1], C.status("pending", renew=True))

    def test_timeline_must_be_complete_and_bound_to_current_pr(self):
        for change in (dict(headRefOid="f" * 40), dict(baseRefOid="f" * 40), dict(timelineItems=None),
                       dict(isDraft=True), dict(state="CLOSED"), dict(potentialMergeCommit=None),
                       dict(potentialMergeCommit=dict(oid="f" * 40)),
                       dict(timelineItems=dict(nodes=None)), dict(timelineItems=dict(nodes=[None])),
                       dict(lastForce=dict(nodes=None)), dict(lastForce=dict(nodes=[None])),
                       dict(timelineItems=dict(nodes=[dict(createdAt="bad")]))):
            with self.subTest(change=change), patch.dict(self.timeline, change):
                self.statuses[:] = [dict(C.status("success"), creator=WRITER)]
                review.main()
                self.assertEqual(self.statuses[0]["state"], "pending")

    def test_repeated_unconfirmed_detail_does_not_move_existing_renewal(self):
        read = review.read
        marker = dict(C.status("pending", renew=True), creator=WRITER, created_at="2026-12-18T14:00:00Z")
        self.statuses.append(marker)
        self.completed()
        details = 0

        def uncertain(path):
            nonlocal details
            if path == "/pulls/7":
                details += 1
                if details == 1:
                    return dict(self.pr, mergeable=None, merge_commit_sha="f" * 40)
            return read(path)

        for _ in range(2):
            details = 0
            with patch.object(review, "read", side_effect=uncertain):
                self.assertEqual(review.main(), 1)
        self.assertEqual(self.writes, [])
        self.assertEqual(review.reconcile(7, C.head), "success")

    def test_unconfirmed_alternate_across_runs_does_not_supersede_prior_renewal(self):
        marker = dict(C.status("pending", renew=True), creator=WRITER, created_at="2026-12-18T14:00:00Z")
        self.statuses.append(marker)
        self.completed()
        with patch.dict(self.pr, mergeable=None, merge_commit_sha="f" * 40):
            self.assertEqual(review.main(), 1)
            self.assertEqual(review.main(), 1)
        self.assertFalse(self.writes)
        self.assertEqual(review.reconcile(7, C.head), "success")
        self.statuses[:] = [marker]
        new = self.switch_candidate()
        self.assertEqual(review.reconcile(7, C.head), "pending")
        self.assertEqual(self.writes[-1], new.status("pending", renew=True))

    def test_confirmed_round_trip_still_invalidates_an_older_renewal(self):
        self.statuses.append(dict(C.status("pending", renew=True), creator=WRITER,
                                  created_at="2026-12-18T14:00:00Z"))
        self.completed()
        other = review.Candidate(7, C.base, C.head, "f" * 40)
        with patch.object(review, "candidate", side_effect=[C, other]):
            self.assertEqual(review.main(), 1)
        self.assertEqual(self.writes, [C.status("pending", renew=True)])
        self.statuses[0]["created_at"] = "2026-12-18T16:00:00Z"
        self.assertEqual(review.reconcile(7, C.head), "unchanged")

    def test_transient_list_only_discrepancy_during_success_preserves_review_time(self):
        read = review.read
        for conflict_at in (1, 2, 3):
            with self.subTest(conflict_at=conflict_at):
                self.writes.clear()
                self.statuses[:] = [dict(C.status("pending", renew=True), creator=WRITER,
                                        created_at="2026-12-18T14:00:00Z")]
                self.completed()
                calls = 0

                def inconsistent(path):
                    nonlocal calls
                    if path == "/pulls?state=open&base=main&per_page=100":
                        calls += 1
                        if calls == conflict_at:
                            return [dict(self.pr, merge_commit_sha="f" * 40)]
                    return read(path)

                with patch.object(review, "read", side_effect=inconsistent):
                    self.assertEqual(review.main(), 1)
                self.assertEqual(self.statuses[0]["state"], "pending")
                self.assertNotIn(C.status("pending", renew=True), self.writes)
                self.assertEqual(review.reconcile(7, C.head), "success")

    def test_inconsistent_listing_does_not_keep_moving_review_time(self):
        marker = dict(C.status("pending", renew=True), creator=WRITER, created_at="2026-12-18T14:00:00Z")
        self.statuses.append(marker)
        read = review.read
        count = 0

        def inconsistent(path):
            nonlocal count
            if path == "/pulls?state=open&base=main&per_page=100":
                count += 1
                if count % 2:
                    return [dict(self.pr, merge_commit_sha="f" * 40)]
            return read(path)

        with patch.object(review, "read", side_effect=inconsistent):
            for _ in range(3):
                count = 0
                self.assertEqual(review.main(), 1)
        self.assertLessEqual(len(self.writes), 1)
        self.assertNotIn(C.status("pending", renew=True), self.writes)

    def test_initial_list_timeout_uses_open_issues_only_to_withdraw(self):
        read = review.read

        def timeout(path):
            if path == "/pulls?state=open&base=main&per_page=100":
                raise TimeoutError
            if path == "/issues?state=open&per_page=100":
                return [dict(number=3), dict(number=7, pull_request=dict(url="unused"))]
            return read(path)

        for prior in ("success", "failure", None):
            with self.subTest(prior=prior):
                self.writes.clear()
                self.statuses[:] = [dict(C.status(prior), creator=WRITER)] if prior else []
                with patch.object(review, "read", side_effect=timeout):
                    self.assertEqual(review.main(), 1)
                    self.assertEqual(review.main(), 1)
                self.assertEqual(self.writes, [] if prior == "failure" else [review.shared_pending(C.head)])

    def test_unchanged_success_detects_deletion_during_ownership_check(self):
        self.statuses.append(dict(C.status("success"), creator=WRITER))

        def delete(c, prior=None, **kwargs):
            self.data["/issues/7/comments?per_page=100"] = []
            return True

        with patch.object(review, "unique_head", side_effect=delete):
            self.assertEqual(review.main(), 1)
        self.assertEqual(self.writes, [C.status("pending")])

    def test_issue_fallback_keeps_first_observation_if_source_moves(self):
        read = review.read
        moved = dict(self.pr, head=dict(self.pr["head"], sha="e" * 40))
        details = 0

        def timeout(path):
            nonlocal details
            if path == "/pulls?state=open&base=main&per_page=100":
                raise TimeoutError
            if path == "/issues?state=open&per_page=100":
                return [dict(number=7, pull_request=dict(url="unused"))]
            if path == "/pulls/7":
                details += 1
                return self.pr if details == 1 else moved
            return read(path)

        with patch.object(review, "read", side_effect=timeout):
            self.assertEqual(review.main(), 1)
        self.assertEqual(self.writes, [review.shared_pending(C.head)])
        self.switch_candidate()
        self.assertEqual(review.reconcile(7, C.head), "pending")
        self.assertEqual(self.writes[-1], review.candidate(7).status("pending", renew=True))

    def check_move(self, path, prior, binding, state, expected, *, missing=False):
        new = review.Candidate(7, C.base, "e" * 40, "f" * 40)
        moved = dict(self.pr, head=dict(self.pr["head"], sha=new.head),
                     mergeable=None if missing else True, merge_commit_sha=None if missing else new.merge)
        listed = dict(self.pr, draft=path != "ready")
        other = dict(listed, number=9)
        self.writes.clear()
        self.statuses[:] = [dict(C.status(prior), creator=WRITER)] if prior and prior != "timeout" else []
        latest = [dict(binding.status(state, renew=state == "pending"), creator=WRITER)]
        writes = []
        snapshots = [listed] if path == "issues" else []
        route = "/pulls?state=open&base=main&per_page=100"

        def api(url, payload=None):
            if prior == "timeout" and url.endswith(f"/commits/{C.head}/statuses?per_page=100"):
                raise TimeoutError
            if path == "issues" and url.endswith(route):
                raise TimeoutError
            if snapshots and url.endswith("/pulls/7"):
                return snapshots.pop()
            if url == f"repos/{review.ORG}/statuses/{new.head}":
                writes.append(payload)
                latest.insert(0, dict(payload, id=55, creator=WRITER))
                return latest[0]
            return self.github(url, payload)

        data = {route: [other, listed] if path == "shared" else [listed],
                "/pulls/9": other, "/pulls/7": moved,
                "/issues?state=open&per_page=100": [dict(number=7, pull_request=dict(url="unused"))],
                f"/commits/{new.head}/statuses?per_page=100": latest}
        with patch.dict(self.data, data), patch.object(review, "call", side_effect=api):
            result = review.main()
        self.assertEqual(self.writes, [review.shared_pending(C.head)] if prior == "success" else [])
        self.assertEqual(writes, expected)
        self.assertEqual(result, int(path in ("ready", "issues") or prior == "timeout"))

    def test_head_move_retires_mismatched_records_on_both_commits(self):
        new = review.Candidate(7, C.base, "e" * 40, "f" * 40)
        other = review.Candidate(8, new.base, new.head, new.merge)
        for path in ("ready", "draft", "shared", "issues"):
            for binding, state, retire_new in ((other, "success", True), (new, "success", False),
                                              (other, "failure", False), (new, "failure", False)):
                with self.subTest(path=path, pr=binding.number, state=state):
                    expected = [] if state == "failure" else [
                        review.shared_pending(new.head) if retire_new else new.status("pending")]
                    self.check_move(path, "success", binding, state, expected)

    def test_moved_draft_checks_new_head_without_old_success(self):
        other = review.Candidate(8, C.base, "e" * 40, "f" * 40)
        for path in ("draft", "shared", "issues"):
            for prior in (None, "failure", "timeout"):
                with self.subTest(path=path, prior=prior):
                    self.check_move(path, prior, other, "success", [review.shared_pending(other.head)])

    def test_moved_head_missing_candidate_preserves_renewal(self):
        new = review.Candidate(7, C.base, "e" * 40, "f" * 40)
        for path in ("ready", "draft", "issues"):
            with self.subTest(path=path):
                self.check_move(path, "success", new, "pending", [], missing=True)
                self.check_move(path, "success", new, "success", [new.status("pending")], missing=True)

    def test_replacement_follows_further_moves_even_when_intermediate_status_is_unavailable(self):
        middle, final = "e" * 40, "f" * 40
        other = review.Candidate(8, C.base, final, C.merge)
        for prior in (None, "failure", "timeout"):
            for state in ("success", "failure"):
                with self.subTest(prior=prior, state=state):
                    self.statuses.clear()
                    self.writes.clear()
                    records = {middle: [dict(C.status("failure"), creator=OWNER)] if prior == "failure" else [],
                               final: [dict(other.status(state), creator=WRITER)]}
                    calls, posts = [], []

                    def api(url, payload=None):
                        if url.endswith("/pulls/7"):
                            head = middle if len(calls) < 3 else final
                            calls.append(head)
                            return dict(self.pr, head=dict(self.pr["head"], sha=head))
                        for head, items in records.items():
                            if url.endswith(f"/commits/{head}/statuses?per_page=100"):
                                if head == middle and prior == "timeout":
                                    raise TimeoutError
                                return copy.deepcopy(items)
                            if url.endswith(f"/statuses/{head}"):
                                posts.append((head, payload))
                                items.insert(0, dict(payload, creator=WRITER, id=len(posts)))
                                return items[0]
                        return self.github(url, payload)

                    with patch.object(review, "call", side_effect=api):
                        self.assertEqual(review.main(), 1)
                    self.assertEqual([v for sha, v in posts if sha == final],
                                     [review.shared_pending(final)] if state == "success" else [])
                    if prior:
                        self.assertFalse(any(sha == middle for sha, _ in posts))

    def test_unstable_source_stops_after_bounded_rechecks(self):
        calls = []

        def moving(path):
            if path == "/pulls/7":
                calls.append(path)
                self.assertLess(len(calls), 12)
                return dict(self.pr, head=dict(self.pr["head"], sha=f"{len(calls):040x}"))
            if path.startswith("/commits/"):
                return [dict(C.status("failure"), creator=OWNER)]
            raise AssertionError(path)

        with patch.object(review, "read", side_effect=moving), self.assertRaises(ValueError):
            review.retire(self.pr)
        self.assertTrue(3 <= len(calls) < 12)
        self.assertFalse(self.writes)

    def test_confirmation_observations_follow_the_replacement_source(self):
        new = review.Candidate(7, C.base, "e" * 40, "f" * 40)
        moved = dict(self.pr, head=dict(self.pr["head"], sha=new.head), merge_commit_sha=new.merge)
        for turn in (2, 3):  # before and after posting success for the original source
            for state in ("success", "pending", "failure"):
                with self.subTest(turn=turn, prior=state):
                    self.statuses.clear()
                    self.writes.clear()
                    latest = [dict(new.status(state, renew=state == "pending"), creator=WRITER,
                                   created_at="2026-12-18T12:00:00Z")]
                    calls = 0
                    writes = []

                    def api(url, payload=None):
                        nonlocal calls
                        if url.endswith("/pulls/7"):
                            calls += 1
                            if calls == turn:
                                return dict(moved, merge_commit_sha="1" * 40)
                            if calls > turn:
                                return moved
                        if url == f"repos/{review.ORG}/statuses/{new.head}":
                            writes.append(payload)
                            latest.insert(0, dict(payload, id=88, creator=WRITER))
                            return latest[0]
                        return self.github(url, payload)

                    with patch.dict(self.data, {f"/commits/{new.head}/statuses?per_page=100": latest}), patch.object(
                            review, "call", side_effect=api):
                        self.assertEqual(review.main(), 1)
                    self.assertEqual(self.writes[-1], review.shared_pending(C.head))
                    self.assertEqual(writes, [] if state == "failure" else [review.shared_pending(new.head)])

    def test_returning_source_cannot_hide_an_observed_candidate_switch(self):
        stale = dict(self.pr, head=dict(self.pr["head"], sha="e" * 40))
        changed = dict(self.pr, merge_commit_sha="f" * 40)
        read = review.read
        for turn in range(1, 5):
            for prior in ("success", "pending"):
                with self.subTest(turn=turn, prior=prior):
                    self.statuses[:] = [dict(C.status(prior, renew=prior == "pending"), creator=WRITER,
                                           created_at="2026-12-18T12:00:00Z")]
                    self.writes.clear()
                    calls = 0

                    def transient(path):
                        nonlocal calls
                        if path == "/pulls/7":
                            calls += 1
                            if calls == turn:
                                return changed
                        return read(path)

                    with patch.dict(self.data, {"/pulls?state=open&base=main&per_page=100": [stale],
                                                f"/commits/{'e' * 40}/statuses?per_page=100": []}), patch.object(
                            review, "read", side_effect=transient):
                        self.assertEqual(review.main(), 1)
                    self.assertEqual(self.writes, [review.shared_pending(C.head)])
                    self.completed(when="2026-12-18T13:00:00Z")
                    self.assertEqual(review.reconcile(7, C.head), "pending")
                    self.assertEqual(self.writes[-1], C.status("pending", renew=True))

    def test_first_replacement_rejects_late_summary_after_candidate_switch(self):
        for draft in (False, True):
            for findings in (False, True):
                with self.subTest(draft=draft, findings=findings):
                    self.pr["merge_commit_sha"] = C.merge
                    self.statuses.clear()
                    self.writes.clear()
                    stale = dict(self.pr, draft=draft, head=dict(self.pr["head"], sha="e" * 40))
                    with patch.dict(self.data, {"/pulls?state=open&base=main&per_page=100": [stale],
                                                f"/commits/{'e' * 40}/statuses?per_page=100": []}):
                        self.assertEqual(review.main(), int(not draft))
                        self.assertEqual(review.main(), int(not draft))
                    new = self.switch_candidate()
                    self.completed(dict(CLEAN, has_any_findings=findings), when="2026-12-18T13:00:00Z")
                    self.assertEqual(review.main(), 0)
                    self.assertEqual(self.writes, [review.shared_pending(C.head), new.status("pending", renew=True)])
                    self.statuses[0]["created_at"] = "2026-12-18T14:00:00Z"
                    self.assertEqual(review.reconcile(7, C.head), "unchanged")
                    self.completed()
                    self.assertEqual(review.reconcile(7, C.head), "success")

    def test_replacement_keeps_first_observation_if_old_status_unavailable(self):
        stale = dict(self.pr, head=dict(self.pr["head"], sha="e" * 40))
        with patch.dict(self.data, {"/pulls?state=open&base=main&per_page=100": [stale]}):
            self.assertEqual(review.main(), 1)
        self.assertEqual(self.writes, [review.shared_pending(C.head)])
        self.assertEqual(review.reconcile(7, C.head), "pending")
        self.assertEqual(self.writes[-1], C.status("pending", renew=True))

    def test_first_replacement_does_not_register_an_ineligible_source(self):
        stale = dict(self.pr, draft=True, head=dict(self.pr["head"], sha="e" * 40))
        with patch.dict(self.data, {"/pulls?state=open&base=main&per_page=100": [stale],
                                    f"/commits/{'e' * 40}/statuses?per_page=100": []}):
            for change in (dict(draft=True), dict(user=dict(OWNER, id=4))):
                with patch.dict(self.pr, change):
                    self.assertEqual(review.main(), 0)
        self.assertFalse(self.writes)

    def test_complete_security_review_requires_full_commit(self):
        for sha in ("", C.head[:7], None, "z" * 40):
            bad = dict(CLEAN, commit_sha=sha, has_unresolved_findings=True)
            self.assertEqual(review.verdict(summary(CLEAN, bad), C.head), "pending")
        del bad["commit_sha"]
        self.assertEqual(review.verdict(summary(CLEAN, bad), C.head), "pending")
        self.assertEqual(review.verdict(summary(CLEAN, dict(bad, commit_sha=C.base)), C.head), "pending")

    def test_single_new_receipt_restores_withdrawn_candidate(self):
        self.statuses[:] = [dict(C.status("success"), creator=WRITER)]
        review.withdraw(self.pr)
        self.assertEqual(self.writes[-1], C.status("pending"))
        self.statuses[0]["created_at"] = "2026-12-18T14:00:00Z"
        self.completed()
        self.assertEqual(review.reconcile(7, C.head), "success")

    def test_no_write_when_inputs_change(self):
        for name, responses in [("candidate", [C, review.Candidate(7, C.base, C.head, "e" * 40)]),
                                ("receipt", [review.receipt(C), ("pending", None)]),
                                ("history", [[], [dict(C.status("failure"), creator=OWNER)]])]:
            with patch.object(review, name, side_effect=responses), self.assertRaises(ValueError):
                review.reconcile(7, C.head)
        self.assertFalse(self.writes)
