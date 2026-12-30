"""离线模拟官方 Codex 摘要、合并候选与提交状态。"""

import copy
from itertools import chain, cycle, product, repeat
import json
import os
import unittest
from contextlib import contextmanager
from unittest.mock import DEFAULT, patch

from scripts import verify_codex as review


C = review.Candidate(7, "a" * 40, "b" * 40, "c" * 40)
MOVED = review.Candidate(7, C.base, "e" * 40, "f" * 40)
OTHER_MOVED = review.Candidate(8, MOVED.base, MOVED.head, MOVED.merge)
ALTERNATE = review.Candidate(7, C.base, C.head, "f" * 40)
OTHER_PR = review.Candidate(8, C.base, C.head, C.merge)
STATUS_PAGE_TWO = f"/commits/{C.head}/statuses?per_page=100&page=2"
OPEN_ISSUES = "/issues?state=open&per_page=100"
OWNER = dict(id=304774077, login="shiyi-log", type="User")
WRITER = dict(id=41898282, login="github-actions[bot]", type="Bot")
CLEAN = dict(commit_sha=C.head, status="completed", has_any_findings=False, has_unresolved_findings=False)
DISABLED = dict(commit_sha=None, status=None, has_any_findings=None, has_unresolved_findings=None)
DETAIL = "/pulls/7"
PULLS = "/pulls?state=open&base=main&per_page=100"
COMMENTS = "/issues/7/comments?per_page=100"
OMITTED = object()
NOON = "2026-12-18T12:00:00Z"
AFTER_REVIEW = "2026-12-18T15:12:00Z"
EARLY, CUTOFF, LATE = (f"2026-12-18T{hour}:00:00Z" for hour in (13, 14, 16))


def mock_review(method, effect):
    return patch.object(review, method, side_effect=effect)


def mock_reads(handler):
    return mock_review("read", handler)


def scripted_reads(routes):
    """Consume each route's responses in order. DEFAULT uses the regular fixture."""
    read = review.read

    def dispatch(path):
        if path in routes:
            response = next(routes[path])
            if response is TimeoutError:
                raise TimeoutError
            if callable(response):
                response = response()
            if response is not DEFAULT:
                return response
        return read(path)

    return mock_reads(dispatch)


def read_once(route, occurrence, response):
    sequence = chain(repeat(DEFAULT, occurrence - 1), [response], repeat(DEFAULT))
    return scripted_reads({route: sequence})


def mock_calls(handler):
    return mock_review("call", handler)


def status_path(head):
    return f"/commits/{head}/statuses?per_page=100"


def saved(state="success", writer=WRITER, *, candidate=C, renew=False, **fields):
    return dict(candidate.status(state, renew), creator=writer, **fields)


def renewal(when=CUTOFF, **fields):
    return saved("pending", renew=True, created_at=when, **fields)


def summary(code=CLEAN, security=DISABLED):
    payload = {"code_review": code}
    if security is not OMITTED:
        payload["security_review"] = security
    data = json.dumps(payload, separators=(",", ":"))
    return ("<!-- codex-pull-request-review-summary -->\n"
            f"<!-- codex-review-state:v1 {data} -->\n\n<details>Codex Review Summary</details>")


class GitHubTests(unittest.TestCase):
    def test_scan_budget_stops_before_call(self):
        with patch.dict(os.environ, GH_TOKEN="offline"), patch.object(review, "remaining", 1), \
                patch("subprocess.run") as run:
            run.return_value.stdout = "{}"
            review.read(DETAIL)
            with self.assertRaises(ValueError):
                review.read(PULLS)
            run.assert_called_once()
            with patch.object(review, "deadline", 26), patch.object(review, "monotonic", return_value=0), \
                    patch.object(review, "remaining", 20):
                with review.hold_back(14, 25):
                    review.read(COMMENTS)
                self.assertLessEqual(run.call_args.kwargs["timeout"], 1)

    def test_cli_receives_only_required_environment(self):
        with patch.dict(os.environ, GH_TOKEN="offline", OTHER="unrelated"), \
                patch("subprocess.run") as run:
            run.return_value.stdout = "{}"
            self.assertEqual(review.read(DETAIL), {})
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
            "": repo, PULLS: [self.pr], DETAIL: self.pr,
            "/git/ref/heads/main": dict(object=dict(sha=C.base)),
            f"/compare/{C.base}...{C.head}?per_page=1": self.delta,
            f"/git/commits/{C.merge}": self.merge, f"/git/commits/{C.head}": dict(sha=C.head, tree=dict(sha="d" * 40)),
            COMMENTS: [self.report], status_path(C.head): self.statuses,
        }
        for stub in (mock_calls(self.github), patch("builtins.print"),
                     patch.dict(os.environ, GITHUB_REPOSITORY=review.ORG, GITHUB_REF="refs/heads/main",
                                GITHUB_REPOSITORY_ID="1503368162", GITHUB_SHA=C.base,
                                GITHUB_EVENT_NAME="issue_comment", GITHUB_RUN_NUMBER="1", GH_TOKEN="offline")):
            stub.start()
            self.addCleanup(stub.stop)

    def pr_at(self, head, **fields):
        return dict(self.pr, head=dict(self.pr["head"], sha=head), **fields)

    @contextmanager
    def track_heads(self, records, *, post_id=None):
        """Serve status histories for other heads and capture each head's writes."""
        call = review.call
        posts = {head: [] for head in records}
        targets = {f"repos/{review.ORG}/statuses/{head}": head for head in records}

        def dispatch(route, payload=None):
            if route not in targets:
                return call(route, payload)
            head = targets[route]
            posts[head].append(payload)
            row = dict(payload, creator=WRITER, id=post_id or sum(map(len, posts.values())))
            records[head].insert(0, row)
            return row

        data = {status_path(head): rows for head, rows in records.items()}
        with patch.dict(self.data, data), mock_calls(dispatch):
            yield posts

    def github(self, route, payload=None):
        if route == "graphql":
            if "ids" in payload["variables"]:
                if self.ancestor is None:
                    raise TimeoutError
                return dict(data=dict(nodes=[self.ancestor]))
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
            self.data.setdefault(STATUS_PAGE_TWO, []).insert(0, self.statuses.pop())
        return self.statuses[0]

    def assertOnlyStatus(self, state):
        self.assertEqual(self.writes, [C.status(state)])

    def assertOnlyRenewal(self, candidate=C):
        self.assertEqual(self.writes, [candidate.status("pending", renew=True)])

    def assertRenewal(self, candidate=C):
        self.assertEqual(self.writes[-1], candidate.status("pending", renew=True))

    def assertWithdrawn(self):
        self.assertEqual(self.writes, [review.shared_pending(C.head)])

    def seed(self, state="success", **fields):
        self.statuses[:] = [saved(state, **fields)] if state else []

    def assertOutcome(self, expected):
        self.assertEqual(review.reconcile(C.number, C.head), expected)

    def assertOutcomeIn(self, *states):
        self.assertIn(review.reconcile(C.number, C.head), states)

    def assertScan(self, exit_code, *, times=1):
        for _ in range(times):
            self.assertEqual(review.main(), exit_code)

    def unknown_merge(self):
        return patch.dict(self.pr, mergeable=None, merge_commit_sha=None)

    def reset_history(self, prior=None, **fields):
        self.writes.clear()
        self.seed(prior, **fields)

    def assertPendingRenewal(self, candidate=C):
        self.assertOutcome("pending")
        self.assertRenewal(candidate)

    def assertWithdrawnThenRenewed(self):
        self.assertWithdrawn()
        self.assertPendingRenewal()

    def assertIgnoredSummary(self, **fields):
        self.completed(**fields)
        self.assertOutcome("unchanged")

    def assertUnchangedSince(self, when):
        self.statuses[0]["created_at"] = when
        self.assertOutcome("unchanged")

    def assertFreshSuccess(self):
        self.completed()
        self.assertOutcome("success")

    def test_verified_once_and_revoked_when_hidden(self):
        self.assertScan(0)
        self.assertOutcome("unchanged")
        self.assertOnlyStatus("success")
        self.node["isMinimized"] = True
        self.assertOutcome("pending")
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
                self.assertOutcomeIn("pending", "unchanged")
        for count in (0, 2):
            self.data[COMMENTS] = [self.report] * count
            self.assertOutcomeIn("pending", "unchanged")
        self.assertOnlyStatus("pending")

    def test_verdict_requires_current_unambiguous_completion(self):
        for body in ("👍", summary() * 2, summary().replace("v1 ", "v2 "), summary({}),
                     summary().replace('"status":', '"status":"failed","status":'),
                     summary(dict(CLEAN, commit_sha=C.base)), summary(dict(CLEAN, status="failed")),
                     summary(dict(CLEAN, status="in_progress")), summary(dict(CLEAN, has_any_findings=0))):
            self.assertEqual(review.verdict(body, C.head), "pending")
        self.assertEqual(review.verdict(summary(dict(CLEAN, has_any_findings=True)), C.head), "failure")
        self.assertSecurityPending(dict(CLEAN, has_unresolved_findings=True))

    def test_local_and_cloud_blockers(self):
        self.seed("failure", writer=OWNER)
        self.assertOutcome("local")
        self.assertFalse(self.writes)
        self.seed(writer=OWNER)
        self.set_report(summary(dict(CLEAN, has_unresolved_findings=True)))
        self.assertOutcome("failure")
        self.assertOnlyStatus("failure")

    def test_candidate_and_list_must_be_complete(self):
        for obj, change in [(self.delta, dict(status="diverged")), (self.merge, dict(parents=[])),
                            (self.merge, dict(tree=dict(sha=C.base))), (self.pr, dict(mergeable=None)),
                            (os.environ, dict(GITHUB_SHA=C.head)),
                            (self.data, {COMMENTS: None})]:
            with patch.dict(obj, change), self.assertRaises(ValueError):
                review.reconcile(7, C.head)
        self.assertFalse(self.writes)

    def test_old_success_does_not_cover_another_candidate(self):
        self.data[COMMENTS] = []
        for base, merge in (("d" * 40, C.merge), (C.base, "e" * 40)):
            old = review.Candidate(C.number, base, C.head, merge)
            self.seed(candidate=old)
            self.assertPendingRenewal()
        legacy = saved("failure", OWNER,
                      description=f"Codex failure on PR #7, candidate {C.merge}")
        self.assertTrue(review.matches(C, legacy))
        self.assertFalse(review.matches(C, dict(legacy, creator=WRITER)))

    def test_missing_evidence_invalidates_legacy_success(self):
        self.seed(writer=OWNER)
        self.data[COMMENTS] = []
        self.assertOutcome("pending")

    def test_new_base_requires_review(self):
        self.seed(candidate=OTHER_PR)
        self.assertOutcome("pending")
        self.assertUnchangedSince(self.report["updated_at"])
        self.report["updated_at"] = "2026-12-18T15:00:00Z"
        self.assertOutcome("unchanged")
        self.set_report(summary(CLEAN, CLEAN))
        self.assertOutcome("unchanged")
        self.completed(when="2026-12-18T14:59:50.133700Z", reason="Manual request")
        self.assertOutcome("success")

    def test_error_or_shared_head_withdraws_old_success(self):
        for path, data in [(COMMENTS, None),
                           (PULLS, [self.pr, dict(self.pr, number=8)])]:
            self.seed()
            with patch.dict(self.data, {path: data}):
                self.assertScan(1)
                self.assertEqual(self.statuses[0]["state"], "pending")

    def test_trusted_failures_cannot_be_overwritten(self):
        other = review.Candidate(8, C.base, C.head, "a" * 40)
        for writer, candidate in ((WRITER, C), (WRITER, ALTERNATE), (OWNER, C), (OWNER, other)):
            self.seed("failure", writer=writer, candidate=candidate)
            for count in (0, 1):
                self.data[COMMENTS] = [self.report] * count
                self.assertOutcomeIn("blocked", "local")
        self.assertFalse(self.writes)

    def set_report(self, body):
        self.report["body"] = self.node["body"] = body

    def completed(self, *, findings=False, when="2026-12-18T15:11:04.122000Z", reason="PR opened"):
        code = dict(CLEAN, has_any_findings=findings)
        row = (f'\n| 📝 **Code Review** | ✅ **Completed** <relative-time datetime="{when}">{when}'
               f'</relative-time> | `{C.head[:7]}` | {reason} |')
        self.set_report(summary(code) + row)

    def check_late_summary(self):
        self.assertUnchangedSince(CUTOFF)
        self.assertFreshSuccess()

    def check_replayed_summaries(self):
        self.statuses[0]["created_at"] = CUTOFF
        for findings in (False, True):
            self.assertIgnoredSummary(findings=findings, when=EARLY)
        self.assertFreshSuccess()

    def switch_candidate(self):
        new = ALTERNATE
        self.pr["merge_commit_sha"] = new.merge
        self.data[f"/git/commits/{new.merge}"] = dict(self.merge, sha=new.merge)
        return new

    def test_first_wait_precedes_late_summary(self):
        with patch.dict(self.data, {COMMENTS: []}):
            self.assertOutcome("pending")
            self.assertOnlyStatus("pending")
        new = self.switch_candidate()
        self.assertPendingRenewal(new)
        self.statuses[0]["created_at"] = AFTER_REVIEW
        self.assertIgnoredSummary()

    def test_renewal_survives_replay(self):
        self.seed()
        new = self.switch_candidate()
        self.completed(when=EARLY)
        self.assertOutcome("pending")
        self.statuses[0]["created_at"] = CUTOFF
        self.assertFreshSuccess()
        self.completed(when=EARLY)
        self.assertOutcome("pending")
        self.assertEqual(self.writes[-1], new.status("pending"))
        self.assertUnchangedSince(LATE)
        self.assertIgnoredSummary(findings=True, when=EARLY)
        self.assertFreshSuccess()
        with mock_review("receipt", TimeoutError):
            self.assertScan(1)
        self.assertEqual(self.writes[-1], new.status("pending"))
        self.assertIgnoredSummary(when=EARLY)
        self.completed(findings=True)
        self.assertOutcome("failure")
        self.assertOutcome("blocked")

    def test_latest_trusted_renewal_across_pages(self):
        marker = renewal()
        self.statuses[:] = [saved("pending")] + [dict(context="OTHER_PR")] * 99
        self.data[STATUS_PAGE_TWO] = [
            marker, dict(marker, creator=OWNER, created_at=EARLY),
            dict(marker, **OTHER_PR.status("pending", renew=True), created_at=EARLY),
            dict(marker, created_at=NOON)]
        for when in ("bad", EARLY, "2026-12-18T14:00:00.999000Z"):
            self.assertIgnoredSummary(when=when)
        self.completed()
        with patch.dict(marker, created_at=None):
            self.assertOutcome("unchanged")
        self.assertOutcome("success")

    def test_late_write_cannot_hide_a_change_on_page_two(self):
        transitions = [saved("pending", candidate=c, renew=True) for c in (OTHER_PR, ALTERNATE)]
        transitions.append(dict(review.shared_pending(C.head), creator=WRITER))
        for transition, state, dirty in product(transitions, ("success", "pending"), (True, False)):
            self.statuses[:] = [saved(state)] + [dict(context="other")] * 99
            self.data[STATUS_PAGE_TWO] = [
                dict(transition, created_at=CUTOFF), renewal(NOON)]
            self.completed(when=EARLY, findings=dirty)
            self.assertPendingRenewal()
            self.check_replayed_summaries()

    def test_success_ack_lost_after_newer_candidate(self):
        self.completed(when=EARLY)
        marker = renewal(candidate=ALTERNATE)
        with self.race_success(marker, lost=True):
            self.assertScan(1)
        self.assertEqual(self.writes[0], C.status("success"))
        self.assertIn(marker, self.statuses)
        self.assertRenewal()
        self.assertOutcome("unchanged")
        self.check_replayed_summaries()

    def test_first_error_then_stale_summary(self):
        with patch.dict(self.data, {COMMENTS: None}):
            self.assertScan(1, times=2)
        self.assertOnlyStatus("pending")
        new = self.switch_candidate()
        self.completed(when=EARLY)
        self.assertScan(0)
        self.assertRenewal(new)
        self.check_late_summary()

    def test_first_tree_timeout_recovers_on_same_candidate(self):
        with mock_review("verify_tree", TimeoutError):
            self.assertScan(1)
        self.assertOnlyStatus("pending")
        self.assertOutcome("success")

    def test_candidate_changes_during_first_error(self):
        def timeout(c):
            self.switch_candidate()
            raise TimeoutError

        with mock_review("receipt", timeout):
            self.assertScan(1)
        self.assertOnlyRenewal(review.candidate(7))
        self.statuses[0]["created_at"] = LATE
        self.assertIgnoredSummary()

    def test_review_after_unknown_candidate(self):
        with self.unknown_merge():
            self.assertScan(1)
        self.assertEqual([s["state"] for s in self.writes], ["pending"])
        self.assertPendingRenewal()

    def test_lost_candidate_blocks_stale_success(self):
        self.seed()
        self.switch_candidate()

        def timeout(c):
            self.pr.update(mergeable=None, merge_commit_sha=None)
            raise TimeoutError

        with mock_review("verify_tree", timeout):
            self.assertScan(1)
        self.pr.update(mergeable=True, merge_commit_sha=C.merge)
        self.assertPendingRenewal()

    def check_candidate_seen_only_on_retry(self, findings):
        self.seed("pending")
        new = self.switch_candidate()
        self.completed(findings=findings, when=EARLY)
        with mock_review("candidate", TimeoutError):
            self.assertScan(1, times=2)
        self.assertOnlyRenewal(new)
        self.pr["merge_commit_sha"] = C.merge
        self.assertPendingRenewal()
        self.check_late_summary()

    def test_retry_switch_rejects_old_success(self):
        self.check_candidate_seen_only_on_retry(False)

    def test_retry_switch_rejects_old_failure(self):
        self.check_candidate_seen_only_on_retry(True)

    def test_unknown_cross_pr_merge_rejects_receipt(self):
        other = dict(self.pr, number=8, mergeable=None, merge_commit_sha=None)
        for findings in (False, True):
            with self.subTest(findings=findings):
                self.reset_history("pending")
                self.completed(findings=findings, when=EARLY)
                with patch.dict(self.data, {"/pulls/8": other, PULLS: [other]}):
                    self.assertScan(1, times=2)
                self.assertEqual(self.writes, [review.suspended(8, C.head, C.base, {})])
                self.assertPendingRenewal()
                self.check_late_summary()

    def test_unknown_merge_keeps_pending_and_renewal(self):
        for renew in (False, True):
            self.seed("pending", renew=renew, created_at=CUTOFF)
            with self.unknown_merge():
                self.assertScan(1)
            self.assertFalse(self.writes)
            self.completed(when=EARLY)
            self.assertOutcome("unchanged" if renew else "success")
            self.writes.clear()

    def test_unknown_merge_rejects_old_base(self):
        old = review.Candidate(C.number, "e" * 40, C.head, C.merge)
        self.seed("pending", candidate=old)
        with self.unknown_merge():
            self.assertScan(1)
        self.assertEqual(self.writes, [review.suspended(7, C.head, C.base, {})])

    def share_head(self):
        other = dict(self.pr, number=8)
        self.data[PULLS].append(other)
        self.data["/pulls/8"] = other

    def test_shared_head_has_one_neutral_marker(self):
        self.share_head()
        for prior in (None, "pending", "success"):
            with self.subTest(prior=prior):
                self.reset_history(prior)
                self.assertScan(1, times=2)
                self.assertWithdrawn()
                self.assertFalse(review.matches(C, self.statuses[0]))

    def test_shared_switch_rejects_old_receipt(self):
        self.seed()
        self.share_head()
        self.assertScan(1)
        self.switch_candidate()
        self.assertScan(1)
        self.data[PULLS].pop()
        self.pr["merge_commit_sha"] = C.merge
        self.completed(when=EARLY)
        self.assertPendingRenewal()
        self.assertUnchangedSince(CUTOFF)
        self.assertIgnoredSummary(findings=True, when=EARLY)
        self.assertFreshSuccess()

    def test_ownership_error_keeps_candidate(self):
        for prior in (None, "pending"):
            with self.subTest(prior=prior):
                self.reset_history(prior)
                self.switch_candidate()
                with mock_review("unique_head", TimeoutError):
                    self.assertScan(1)
                self.assertWithdrawn()
                self.pr["merge_commit_sha"] = C.merge
                self.assertPendingRenewal()

    def test_switch_before_base_timeout(self):
        def restore_merge():
            if self.pr["merge_commit_sha"] != C.merge:
                self.pr["merge_commit_sha"] = C.merge
                raise TimeoutError
            return DEFAULT

        for prior in ("pending", "success", None):
            with self.subTest(prior=prior):
                self.reset_history(prior)
                self.switch_candidate()
                with scripted_reads({"/git/ref/heads/main": repeat(restore_merge)}):
                    self.assertScan(1)
                self.assertOnlyRenewal()
                self.statuses[0]["created_at"] = LATE
                self.assertIgnoredSummary()

    def test_missing_detail_uses_neutral_marker(self):
        self.seed()
        with scripted_reads({DETAIL: repeat(TimeoutError)}):
            self.assertScan(1)
        self.assertWithdrawnThenRenewed()

    def test_unconfirmed_merge_sha_survives_retry(self):
        for switched_at in (1, 2, 3):
            with self.subTest(switched_at=switched_at):
                self.reset_history("success" if switched_at < 3 else "pending")
                self.completed(when=EARLY)
                unknown = dict(self.pr, mergeable=None, merge_commit_sha="f" * 40)
                with read_once(DETAIL, switched_at, unknown):
                    self.assertScan(1)
                self.assertRenewal()
                self.check_replayed_summaries()

    def test_retry_list_vs_prior_binding(self):
        for merge in (C.merge, "f" * 40):
            with self.subTest(merge=merge):
                self.reset_history("pending")
                listed = dict(self.pr, merge_commit_sha=merge)
                with self.unknown_merge(), read_once(PULLS, 2, [listed]) as calls:
                    self.assertScan(1)
                self.assertEqual(sum(call.args == (PULLS,) for call in calls.call_args_list), 2)
                self.assertEqual(self.writes, [] if merge == C.merge else [review.shared_pending(C.head)])
                self.assertOutcome("success" if merge == C.merge else "pending")

    def test_switch_only_visible_in_pr_list_requires_review(self):
        self.seed()
        listed = dict(self.pr, merge_commit_sha="f" * 40)
        with patch.dict(self.data, {PULLS: [listed]}):
            self.assertScan(1)
        self.assertEqual(self.writes[-1]["state"], "pending")
        self.assertNotEqual(self.writes[-1], C.status("pending"))
        self.assertOutcomeIn("pending", "unchanged")
        self.assertRenewal()

    def test_list_error_leaves_owner_unknown(self):
        self.seed()
        with mock_review("receipt", TimeoutError), mock_review("unique_head", TimeoutError):
            self.assertScan(1)
        self.assertWithdrawnThenRenewed()

    def test_context_case_cannot_hide_failures_or_renewals(self):
        for creator in (WRITER, OWNER):
            self.seed("failure", writer=creator, context=review.CONTEXT.lower())
            self.assertOutcomeIn("blocked", "local")
        self.seed("pending", renew=True, context=review.CONTEXT.upper(), created_at=LATE)
        self.assertIgnoredSummary()
        self.assertFalse(self.writes)

    def test_empty_history_pages_require_the_listed_head(self):
        for head, page in product((OMITTED, None, "e" * 40), (1, 2)):
            with self.subTest(head=head, page=page):
                self.reset_history("success")
                changed = dict(self.past, headRefOid=head)
                if head is OMITTED:
                    del changed["headRefOid"]
                first = dict(self.past, commits=dict(nodes=[], pageInfo=dict(hasNextPage=True, endCursor="more")))
                pages = iter([first, changed] if page == 2 else [changed])

                def api(route, payload=None):
                    if route == "graphql" and "beforeCommit" in payload["query"]:
                        return {"data": {"repository": {"pullRequest": next(pages)}}}
                    return self.github(route, payload)

                with mock_calls(api):
                    self.assertScan(1)
                self.assertWithdrawnThenRenewed()

    def test_history_detects_transient_source(self):
        self.seed()
        with self.stale_listing(failed_by=OWNER), patch.dict(self.past, headRefOid=C.head):
            self.assertScan(1)
        self.assertWithdrawnThenRenewed()

    def test_summary_detects_transient_head(self):
        self.seed()
        with self.stale_listing(failed_by=dict(OWNER, id=0)), patch.object(review, "verify_tree"):
            self.assertScan(1)
        self.assertWithdrawn()

    def test_one_timeout_does_not_prevent_other_revocations(self):
        self.seed()
        with self.stale_listing(failed_by=OWNER) as pr:
            lost = review.Candidate(7, C.base, "9" * 40, C.merge)
            with scripted_reads({status_path(lost.head): repeat(TimeoutError)}), self.assertRaises(ValueError):
                review.withdraw(pr, lost, rechecked=C, shared=True)
        self.assertWithdrawn()

    def test_only_explicit_negative_status_skips_lookup(self):
        item = dict(context=review.CONTEXT.lower(), state="PENDING")
        for items in ([item], [], [dict(item, state="SUCCESS")], [item, item], [{}]):
            self.assertEqual(review.priority(dict(status=dict(contexts=items))) is None, items == [item])

    def long_history(self):
        nodes = [dict(commit=dict(oid=f"{i:040x}")) for i in range(101)]
        self.past["commits"] = dict(nodes=nodes, pageInfo=dict(hasNextPage=False))
        for row in nodes:
            self.data[status_path(row["commit"]["oid"])] = []
        return nodes

    def test_draft_scans_later_history(self):
        head = self.long_history()[-1]["commit"]["oid"]
        with patch.dict(self.pr, draft=True), self.track_heads({head: [saved()]}) as posts:
            self.assertScan(1)
            self.assertScan(0)
            self.assertEqual(posts[head], [review.shared_pending(head)])
        self.assertTrue(all(s["state"] == "pending" for s in self.writes))

    def test_blocked_draft_rotates_without_writing_progress(self):
        head = self.long_history()[-1]["commit"]["oid"]
        for draft, writer in ((True, WRITER), (False, OWNER)):
            self.reset_history("failure", writer=writer, candidate=ALTERNATE)
            with patch.dict(self.pr, draft=draft), self.track_heads({head: [saved()]}) as posts:
                for i in ("1", "2"):
                    with patch.dict(os.environ, GITHUB_RUN_NUMBER=i):
                        self.assertScan(1)
                self.assertTrue(posts[head])
            self.assertFalse(self.writes)

    def test_unbounded_fallback_stops_without_approval(self):
        nodes = self.long_history()
        self.seed("failure", candidate=OTHER_PR)
        self.assertScan(1)
        self.assertTrue(all(s["state"] == "pending" for s in self.writes))
        with patch.dict(self.statuses[1], creator=OWNER):
            self.assertScan(1)
        lost = nodes[0]["commit"]
        with self.track_heads({lost["oid"]: [saved()]}) as posts:
            self.assertScan(0)
            self.assertTrue(posts[lost["oid"]])
        lost["node"] = "prior"
        status = dict(contexts=[dict(context=review.CONTEXT, state="SUCCESS")])
        other = nodes[-1]["commit"]
        other["status"] = status
        for self.ancestor in (None, lost, dict(lost, status=dict(contexts=[dict(state="SUCCESS")]))):
            with self.track_heads({h["oid"]: [saved()] for h in (other, lost)}) as posts:
                self.assertScan(1)
                self.assertTrue(all(posts.values()))
        self.ancestor = dict(lost, status=dict(contexts=[dict(context="CI", state="SUCCESS")]))
        with scripted_reads({status_path(nodes[40]["commit"]["oid"]): repeat(TimeoutError)}):
            self.assertScan(0)
        self.ancestor = dict(lost, status=status)
        with self.track_heads({lost["oid"]: [saved()]}) as posts:
            self.assertScan(0)
            self.assertEqual(posts[lost["oid"]], [review.shared_pending(lost["oid"])])
        self.assertRenewal()
        self.check_replayed_summaries()

    def test_low_budget_does_not_publish_success(self):
        with patch.object(review, "remaining", 10), self.assertRaises(ValueError):
            self.assertOutcome("success")
        self.assertFalse(self.writes)

    def test_many_comment_pages_need_post_write_reserve(self):
        # A 20-page receipt must be read again after writing success.
        for page in range(1, 20):
            path = COMMENTS if page == 1 else f"{COMMENTS}&page={page}"
            self.data[path] = [dict(user=OWNER, id=page)] * 100
        self.data[COMMENTS + "&page=20"] = [self.report]
        requests = []

        def counted(route, payload=None):
            if not review.remaining:
                raise ValueError("exhausted")
            review.remaining -= 1
            requests.append(route)
            return self.github(route, payload)

        with mock_calls(counted), patch.object(review, "remaining", 220):
            self.assertOutcome("success")
            before_post = requests.index(f"repos/{review.ORG}/statuses/{C.head}")
            self.assertGreater(len(requests) - before_post, 25)
            self.reset_history()
            review.remaining = before_post + 25
            with self.assertRaises(ValueError):
                self.assertOutcome("success")
            self.assertFalse(self.writes)

    def test_external_pulls_never_consume_history_budget(self):
        pulls = []
        for n in range(10, 40):
            pr = self.pr_at(MOVED.head, number=n, user=dict(OWNER, id=n))
            self.data[f"/pulls/{n}"] = pr
            pulls.append(pr)
        self.data[PULLS] = pulls + [self.pr]
        self.data[status_path(MOVED.head)] = []
        with patch.object(review, "retire_previous", wraps=review.retire_previous) as history:
            self.assertScan(0)
            history.assert_called_once_with(self.pr, 1)
        self.assertOnlyStatus("success")

    def test_retire_only_own_prior_head(self):
        former = "e" * 40
        old = dict(oid=former, status=None)
        tip = dict(oid="9" * 40, status=dict(contexts=[dict(context=review.CONTEXT, state="PENDING")]))
        for field, node in (("commits", dict(commit=old)), ("pushes", dict(id="force", beforeCommit=old)),
                            ("pushes", dict(id="force", beforeCommit=tip))):
            for number, state in ((7, "success"), (8, "success"), (7, "failure")):
                with self.subTest(field=field, number=number, state=state):
                    binding = review.Candidate(number, C.base, former, "f" * 40)
                    records = [saved(state, candidate=binding)]

                    def api(route, payload=None):
                        if "/compare/" in route and "per_page=100" in route:
                            before = node["beforeCommit"]
                            commits = [old, tip] if before == tip else [old]
                            return dict(base_commit=dict(sha=C.base), commits=[dict(sha=c["oid"]) for c in commits],
                                        total_commits=len(commits))
                        if route == "graphql" and "beforeCommit" in payload["query"]:
                            cursor = payload["variables"].get(field)
                            if not cursor:
                                page = dict(nodes=[], pageInfo=dict(hasNextPage=True, endCursor="more"))
                                return {"data": {"repository": {"pullRequest": {**self.past, field: page}}}}
                            self.assertEqual(cursor, "more")
                        return self.github(route, payload)

                    page = dict(nodes=[node], pageInfo=dict(hasNextPage=False))
                    tracking = self.track_heads({former: records}, post_id=88)
                    with patch.dict(self.past, {field: page}), mock_calls(api), tracking as posts:
                        self.assertScan(0, times=2)
                    expected = [review.shared_pending(former)] if number == 7 and state == "success" else []
                    self.assertEqual(posts[former], expected)

    def test_ancestor_timeout_allows_revocation(self):
        self.past["pushes"] = dict(nodes=[dict(id="force", beforeCommit=dict(oid=MOVED.head))], pageInfo=dict(hasNextPage=False))
        first = dict(base_commit=dict(sha=C.base), total_commits=3, commits=[dict(sha="1" * 40)])
        records = {c: [saved("success")] for c in [MOVED.head, "1" * 40]}
        path = f"/compare/{C.base}...{MOVED.head}?per_page=100&page="
        with self.track_heads(records) as posts, patch.dict(self.data, {path+"1": first}):
            self.assertScan(1)
        for head in records:
            self.assertEqual(posts[head], [review.shared_pending(head)])

        with patch.object(review, "remaining", 90), patch.object(review, "read") as read:
            list(review.previous_heads(self.pr, []))
            read.assert_not_called()

    def test_force_push_history_resumes_with_real_budget(self):
        tips = [f"{i:040x}" for i in range(130)]
        covered = set()
        for tip in tips:
            commits = [dict(sha=tip)]
            if tip == tips[-1]:
                commits.insert(0, dict(sha=MOVED.head))
            path = f"/compare/{C.base}...{tip}?per_page=100&page=1"
            self.data[path] = dict(base_commit=dict(sha=C.base), commits=commits, total_commits=len(commits))
            self.data[status_path(tip)] = []

        def counted(route, payload=None):
            if not review.remaining:
                raise ValueError("exhausted")
            review.remaining -= 1
            if route == "graphql" and "beforeCommit" in payload["query"]:
                start = int(payload["variables"].get("pushes") or 0)
                nodes = [dict(id=h, beforeCommit=dict(oid=h)) for h in tips[start:start+20]]
                info = dict(hasNextPage=start+20 < len(tips), endCursor=str(start+20))
                self.past["pushes"] = dict(nodes=nodes, pageInfo=info)
            if "/compare/" in route and "per_page=100" in route:
                covered.add(route.split("...")[1][:40])
            return dispatch(route, payload)

        with self.track_heads({MOVED.head: [saved()]}) as posts:
            dispatch = review.call
            with mock_calls(counted):
                for run in range(1, 13):
                    with patch.dict(os.environ, GITHUB_RUN_NUMBER=str(run)):
                        if review.main() == 0:
                            break
                    self.assertEqual(self.statuses[0]["state"], "pending")
                self.assertEqual(covered, set(tips))
                self.assertEqual(posts[MOVED.head], [review.shared_pending(MOVED.head)])
                self.assertEqual(self.writes[-1], C.status("success"))

    def test_repeated_foreign_successes_leave_budget_for_batches(self):
        for size in (16, 101):
            self.reset_history()
            self.foreign_history(size)

    def foreign_history(self, size):
        nodes = self.long_history()
        del nodes[size:]
        for i in range(160):
            head = f"{i+1000:040x}"
            status = dict(contexts=[dict(context=review.CONTEXT, state="SUCCESS")])
            nodes.append(dict(commit=dict(oid=head, status=status)))
            self.data[status_path(head)] = [saved(candidate=OTHER_PR)]

        def counted(route, payload=None):
            review.remaining -= 1
            return self.github(route, payload)

        with mock_calls(counted):
            for _ in range(30):
                if review.main() == 0:
                    break
                self.assertEqual(self.statuses[0]["state"], "pending")
            self.assertEqual(self.writes[-1], C.status("success"))
            self.assertGreater(review.remaining, 0)

    def test_many_foreign_bindings_do_not_starve_current_review(self):
        nodes = []
        for i in range(250):
            oid = f"{i:040x}"
            status = dict(context=review.CONTEXT, state="SUCCESS", targetUrl=OTHER_PR.status("success")["target_url"])
            nodes.append(dict(commit=dict(oid=oid, status=dict(contexts=[status]))))
            self.data[status_path(oid)] = [saved(candidate=OTHER_PR)]

        def counted(route, payload=None):
            review.remaining -= 1
            if route == "graphql" and "beforeCommit" in payload["query"]:
                start = int(payload["variables"].get("commits") or 0)
                info = dict(hasNextPage=start+100 < len(nodes), endCursor=str(start+100))
                self.past["commits"] = dict(nodes=nodes[start:start+100], pageInfo=info)
            return self.github(route, payload)

        with mock_calls(counted):
            self.assertScan(0)
        self.assertOnlyStatus("success")

    def test_exhausted_comments_still_revoke_both_heads(self):
        self.seed()
        other = self.pr_at(MOVED.head, number=8, draft=True, merge_commit_sha=MOVED.merge)
        self.data[PULLS].append(other)
        self.data["/pulls/8"] = other
        calls = []

        def crowded(route, payload=None):
            if review.remaining <= 0:
                raise ValueError("exhausted")
            review.remaining -= 1
            calls.append(route)
            if "/issues/7/comments" in route:
                return [dict(user=OWNER, id=len(calls))] * 100
            return dispatch(route, payload)

        with self.track_heads({MOVED.head: [saved(candidate=OTHER_MOVED)]}) as posts:
            dispatch = review.call
            with mock_calls(crowded):
                self.assertScan(1)
        self.assertLessEqual(len(calls), review.REQUESTS)
        self.assertEqual(posts[MOVED.head], [review.shared_pending(MOVED.head)])
        self.assertEqual(self.writes[-1]["state"], "pending")

    def test_missing_counts_keep_revocations(self):
        self.seed("failure")
        tip = MOVED.head
        self.past["pushes"] = dict(nodes=[dict(id="f", beforeCommit=dict(oid=tip))], pageInfo=dict(hasNextPage=False))
        for page in ({}, dict(total_commits=None)):
            self.data[f"/compare/{C.base}...{tip}?per_page=100&page=1"] = page
            with self.track_heads({tip: [saved()]}) as posts:
                self.assertScan(1)
                self.assertEqual(posts[tip], [review.shared_pending(tip)])
        self.assertFalse(self.writes)

    def test_nested_rotation_and_costly_tips(self):
        cases = [(64, 5, 4, True, 1), (64, 5, 8, True, 2), (32, 500, 448, True, 1),
                 (32, 500, 300, False, 1), (1, 1186, 45, False, 1),
                 (1, 2601, 180, False, 1), (1, 4401, 145, False, 1)]
        for total, count, rounds, blocked, peers in cases:
            tips = [f"{i:040x}" for i in range(total)]
            status = dict(contexts=[dict(context=review.CONTEXT, state="PENDING")])
            nodes = [dict(id=h, beforeCommit=dict(oid=h, status=status)) for h in tips]
            seen, ids = set(), {}
            self.reset_history("failure" if blocked else None)

            def api(route, payload=None):
                review.remaining -= 1
                if route == "graphql":
                    v = payload["variables"]
                    if "ids" in v:
                        self.assertLessEqual(len(v["ids"]), 100)
                        return dict(data=dict(nodes=[dict(oid=h, status=None) for h in v["ids"]]))
                    if "beforeCommit" in payload["query"]:
                        start = int(v.get("pushes") or 0)
                        info = dict(hasNextPage=start+20 < total, endCursor=str(start+20))
                        self.past["pushes"] = dict(nodes=nodes[start:start+20], pageInfo=info)
                if "/compare/" in route and "per_page=100" in route:
                    tip = route.split("...")[1][:40]
                    start = 100 * (int(route.split("=")[-1])-1)
                    page = [dict(sha=h, node_id=h) for h in ids[tip][start:start+100]]
                    return dict(base_commit=dict(sha=C.base), commits=page, total_commits=count)
                if not blocked and status_path(C.head) in route:
                    start = (int(route.split("&page=")[1])-1)*100 if "&page=" in route else 0
                    return [dict(r, id=len(self.writes)-i, creator=WRITER)
                            for i, r in enumerate(reversed(self.writes)) if start <= i < start+100]
                if "/statuses?" in route:
                    seen.add(route.split("/")[-2])
                return dispatch(route, payload)

            for i, tip in enumerate(tips):
                ids[tip] = [f"{1000+i*count+j:040x}" for j in range(count-1)] + [tip]
                for head in ids[tip]:
                    self.data[status_path(head)] = []
            lost = ids[tips[-1]][-2]
            with self.track_heads({lost: [saved()]}) as posts:
                dispatch = review.call
                # 后续四个 PR 各留 16 次请求。
                budget = 176 if count in (1186, 2601) else 240
                pulls = [self.pr, self.pr_at(MOVED.head, number=8)][:peers]
                with mock_calls(api), patch.object(review, "REQUESTS", budget), patch.dict(self.data, {PULLS: pulls}):
                    # 仅首位有足够额度，按实际排首位的序号核验。
                    for run in range(1, rounds+1, peers):
                        with patch.dict(os.environ, GITHUB_RUN_NUMBER=str(run)):
                            if not review.main() and not blocked:
                                break
                        self.assertGreaterEqual(review.remaining, 0)
                self.assertEqual(posts[lost], [review.shared_pending(lost)])
                self.assertTrue(all(set(group[:-1]) <= seen for group in ids.values()))
                self.assertEqual(self.statuses[0]["state"], "failure" if blocked else "success")

    def test_repeated_history_moves_retire_every_transient_source(self):
        first, other = "9" * 40, "8" * 40
        self.seed()
        self.past["commits"] = dict(nodes=[dict(commit=dict(oid=h)) for h in (first, MOVED.head)],
                                    pageInfo=dict(hasNextPage=False))
        views = iter([self.pr_at(other), self.pr_at(MOVED.head)])
        self.data[DETAIL] = self.pr_at(MOVED.head, merge_commit_sha=MOVED.merge)

        def moving(route, payload=None):
            if route == f"repos/{review.ORG}" + DETAIL:
                return next(views, self.data[DETAIL])
            return self.github(route, payload)

        records = {first: [saved()], MOVED.head: [saved(candidate=MOVED)], other: [saved()]}
        with mock_calls(moving), self.track_heads(records) as posts:
            self.assertScan(1)
        self.assertWithdrawn()
        for head in records:
            self.assertEqual(posts[head], [review.shared_pending(head)])

    def test_source_moves_on_second_history_page(self):
        old = "9" * 40
        self.seed()
        self.data[DETAIL] = self.pr_at(MOVED.head, merge_commit_sha=MOVED.merge)
        page = dict(nodes=[dict(commit=dict(oid=old))], pageInfo=dict(hasNextPage=True, endCursor="more"))

        def moving(route, payload=None):
            if route == "graphql" and "beforeCommit" in payload["query"]:
                self.past["commits"] = page
                if payload["variables"]["commits"]:
                    self.past["headRefOid"] = MOVED.head
            return self.github(route, payload)

        records = {old: [saved()], MOVED.head: [saved(candidate=MOVED)]}
        with mock_calls(moving), self.track_heads(records) as posts:
            self.assertScan(1)
        self.assertEqual(posts[old], [review.shared_pending(old)])
        self.assertWithdrawn()
        self.assertEqual(posts[MOVED.head][-1]["state"], "pending")

    def test_racing_renewal_survives_failed_withdrawal(self):
        for lost in (False, True):
            self.reset_history()
            with self.race_success(renewal(LATE, id=44), lost=lost), patch.object(review, "withdraw", side_effect=TimeoutError):
                self.assertScan(1)
            self.assertRenewal()

    def test_unknown_history_blocks_approval(self):
        for field, key in (("commits", "commit"), ("pushes", "beforeCommit")):
            self.reset_history("success")
            page = dict(nodes=[{key: None}], pageInfo=dict(hasNextPage=False))
            with patch.dict(self.past, {field: page}):
                self.assertScan(1)
            self.assertWithdrawn()

    def test_candidate_seen_while_retiring_an_earlier_commit(self):
        commits = []
        for k, writer in (("e", WRITER), ("9", OWNER)):
            former = review.Candidate(7, C.base, k * 40, "d" * 40)
            commit = dict(oid=former.head, status=dict(contexts=[dict(context=review.CONTEXT, state="SUCCESS")]))
            commits.append(dict(commit=commit))
            path = status_path(former.head)
            self.data[path] = [saved(writer=writer, candidate=former)]
        self.data[PULLS] = [dict(self.pr, merge_commit_sha=None)]
        first = dict(self.pr)
        new = self.switch_candidate()

        self.past["commits"] = dict(nodes=commits, pageInfo=dict(hasNextPage=False))
        self.seed(candidate=new)
        self.completed()
        checks = chain([self.pr, dict(first, mergeable=None)], repeat(DEFAULT))
        with scripted_reads({DETAIL: checks}), patch.object(review, "revoke"):
            self.assertScan(1)
        self.assertNotEqual(self.statuses[0]["state"], "success")

        snapshots = [first, dict(first, mergeable=None), dict(first, mergeable=None, merge_commit_sha=None)]
        for snapshot, findings, count in product(snapshots, (False, True), (1, 2)):
            self.past["commits"] = dict(nodes=commits[:count], pageInfo=dict(hasNextPage=False))
            self.completed(findings=findings)
            self.reset_history()
            details = [snapshot] * (count if snapshot is first else 1)
            reads = {DETAIL: chain(details, repeat(DEFAULT))}
            with scripted_reads(reads), patch.object(review, "revoke") as revoke:
                self.assertScan(1)
                self.assertEqual(revoke.call_count, count)
            self.assertOnlyRenewal(new)
            self.check_replayed_summaries()

        with mock_review("revoke", [TimeoutError, None]) as revoke:
            self.assertScan(1)
            self.assertEqual(revoke.call_count, 2)

    def test_shared_head_does_not_overwrite_failure(self):
        self.share_head()
        for creator in (WRITER, OWNER):
            self.seed("failure", writer=creator)
            self.assertScan(1)
        self.assertFalse(self.writes)

    def test_first_error_preserves_racing_status(self):
        self.check_stale_run()
        with mock_review("verify_tree", TimeoutError), mock_review("latest", [None, saved("failure", OWNER)]):
            self.assertScan(1)
        self.assertFalse(self.writes)

    def test_obsolete_failure_allows_new_review(self):
        other_base = review.Candidate(7, "9" * 40, C.head, "a" * 40)
        for old, dirty in product((OTHER_PR, other_base), (False, True)):
            self.reset_history("failure", candidate=old)
            self.completed(findings=dirty)
            self.assertPendingRenewal()
            self.assertUnchangedSince(AFTER_REVIEW)
            self.statuses[0]["created_at"] = "2026-12-18T15:00:00Z"
            self.assertFreshSuccess()

    def test_failure_survives_round_trip_across_pages(self):
        other = review.Candidate(7, C.base, C.head, "a" * 40)
        self.statuses[:] = [saved(candidate=other)] + [dict(context="other")] * 99
        self.data[STATUS_PAGE_TWO] = [saved("failure")]
        self.completed()
        self.assertOutcome("failure")
        self.assertOnlyStatus("failure")
        self.assertOutcome("blocked")

    def test_unknown_merge_keeps_trusted_binding(self):
        for prior in (C, ALTERNATE):
            self.seed(candidate=prior)
            with self.unknown_merge():
                self.assertScan(1)
            self.assertEqual(self.writes[-1], prior.status("pending"))
            self.assertOutcome("success" if prior == C else "pending")
        bad = saved(writer=dict(WRITER, id=5))
        self.assertNotEqual(review.suspended(7, C.head, C.base, bad), C.status("pending"))

    def assertSecurityPending(self, security):
        self.assertEqual(review.verdict(summary(CLEAN, security), C.head), "pending")

    def check_security_status(self, security, expected):
        body = summary(security=security)
        self.set_report(body)
        self.assertEqual(review.verdict(body, C.head), expected)
        self.assertOutcome(expected)
        self.assertOnlyStatus(expected)

    def test_security_review_omitted(self):
        self.check_security_status(OMITTED, "pending")

    def test_security_review_null_revokes_previous_success(self):
        self.seed()
        self.check_security_status(None, "pending")

    def test_security_review_explicitly_disabled(self):
        self.check_security_status(DISABLED, "success")

    def test_security_review_completed_on_current_commit(self):
        self.check_security_status(CLEAN, "success")

    def test_invalid_security_stays_pending(self):
        for bad in ({}, dict(DISABLED, extra=None), {"status": None}, [], False,
                    dict(CLEAN, status=None), dict(DISABLED, has_unresolved_findings=True),
                    dict(CLEAN, status=""), dict(CLEAN, status=1), dict(CLEAN, status="running")):
            self.assertSecurityPending(bad)

    def test_transient_error_reuses_review(self):
        self.seed()
        with patch.dict(self.data, {COMMENTS: None}):
            self.assertScan(1)
        self.assertEqual(self.statuses[0]["state"], "pending")
        self.assertOutcome("success")

    def test_missing_summary_revokes_success(self):
        for body in ("", summary(dict(CLEAN, status="running")), summary({})):
            self.set_report(body)
            self.seed()
            self.assertOutcome("pending")
            self.assertEqual(self.writes[-1], C.status("pending"))

    def test_repeated_full_page_stops(self):
        with patch.object(review, "read", return_value=[self.report] * 100) as read:
            with self.assertRaises(ValueError):
                list(review.pages("/test"))
            self.assertEqual(read.call_count, 2)

    def test_invalid_security_is_not_a_blocker(self):
        dirty = dict(CLEAN, has_any_findings=True)
        for security in (OMITTED, None, {}, dict(status=None), dict(CLEAN, status=None),
                         dict(CLEAN, has_any_findings=0), dict(CLEAN, commit_sha=C.base)):
            with self.subTest(security=security):
                self.reset_history()
                self.set_report(summary(dirty, security))
                self.assertOutcome("pending")
                self.set_report(summary())
                self.assertOutcome("success")
                self.assertEqual(self.writes, [C.status("pending"), C.status("success")])
        for security in (DISABLED, CLEAN):
            self.assertEqual(review.verdict(summary(dirty, security), C.head), "failure")

    def test_security_flags_must_be_boolean(self):
        flags = ("has_any_findings", "has_unresolved_findings")
        for key, value in product(flags, (0, 1, "false", "true", None, OMITTED, False, True)):
            with self.subTest(field=key, value=value):
                security = dict(CLEAN)
                if value is OMITTED:
                    del security[key]
                else:
                    security[key] = value
                ok = value is False or (key == "has_any_findings" and value is True)
                self.reset_history()
                self.check_security_status(security, "success" if ok else "pending")

    def check_stale_run(self):
        with patch.dict(os.environ, GITHUB_SHA="e" * 40):
            self.assertScan(1)

    def test_stale_run_never_withdraws_new_success(self):
        self.seed()
        self.check_stale_run()
        self.assertFalse(self.writes)

    def test_paginate_before_withdrawal(self):
        self.data[PULLS] = [self.pr_at("f" * 40, draft=True)] * 100
        self.data[PULLS + "&page=2"] = [self.pr]
        self.data[status_path('f' * 40)] = []
        self.statuses[:] = [dict(context="other")] * 100
        self.data[STATUS_PAGE_TWO] = [saved()]
        self.data[COMMENTS] = None
        self.assertScan(1)
        self.assertEqual(self.writes[-1]["state"], "pending")

    def change_after_receipt(self, change):
        self.seed()
        receipt = review.receipt

        def change_after_read(candidate):
            result = receipt(candidate)
            change()
            return result

        with mock_review("receipt", change_after_read):
            self.assertScan(1)

    def test_unchanged_success_rechecks_deleted_receipt(self):
        self.change_after_receipt(lambda: self.data.update({COMMENTS: []}))
        self.assertOnlyStatus("pending")

    def test_recheck_success_and_ownership(self):
        self.change_after_receipt(self.switch_candidate)
        self.assertOnlyRenewal(review.candidate(7))
        self.pr["merge_commit_sha"] = C.merge
        self.seed()
        with patch.object(review, "unique_head", return_value=False):
            self.assertScan(1)
        self.assertEqual(self.writes[-1], review.shared_pending(C.head))

    def test_recheck_remembers_round_trip(self):
        for prior, count in (("success", 1), ("pending", 1), ("pending", 2), (None, 1)):
            sequence = [C] * count + [ALTERNATE]
            with self.subTest(prior=prior, reads=len(sequence)):
                self.reset_history(prior)
                self.completed(when=EARLY)
                with mock_review("candidate", sequence):
                    self.assertScan(1)
                expected = [C.status("success")] if len(sequence) == 3 else []
                self.assertEqual(self.writes, expected + [C.status("pending", renew=True)])
                self.check_replayed_summaries()

    def test_recheck_switch_needs_review(self):
        self.seed()
        with mock_review("candidate", [C, ALTERNATE]), self.unknown_merge():
            self.assertScan(1)
        self.assertEqual(self.writes, [review.suspended(7, C.head, C.base, {})])
        self.assertPendingRenewal()

    def test_evidence_changed_after_write(self):
        valid = review.receipt(C)
        with mock_review("receipt", [valid, valid, ("failure", None)]):
            self.assertScan(1)
        self.assertEqual([s["state"] for s in self.writes], ["success", "pending"])

    def test_paginated_comments_require_one_report(self):
        normal = dict(user=OWNER, body="ordinary")
        for first, second, expected in ((0, 1, "success"), (1, 0, "success"), (1, 1, "pending")):
            self.data[COMMENTS] = [normal] * (100 - first) + [self.report] * first
            self.data[COMMENTS + "&page=2"] = [self.report] * second
            self.assertEqual(review.receipt(C)[0], expected)

    def test_ineligible_pr_cannot_inherit_another_pr_success(self):
        other = dict(self.pr, number=8, head=dict(self.pr["head"], ref="main"))
        self.seed()
        with patch.dict(self.data, {"/pulls/8": other, PULLS: [other]}):
            self.assertScan(0, times=2)
        self.assertWithdrawnThenRenewed()

    def test_draft_timeout_rechecks_list(self):
        draft = dict(self.pr, number=8, draft=True)
        for state in ("success", "failure", None):
            with self.subTest(state=state):
                self.reset_history(state)
                routes = {"/pulls/8": repeat(TimeoutError), PULLS: repeat([draft])}
                with scripted_reads(routes) as calls:
                    review.main()
                    review.main()
                self.assertGreaterEqual(sum(call.args == (PULLS,) for call in calls.call_args_list), 4)
                self.assertEqual(self.writes, [review.shared_pending(C.head)] if state == "success" else [])

    def test_draft_fallback_matches_binding(self):
        draft = dict(self.pr, draft=True)
        self.seed()
        for change in (dict(number=8), dict(head=dict(draft["head"], sha="f" * 40)),
                       dict(base=dict(draft["base"], sha="e" * 40))):
            with self.subTest(change=change):
                lists = iter([[draft], [dict(draft, **change)]])
                with scripted_reads({DETAIL: repeat(TimeoutError), PULLS: lists}):
                    self.assertScan(1)
                self.assertFalse(self.writes)

    def test_ineligible_retires_trusted_only(self):
        self.pr["draft"] = True
        for records in ([], [saved("failure", OWNER)],
                        [saved(writer=dict(WRITER, id=5))],
                        [saved("success", target_url="other")]):
            self.statuses[:] = records
            self.assertScan(0)
        self.seed()
        self.check_stale_run()
        self.assertFalse(self.writes)

    def test_switch_retires_original_only(self):
        self.seed()

        def move():
            self.pr["head"]["sha"] = MOVED.head
            return DEFAULT

        with read_once(DETAIL, 2, move):
            self.assertScan(1)
        self.assertWithdrawn()
        self.pr["head"]["sha"] = C.head
        self.assertPendingRenewal()

    def test_ownership_change_forces_review(self):
        for changed in ([], [dict(self.pr, draft=True)], [self.pr_at(MOVED.head)]):
            with self.subTest(change=changed):
                self.reset_history("success")
                with read_once(PULLS, 2, changed):
                    self.assertScan(1)
                self.assertWithdrawnThenRenewed()

    def test_draft_rejects_other_pr_success(self):
        for draft in (False, True):
            with self.subTest(listed_draft=draft):
                self.reset_history("success")
                listed = dict(self.pr, number=8, draft=draft)
                current = dict(listed, draft=not draft)
                with patch.dict(self.data, {"/pulls/8": current, PULLS: [listed]}):
                    self.assertScan(0 if draft else 1)
                self.assertWithdrawn()

    def test_moved_draft_keeps_shared_head_visible(self):
        self.seed()
        first, other = (dict(self.pr, draft=True, number=n) for n in (8, 9))
        data = {"/pulls/8": self.pr_at(MOVED.head, draft=True, number=8), "/pulls/9": other,
                status_path(MOVED.head): [], PULLS: [first, other]}
        with patch.dict(self.data, data):
            self.assertScan(0)
        self.assertWithdrawn()

    def test_retirement_uses_latest_source_after_round_trip(self):
        self.seed()
        other = dict(self.pr, number=8)
        moved = self.pr_at(MOVED.head, number=8, merge_commit_sha=MOVED.merge)
        details = iter([moved, moved, other])
        with patch.dict(self.data, {PULLS: [other]}), scripted_reads({"/pulls/8": details}):
            self.assertScan(1)
        self.assertWithdrawn()

    def race_success(self, competing, *, lost=False):
        def post(route, payload=None):
            success = payload and payload.get("state") == "success"
            if success:
                self.statuses.insert(0, competing.copy())
            result = self.github(route, payload)
            if success and lost:
                raise TimeoutError
            return result

        return mock_calls(post)

    def test_concurrent_failure_wins(self):
        for writer, lost in product((OWNER, WRITER), (False, True)):
            with self.subTest(writer=writer["login"], lost=lost):
                self.reset_history()
                with self.race_success(saved("failure", writer, id=44), lost=lost):
                    self.assertScan(1)
                self.assertEqual([s["state"] for s in self.writes], ["success", "failure"])
                self.assertOutcomeIn("local", "blocked")

    def test_concurrent_renewal_cannot_be_hidden_by_success(self):
        self.completed()
        with self.race_success(renewal(LATE, id=44)):
            self.assertScan(1)
        self.assertRenewal()
        self.assertOutcome("unchanged")

    def test_unconfirmed_source_keeps_first_binding(self):
        moved = self.pr_at(MOVED.head, mergeable=None, merge_commit_sha=MOVED.merge)
        with scripted_reads({DETAIL: chain([DEFAULT], repeat(moved))}):
            self.assertScan(1)
        self.assertWithdrawn()
        self.switch_candidate()
        self.assertPendingRenewal(review.candidate(7))

    def test_withdrawal_recovers_candidate(self):
        for merge in (None, C.merge):
            with self.subTest(merge=merge):
                self.reset_history()
                unknown = dict(self.pr, mergeable=None, merge_commit_sha=merge)
                with read_once(DETAIL, 1, unknown):
                    self.assertScan(1)
                self.assertOnlyRenewal()
                self.check_replayed_summaries()

    def test_error_then_move_needs_review(self):
        def timeout(c):
            self.pr["head"]["sha"] = "e" * 40
            raise TimeoutError

        with mock_review("receipt", timeout):
            self.assertScan(1)
        self.assertWithdrawn()
        self.pr["head"]["sha"] = C.head
        new = self.switch_candidate()
        self.completed(when=EARLY)
        self.assertPendingRenewal(new)
        self.check_replayed_summaries()

    def timeline_event(self, when=CUTOFF):
        self.timeline["timelineItems"]["nodes"] = [dict(createdAt=when)]

    def force_push(self, target):
        self.timeline["lastForce"]["nodes"] = [dict(createdAt=CUTOFF, afterCommit=target)]

    def test_timeline_detects_round_trip(self):
        self.completed(when=EARLY)
        self.assertOutcome("success")
        self.timeline_event()
        self.assertOutcome("pending")
        self.assertIgnoredSummary(findings=True, when=EARLY)
        self.assertFreshSuccess()

    def test_force_then_fast_forward_needs_review(self):
        targets = (None, dict(oid="e" * 40))
        for target, prior, finding in product(targets, ("success", "pending", None), (False, True)):
            with self.subTest(target=target, prior=prior, finding=finding):
                self.seed(prior, renew=prior == "pending", created_at=EARLY)
                # Rewind at 14:00, old review completes at 14:05, fast-forward back at 14:10.
                self.force_push(target)
                self.timeline_event("2026-12-18T14:01:00Z")
                self.completed(findings=finding, when="2026-12-18T14:05:00Z")
                self.assertPendingRenewal()
                self.assertUnchangedSince("2026-12-18T14:11:00Z")
                self.assertFreshSuccess()
                self.assertOutcome("unchanged")

    def test_return_marker_precedes_first_available_summary(self):
        self.force_push(dict(oid=C.base))
        self.timeline_event()
        for reports, change in (([], {}), ([self.report] * 2, {}), ([], dict(potentialMergeCommit=None)),
                                ([dict(self.report, performed_via_github_app=None)], {})):
            with self.subTest(count=len(reports), change=change):
                self.reset_history()
                with patch.dict(self.data, {COMMENTS: reports}), patch.dict(self.timeline, change):
                    self.assertOutcome("pending")
                    self.assertOnlyRenewal()
                    self.assertUnchangedSince("2026-12-18T14:10:00Z")
                self.completed(when="2026-12-18T14:15:00Z")
                self.assertOutcome("success")
                self.assertEqual(len(self.writes), 2)

    def test_force_to_current_head_has_known_return_time(self):
        self.force_push(dict(oid=C.head))
        self.completed(when="2026-12-18T13:59:59Z")
        self.assertOutcome("pending")
        self.assertEqual(self.writes[-1], C.status("pending"))
        self.assertFreshSuccess()

    def test_timeline_and_candidate_markers_both_apply(self):
        self.statuses.append(renewal(LATE))
        self.timeline_event()
        self.assertIgnoredSummary()
        self.completed(when="2026-12-18T16:00:01Z")
        self.assertOutcome("success")

    def test_graphql_unknown_preserves_renewal(self):
        for renewed in (False, True):
            with self.subTest(renewed=renewed):
                self.reset_history("pending" if renewed else "success", renew=renewed, created_at=CUTOFF)
                self.completed()
                with patch.dict(self.timeline, potentialMergeCommit=None):
                    self.assertScan(0, times=2)
                self.assertEqual(self.writes, [] if renewed else [C.status("pending")])
                self.assertOutcome("success")

    def test_api_conflict_keeps_renewal(self):
        self.seed()
        with patch.dict(self.timeline, potentialMergeCommit=dict(oid="f" * 40)):
            self.assertScan(1, times=2)
        self.assertWithdrawnThenRenewed()

    def test_require_complete_pr_timeline(self):
        for change in (dict(headRefOid="f" * 40), dict(baseRefOid="f" * 40), dict(timelineItems=None),
                       dict(isDraft=True), dict(state="CLOSED"), dict(potentialMergeCommit=None),
                       dict(potentialMergeCommit=dict(oid="f" * 40)),
                       dict(timelineItems=dict(nodes=None)), dict(timelineItems=dict(nodes=[None])),
                       dict(lastForce=dict(nodes=None)), dict(lastForce=dict(nodes=[None])),
                       dict(timelineItems=dict(nodes=[dict(createdAt="bad")]))):
            with self.subTest(change=change), patch.dict(self.timeline, change):
                self.seed()
                review.main()
                self.assertEqual(self.statuses[0]["state"], "pending")

    def completed_after_renewal(self):
        marker = renewal()
        self.statuses.append(marker)
        self.completed()
        return marker

    def test_unconfirmed_detail_keeps_renewal(self):
        self.completed_after_renewal()
        unknown = dict(self.pr, mergeable=None, merge_commit_sha="f" * 40)
        for _ in range(2):
            with read_once(DETAIL, 1, unknown):
                self.assertScan(1)
        self.assertEqual(self.writes, [])
        self.assertOutcome("success")

    def test_unconfirmed_switch_keeps_renewal(self):
        marker = self.completed_after_renewal()
        with patch.dict(self.pr, mergeable=None, merge_commit_sha="f" * 40):
            self.assertScan(1, times=2)
        self.assertFalse(self.writes)
        self.assertOutcome("success")
        self.statuses[:] = [marker]
        self.assertPendingRenewal(self.switch_candidate())

    def test_round_trip_invalidates_renewal(self):
        self.completed_after_renewal()
        with mock_review("candidate", [C, ALTERNATE]):
            self.assertScan(1)
        self.assertOnlyRenewal()
        self.assertUnchangedSince(LATE)

    def test_list_glitch_keeps_review_time(self):
        for conflict_at in (1, 2, 3):
            with self.subTest(conflict_at=conflict_at):
                self.reset_history("pending", renew=True, created_at=CUTOFF)
                self.completed()
                conflict = dict(self.pr, merge_commit_sha="f" * 40)
                with read_once(PULLS, conflict_at, [conflict]):
                    self.assertScan(1)
                self.assertEqual(self.statuses[0]["state"], "pending")
                self.assertNotIn(C.status("pending", renew=True), self.writes)
                self.assertOutcome("success")

    def test_unstable_list_preserves_review_time(self):
        self.statuses.append(renewal())
        conflict = dict(self.pr, merge_commit_sha=ALTERNATE.merge)
        for _ in range(3):
            with scripted_reads({PULLS: cycle(([conflict], DEFAULT))}):
                self.assertScan(1)
        self.assertLessEqual(len(self.writes), 1)
        self.assertNotIn(C.status("pending", renew=True), self.writes)

    def test_list_timeout_uses_issues_to_revoke(self):
        issues = [dict(number=3), dict(number=7, pull_request=dict(url="unused"))]
        for prior in ("success", "failure", None):
            with self.subTest(prior=prior):
                self.reset_history(prior)
                with scripted_reads({PULLS: repeat(TimeoutError), OPEN_ISSUES: repeat(issues)}):
                    self.assertScan(1, times=2)
                self.assertEqual(self.writes, [] if prior == "failure" else [review.shared_pending(C.head)])

    def test_ownership_check_detects_deletion(self):
        self.seed()

        def delete(c, prior=None, **kwargs):
            self.data[COMMENTS] = []
            return True

        with mock_review("unique_head", delete):
            self.assertScan(1)
        self.assertOnlyStatus("pending")

    def test_unavailable_merge_before_source_move(self):
        moved = self.pr_at(MOVED.head)
        for issues, missing in product((False, True), (True, False)):
            with self.subTest(issues=issues, missing=missing):
                self.reset_history()
                first = dict(self.pr, mergeable=None if missing else True, merge_commit_sha=None if missing else C.merge)
                routes = {PULLS: repeat(TimeoutError if issues else [first]),
                          OPEN_ISSUES: repeat([dict(number=7, pull_request=True)]),
                          DETAIL: chain([first], repeat(moved))}
                with scripted_reads(routes):
                    self.assertScan(1)
                self.assertWithdrawn()
                self.assertPendingRenewal(self.switch_candidate())

    def check_move(self, path, prior, binding, state, expected, *, missing=False, unavailable=False):
        new = MOVED
        moved = self.pr_at(new.head, mergeable=None if missing else True,
                           merge_commit_sha=None if missing else new.merge)
        listed = dict(self.pr, draft=path not in ("ready", "withdraw"))
        other = dict(listed, number=9)
        self.reset_history(None if prior == "timeout" else prior)
        latest = [saved(state, renew=state == "pending", candidate=binding)]
        routes = {}
        if prior == "timeout":
            routes[status_path(C.head)] = repeat(TimeoutError)
        if path == "issues":
            routes[PULLS] = repeat(TimeoutError)
            routes[DETAIL] = chain([listed], repeat(DEFAULT))
        if path == "withdraw":
            snapshots = [listed, listed]
            routes[DETAIL] = chain(repeat(snapshots.pop, 2), repeat(TimeoutError if unavailable else DEFAULT))
            routes[COMMENTS] = repeat(TimeoutError)
            routes[PULLS] = repeat(lambda: DEFAULT if snapshots else [moved])
        data = {PULLS: [other, listed] if path == "shared" else [listed],
                "/pulls/9": other, DETAIL: moved,
                OPEN_ISSUES: [dict(number=7, pull_request=dict(url="unused"))]}
        tracking = self.track_heads({new.head: latest}, post_id=55)
        with patch.dict(self.data, data), scripted_reads(routes), tracking as posts:
            result = review.main()
        self.assertEqual(self.writes, [review.shared_pending(C.head)] if prior == "success" else [])
        self.assertEqual(posts[new.head], expected)
        self.assertEqual(result, int(path in ("ready", "issues", "withdraw") or prior == "timeout"))

    def test_move_retires_both_sources(self):
        paths = ("ready", "draft", "shared", "issues", "withdraw")
        for path, state, binding in product(paths, ("success", "failure"), (OTHER_MOVED, MOVED)):
            with self.subTest(path=path, pr=binding.number, state=state):
                pending = review.shared_pending(MOVED.head) if binding == OTHER_MOVED else MOVED.status("pending")
                self.check_move(path, "success", binding, state, [pending] if state == "success" else [])

    def test_listing_cannot_confirm_new_head(self):
        self.check_move("withdraw", "success", OTHER_MOVED, "success", [], unavailable=True)

    def test_moved_draft_checks_new_head_without_old_success(self):
        other = OTHER_MOVED
        for path, prior in product(("draft", "shared", "issues"), (None, "failure", "timeout")):
            with self.subTest(path=path, prior=prior):
                self.check_move(path, prior, other, "success", [review.shared_pending(other.head)])

    def test_moved_head_missing_candidate_preserves_renewal(self):
        new = MOVED
        for path in ("ready", "draft", "issues", "withdraw"):
            with self.subTest(path=path):
                self.check_move(path, "success", new, "pending", [], missing=True)
                self.check_move(path, "success", new, "success", [new.status("pending")], missing=True)

    def test_follow_moves_past_status_errors(self):
        middle, final = "e" * 40, "f" * 40
        other = review.Candidate(8, C.base, final, C.merge)
        for prior, state, draft in product((None, "failure", "timeout"), ("success", "failure"), (False, True)):
            with self.subTest(prior=prior, state=state, draft=draft):
                self.reset_history()
                records = {middle: [saved("failure", OWNER)] if prior == "failure" else [],
                           final: [saved(state, candidate=other)]}
                change = dict(mergeable=None, merge_commit_sha=None) if draft else {}
                first, last = (self.pr_at(head, **change) for head in (middle, final))
                routes = {DETAIL: chain(repeat(first, 1 if draft else 3), repeat(last))}
                if prior == "timeout":
                    routes[status_path(middle)] = repeat(TimeoutError)
                listing = patch.dict(self.data, {PULLS: [dict(self.pr, draft=draft)]})
                with listing, scripted_reads(routes), self.track_heads(records) as posts:
                    self.assertScan(int(not draft or prior == "timeout"))
                self.assertEqual(posts[final], [review.shared_pending(final)] if state == "success" else [])
                self.assertEqual(posts[middle], [] if prior else [review.shared_pending(middle)])

    def test_unstable_source_stops_after_bounded_rechecks(self):
        calls = 0

        def moving(path):
            nonlocal calls
            if path == DETAIL:
                calls += 1
                self.assertLess(calls, 12)
                return self.pr_at(f"{calls:040x}")
            if path.startswith("/commits/"):
                return [saved("failure", OWNER)]
            raise AssertionError(path)

        with mock_reads(moving), self.assertRaises(ValueError):
            review.retire(self.pr)
        self.assertTrue(3 <= calls < 12)
        self.assertFalse(self.writes)

    def test_confirmation_tracks_replacement(self):
        head = MOVED.head
        moved = self.pr_at(head, merge_commit_sha=MOVED.merge)
        changed = dict(moved, merge_commit_sha="1" * 40)
        for turn, state in product((2, 3), ("success", "pending", "failure")):
            with self.subTest(turn=turn, prior=state):
                self.reset_history()
                latest = [saved(state, renew=state == "pending", candidate=MOVED, created_at=NOON)]
                details = chain(repeat(DEFAULT, turn - 1), [changed], repeat(moved))
                with scripted_reads({DETAIL: details}), self.track_heads({head: latest}, post_id=88) as posts:
                    self.assertScan(1)
                self.assertEqual(self.writes[-1], review.shared_pending(C.head))
                self.assertEqual(posts[head], [] if state == "failure" else [review.shared_pending(head)])

    @contextmanager
    def stale_listing(self, draft=False, *, missing=False, failed_by=None):
        pr = self.pr_at(MOVED.head, draft=draft)
        status = status_path(MOVED.head)
        data = {PULLS: [pr]}
        if failed_by:
            data[DETAIL] = pr
            data[status] = [saved("failure", failed_by)]
        elif not missing:
            data[status] = []
        with patch.dict(self.data, data), patch.dict(self.past, headRefOid=MOVED.head):
            yield pr

    def transient_head(self, path, original):
        records = {}
        details = [self.pr]
        if path in ("history", "roundtrip"):
            if path == "roundtrip":
                details = [dict(self.pr, merge_commit_sha=ALTERNATE.merge)] + details * 4
            old = review.Candidate(7, C.base, "9" * 40, C.merge)
            self.past["commits"] = dict(nodes=[dict(commit=dict(oid=old.head))], pageInfo=dict(hasNextPage=False))
            records[old.head] = [saved(candidate=old)]
        elif path == "unknown":
            details = [dict(self.pr, mergeable=None, merge_commit_sha=None)]
        elif path == "withdraw":
            details *= 2
        elif path == "confirm":
            details.clear()
        routes = {DETAIL: chain(details, repeat(original))}
        with scripted_reads(routes), self.track_heads(records, post_id=44):
            if path == "confirm":
                review.withdraw(original, review.listed_candidate(original), switched=True, rechecked=C)
            else:
                self.assertScan(1)
                if records:
                    self.assertEqual(review.read(status_path(old.head))[0]["state"], "pending")

    def test_remember_transient_head(self):
        paths = ("history", "roundtrip", "initial", "withdraw", "confirm", "unknown")
        for path, prior in product(paths, (None, "success", "pending", "failure", "other")):
            with self.subTest(path=path, prior=prior):
                if path == "roundtrip" and prior not in ("success", "pending"):
                    continue
                self.pr["merge_commit_sha"] = C.merge
                if prior == "other":
                    self.reset_history("success", candidate=OTHER_PR)
                else:
                    self.reset_history(prior)
                writer = OWNER if path == "confirm" else None
                with self.stale_listing(failed_by=writer) as original, patch.dict(self.past):
                    self.transient_head(path, original)
                if prior in ("failure", "other"):
                    self.assertFalse(self.writes)
                    continue
                self.assertWithdrawn()
                new = C if path == "roundtrip" else self.switch_candidate()
                self.completed(when=EARLY)
                self.assertScan(0)
                self.assertRenewal(new)
                self.check_late_summary()

    def test_return_keeps_candidate_switch(self):
        changed = dict(self.pr, merge_commit_sha="f" * 40)
        for turn, prior in product(range(1, 5), ("success", "pending")):
            with self.subTest(turn=turn, prior=prior):
                self.reset_history(prior, renew=prior == "pending", created_at=NOON)
                with self.stale_listing(), read_once(DETAIL, turn, changed):
                    self.assertScan(1)
                self.assertWithdrawn()
                self.completed(when=EARLY)
                self.assertPendingRenewal()

    def test_replacement_rejects_stale_summary(self):
        cases = [(False, True, {}), (True, True, {}), (True, False, {}),
                 (True, False, dict(mergeable=None)), (True, False, dict(mergeable=None, merge_commit_sha=None))]
        for (draft, moved, change), findings in product(cases, (False, True)):
            with self.subTest(draft=draft, moved=moved, change=change, findings=findings):
                self.pr["merge_commit_sha"] = C.merge
                self.reset_history()
                listing = patch.dict(self.data, {PULLS: [dict(self.pr, draft=True)]})
                with patch.dict(self.pr, change), self.stale_listing(draft) if moved else listing:
                    self.assertScan(int(not draft), times=2)
                new = self.switch_candidate()
                self.completed(findings=findings, when=EARLY)
                self.assertScan(0)
                self.assertEqual(self.writes, [review.shared_pending(C.head), new.status("pending", renew=True)])
                self.check_late_summary()

    def test_replacement_survives_status_error(self):
        with self.stale_listing(missing=True):
            self.assertScan(1)
        self.assertWithdrawnThenRenewed()

    def test_ignore_ineligible_replacement(self):
        with self.stale_listing(draft=True):
            for change in (dict(draft=True), dict(user=dict(OWNER, id=4))):
                with patch.dict(self.pr, change):
                    self.assertScan(0)
        self.assertFalse(self.writes)

    def test_complete_security_review_requires_full_commit(self):
        for sha in ("", C.head[:7], None, "z" * 40):
            bad = dict(CLEAN, commit_sha=sha)
            self.assertSecurityPending(bad)
        del bad["commit_sha"]
        self.assertSecurityPending(bad)
        self.assertSecurityPending(dict(bad, commit_sha=C.base))

    def test_single_new_receipt_restores_withdrawn_candidate(self):
        self.seed()
        review.withdraw(self.pr)
        self.assertEqual(self.writes[-1], C.status("pending"))
        self.statuses[0]["created_at"] = CUTOFF
        self.assertFreshSuccess()

    def test_no_write_when_inputs_change(self):
        other = review.Candidate(7, C.base, C.head, "e" * 40)
        for name, responses in [("candidate", [C, other]), ("receipt", [review.receipt(C), ("pending", None)]),
                                ("history", [[], [saved("failure", OWNER)]])]:
            with mock_review(name, responses), self.assertRaises(ValueError):
                review.reconcile(7, C.head)
        self.assertFalse(self.writes)
