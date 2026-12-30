"""离线模拟官方 Codex 摘要、合并候选与提交状态。"""

import copy
from itertools import chain, cycle, product, repeat
import json
import os
import unittest
from contextlib import ExitStack, contextmanager
from functools import wraps
from unittest.mock import DEFAULT, patch

from scripts import verify_codex as gate
from scripts.verify_codex import Candidate, shared_pending


OK, FAIL, WAIT = "success", "failure", "pending"
C = Candidate(7, "a" * 40, "b" * 40, "c" * 40)
MOVED = Candidate(7, C.base, "e" * 40, "f" * 40)
PEER_MOVED = Candidate(8, MOVED.base, MOVED.head, MOVED.merge)
ALT = Candidate(7, C.base, C.head, "f" * 40)
OTHER_PR = Candidate(8, C.base, C.head, C.merge)


def log_path(head):
    return f"/commits/{head}/statuses?per_page=100"


STATUSES = log_path(C.head)
PAGE_TWO = STATUSES + "&page=2"
OPEN_ISSUES = "/issues?state=open&per_page=100"
OWNER = dict(id=304774077, login="shiyi-log", type="User")
WRITER = dict(id=41898282, login="github-actions[bot]", type="Bot")
CLEAN = dict(commit_sha=C.head, status="completed", has_any_findings=False, has_unresolved_findings=False)
DISABLED = dict(commit_sha=None, status=None, has_any_findings=None, has_unresolved_findings=None)
MISSING_MERGE = dict(mergeable=None, merge_commit_sha=None)
UNCONFIRMED = dict(mergeable=None, merge_commit_sha=ALT.merge)
MAIN = "/git/ref/heads/main"
DETAIL = "/pulls/7"
PULLS = "/pulls?state=open&base=main&per_page=100"
COMMENTS = "/issues/7/comments?per_page=100"
BOOL = False, True
OMITTED = object()


override = patch.dict


def environment(**values):
    return override(os.environ, **values)


def at(time):
    return f"2026-12-18T{time}Z"


NOON = at("12:00:00")
AFTER_REVIEW = at("15:12:00")
EARLY, CUTOFF, LATE = (at(f"{hour}:00:00") for hour in (13, 14, 16))


def mock_gate(*args, **kwargs):
    return patch.object(gate, *args, **kwargs)


def stub(method, effect):
    return mock_gate(method, side_effect=effect)


def timeout_at(method, after=None):
    def timeout(c):
        after()
        raise TimeoutError

    return stub(method, timeout if after is not None else TimeoutError)


def replies(routes):
    read = gate.read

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

    return stub("read", dispatch)


def read_once(route, occurrence, response):
    sequence = chain(repeat(DEFAULT, occurrence - 1), [response], repeat(DEFAULT))
    return replies({route: sequence})


def history_query(route, payload):
    return route == "graphql" and "beforeCommit" in payload["query"]


def gql_page(nodes, cursor=None):
    info = dict(hasNextPage=cursor is not None)
    if cursor is not None:
        info["endCursor"] = cursor
    return dict(nodes=nodes, pageInfo=info)


def page_for(nodes, variables, field, size):
    start = int(variables.get(field) or 0)
    end = start + size
    return dict(nodes=nodes[start:end], pageInfo=dict(hasNextPage=end < len(nodes), endCursor=str(end)))


def saved(state=OK, writer=WRITER, *, candidate=C, renew=False, **fields):
    row = candidate.status(state, renew)
    if writer == OWNER:
        row["target_url"] = row["target_url"].removesuffix(gate.RUN)
    return dict(row, creator=writer, **fields)


def renewal(when=CUTOFF, **fields):
    return saved(WAIT, renew=True, created_at=when, **fields)


def with_field(data, key, value):
    fields = {**data, key: value}
    if value is OMITTED:
        del fields[key]
    return fields


def summary(code=CLEAN, security=DISABLED):
    payload = {"code_review": code}
    if security is not OMITTED:
        payload["security_review"] = security
    data = json.dumps(payload, separators=(",", ":"))
    return ("<!-- codex-pull-request-review-summary -->\n"
            f"<!-- codex-review-state:v1 {data} -->\n\n<details>Codex Review Summary</details>")


class GitHubTests(unittest.TestCase):
    def test_scan_budget_stops_before_call(self):
        with environment(GH_TOKEN="offline"), mock_gate("remaining", 1), \
                patch("subprocess.run") as run:
            run.return_value.stdout = "{}"
            gate.read(DETAIL)
            with self.assertRaises(ValueError):
                gate.read(PULLS)
            run.assert_called_once()
            with mock_gate("deadline", 26), mock_gate("monotonic", return_value=0), \
                    mock_gate("remaining", 20):
                with gate.hold_back(14, 25):
                    gate.read(COMMENTS)
                self.assertLessEqual(run.call_args.kwargs["timeout"], 1)

    def test_cli_receives_only_required_environment(self):
        with environment(GH_TOKEN="offline", OTHER="unrelated"), \
                patch("subprocess.run") as run:
            run.return_value.stdout = "{}"
            self.assertEqual(gate.read(DETAIL), {})
            env = run.call_args.kwargs["env"]
            self.assertEqual(env["GH_TOKEN"], "offline")
            self.assertEqual(set(env), {"PATH", "HOME", "GH_TOKEN"})


class VerifyCodexTests(unittest.TestCase):
    eq = unittest.TestCase.assertEqual
    raises = unittest.TestCase.assertRaises
    true = unittest.TestCase.assertTrue
    false = unittest.TestCase.assertFalse
    case = unittest.TestCase.subTest
    excludes = unittest.TestCase.assertNotIn

    def setUp(self):
        fork = dict(id=1447253309, full_name="shiyi-log/duankou", private=False, owner=OWNER)
        repo = dict(id=1503368162, full_name="shiyi-work/duankou", private=False,
                    fork=True, default_branch="main", parent=fork)
        self.pr = dict(number=7, state="open", draft=False, user=OWNER, mergeable=True, merge_commit_sha=C.merge,
                       head=dict(ref="codex/task", repo=fork, sha=C.head), base=dict(ref="main", repo=repo, sha=C.base))
        self.alternate = dict(self.pr, merge_commit_sha=ALT.merge)
        self.other = dict(self.pr, number=8)
        self.report = dict(id=5, node_id="summary", updated_at=at("14:38:05"), body=summary(),
                           user=dict(id=199175422, login="chatgpt-codex-connector[bot]", type="Bot"),
                           performed_via_github_app=dict(id=1144995, slug="chatgpt-codex-connector"))
        self.node = dict(body=self.report["body"], isMinimized=False, lastEditedAt=self.report["updated_at"],
                         author=dict(databaseId=199175422), editor=dict(databaseId=199175422))
        self.timeline = dict(headRefOid=C.head, baseRefOid=C.base, isDraft=False, state="OPEN",
                             timelineItems=dict(nodes=[]), lastForce=dict(nodes=[]))
        self.writes, self.rows = [], []
        empty = gql_page([])
        self.past = dict(baseRefOid=C.base, headRefOid=C.head, commits=empty, pushes=empty)
        self.delta = dict(status="ahead", merge_base_commit=dict(sha=C.base))
        self.merge = dict(sha=C.merge, parents=[dict(sha=C.base), dict(sha=C.head)], tree=dict(sha="d" * 40))
        self.data = {
            "": repo, PULLS: [self.pr], DETAIL: self.pr,
            MAIN: dict(object=dict(sha=C.base)),
            f"/compare/{C.base}...{C.head}?per_page=1": self.delta,
            f"/git/commits/{C.merge}": self.merge, f"/git/commits/{C.head}": dict(sha=C.head, tree=dict(sha="d" * 40)),
            COMMENTS: [self.report], STATUSES: self.rows,
        }
        for fixture in (stub("call", self.github), patch("builtins.print"),
                     environment(GITHUB_REPOSITORY=gate.ORG, GITHUB_REF="refs/heads/main",
                                GITHUB_REPOSITORY_ID="1503368162", GITHUB_SHA=C.base,
                                GITHUB_EVENT_NAME="issue_comment", GITHUB_RUN_NUMBER="1", GH_TOKEN="offline")):
            fixture.start()
            self.addCleanup(fixture.stop)

    def routes(self, fixtures):
        return override(self.data, fixtures)

    def pr_at(self, head, **fields):
        return dict(self.pr, head=dict(self.pr["head"], sha=head), **fields)

    @contextmanager
    def track(self, records, *, post_id=None):
        call = gate.call
        posts = {head: [] for head in records}
        targets = {f"repos/{gate.ORG}/statuses/{head}": head for head in records}

        def dispatch(route, payload=None):
            if route not in targets:
                return call(route, payload)
            head = targets[route]
            posts[head].append(payload)
            row = dict(payload, creator=WRITER, id=post_id or sum(map(len, posts.values())))
            records[head].insert(0, row)
            return row

        data = {log_path(head): rows for head, rows in records.items()}
        with self.routes(data), stub("call", dispatch):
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
            self.eq(payload["variables"], {"id": "summary", "number": 7} if report else {"number": 7})
            self.assertIn("lastForce:", payload["query"])
            self.eq("node(id:$id)" in payload["query"], report)
            pr = dict(potentialMergeCommit=dict(oid=self.pr.get("merge_commit_sha")))
            pr.update(copy.deepcopy(self.timeline))
            return {"data": {"node": copy.deepcopy(self.node) if report else None, "repository": {"pullRequest": pr}}}
        path = route.removeprefix("repos/shiyi-work/duankou")
        if payload is None:
            return copy.deepcopy(self.data[path])
        self.eq(route, f"repos/shiyi-work/duankou/statuses/{C.head}")
        self.writes.append(payload)
        self.rows.insert(0, dict(payload, id=len(self.writes), creator=WRITER))
        if len(self.rows) > 100:
            self.data.setdefault(PAGE_TWO, []).insert(0, self.rows.pop())
        return self.rows[0]

    def revoked(self, posts, *heads):
        for head in heads:
            self.eq(posts[head], [shared_pending(head)])

    def pending(self):
        self.eq(self.rows[0]["state"], WAIT)

    def last_status(self, state, candidate=C):
        self.eq(self.writes[-1], candidate.status(state))

    def single(self, state):
        self.eq(self.writes, [C.status(state)])

    def one_renewal(self, candidate=C):
        self.eq(self.writes, [candidate.status(WAIT, renew=True)])

    def renewed(self, candidate=C):
        self.eq(self.writes[-1], candidate.status(WAIT, renew=True))

    def withdrawn(self, expected=True):
        self.eq(self.writes, [shared_pending(C.head)] if expected else [])

    def suspended(self, number):
        self.eq(self.writes, [gate.suspended(number, C.head, C.base, {})])

    def idle(self):
        self.false(self.writes)

    def states(self, *states):
        self.eq([s["state"] for s in self.writes], list(states))

    def seed(self, state=OK, **fields):
        self.rows[:] = [saved(state, **fields)] if state else []

    def expect(self, expected=OK):
        self.eq(gate.reconcile(7, C.head), expected)

    def one_of(self, *states):
        self.assertIn(gate.reconcile(C.number, C.head), states)

    def rescan(self, *fixtures, code=1, times=1):
        self.seed()
        self.scan(code, *fixtures, times=times)

    def scan(self, exit_code, *fixtures, times=1):
        with ExitStack() as stack:
            for fixture in fixtures:
                stack.enter_context(fixture)
            for _ in range(times):
                self.eq(gate.main(), exit_code)

    def unknown_merge(self):
        return override(self.pr, MISSING_MERGE)

    def reset(self, prior=None, **fields):
        self.writes.clear()
        self.seed(prior, **fields)

    @contextmanager
    def scenario(self, initial=None, **params):
        with self.case(**params):
            self.reset(initial)
            yield

    def cases(*, initial=None, **axes):
        def decorate(test):
            @wraps(test)
            def run(self):
                for values in product(*axes.values()):
                    params = dict(zip(axes, values))
                    with self.case(**params):
                        self.reset(initial)
                        test(self, **params)
            return run
        return decorate

    def unchanged(self):
        self.expect("unchanged")

    def pending_result(self):
        self.expect(WAIT)
        self.last_status(WAIT)

    def renew(self, candidate=C):
        self.expect(WAIT)
        self.renewed(candidate)

    def rebound(self):
        self.withdrawn()
        self.renew()

    def ignored(self, *, since=None, **fields):
        if since is not None:
            self.rows[0]["created_at"] = since
        self.completed(**fields)
        self.unchanged()

    def still(self, when):
        self.rows[0]["created_at"] = when
        self.unchanged()

    def fresh(self, **fields):
        self.completed(**fields)
        self.expect()

    def test_verified_once_and_revoked_when_hidden(self):
        self.scan(0)
        self.unchanged()
        self.single(OK)
        self.node["isMinimized"] = True
        self.pending_result()

    def test_wrong_source_or_event(self):
        for obj, change in [(self.pr, dict(draft=True)), (self.pr, dict(user=dict(OWNER, id=1))),
                            (self.pr["head"], dict(ref="main")), (self.pr["head"], dict(repo=None)),
                            (self.pr["base"], dict(ref="other")), (self.pr, dict(state="closed"))]:
            with override(obj, change):
                self.false(gate.eligible(self.pr))
        for change in [dict(GITHUB_EVENT_NAME="pull_request"), dict(GITHUB_REPOSITORY=gate.PERSONAL),
                       dict(GITHUB_REF="refs/heads/other")]:
            with override(os.environ, change), self.raises(ValueError):
                gate.main()
        self.idle()

    def test_tampered_or_missing_report(self):
        for obj, change in [(self.report["user"], dict(id=1)), (self.report["performed_via_github_app"], dict(id=1)),
                            (self.node, dict(body="edited")), (self.node, dict(editor=None)),
                            (self.node, dict(editor=dict(databaseId=1))), (self.node, dict(isMinimized=True)),
                            (self.node, dict(author=dict(databaseId=1)))]:
            with override(obj, change):
                self.one_of(WAIT, "unchanged")
        for count in (0, 2):
            self.data[COMMENTS] = [self.report] * count
            self.one_of(WAIT, "unchanged")
        self.single(WAIT)

    def test_verdict_requires_current_unambiguous_completion(self):
        for body in ("👍", summary() * 2, summary().replace("v1 ", "v2 "), summary({}),
                     summary().replace('"status":', '"status":"failed","status":'),
                     summary(dict(CLEAN, commit_sha=C.base)), summary(dict(CLEAN, status="failed")),
                     summary(dict(CLEAN, status="in_progress")), summary(dict(CLEAN, has_any_findings=0))):
            self.eq(gate.verdict(body, C.head), WAIT)
        self.eq(gate.verdict(summary(dict(CLEAN, has_any_findings=True)), C.head), FAIL)
        self.bad_security(dict(CLEAN, has_unresolved_findings=True))

    def test_local_and_cloud_blockers(self):
        self.seed(FAIL, writer=OWNER)
        self.expect("local")
        self.idle()
        self.seed(writer=OWNER)
        self.set_report(summary(dict(CLEAN, has_unresolved_findings=True)))
        self.expect(FAIL)
        expected = C.status(FAIL)
        expected["target_url"] += "#since-0"
        self.eq(self.writes, [expected])
        self.expect("blocked")

    def test_candidate_and_list_must_be_complete(self):
        for obj, change in [(self.delta, dict(status="diverged")), (self.merge, dict(parents=[])),
                            (self.merge, dict(tree=dict(sha=C.base))), (self.pr, dict(mergeable=None)),
                            (os.environ, dict(GITHUB_SHA=C.head)),
                            (self.data, {COMMENTS: None})]:
            with override(obj, change), self.raises(ValueError):
                gate.reconcile(7, C.head)
        self.idle()

    def test_old_success_does_not_cover_another_candidate(self):
        self.data[COMMENTS] = []
        for base, merge in (("d" * 40, C.merge), (C.base, "e" * 40)):
            old = Candidate(C.number, base, C.head, merge)
            self.seed(candidate=old)
            self.renew()
        legacy = saved(FAIL, OWNER,
                      description=f"Codex failure on PR #7, candidate {C.merge}")
        self.true(gate.matches(C, legacy))
        self.false(gate.matches(C, dict(legacy, creator=WRITER)))

    def test_missing_evidence_invalidates_legacy_success(self):
        self.seed(writer=OWNER)
        self.data[COMMENTS] = []
        self.expect(WAIT)

    def test_new_base_requires_review(self):
        self.seed(candidate=OTHER_PR)
        self.expect(WAIT)
        self.still(self.report["updated_at"])
        self.report["updated_at"] = at("15:00:00")
        self.unchanged()
        self.set_report(summary(CLEAN, CLEAN))
        self.unchanged()
        self.fresh(when=at("14:59:50.133700"), reason="Manual request")

    def test_error_or_shared_head_withdraws_old_success(self):
        for data in ({COMMENTS: None}, {PULLS: [self.pr, self.other]}):
            self.rescan(self.routes(data))
            self.pending()

    def test_trusted_failures_cannot_be_overwritten(self):
        other = Candidate(8, C.base, C.head, "a" * 40)
        for writer, candidate in ((WRITER, C), (WRITER, ALT), (OWNER, C), (OWNER, other)):
            self.seed(FAIL, writer=writer, candidate=candidate)
            for count in (0, 1):
                self.data[COMMENTS] = [self.report] * count
                self.one_of("blocked", "local")
        self.idle()

    def set_report(self, body):
        self.report["body"] = self.node["body"] = body

    def completed(self, *, findings=False, when=at("15:11:04.122000"), reason="PR opened"):
        code = dict(CLEAN, has_any_findings=findings)
        row = (f'\n| 📝 **Code Review** | ✅ **Completed** <relative-time datetime="{when}">{when}'
               f'</relative-time> | `{C.head[:7]}` | {reason} |')
        self.set_report(summary(code) + row)

    def early(self, findings=False):
        self.completed(findings=findings, when=EARLY)

    def check_renewal_after_switch(self, candidate):
        self.early()
        self.scan(0)
        self.renewed(candidate)
        self.check_late_summary()

    def check_late_summary(self):
        self.still(CUTOFF)
        self.fresh()

    def check_stale_failure(self):
        self.ignored(findings=True, when=EARLY)
        self.fresh()

    def check_replays(self):
        self.rows[0]["created_at"] = CUTOFF
        self.ignored(findings=False, when=EARLY)
        self.check_stale_failure()

    def restore_sha(self):
        self.pr["merge_commit_sha"] = C.merge

    def switch(self):
        new = ALT
        self.pr["merge_commit_sha"] = new.merge
        self.data[f"/git/commits/{new.merge}"] = dict(self.merge, sha=new.merge)
        return new

    def test_first_wait_precedes_late_summary(self):
        with self.routes({COMMENTS: []}):
            self.expect(WAIT)
            self.single(WAIT)
        self.renew(self.switch())
        self.ignored(since=AFTER_REVIEW)

    def test_renewal_survives_replay(self):
        self.seed()
        new = self.switch()
        self.early()
        self.expect(WAIT)
        self.rows[0]["created_at"] = CUTOFF
        self.fresh()
        self.early()
        self.expect(WAIT)
        self.last_status(WAIT, new)
        self.still(LATE)
        self.check_stale_failure()
        self.scan(1, timeout_at("receipt"))
        self.last_status(WAIT, new)
        self.ignored(when=EARLY)
        self.completed(findings=True)
        self.expect(FAIL)
        self.expect("blocked")

    def test_latest_trusted_renewal_across_pages(self):
        marker = renewal()
        self.rows[:] = [saved(WAIT)] + [dict(context="OTHER_PR")] * 99
        self.data[PAGE_TWO] = [
            marker, dict(marker, creator=OWNER, created_at=EARLY),
            dict(marker, **OTHER_PR.status(WAIT, renew=True), created_at=EARLY),
            dict(marker, created_at=NOON)]
        for when in ("bad", EARLY, at("14:00:00.999000")):
            self.ignored(when=when)
        self.completed()
        with override(marker, created_at=None):
            self.unchanged()
        self.expect()

    def test_late_write_cannot_hide_a_change_on_page_two(self):
        transitions = [saved(WAIT, candidate=c, renew=True) for c in (OTHER_PR, ALT)]
        transitions.append(dict(shared_pending(C.head), creator=WRITER))
        for transition, state, dirty in product(transitions, (OK, WAIT), (True, False)):
            self.rows[:] = [saved(state)] + [dict(context="other")] * 99
            self.data[PAGE_TWO] = [
                dict(transition, created_at=CUTOFF), renewal(NOON)]
            self.early(dirty)
            self.renew()
            self.check_replays()

    def test_success_ack_lost_after_newer_candidate(self):
        self.early()
        marker = renewal(candidate=ALT)
        self.scan(1, self.race_post(marker, lost=True))
        self.eq(self.writes[0], C.status(OK))
        self.assertIn(marker, self.rows)
        self.renewed()
        self.unchanged()
        self.check_replays()

    def test_first_error_then_stale_summary(self):
        self.scan(1, self.routes({COMMENTS: None}), times=2)
        self.single(WAIT)
        self.check_renewal_after_switch(self.switch())

    def test_first_tree_timeout_recovers_on_same_candidate(self):
        self.scan(1, timeout_at("verify_tree"))
        self.single(WAIT)
        self.expect()

    def test_candidate_changes_during_first_error(self):
        self.scan(1, timeout_at("receipt", self.switch))
        self.one_renewal(gate.candidate(7))
        self.ignored(since=LATE)

    def test_review_after_unknown_candidate(self):
        self.scan(1, self.unknown_merge())
        self.states(WAIT)
        self.renew()

    def test_lost_candidate_blocks_stale_success(self):
        self.seed()
        self.switch()

        self.scan(1, timeout_at("verify_tree", lambda: self.pr.update(MISSING_MERGE)))
        self.pr.update(mergeable=True, merge_commit_sha=C.merge)
        self.renew()

    def check_candidate_seen_only_on_retry(self, findings):
        self.seed(WAIT)
        new = self.switch()
        self.early(findings)
        self.scan(1, timeout_at("candidate"), times=2)
        self.one_renewal(new)
        self.restore_sha()
        self.renew()
        self.check_late_summary()

    def test_retry_switch_rejects_old_success(self):
        self.check_candidate_seen_only_on_retry(False)

    def test_retry_switch_rejects_old_failure(self):
        self.check_candidate_seen_only_on_retry(True)

    @cases(initial=WAIT, findings=BOOL)
    def test_unknown_cross_pr_merge_rejects_receipt(self, findings):
        other = dict(self.other, **MISSING_MERGE)
        self.early(findings)
        self.scan(1, self.routes({"/pulls/8": other, PULLS: [other]}), times=2)
        self.suspended(8)
        self.renew()
        self.check_late_summary()

    def test_unknown_merge_keeps_pending_and_renewal(self):
        for renew in BOOL:
            self.seed(WAIT, renew=renew, created_at=CUTOFF)
            self.scan(1, self.unknown_merge())
            self.idle()
            self.early()
            self.expect("unchanged" if renew else OK)
            self.writes.clear()

    def test_unknown_merge_rejects_old_base(self):
        old = Candidate(C.number, "e" * 40, C.head, C.merge)
        self.seed(WAIT, candidate=old)
        self.scan(1, self.unknown_merge())
        self.suspended(7)

    def share_head(self):
        self.data[PULLS].append(self.other)
        self.data["/pulls/8"] = self.other

    def test_shared_head_has_one_neutral_marker(self):
        self.share_head()
        for prior in (None, WAIT, OK):
            with self.scenario(prior, prior=prior):
                self.scan(1, times=2)
                self.withdrawn()
                self.false(gate.matches(C, self.rows[0]))

    def test_shared_switch_rejects_old_receipt(self):
        self.seed()
        self.share_head()
        self.scan(1)
        self.switch()
        self.scan(1)
        self.data[PULLS].pop()
        self.restore_sha()
        self.early()
        self.renew()
        self.still(CUTOFF)
        self.check_stale_failure()

    @cases(prior=(None, WAIT))
    def test_ownership_error_keeps_candidate(self, prior):
        self.reset(prior)
        self.switch()
        self.scan_revoke(1, timeout_at("unique_head"))
        self.restore_sha()
        self.renew()

    @cases(prior=(WAIT, OK, None))
    def test_switch_before_base_timeout(self, prior):
        def restore_merge():
            if self.pr["merge_commit_sha"] != C.merge:
                self.restore_sha()
                raise TimeoutError
            return DEFAULT

        self.reset(prior)
        self.switch()
        self.scan(1, replies({MAIN: repeat(restore_merge)}))
        self.one_renewal()
        self.ignored(since=LATE)

    def test_missing_detail_uses_neutral_marker(self):
        self.rescan(self.detail_reads(then=TimeoutError))
        self.rebound()

    @cases(switched_at=(1, 2, 3))
    def test_unconfirmed_merge_sha_survives_retry(self, switched_at):
        self.reset(OK if switched_at < 3 else WAIT)
        self.early()
        unknown = dict(self.pr, **UNCONFIRMED)
        self.scan(1, read_once(DETAIL, switched_at, unknown))
        self.renewed()
        self.check_replays()

    @cases(initial=WAIT, merge=(C.merge, "f" * 40))
    def test_retry_list_vs_prior_binding(self, merge):
        listed = dict(self.pr, merge_commit_sha=merge)
        with self.unknown_merge(), read_once(PULLS, 2, [listed]) as calls:
            self.scan(1)
        self.eq(sum(call.args == (PULLS,) for call in calls.call_args_list), 2)
        self.withdrawn(expected=merge != C.merge)
        self.expect(OK if merge == C.merge else WAIT)

    def test_switch_only_visible_in_pr_list_requires_review(self):
        self.rescan(self.routes({PULLS: [self.alternate]}))
        self.eq(self.writes[-1]["state"], WAIT)
        self.assertNotEqual(self.writes[-1], C.status(WAIT))
        self.one_of(WAIT, "unchanged")
        self.renewed()

    def test_list_error_leaves_owner_unknown(self):
        self.rescan(timeout_at("receipt"), timeout_at("unique_head"))
        self.rebound()

    def test_context_case_cannot_hide_failures_or_renewals(self):
        for creator in (WRITER, OWNER):
            self.seed(FAIL, writer=creator, context=gate.CONTEXT.lower())
            self.one_of("blocked", "local")
        self.seed(WAIT, renew=True, context=gate.CONTEXT.upper(), created_at=LATE)
        self.ignored()
        self.idle()

    @cases(initial=OK, head=(OMITTED, None, "e" * 40), page=(1, 2))
    def test_empty_history_pages_require_the_listed_head(self, head, page):
        changed = with_field(self.past, "headRefOid", head)
        first = dict(self.past, commits=gql_page([], "more"))
        pages = iter([first, changed] if page == 2 else [changed])

        def api(route, payload=None):
            if history_query(route, payload):
                return {"data": {"repository": {"pullRequest": next(pages)}}}
            return self.github(route, payload)

        self.scan(1, stub("call", api))
        self.rebound()

    def test_history_detects_transient_source(self):
        self.rescan(self.stale_listing(failed_by=OWNER), override(self.past, headRefOid=C.head))
        self.rebound()

    def test_summary_detects_transient_head(self):
        self.rescan(self.stale_listing(failed_by=dict(OWNER, id=0)), mock_gate("verify_tree"))
        self.withdrawn()

    def test_one_timeout_does_not_prevent_other_revocations(self):
        self.seed()
        with self.stale_listing(failed_by=OWNER) as pr:
            lost = Candidate(7, C.base, "9" * 40, C.merge)
            with replies({log_path(lost.head): repeat(TimeoutError)}), self.raises(ValueError):
                gate.withdraw(pr, lost, rechecked=C, shared=True)
        self.withdrawn()

    def test_only_explicit_negative_status_skips_lookup(self):
        item = dict(context=gate.CONTEXT.lower(), state="PENDING")
        for items in ([item], [], [dict(item, state="SUCCESS")], [item, item], [{}]):
            self.eq(gate.priority(dict(status=dict(contexts=items))) is None, items == [item])

    def long_history(self):
        nodes = [dict(commit=dict(oid=f"{i:040x}")) for i in range(101)]
        self.past["commits"] = gql_page(nodes)
        for row in nodes:
            self.data[log_path(row["commit"]["oid"])] = []
        return nodes

    def test_draft_scans_later_history(self):
        head = self.long_history()[-1]["commit"]["oid"]
        with override(self.pr, draft=True), self.track({head: [saved()]}) as posts:
            self.scan(1)
            self.scan(0)
            self.revoked(posts, head)
        self.true(all(s["state"] == WAIT for s in self.writes))

    def test_blocked_draft_rotates_without_writing_progress(self):
        head = self.long_history()[-1]["commit"]["oid"]
        for draft, writer in ((True, WRITER), (False, OWNER)):
            self.reset(FAIL, writer=writer, candidate=ALT)
            with override(self.pr, draft=draft), self.track({head: [saved()]}) as posts:
                for i in ("1", "2"):
                    self.scan(1, environment(GITHUB_RUN_NUMBER=i))
                self.true(posts[head])
            self.idle()

    def test_unbounded_fallback_stops_without_approval(self):
        nodes = self.long_history()
        self.seed(FAIL, candidate=OTHER_PR)
        self.scan(1)
        self.true(all(s["state"] == WAIT for s in self.writes))
        self.scan(1, override(self.rows[1], creator=OWNER))
        lost = nodes[0]["commit"]
        with self.track({lost["oid"]: [saved()]}) as posts:
            self.scan(0)
            self.true(posts[lost["oid"]])
        lost["node"] = "prior"
        status = dict(contexts=[dict(context=gate.CONTEXT, state="SUCCESS")])
        other = nodes[-1]["commit"]
        other["status"] = status
        for self.ancestor in (None, lost, dict(lost, status=dict(contexts=[dict(state="SUCCESS")]))):
            with self.track({h["oid"]: [saved()] for h in (other, lost)}) as posts:
                self.scan(1)
                self.true(all(posts.values()))
        self.ancestor = dict(lost, status=dict(contexts=[dict(context="CI", state="SUCCESS")]))
        self.scan(0, replies({log_path(nodes[40]["commit"]["oid"]): repeat(TimeoutError)}))
        self.ancestor = dict(lost, status=status)
        with self.track({lost["oid"]: [saved()]}) as posts:
            self.scan(0)
            self.revoked(posts, lost["oid"])
        self.renewed()
        self.check_replays()

    def test_low_budget_does_not_publish_success(self):
        with mock_gate("remaining", 10), self.raises(ValueError):
            self.expect()
        self.idle()

    def budgeted(self, respond, *, commits=None, pushes=None, enforce=True, calls=None):
        def counted(route, payload=None):
            if enforce and gate.remaining <= 0:
                raise ValueError("exhausted")
            gate.remaining -= 1
            if calls is not None:
                calls.append(route)
            if history_query(route, payload):
                for field, nodes, size in (("commits", commits, 100), ("pushes", pushes, 20)):
                    if nodes is not None:
                        self.past[field] = page_for(nodes, payload["variables"], field, size)
            return respond(route, payload)

        return stub("call", counted)

    def page(self, route):
        start = (int(route.partition("&page=")[2] or 1) - 1) * 100
        return slice(start, start+100)

    def comparison(self, commits, total=None):
        count = len(commits) if total is None else total
        return dict(base_commit=dict(sha=C.base), commits=commits, total_commits=count)

    def compare_path(self, tip):
        return f"/compare/{C.base}...{tip}?per_page=100&page=1"

    def test_many_comment_pages_need_post_write_reserve(self):
        for page in range(1, 20):
            path = COMMENTS if page == 1 else f"{COMMENTS}&page={page}"
            self.data[path] = [dict(user=OWNER, id=page)] * 100
        self.data[COMMENTS + "&page=20"] = [self.report]
        requests = []
        with self.budgeted(self.github, calls=requests), mock_gate("remaining", 220):
            self.expect()
            before_post = requests.index(f"repos/{gate.ORG}/statuses/{C.head}")
            self.true(len(requests) - before_post > 25)
            self.reset()
            gate.remaining = before_post + 25
            with self.raises(ValueError):
                self.expect()
            self.idle()

    def test_external_pulls_never_consume_history_budget(self):
        pulls = []
        for n in range(10, 40):
            pr = self.pr_at(MOVED.head, number=n, user=dict(OWNER, id=n))
            self.data[f"/pulls/{n}"] = pr
            pulls.append(pr)
        self.data[PULLS] = pulls + [self.pr]
        self.data[log_path(MOVED.head)] = []
        with mock_gate("retire_previous", wraps=gate.retire_previous) as history:
            self.scan(0)
            history.assert_called_once_with(self.pr, 1)
        self.single(OK)

    def test_retire_only_own_prior_head(self):
        former = MOVED.head
        old = dict(oid=former, status=None)
        tip = dict(oid="9" * 40, status=dict(contexts=[dict(context=gate.CONTEXT, state="PENDING")]))
        for field, node in (("commits", dict(commit=old)), ("pushes", dict(id="force", beforeCommit=old)),
                            ("pushes", dict(id="force", beforeCommit=tip))):
            def api(route, payload=None):
                if "/compare/" in route and "per_page=100" in route:
                    heads = [former, tip["oid"]] if node["beforeCommit"] == tip else [former]
                    return self.comparison([dict(sha=h) for h in heads])
                if history_query(route, payload):
                    cursor = payload["variables"].get(field)
                    if not cursor:
                        page = gql_page([], "more")
                        return {"data": {"repository": {"pullRequest": {**self.past, field: page}}}}
                    self.eq(cursor, "more")
                return self.github(route, payload)

            for number, state in ((7, OK), (8, OK), (7, FAIL)):
                with self.case(field=field, number=number, state=state):
                    binding = MOVED if number == 7 else PEER_MOVED
                    records = [saved(state, candidate=binding)]
                    page = gql_page([node])
                    tracking = self.track({former: records}, post_id=88)
                    with override(self.past, {field: page}), stub("call", api), tracking as posts:
                        self.scan(0, times=2)
                    expected = [shared_pending(former)] if number == 7 and state == OK else []
                    self.eq(posts[former], expected)

    def test_ancestor_timeout_allows_revocation(self):
        self.past["pushes"] = gql_page([dict(id="force", beforeCommit=dict(oid=MOVED.head))])
        first = dict(base_commit=dict(sha=C.base), total_commits=3, commits=[dict(sha="1" * 40)])
        records = {c: [saved()] for c in [MOVED.head, "1" * 40]}
        with self.track(records) as posts, self.routes({self.compare_path(MOVED.head): first}):
            self.scan(1)
        self.revoked(posts, *records)

        with mock_gate("remaining", 90), mock_gate("read") as read:
            list(gate.previous_heads(self.pr, []))
            read.assert_not_called()

    def test_force_push_history_resumes_with_real_budget(self):
        tips = [f"{i:040x}" for i in range(130)]
        calls = []
        for tip in tips:
            heads = [MOVED.head, tip] if tip == tips[-1] else [tip]
            self.data[self.compare_path(tip)] = self.comparison([dict(sha=h) for h in heads])
            self.data[log_path(tip)] = []

        nodes = [dict(id=h, beforeCommit=dict(oid=h)) for h in tips]
        tracking = self.track({MOVED.head: [saved()]})
        with tracking as posts, self.budgeted(gate.call, pushes=nodes, calls=calls):
            for run in range(1, 13):
                with environment(GITHUB_RUN_NUMBER=str(run)):
                    if gate.main() == 0:
                        break
                self.pending()
            covered = {r.split("...")[1][:40] for r in calls if "/compare/" in r and "per_page=100" in r}
            self.eq(covered, set(tips))
            self.revoked(posts, MOVED.head)
            self.last_status(OK)

    def test_draft_refreshes_success_after_checkpoint(self):
        head = MOVED.head
        rows = [saved(id=70)] + [dict(context="CI", id=i) for i in range(500)]
        clue = dict(context=gate.CONTEXT, state="SUCCESS", targetUrl=rows[0]["target_url"])
        old = dict(oid=head, status=dict(contexts=[clue]))
        self.past["commits"] = gql_page([dict(commit=old)])

        def statuses(route, payload):
            if log_path(head) in route:
                return rows[self.page(route)]
            return dispatch(route, payload)

        with override(self.pr, draft=True), self.track({head: rows}) as posts:
            dispatch = gate.call
            with self.budgeted(statuses, enforce=False):
                self.scan(1)
                self.revoked(posts, head)
                self.true(gate.batch_suffix(self.rows[0]))
                rows.insert(0, saved(id=71))
                self.scan(0)
                self.eq(posts[head], [shared_pending(head)] * 2)

    def test_repeated_foreign_successes_leave_budget_for_batches(self):
        small = product([0], (4, 22, 32))
        large = product((16, 101), (100, 130, 136, 160, 165, 169, 300))
        for size, count in chain(small, large):
            self.reset()
            self.foreign_history(size, count)

    def foreign_history(self, size, count, *, explicit=False):
        nodes = [] if explicit else self.long_history()[:size]
        record = saved(candidate=OTHER_PR)
        for i in range(count):
            head = f"{i if explicit else i+1000:040x}"
            clue = dict(context=gate.CONTEXT, state="SUCCESS")
            if explicit:
                clue.update(targetUrl=record["target_url"])
            nodes.append(dict(commit=dict(oid=head, status=dict(contexts=[clue]))))
            self.data[log_path(head)] = [record.copy()]

        def crowded(route, payload):
            if count in (4, 22, 32, 100) and "/statuses?" in route and STATUSES not in route:
                path, _, page = route.partition("&page=")
                if page == ("40" if count == 4 else "5"):
                    return self.github(path)
                return [dict(context=page or "other")] * 100
            if count in (4, 22, 32, 136) and COMMENTS in route:
                if route.endswith("&page=17" if count == 22 else "&page=4"):
                    return [self.report]
                return [dict(user=OWNER, id=route)] * 100
            if count == 130 and STATUSES in route:
                rows = self.rows + [dict(context=str(i)) for i in range(400)]
                return rows[self.page(route)]
            return self.github(route, payload)

        counted = self.budgeted(crowded, commits=nodes)
        if explicit:
            self.scan(0, counted)
            self.single(OK)
            return
        with counted:
            for _ in range(30):
                if gate.main() == 0:
                    break
                self.pending()
            self.last_status(OK)
            self.true(gate.remaining > 0)

    def test_many_foreign_bindings_do_not_starve_current_review(self):
        self.foreign_history(0, 250, explicit=True)

    @cases(prior=(None, OK, WAIT, FAIL), budget=(18, 70, 120, 127))
    def test_deferred_history(self, prior, budget):
        self.reset(prior, renew=prior == WAIT, created_at=NOON)
        self.completed()
        with self.budgeted(self.github, commits=self.long_history()):
            self.scan(1, mock_gate("REQUESTS", budget))
            self.eq(self.writes, [] if prior in (FAIL, WAIT) else [C.status(WAIT)])
            if prior != FAIL:
                self.scan(1, times=2)
                self.scan(0)
                self.last_status(OK)

    @cases(draft=(True, False))
    def test_exhausted_comments_still_revoke_both_heads(self, draft):
        self.seed()
        other = self.pr_at(MOVED.head, number=8, draft=draft, merge_commit_sha=MOVED.merge)
        self.data[PULLS] = [self.pr, other]
        self.data["/pulls/8"] = other
        calls = []

        def crowded(route, payload):
            if STATUSES in route:
                rows = self.rows[:-1] + [dict(context=str(i)) for i in range(300)] + self.rows[-1:]
                return rows[self.page(route)]
            if "/issues/7/comments" in route:
                return [dict(user=OWNER, id=len(calls))] * 100
            return dispatch(route, payload)

        with self.track({MOVED.head: [saved(candidate=PEER_MOVED)]}) as posts:
            dispatch = gate.call
            self.scan(1, self.budgeted(crowded, calls=calls))
        self.assertLessEqual(len(calls), gate.REQUESTS)
        self.eq(posts[MOVED.head], [shared_pending(MOVED.head) if draft else PEER_MOVED.status(WAIT)])
        self.eq(self.writes[-1]["state"], WAIT)

    def test_missing_counts_keep_revocations(self):
        self.seed(FAIL)
        tip = MOVED.head
        self.past["pushes"] = gql_page([dict(id="f", beforeCommit=dict(oid=tip))])
        for page in ({}, dict(total_commits=None)):
            self.data[self.compare_path(tip)] = page
            with self.track({tip: [saved()]}) as posts:
                self.scan(1)
                self.revoked(posts, tip)
        self.idle()

    def test_nested_rotation_and_costly_tips(self):
        cases = [(64, 5, 4, True, 1), (64, 5, 8, True, 2), (32, 500, 448, True, 1),
                 (32, 500, 300, False, 1), (1, 1186, 45, False, 1),
                 (1, 2601, 180, False, 1), (1, 4401, 145, False, 1), (1, 267, 12, False, 1),
                 (1, 14001, 280, False, 1), (1, 26, 32, True, 1), (1, 26, 8, False, 1), (1, 10, 8, False, 1)]
        for case in cases:
            self.nested_rotation(*case)

    def nested_rotation(self, total, count, rounds, blocked, peers):
        tips = [f"{i:040x}" for i in range(total)]
        status = dict(contexts=[dict(context=gate.CONTEXT, state="PENDING")])
        nodes = [dict(id=h, beforeCommit=dict(oid=h, status=status)) for h in tips]
        seen, ids, clues = set(), {}, {}
        self.reset(FAIL if blocked else None)

        def api(route, payload):
            if route == "graphql" and "ids" in payload["variables"]:
                batch = payload["variables"]["ids"]
                self.true(len(batch) <= 100)
                return dict(data=dict(nodes=[dict(oid=h, status=clues.get(h)) for h in batch]))
            if "/compare/" in route and "per_page=100" in route:
                tip = route.split("...")[1][:40]
                page = [dict(sha=h, node_id=h) for h in ids[tip][self.page(route)]]
                return self.comparison(page, count)
            if not blocked and STATUSES in route:
                page = self.page(route)
                return [dict(r, id=len(self.writes)-i, creator=WRITER)
                        for i, r in enumerate(reversed(self.writes)) if page.start <= i < page.stop]
            if "/statuses?" in route:
                h = route.split("/")[-2]
                if count in (10, 26) and h in clues:
                    path, _, page = route.partition("&page=")
                    if page != ("20" if count == 10 else "9"):
                        return [dict(context=page or "other")] * 100
                    route = path
                seen.add(h)
            return dispatch(route, payload)

        for i, tip in enumerate(tips):
            ids[tip] = [f"{1000+i*count+j:040x}" for j in range(count-1)] + [tip]
            for head in ids[tip]:
                self.data[log_path(head)] = []
        if count in (267, 26, 10):
            for h in ids[tips[0]][:165 if count == 267 else count-2]:
                clues[h] = dict(contexts=[dict(context=gate.CONTEXT, state="SUCCESS", targetUrl=None)])
                self.data[log_path(h)] = [saved(candidate=OTHER_PR)]
        lost = ids[tips[-1]][-2]
        with self.track({lost: [saved()]}) as posts:
            dispatch = gate.call
            budget = 176 if count in (1186, 2601) else 240
            pulls = [self.pr, self.pr_at(MOVED.head, number=8)][:peers]
            history = self.budgeted(api, pushes=nodes, enforce=False)
            with history, mock_gate("REQUESTS", budget), self.routes({PULLS: pulls}):
                # 仅首位有足够额度，按实际排首位的序号核验。
                for run in range(1, rounds+1, peers):
                    with environment(GITHUB_RUN_NUMBER=str(run)):
                        if not gate.main() and not blocked:
                            break
                    self.true(gate.remaining >= 0)
            self.revoked(posts, lost)
            self.true(all(set(group[:-1]) <= seen for group in ids.values()))
            self.eq(self.rows[0]["state"], FAIL if blocked else OK)

    def test_timeout_after_write_and_source_move(self):
        moved = self.pr_at(MOVED.head)
        routes = {DETAIL: chain([DEFAULT] * 2, repeat(TimeoutError)), PULLS: iter([[self.pr], [self.pr], [moved]])}
        self.scan(1, replies(routes))
        self.states(OK, WAIT)

    def test_repeated_history_moves_retire_every_transient_source(self):
        first, other = "9" * 40, "8" * 40
        self.seed()
        self.past["commits"] = gql_page([dict(commit=dict(oid=h)) for h in (first, MOVED.head)])
        views = iter([self.pr_at(other), self.pr_at(MOVED.head)])
        self.data[DETAIL] = self.pr_at(MOVED.head, merge_commit_sha=MOVED.merge)

        def moving(route, payload=None):
            if route == f"repos/{gate.ORG}" + DETAIL:
                return next(views, self.data[DETAIL])
            return self.github(route, payload)

        records = {first: [saved()], MOVED.head: [saved(candidate=MOVED)], other: [saved()]}
        with stub("call", moving), self.track(records) as posts:
            self.scan(1)
        self.withdrawn()
        self.revoked(posts, *records)

    def test_source_moves_on_second_history_page(self):
        old = "9" * 40
        self.seed()
        self.data[DETAIL] = self.pr_at(MOVED.head, merge_commit_sha=MOVED.merge)
        page = gql_page([dict(commit=dict(oid=old))], "more")

        def moving(route, payload=None):
            if history_query(route, payload):
                self.past["commits"] = page
                if payload["variables"]["commits"]:
                    self.past["headRefOid"] = MOVED.head
            return self.github(route, payload)

        records = {old: [saved()], MOVED.head: [saved(candidate=MOVED)]}
        with stub("call", moving), self.track(records) as posts:
            self.scan(1)
        self.revoked(posts, old)
        self.withdrawn()
        self.eq(posts[MOVED.head][-1]["state"], WAIT)

    def test_racing_renewal_survives_failed_withdrawal(self):
        for lost in BOOL:
            self.reset()
            self.scan(1, self.race_post(renewal(LATE, id=44), lost=lost), timeout_at("withdraw"))
            self.renewed()

    def test_unknown_history_blocks_approval(self):
        for field, key in (("commits", "commit"), ("pushes", "beforeCommit")):
            self.reset(OK)
            page = gql_page([{key: None}])
            self.scan(1, override(self.past, {field: page}))
            self.withdrawn()

    def detail_reads(self, *items, then=DEFAULT):
        return replies({DETAIL: chain(items, repeat(then))})

    def test_candidate_seen_while_retiring_an_earlier_commit(self):
        commits = []
        for k, writer in (("e", WRITER), ("9", OWNER)):
            former = Candidate(7, C.base, k * 40, "d" * 40)
            commit = dict(oid=former.head, status=dict(contexts=[dict(context=gate.CONTEXT, state="SUCCESS")]))
            commits.append(dict(commit=commit))
            self.data[log_path(former.head)] = [saved(writer=writer, candidate=former)]
        self.data[PULLS] = [dict(self.pr, merge_commit_sha=None)]
        first = dict(self.pr)
        new = self.switch()

        self.past["commits"] = gql_page(commits)
        self.seed(candidate=new)
        self.completed()
        checks = self.detail_reads(self.pr, dict(first, mergeable=None))
        self.scan(1, checks, mock_gate("revoke"))
        self.assertNotEqual(self.rows[0]["state"], OK)

        snapshots = [first, dict(first, mergeable=None), dict(first, **MISSING_MERGE)]
        for snapshot, findings, count in product(snapshots, BOOL, (1, 2)):
            self.past["commits"] = gql_page(commits[:count])
            self.completed(findings=findings)
            self.reset()
            details = [snapshot] * (count if snapshot is first else 1)
            with self.detail_reads(*details), mock_gate("revoke") as revoke:
                self.scan(1)
                self.eq(revoke.call_count, count)
            self.one_renewal(new)
            self.check_replays()

        with stub("revoke", [TimeoutError, None]) as revoke:
            self.scan(1)
            self.eq(revoke.call_count, 2)

    def test_shared_head_does_not_overwrite_failure(self):
        self.share_head()
        for creator in (WRITER, OWNER):
            self.seed(FAIL, writer=creator)
            self.scan(1)
        self.idle()

    def test_first_error_preserves_racing_status(self):
        self.check_stale_run()
        self.scan(1, timeout_at("verify_tree"), stub("latest", [None, saved(FAIL, OWNER)]))
        self.idle()

    def test_obsolete_failure_allows_new_review(self):
        other_base = Candidate(7, "9" * 40, C.head, "a" * 40)
        for old, dirty in product((OTHER_PR, other_base), BOOL):
            self.reset(FAIL, candidate=old)
            self.completed(findings=dirty)
            self.renew()
            self.still(AFTER_REVIEW)
            self.rows[0]["created_at"] = at("15:00:00")
            self.fresh()

    def test_failure_survives_round_trip_across_pages(self):
        self.completed()
        for top, old, state in product((ALT, OTHER_PR), (C, ALT), (WAIT, OK)):
            self.reset(state, candidate=top)
            self.rows.extend([dict(context="other")] * 99)
            self.data[PAGE_TWO] = [saved(FAIL, candidate=old)]
            self.expect(FAIL)
            self.single(FAIL)
            self.expect("blocked")
            self.eq(gate.blocker(ALT, list(gate.history(C))), "blocked")

    def test_unknown_merge_keeps_trusted_binding(self):
        for prior in (C, ALT):
            self.seed(candidate=prior)
            self.scan(1, self.unknown_merge())
            self.last_status(WAIT, prior)
            self.expect(OK if prior == C else WAIT)
        bad = saved(writer=dict(WRITER, id=5))
        self.assertNotEqual(gate.suspended(7, C.head, C.base, bad), C.status(WAIT))

    def bad_security(self, security):
        self.eq(gate.verdict(summary(CLEAN, security), C.head), WAIT)

    def check_security_status(self, security, expected):
        body = summary(security=security)
        self.set_report(body)
        self.eq(gate.verdict(body, C.head), expected)
        self.expect(expected)
        self.single(expected)

    def test_security_review_omitted(self):
        self.check_security_status(OMITTED, WAIT)

    def test_security_review_null_revokes_previous_success(self):
        self.seed()
        self.check_security_status(None, WAIT)

    def test_security_review_explicitly_disabled(self):
        self.check_security_status(DISABLED, OK)

    def test_security_review_completed_on_current_commit(self):
        self.check_security_status(CLEAN, OK)

    def test_invalid_security_stays_pending(self):
        for bad in ({}, dict(DISABLED, extra=None), {"status": None}, [], False,
                    dict(CLEAN, status=None), dict(DISABLED, has_unresolved_findings=True),
                    dict(CLEAN, status=""), dict(CLEAN, status=1), dict(CLEAN, status="running")):
            self.bad_security(bad)

    def test_transient_error_reuses_review(self):
        self.rescan(self.routes({COMMENTS: None}))
        self.pending()
        self.expect()

    def test_missing_summary_revokes_success(self):
        for body in ("", summary(dict(CLEAN, status="running")), summary({})):
            self.set_report(body)
            self.seed()
            self.pending_result()

    def test_repeated_full_page_stops(self):
        with mock_gate("read", return_value=[self.report] * 100) as read, self.raises(ValueError):
            list(gate.pages("/test"))
        self.eq(read.call_count, 2)

    def test_invalid_security_is_not_a_blocker(self):
        dirty = dict(CLEAN, has_any_findings=True)
        for security in (OMITTED, None, {}, dict(status=None), dict(CLEAN, status=None),
                         dict(CLEAN, has_any_findings=0), dict(CLEAN, commit_sha=C.base)):
            with self.scenario(security=security):
                self.set_report(summary(dirty, security))
                self.expect(WAIT)
                self.set_report(summary())
                self.expect()
                self.eq(self.writes, [C.status(WAIT), C.status(OK)])
        for security in (DISABLED, CLEAN):
            self.eq(gate.verdict(summary(dirty, security), C.head), FAIL)

    @cases(key=("has_any_findings", "has_unresolved_findings"),
           value=(0, 1, "false", "true", None, OMITTED, False, True))
    def test_security_flags_must_be_boolean(self, key, value):
        self.check_security_status(with_field(CLEAN, key, value), OK if value is False else WAIT)

    def check_stale_run(self):
        self.scan(1, environment(GITHUB_SHA="e" * 40))

    def test_stale_run_never_withdraws_new_success(self):
        self.seed()
        self.check_stale_run()
        self.idle()

    def test_paginate_before_withdrawal(self):
        self.data[PULLS] = [self.pr_at("f" * 40, draft=True)] * 100
        self.data[PULLS + "&page=2"] = [self.pr]
        self.data[log_path('f' * 40)] = []
        self.rows[:] = [dict(context="other")] * 100
        self.data[PAGE_TWO] = [saved()]
        self.data[COMMENTS] = None
        self.scan(1)
        self.eq(self.writes[-1]["state"], WAIT)

    def change_after_receipt(self, change):
        receipt = gate.receipt

        def change_after_read(candidate):
            result = receipt(candidate)
            change()
            return result

        self.rescan(stub("receipt", change_after_read))

    def test_unchanged_success_rechecks_deleted_receipt(self):
        self.change_after_receipt(lambda: self.data.update({COMMENTS: []}))
        self.single(WAIT)

    def test_recheck_success_and_ownership(self):
        self.change_after_receipt(self.switch)
        self.one_renewal(gate.candidate(7))
        self.restore_sha()
        self.rescan(mock_gate("unique_head", return_value=False))
        self.eq(self.writes[-1], shared_pending(C.head))

    @cases(case=((OK, 1), (WAIT, 1), (WAIT, 2), (None, 1)))
    def test_recheck_remembers_round_trip(self, case):
        prior, count = case
        sequence = [C] * count + [ALT]
        self.reset(prior)
        self.early()
        self.scan(1, stub("candidate", sequence))
        expected = [C.status(OK)] if len(sequence) == 3 else []
        self.eq(self.writes, expected + [C.status(WAIT, renew=True)])
        self.check_replays()

    def test_recheck_switch_needs_review(self):
        self.rescan(stub("candidate", [C, ALT]), self.unknown_merge())
        self.suspended(7)
        self.renew()

    @cases(change=BOOL)
    def test_evidence_changed_after_write(self, change):
        valid = gate.receipt(C)
        fault = (stub("candidate", [C, C, ALT]) if change else
                 stub("receipt", [valid, valid, (FAIL, None)]))
        self.scan(1, fault, timeout_at("withdraw"))
        self.states(OK, WAIT)

    def test_paginated_comments_require_one_report(self):
        normal = dict(user=OWNER, body="ordinary")
        for first, second, expected in ((0, 1, OK), (1, 0, OK), (1, 1, WAIT)):
            self.data[COMMENTS] = [normal] * (100 - first) + [self.report] * first
            self.data[COMMENTS + "&page=2"] = [self.report] * second
            self.eq(gate.receipt(C)[0], expected)

    def scan_revoke(self, code, *fixtures):
        self.scan(code, *fixtures)
        self.withdrawn()

    def test_ineligible_pr_cannot_inherit_another_pr_success(self):
        other = dict(self.other, head=dict(self.pr["head"], ref="main"))
        self.rescan(self.routes({"/pulls/8": other, PULLS: [other]}), code=0, times=2)
        self.rebound()

    @cases(state=(OK, FAIL, None))
    def test_draft_timeout_rechecks_list(self, state):
        self.reset(state)
        draft = dict(self.other, draft=True)
        routes = {"/pulls/8": repeat(TimeoutError), PULLS: repeat([draft])}
        with replies(routes) as calls:
            gate.main()
            gate.main()
        self.assertGreaterEqual(sum(call.args == (PULLS,) for call in calls.call_args_list), 4)
        self.withdrawn(expected=state == OK)

    def test_draft_fallback_matches_binding(self):
        draft = dict(self.pr, draft=True)
        self.seed()
        for change in (dict(number=8), dict(head=dict(draft["head"], sha="f" * 40)),
                       dict(base=dict(draft["base"], sha="e" * 40))):
            with self.case(change=change):
                lists = iter([[draft], [dict(draft, **change)]])
                self.scan(1, replies({DETAIL: repeat(TimeoutError), PULLS: lists}))
                self.idle()

    def test_ineligible_retires_trusted_only(self):
        self.pr["draft"] = True
        for records in ([], [saved(FAIL, OWNER)], [saved(writer=dict(WRITER, id=5))],
                        [saved(target_url="other")]):
            self.rows[:] = records
            self.scan(0)
        self.seed()
        self.check_stale_run()
        self.idle()

    def test_switch_retires_original_only(self):
        self.seed()

        def move():
            self.pr["head"]["sha"] = MOVED.head
            return DEFAULT

        self.scan_revoke(1, read_once(DETAIL, 2, move))
        self.pr["head"]["sha"] = C.head
        self.renew()

    def test_ownership_change_forces_review(self):
        for changed in ([], [dict(self.pr, draft=True)], [self.pr_at(MOVED.head)]):
            with self.scenario(OK, change=changed):
                self.scan(1, read_once(PULLS, 2, changed))
                self.rebound()

    @cases(initial=OK, listed_draft=BOOL)
    def test_draft_rejects_other_pr_success(self, listed_draft):
        listed = dict(self.other, draft=listed_draft)
        current = dict(listed, draft=not listed_draft)
        self.scan_revoke(int(not listed_draft), self.routes({"/pulls/8": current, PULLS: [listed]}))

    def test_moved_draft_keeps_shared_head_visible(self):
        self.seed()
        first, other = (dict(self.pr, draft=True, number=n) for n in (8, 9))
        data = {"/pulls/8": self.pr_at(MOVED.head, draft=True, number=8), "/pulls/9": other,
                log_path(MOVED.head): [], PULLS: [first, other]}
        self.scan_revoke(0, self.routes(data))

    def test_retirement_uses_latest_source_after_round_trip(self):
        self.seed()
        moved = self.pr_at(MOVED.head, number=8, merge_commit_sha=MOVED.merge)
        details = iter([moved, moved, self.other])
        self.scan_revoke(1, self.routes({PULLS: [self.other]}), replies({"/pulls/8": details}))

    def race_post(self, competing=None, *, lost=False, state=OK, advance=None):
        def post(route, payload=None):
            first = payload and payload.get("state") == state and not self.writes
            if first and competing:
                self.rows.insert(0, competing.copy())
            result = self.github(route, payload)
            if self.writes and (advance == "post" and first or advance == route):
                self.data[MAIN]["object"]["sha"] = self.pr["base"]["sha"] = "d" * 40
            if first and lost:
                if isinstance(lost, str):
                    return {"id": result["id"]} if lost == "partial" else {}
                raise TimeoutError
            return result

        return stub("call", post)

    @cases(prior=(C, ALT, OTHER_PR), lost=(True, False))
    def test_racing_renewal_invalidates_stale_failure(self, prior, lost):
        self.early(True)
        self.scan(1, self.race_post(renewal(id=44, candidate=prior), lost=lost, state=FAIL))
        self.renewed()
        self.check_replays()

    def reset_base(self):
        self.data[MAIN]["object"]["sha"] = self.pr["base"]["sha"] = C.base

    @cases(advance=("post", "graphql"), lost=(False, True, "partial", "empty"),
           turn=(4, 5, 6, 99), bad=(TimeoutError, [], None, [{}], [dict(context=gate.CONTEXT, id=7)], "old", "partial"))
    def test_withdraw_after_main_moves(self, advance, lost, turn, bad):
        self.reset_base()
        if bad == "partial":
            bad = [dict(context=gate.CONTEXT, state=OK, creator=WRITER, id=1)]
        if bad == "old":
            self.seed(WAIT, id=10)
            bad = self.rows.copy()
        race = self.race_post(renewal(id=44) if lost else None, lost=lost, advance=advance)
        self.scan(1, race, read_once(STATUSES, turn, bad))
        self.renewed()

    @cases(lost=BOOL)
    def test_empty_reads_after_post(self, lost):
        self.reset_base()
        reads = chain(repeat(DEFAULT, 3), [[], []], repeat(DEFAULT))
        self.scan(1, self.race_post(lost=lost, advance="post"), replies({STATUSES: reads}))
        self.renewed()

    @cases(writer=(OWNER, WRITER), lost=BOOL)
    def test_concurrent_failure_wins(self, writer, lost):
        self.scan(1, self.race_post(saved(FAIL, writer, id=44), lost=lost))
        self.states(OK, FAIL)
        self.one_of("local", "blocked")

    @cases(lost=(True, "partial", "empty"))
    def test_lost_pending_cannot_hide_failure(self, lost):
        race = self.race_post(saved(FAIL, id=44), lost=lost, state=WAIT)
        self.scan(1, race, self.routes({COMMENTS: []}), timeout_at("withdraw"))
        self.states(WAIT, FAIL)

    def test_concurrent_renewal_cannot_be_hidden_by_success(self):
        self.completed()
        self.scan(1, self.race_post(renewal(LATE, id=44)))
        self.renewed()
        self.unchanged()

    def test_unconfirmed_source_keeps_first_binding(self):
        moved = self.pr_at(MOVED.head, mergeable=None, merge_commit_sha=MOVED.merge)
        self.scan_revoke(1, self.detail_reads(DEFAULT, then=moved))
        self.switch()
        self.renew(gate.candidate(7))

    @cases(merge=(None, C.merge))
    def test_withdrawal_recovers_candidate(self, merge):
        unknown = dict(self.pr, mergeable=None, merge_commit_sha=merge)
        self.scan(1, self.detail_reads(unknown))
        self.one_renewal()
        self.check_replays()

    def test_error_then_move_needs_review(self):
        def move():
            self.pr["head"]["sha"] = MOVED.head

        self.scan_revoke(1, timeout_at("receipt", move))
        self.pr["head"]["sha"] = C.head
        new = self.switch()
        self.early()
        self.renew(new)
        self.check_replays()

    def timeline_event(self, when=CUTOFF):
        self.timeline["timelineItems"]["nodes"] = [dict(createdAt=when)]

    def force_push(self, target):
        self.timeline["lastForce"]["nodes"] = [dict(createdAt=CUTOFF, afterCommit=target)]

    def test_timeline_detects_round_trip(self):
        self.fresh(when=EARLY)
        self.timeline_event()
        self.expect(WAIT)
        self.check_stale_failure()

    @cases(target=(None, dict(oid=MOVED.head)), prior=(OK, WAIT, None), finding=BOOL)
    def test_force_then_fast_forward_needs_review(self, target, prior, finding):
        self.seed(prior, renew=prior == WAIT, created_at=EARLY)
        self.force_push(target)
        self.timeline_event(at("14:01:00"))
        self.completed(findings=finding, when=at("14:05:00"))
        self.renew()
        self.still(at("14:11:00"))
        self.fresh()
        self.unchanged()

    def test_return_marker_precedes_first_available_summary(self):
        self.force_push(dict(oid=C.base))
        self.timeline_event()
        for reports, change in (([], {}), ([self.report] * 2, {}), ([], dict(potentialMergeCommit=None)),
                                ([dict(self.report, performed_via_github_app=None)], {})):
            with self.scenario(count=len(reports), change=change):
                with self.routes({COMMENTS: reports}), override(self.timeline, change):
                    self.expect(WAIT)
                    self.one_renewal()
                    self.still(at("14:10:00"))
                self.fresh(when=at("14:15:00"))
                self.eq(len(self.writes), 2)

    @cases(lost=(False, True, "partial"), block=BOOL, gap=((), (DEFAULT,)))
    def test_delayed_success(self, lost, block, gap):
        self.reset_base()
        self.seed(WAIT, id=22)
        race = self.race_post(saved(FAIL, id=44) if block else None, lost=lost, advance="post")
        stale = self.rows.copy()
        reads = chain(repeat(DEFAULT, 3), [stale]*2, gap, [stale]*3, repeat(DEFAULT))
        with mock_gate("sleep"):
            self.scan(1, race, replies({STATUSES: reads}))
        self.states(OK, FAIL if block else WAIT)

    def test_delayed_success_over_owner(self):
        self.seed(writer=OWNER, id=22)
        lag = repeat(True, 8)
        tail = [dict(context=str(i)) for i in range(1200)]
        with self.race_post(lost=True, advance="post") as post:
            def api(route, payload):
                if STATUSES not in route:
                    return post(route, payload)
                hidden = route.endswith(STATUSES) and self.writes and next(lag, False)
                return (self.rows[1 if hidden else 0:] + tail)[self.page(route)]

            self.scan(1, self.budgeted(api), mock_gate("sleep"))
        self.states(OK, WAIT)

    @cases(writer=(OWNER, WRITER), lost=(True, False))
    def test_other_run_keeps_its_success(self, writer, lost):
        with mock_gate("RUN", "#run-" + "f" * 32):
            peer = saved(writer=writer, id=9)

        def race(route, payload=None):
            result = self.github(route, payload)
            if payload and payload.get("state") == OK:
                self.rows.insert(0, peer)
                if lost:
                    raise TimeoutError
            return result

        self.scan(0, stub("call", race))
        self.single(OK)
        self.eq(self.rows[0], peer)

    @cases(timeout=(0, 1, 2))
    def test_protect_undo(self, timeout):
        now = reads = bases = 0

        def api(route, payload):
            nonlocal now, reads, bases
            if self.writes:
                reads += route.endswith(STATUSES)
                bases += MAIN in route
                if not timeout and reads == 1 and STATUSES in route:
                    return [dict(context=route)] * 100
                if timeout and reads < 2:
                    now = min(now + 30, gate.deadline)
                if now >= gate.deadline or timeout and bases >= timeout and MAIN in route:
                    raise TimeoutError
            return self.github(route, payload)

        with mock_gate("monotonic", side_effect=lambda: now), mock_gate("deadline", 175 if timeout == 2 else 70), \
                mock_gate("remaining", 90), self.budgeted(api), self.raises((ValueError, TimeoutError)):
            self.expect()
        self.states(OK, WAIT)

    def test_undo_request_timeout(self):
        with self.race_post(advance="post") as post:
            faults = iter([True, False])
            def drop(route, payload=None):
                if payload and payload.get("state") == WAIT and next(faults):
                    raise TimeoutError
                return post(route, payload)
            self.scan(1, stub("call", drop))
        self.pending()

    @cases(batch=BOOL)
    def test_force_then_interrupted_first_scan(self, batch):
        self.force_push(dict(oid=MOVED.head))
        if batch:
            self.long_history()
            self.scan(1)
        else:
            self.scan(1, timeout_at("verify_tree"))
        self.rows[0]["created_at"] = at("14:10:00")
        self.completed(when=at("14:05:00"), findings=True)
        self.expect(WAIT if batch else "unchanged")
        self.fresh()
        self.unchanged()
        with self.routes({COMMENTS: []}):
            self.pending_result()
        self.expect()

    def test_post_timeout_with_unavailable_details(self):
        self.scan(1, replies({DETAIL: chain([DEFAULT] * 2, repeat(TimeoutError)),
                                  PULLS: chain([DEFAULT] * 2, repeat(TimeoutError))}))
        self.states(OK, WAIT)

    def test_force_to_current_head_has_known_return_time(self):
        self.force_push(dict(oid=C.head))
        self.completed(when=at("13:59:59"))
        self.pending_result()
        self.fresh()

    def test_timeline_and_candidate_markers_both_apply(self):
        self.rows.append(renewal(LATE))
        self.timeline_event()
        self.ignored()
        self.fresh(when=at("16:00:01"))

    @cases(renewed=BOOL)
    def test_graphql_unknown_preserves_renewal(self, renewed):
        self.reset(WAIT if renewed else OK, renew=renewed, created_at=CUTOFF)
        self.completed()
        self.scan(0, override(self.timeline, potentialMergeCommit=None), times=2)
        self.eq(self.writes, [] if renewed else [C.status(WAIT)])
        self.expect()

    def test_api_conflict_keeps_renewal(self):
        self.rescan(override(self.timeline, potentialMergeCommit=dict(oid="f" * 40)), times=2)
        self.rebound()

    @cases(change=(dict(headRefOid="f" * 40), dict(baseRefOid="f" * 40), dict(timelineItems=None),
                   dict(isDraft=True), dict(state="CLOSED"), dict(potentialMergeCommit=None),
                   dict(potentialMergeCommit=dict(oid="f" * 40)),
                   *({field: dict(nodes=nodes)} for field in ("timelineItems", "lastForce")
                     for nodes in (None, [None])),
                   dict(timelineItems=dict(nodes=[dict(createdAt="bad")]))))
    def test_require_complete_pr_timeline(self, change):
        with override(self.timeline, change):
            self.seed()
            gate.main()
            self.pending()

    def after_renewal(self):
        marker = renewal()
        self.rows.append(marker)
        self.completed()
        return marker

    def test_unconfirmed_detail_keeps_renewal(self):
        self.after_renewal()
        unknown = dict(self.pr, **UNCONFIRMED)
        for _ in range(2):
            self.scan(1, self.detail_reads(unknown))
        self.idle()
        self.expect()

    def test_unconfirmed_switch_keeps_renewal(self):
        marker = self.after_renewal()
        self.scan(1, override(self.pr, UNCONFIRMED), times=2)
        self.idle()
        self.expect()
        self.rows[:] = [marker]
        self.renew(self.switch())

    def test_round_trip_invalidates_renewal(self):
        self.after_renewal()
        self.scan(1, stub("candidate", [C, ALT]))
        self.one_renewal()
        self.still(LATE)

    @cases(conflict_at=(1, 2, 3))
    def test_list_glitch_keeps_review_time(self, conflict_at):
        self.after_renewal()
        self.scan(1, read_once(PULLS, conflict_at, [self.alternate]))
        self.pending()
        self.excludes(C.status(WAIT, renew=True), self.writes)
        self.expect()

    def test_unstable_list_preserves_review_time(self):
        self.rows.append(renewal())
        for _ in range(3):
            self.scan(1, replies({PULLS: cycle(([self.alternate], DEFAULT))}))
        self.true(len(self.writes) <= 1)
        self.excludes(C.status(WAIT, renew=True), self.writes)

    @cases(prior=(OK, FAIL, None))
    def test_list_timeout_uses_issues_to_revoke(self, prior):
        self.reset(prior)
        issues = [dict(number=3), dict(number=7, pull_request=dict(url="unused"))]
        self.scan(1, replies({PULLS: repeat(TimeoutError), OPEN_ISSUES: repeat(issues)}), times=2)
        self.withdrawn(expected=prior != FAIL)

    def test_ownership_check_detects_deletion(self):
        def delete(c, prior=None, **kwargs):
            self.data[COMMENTS] = []
            return True

        self.rescan(stub("unique_head", delete))
        self.single(WAIT)

    @cases(issues=BOOL, missing=(True, False))
    def test_unavailable_merge_before_source_move(self, issues, missing):
        moved = self.pr_at(MOVED.head)
        first = dict(self.pr, **(MISSING_MERGE if missing else {}))
        routes = {PULLS: repeat(TimeoutError if issues else [first]),
                  OPEN_ISSUES: repeat([dict(number=7, pull_request=True)]),
                  DETAIL: chain([first], repeat(moved))}
        self.scan_revoke(1, replies(routes))
        self.renew(self.switch())

    def check_move(self, path, expected, *, prior=OK, binding=PEER_MOVED, state=OK,
                   missing=False, unavailable=False):
        merge = MISSING_MERGE if missing else dict(merge_commit_sha=MOVED.merge)
        moved = self.pr_at(MOVED.head, **merge)
        listed = dict(self.pr, draft=path not in ("ready", "withdraw"))
        other = dict(listed, number=9)
        timeout = prior == "timeout"
        self.reset(None if timeout else prior)
        latest = [saved(state, renew=state == WAIT, candidate=binding)]
        routes = {STATUSES: repeat(TimeoutError)} if timeout else {}
        if path == "issues":
            routes[PULLS] = repeat(TimeoutError)
            routes[DETAIL] = chain([listed], repeat(DEFAULT))
        elif path == "withdraw":
            snapshots = [listed, listed]
            routes[DETAIL] = chain(repeat(snapshots.pop, 2), repeat(TimeoutError if unavailable else DEFAULT))
            routes[COMMENTS] = repeat(TimeoutError)
            routes[PULLS] = repeat(lambda: DEFAULT if snapshots else [moved])
        data = {PULLS: [other, listed] if path == "shared" else [listed],
                "/pulls/9": other, DETAIL: moved,
                OPEN_ISSUES: [dict(number=7, pull_request=dict(url="unused"))]}
        tracking = self.track({MOVED.head: latest}, post_id=55)
        with self.routes(data), replies(routes), tracking as posts:
            result = gate.main()
        self.withdrawn(expected=prior == OK)
        self.eq(posts[MOVED.head], expected)
        self.eq(result, int(path in ("ready", "issues", "withdraw") or timeout))

    @cases(path=("ready", "draft", "shared", "issues", "withdraw"),
           state=(OK, FAIL), binding=(PEER_MOVED, MOVED))
    def test_move_retires_both_sources(self, path, state, binding):
        pending = shared_pending(MOVED.head) if binding == PEER_MOVED else MOVED.status(WAIT)
        self.check_move(path, [pending] if state == OK else [], binding=binding, state=state)

    def test_listing_cannot_confirm_new_head(self):
        self.check_move("withdraw", [], unavailable=True)

    @cases(path=("draft", "shared", "issues"), prior=(None, FAIL, "timeout"))
    def test_moved_draft_checks_new_head_without_old_success(self, path, prior):
        self.check_move(path, [shared_pending(MOVED.head)], prior=prior)

    @cases(path=("ready", "draft", "issues", "withdraw"))
    def test_moved_head_missing_candidate_preserves_renewal(self, path):
        self.check_move(path, [], binding=MOVED, state=WAIT, missing=True)
        self.check_move(path, [MOVED.status(WAIT)], binding=MOVED, missing=True)

    @cases(prior=(None, FAIL, "timeout"), state=(OK, FAIL), draft=BOOL)
    def test_follow_moves_past_status_errors(self, prior, state, draft):
        middle, final = MOVED.head, "f" * 40
        other = Candidate(8, C.base, final, C.merge)
        records = {middle: [saved(FAIL, OWNER)] if prior == FAIL else [],
                   final: [saved(state, candidate=other)]}
        change = MISSING_MERGE if draft else {}
        first, last = (self.pr_at(head, **change) for head in (middle, final))
        routes = {DETAIL: chain(repeat(first, 1 if draft else 3), repeat(last))}
        if prior == "timeout":
            routes[log_path(middle)] = repeat(TimeoutError)
        listing = self.routes({PULLS: [dict(self.pr, draft=draft)]})
        with listing, replies(routes), self.track(records) as posts:
            self.scan(int(not draft or prior == "timeout"))
        self.eq(posts[final], [shared_pending(final)] if state == OK else [])
        self.eq(posts[middle], [] if prior else [shared_pending(middle)])

    def test_unstable_source_stops_after_bounded_rechecks(self):
        calls = 0

        def moving(path):
            nonlocal calls
            if path == DETAIL:
                calls += 1
                self.true(calls < 12)
                return self.pr_at(f"{calls:040x}")
            if path.startswith("/commits/"):
                return [saved(FAIL, OWNER)]
            raise AssertionError(path)

        with stub("read", moving), self.raises(ValueError):
            gate.retire(self.pr)
        self.true(3 <= calls < 12)
        self.idle()

    @cases(turn=(2, 3), state=(OK, WAIT, FAIL))
    def test_confirmation_tracks_replacement(self, turn, state):
        head = MOVED.head
        moved = self.pr_at(head, merge_commit_sha=MOVED.merge)
        changed = dict(moved, merge_commit_sha="1" * 40)
        latest = [saved(state, renew=state == WAIT, candidate=MOVED, created_at=NOON)]
        details = self.detail_reads(*repeat(DEFAULT, turn - 1), changed, then=moved)
        with details, self.track({head: latest}, post_id=88) as posts:
            self.scan(1)
        self.eq(self.writes[-1], shared_pending(C.head))
        self.eq(posts[head], [] if state == FAIL else [shared_pending(head)])

    @contextmanager
    def stale_listing(self, draft=False, *, missing=False, failed_by=None):
        pr = self.pr_at(MOVED.head, draft=draft)
        status = log_path(MOVED.head)
        data = {PULLS: [pr]}
        if failed_by:
            data[DETAIL] = pr
            data[status] = [saved(FAIL, failed_by)]
        elif not missing:
            data[status] = []
        with self.routes(data), override(self.past, headRefOid=MOVED.head):
            yield pr

    def transient_head(self, path, original):
        records = {}
        if path in ("history", "roundtrip"):
            old = Candidate(7, C.base, "9" * 40, C.merge)
            self.past["commits"] = gql_page([dict(commit=dict(oid=old.head))])
            records[old.head] = [saved(candidate=old)]
        details = {"roundtrip": [self.alternate] + [self.pr] * 4,
                   "unknown": [dict(self.pr, **MISSING_MERGE)],
                   "withdraw": [self.pr] * 2, "confirm": []}.get(path, [self.pr])
        with self.detail_reads(*details, then=original), self.track(records, post_id=44):
            if path == "confirm":
                gate.withdraw(original, gate.listed_candidate(original), switched=True, rechecked=C)
                return
            self.scan(1)
            if records:
                self.eq(gate.read(log_path(old.head))[0]["state"], WAIT)

    @cases(path=("history", "roundtrip", "initial", "withdraw", "confirm", "unknown"),
           prior=(None, OK, WAIT, FAIL, "other"))
    def test_remember_transient_head(self, path, prior):
        if path == "roundtrip" and prior not in (OK, WAIT):
            return
        self.restore_sha()
        if prior == "other":
            self.reset(OK, candidate=OTHER_PR)
        else:
            self.reset(prior)
        writer = OWNER if path == "confirm" else None
        with self.stale_listing(failed_by=writer) as original, override(self.past):
            self.transient_head(path, original)
        if prior in (FAIL, "other"):
            self.idle()
            return
        self.withdrawn()
        new = C if path == "roundtrip" else self.switch()
        self.check_renewal_after_switch(new)

    @cases(turn=range(1, 5), prior=(OK, WAIT))
    def test_return_keeps_candidate_switch(self, turn, prior):
        self.reset(prior, renew=prior == WAIT, created_at=NOON)
        self.scan_revoke(1, self.stale_listing(), read_once(DETAIL, turn, self.alternate))
        self.early()
        self.renew()

    @cases(case=((False, True, {}), (True, True, {}), (True, False, {}),
                 (True, False, dict(mergeable=None)), (True, False, MISSING_MERGE)), findings=BOOL)
    def test_replacement_rejects_stale_summary(self, case, findings):
        draft, moved, change = case
        self.restore_sha()
        self.reset()
        listing = self.routes({PULLS: [dict(self.pr, draft=True)]})
        with override(self.pr, change), self.stale_listing(draft) if moved else listing:
            self.scan(int(not draft), times=2)
        new = self.switch()
        self.early(findings)
        self.scan(0)
        self.eq(self.writes, [shared_pending(C.head), new.status(WAIT, renew=True)])
        self.check_late_summary()

    def test_replacement_survives_status_error(self):
        self.scan(1, self.stale_listing(missing=True))
        self.rebound()

    def test_ignore_ineligible_replacement(self):
        with self.stale_listing(draft=True):
            for change in (dict(draft=True), dict(user=dict(OWNER, id=4))):
                self.scan(0, override(self.pr, change))
        self.idle()

    def test_complete_security_review_requires_full_commit(self):
        for sha in ("", C.head[:7], None, "z" * 40, OMITTED, C.base):
            self.bad_security(with_field(CLEAN, "commit_sha", sha))

    def test_single_new_receipt_restores_withdrawn_candidate(self):
        self.seed()
        gate.withdraw(self.pr)
        self.last_status(WAIT)
        self.rows[0]["created_at"] = CUTOFF
        self.fresh()

    def test_no_write_when_inputs_change(self):
        other = Candidate(7, C.base, C.head, "e" * 40)
        for name, responses in [("candidate", [C, other]), ("receipt", [gate.receipt(C), (WAIT, None)]),
                                ("history", [[], [saved(FAIL, OWNER)]])]:
            with stub(name, responses), self.raises(ValueError):
                gate.reconcile(7, C.head)
        self.idle()
