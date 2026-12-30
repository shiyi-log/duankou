"""仅从组织 main 核验审查。"""

import hashlib
import json
import os
import re
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import monotonic, sleep
from uuid import uuid4


ORG, PERSONAL = "shiyi-work/duankou", "shiyi-log/duankou"
SOURCE, FORK, OWNER = 1503368162, 1447253309, 304774077
BOT, APP, ACTIONS = 199175422, 1144995, 41898282
CONNECTOR = "chatgpt-codex-connector"
CONTEXT = "Independent Codex Review"
SHA = re.compile("[0-9a-f]{40}")
OK, FAIL, WAIT = "success", "failure", "pending"
RUN = "#run-" + uuid4().hex
HEADER = "<!-- codex-pull-request-review-summary -->"
PRIOR = """query($number:Int!, $commits:String, $pushes:String){
 repository(owner:"shiyi-work",name:"duankou"){
  pullRequest(number:$number){
   headRefOid baseRefOid
   commits(first:100,after:$commits){pageInfo{hasNextPage endCursor}
    nodes{commit{... previous}}}
   pushes:timelineItems(first:20,after:$pushes,itemTypes:[HEAD_REF_FORCE_PUSHED_EVENT]){
    pageInfo{hasNextPage endCursor}
    nodes{... on HeadRefForcePushedEvent{id beforeCommit{... previous}}}}
  }
 }
}
fragment previous on Commit {
 oid status{contexts{context state targetUrl}}
}"""
PR_FIELDS = """
  repository(owner:"shiyi-work", name:"duankou") {
    pullRequest(number:$number) {
      headRefOid baseRefOid isDraft state potentialMergeCommit { oid }
      lastForce: timelineItems(last:1, itemTypes:[HEAD_REF_FORCE_PUSHED_EVENT]) {
        nodes { ... on HeadRefForcePushedEvent { createdAt afterCommit { oid } } }
      }
      timelineItems(last:1, itemTypes:[
        HEAD_REF_FORCE_PUSHED_EVENT, HEAD_REF_DELETED_EVENT, HEAD_REF_RESTORED_EVENT,
        BASE_REF_FORCE_PUSHED_EVENT, BASE_REF_CHANGED_EVENT, REOPENED_EVENT,
        CONVERT_TO_DRAFT_EVENT, READY_FOR_REVIEW_EVENT
      ]) {
        nodes {
          ... on HeadRefForcePushedEvent { createdAt }
          ... on HeadRefDeletedEvent { createdAt }
          ... on HeadRefRestoredEvent { createdAt }
          ... on BaseRefForcePushedEvent { createdAt }
          ... on BaseRefChangedEvent { createdAt }
          ... on ReopenedEvent { createdAt }
          ... on ConvertToDraftEvent { createdAt }
          ... on ReadyForReviewEvent { createdAt }
        }
      }
    }
  }
}"""
TIMELINE_QUERY = "query($number:Int!) {" + PR_FIELDS
QUERY = """query($id:ID!, $number:Int!) {
  node(id:$id) {
    ... on IssueComment {
      body isMinimized lastEditedAt
      author { ... on Bot { databaseId } }
      editor { ... on Bot { databaseId } }
    }
  }
""" + PR_FIELDS


def require(ok, message):
    if not ok:
        raise ValueError(message)


# 所有 PR 共用预算，预留失败报告时间。
REQUESTS = 240
remaining, deadline = REQUESTS, float("inf")


def call(route, payload=None):
    global remaining
    seconds = deadline - monotonic()
    require(remaining > 0 and seconds > 0, "请求超限")
    remaining -= 1
    args = ["gh", "api", "--hostname", "github.com", route]
    if payload is not None:
        args.extend(["--method", "POST", "--input", "-"])
    env = {key: os.environ[key] for key in ("PATH", "HOME", "GH_TOKEN")}
    output = subprocess.run(args, env=env, input=json.dumps(payload) if payload is not None else None,
                            text=True, capture_output=True, timeout=min(seconds, 30), check=True)
    return json.loads(output.stdout)


def read(path):
    return call("repos/" + ORG + path)


def pages(path):
    path += ("&" if "?" in path else "?") + "per_page=100"
    previous = None
    for number in range(1, 1001):
        items = read(path if number == 1 else f"{path}&page={number}")
        require(type(items) is list and len(items) <= 100, "列表格式异常")
        require(items != previous, "分页没有前进")
        yield from items
        if len(items) < 100:
            return
        previous = items
    raise ValueError("分页超出核验范围")


def actor(obj, uid, name, kind="Bot"):
    return (obj.get("id"), obj.get("login"), obj.get("type")) == (uid, name, kind)


def owned(pr):
    return actor(pr["user"], OWNER, "shiyi-log", "User")


def eligible(pr, *, allow_draft=False):
    head, base = pr["head"], pr["base"]
    fork = head.get("repo") or {}
    return (pr["state"] == "open" and (pr["draft"] is False or (allow_draft and pr["draft"] is True))
            and owned(pr)
            and base["ref"] == "main" and base["repo"]["id"] == SOURCE
            and base["repo"]["full_name"] == ORG and base["repo"]["private"] is False
            and head["ref"] not in ("main", "HEAD", "") and fork.get("id") == FORK
            and fork["full_name"] == PERSONAL and fork["private"] is False
            and actor(fork["owner"], OWNER, "shiyi-log", "User"))


@dataclass(frozen=True)
class Candidate:
    number: int
    base: str
    head: str
    merge: str

    def status(self, state, renew=False):
        label = "new review required" if renew else state
        return dict(context=CONTEXT, state=state,
                    description=f"Codex {label} on PR #{self.number}, base {self.base}, candidate {self.merge}",
                    target_url=f"https://github.com/{ORG}/pull/{self.number}/files" + (RUN if state == OK else ""))


def refs(pr):
    return pr["number"], pr["base"]["sha"], pr["head"]["sha"]


def listed_candidate(pr):
    merge = pr.get("merge_commit_sha")
    if isinstance(merge, str) and SHA.fullmatch(merge):
        return Candidate(*refs(pr), merge)
    return None


class UnconfirmedCandidate(ValueError):
    def __init__(self, pr, *, detail=False):
        super().__init__("合并候选未确认")
        self.observed = listed_candidate(pr)
        self.detail = detail_key(pr) if detail else None
        self.head, self.base = pr["head"]["sha"], pr["base"]["sha"]


def pulls_main():
    return pages("/pulls?state=open&base=main")


def detail(n):
    return read(f"/pulls/{n}")


def candidate(n):
    require(type(n) is int and n > 0, "PR 编号无效")
    pr = detail(n)
    c = listed_candidate(pr)
    if pr["number"] != n or not eligible(pr):
        raise CandidateChanged("PR 归属已变")
    if pr.get("mergeable") is not True or not c:
        raise UnconfirmedCandidate(pr, detail=True)
    require(c and all(SHA.fullmatch(sha or "") for sha in (c.base, c.head)), "提交格式异常")
    return c


def verify_base(c):
    require(read("/git/ref/heads/main")["object"]["sha"] == c.base == os.environ["GITHUB_SHA"],
            "主线已变")


def verify_tree(c):
    delta = read(f"/compare/{c.base}...{c.head}?per_page=1")
    merge, head = (read("/git/commits/" + sha) for sha in (c.merge, c.head))
    require(delta["status"] == "ahead" and delta["merge_base_commit"]["sha"] == c.base
            and merge["sha"] == c.merge and head["sha"] == c.head
            and [p["sha"] for p in merge["parents"]] == [c.base, c.head]
            and merge["tree"]["sha"] == head["tree"]["sha"], "候选不符")


def unique(pairs):
    require(len(dict(pairs)) == len(pairs), "重复字段")
    return dict(pairs)


def verdict(body, head):
    lines = body.splitlines()
    if len(lines) < 2 or lines[0] != HEADER or body.count("<!-- codex-review-state:") != 1:
        return WAIT
    match = re.fullmatch(r"<!-- codex-review-state:v1 (\{.*\}) -->", lines[1])
    if not match:
        return WAIT
    try:
        data = json.loads(match[1], object_pairs_hook=unique)
        flags = ("has_any_findings", "has_unresolved_findings")
        fields = {"commit_sha", "status", *flags}
        for section in ("code_review", "security_review"):
            item = data[section]
            if not isinstance(item, dict) or set(item) != fields:
                return WAIT
            if section == "security_review" and all(value is None for value in item.values()):
                continue
            if (item["commit_sha"] != head or item["status"] != "completed"
                    or any(type(item[key]) is not bool for key in flags)):
                return WAIT
        if any(data["security_review"][key] for key in flags):
            return WAIT
        return FAIL if any(data["code_review"][key] for key in flags) else OK
    except (ValueError, KeyError, TypeError, AttributeError):
        return WAIT


@dataclass(frozen=True)
class Evidence:
    report_id: int
    updated_at: str
    body: str
    events: list
    forces: list


def receipt(c):
    reports = [item for item in pages(f"/issues/{c.number}/comments")
               if actor(item["user"], BOT, CONNECTOR + "[bot]")
               and (item.get("body") or "").startswith(HEADER)]
    report = reports[0] if len(reports) == 1 else None
    app = (report or {}).get("performed_via_github_app") or {}
    variables = {"number": c.number}
    if app.get("id") == APP and app.get("slug") == CONNECTOR:
        variables["id"] = report["node_id"]
    else:
        report = None
    query = QUERY if report else TIMELINE_QUERY
    result = call("graphql", {"query": query, "variables": variables})
    require(not result.get("errors"), "无法核对摘要")
    pr = result["data"]["repository"]["pullRequest"]
    check_source(pr, c.number, c.base, c.head, True)
    if pr["isDraft"] is not False or pr["state"] != "OPEN":
        raise UnclearBinding("PR 已变")
    events = pr["timelineItems"]["nodes"]
    forces = pr["lastForce"]["nodes"]
    require(all(type(items) is list and len(items) <= 1 for items in (events, forces)), "PR 时间线不完整")
    pending = (WAIT, Evidence(0, "", "", events, forces))
    merge = pr["potentialMergeCommit"]
    if not merge or not merge.get("oid"):
        # 重算合并性期间仅保留已确认源的时间线。
        return pending
    if merge["oid"] != c.merge:
        raise UnclearBinding("候选不一致")
    node = result["data"].get("node")
    if not report or not node or node["isMinimized"] is not False or node["body"] != report["body"]:
        return pending
    edited = node["lastEditedAt"] is not None or node["editor"] is not None
    if ((node["author"] or {}).get("databaseId") != BOT
            or (edited and (node["editor"] or {}).get("databaseId") != BOT)):
        return pending
    evidence = Evidence(report["id"], report["updated_at"], report["body"], events, forces)
    if any(not fresh_code_review(c, evidence, event["createdAt"]) for event in events + forces):
        return WAIT, evidence
    return verdict(report["body"], c.head), evidence


def history(c):
    for s in pages(f"/commits/{c.head}/statuses"):
        if s["context"].lower() == CONTEXT.lower():
            yield dict(s, context=CONTEXT)


def full_history(c):
    start, when = remaining, monotonic()
    rows = iter(history(c))
    top = next(rows, None)
    if not top:
        return []
    # 预留异常撤销路径中四次重查的翻页成本。
    with hold_back(4 * (start - remaining), 4 * (monotonic() - when)):
        return [top, *rows]


def latest(c):
    return next(history(c), None)


def owner(status):
    return actor(status["creator"], OWNER, "shiyi-log", "User")


def matches(c, status):
    if not status or not (actions(status) or owner(status)):
        return False
    if status["state"] == WAIT and needs_new_review(c, status):
        return True
    expected = c.status(status["state"])
    if status["state"] == OK:
        expected["target_url"] = expected["target_url"].removesuffix(RUN)
        if actions(status):
            link = re.sub(r"#run-[0-9a-f]{32}\Z", "", status.get("target_url") or "")
            status = dict(status, target_url=link)
    if owner(status):
        legacy = f"Codex {status['state']} on PR #{c.number}, candidate {c.merge}"
        if status.get("description") == legacy:
            expected["description"] = legacy
    elif status["state"] == WAIT:
        expected["target_url"] += batch_suffix(status)
    return all(status.get(k) == v for k, v in expected.items())


def actions(status):
    return actor(status["creator"], ACTIONS, "github-actions[bot]")


def written(status, expected):
    return actions(status) and all(status.get(k) == v for k, v in expected.items())


def needs_new_review(c, status):
    return written(status, c.status(WAIT, renew=True))


def fresh_code_review(c, evidence, threshold):
    # 只认代码审查时间。
    rows = [line for line in evidence.body.splitlines() if line.startswith("| 📝 **Code Review** |")]
    if len(rows) != 1:
        return False
    match = re.fullmatch(
        r'\| 📝 \*\*Code Review\*\* \| ✅ \*\*Completed\*\* <relative-time datetime="([^"]+)">'
        r'\1</relative-time> \| `([0-9a-f]{7,40})` \| [^|]+ \|', rows[0])
    if not match or not c.head.startswith(match[2]):
        return False
    return after_cutoff(match[1], threshold)


def after_cutoff(timestamp, threshold):
    try:
        finished = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        since = datetime.fromisoformat(threshold.replace("Z", "+00:00"))
        return (finished.tzinfo is not None and since.tzinfo is not None
                and finished >= since + timedelta(seconds=1))
    except (TypeError, KeyError, ValueError, AttributeError, OverflowError):
        return False


def return_cutoff(c, evidence, marker, records):
    # 普通快进返回以首次确认时间为界。
    if not evidence or not evidence.forces:
        return marker, False
    event = evidence.forces[0]
    if ((event["afterCommit"] or {}).get("oid") == c.head
            or marker and after_cutoff(marker.get("created_at"), event["createdAt"])):
        return marker, False
    first = None
    for row in records:
        if not matches(c, row) or needs_new_review(c, row):
            break
        if actions(row) and row["state"] == WAIT and after_cutoff(row.get("created_at"), event["createdAt"]):
            first = row
    return first, first is None


def unique_head(c, prior=None, *, check_merge=True):
    found = False
    for pr in pulls_main():
        if pr["head"]["sha"] != c.head:
            if pr["number"] == c.number:
                change = UnclearBinding("列表换源")
                change.detail = detail_key(pr)
                change.view = pr
                raise change
            continue
        if pr["number"] != c.number or found or not eligible(pr):
            return False
        found = True
        listed = listed_candidate(pr)
        # 详情缺失时比对旧记录。
        same = listed is None or (listed == c if c.merge else matches(listed, prior))
        if pr["base"]["sha"] != c.base:
            raise CandidateChanged("列表换基线")
        if check_merge and not same:
            raise UnconfirmedCandidate(pr)
    return found


class UnclearBinding(ValueError):
    pass


def check_source(view, n, base, head, track):
    if view["baseRefOid"] != base:
        raise UnclearBinding("PR 基线已变")
    moved = view.get("headRefOid")
    if moved != head:
        change = UnclearBinding("源提交已变")
        if track and SHA.fullmatch(moved or ""):
            change.detail = Candidate(n, base, moved, "")
        raise change


def require_unique(ok):
    if not ok:
        raise UnclearBinding("源不唯一")


def shared_pending(head):
    return dict(context=CONTEXT, state=WAIT, description="New review required for unconfirmed PR candidate",
                target_url=f"https://github.com/{ORG}/commit/{head}")


class CandidateChanged(ValueError):
    """候选切回也要重审。"""

    def __init__(self, reason, observed=None):
        super().__init__(reason)
        self.observed = observed


def confirm_candidate(c):
    checked = candidate(c.number)
    if checked != c:
        raise CandidateChanged("候选已变", checked)
    verify_base(c)


def cutoff(c, records):
    for item in records:
        if needs_new_review(c, item):
            return item, False
        if not matches(c, item):
            return None, True
    return None, False


def blocker(c, records):
    if any(s["state"] == FAIL and owner(s) for s in records):
        return "local"
    for i, s in enumerate(records):
        if s["state"] != FAIL:
            continue
        url, tagged, since = (s.get("target_url") or "").partition("#since-")
        old = previous_candidate(c.head, c.base, dict(s, target_url=url), (FAIL,))
        if old and old.number == c.number and old.base == c.base:
            if tagged:
                # 仍检查更早的阻断。
                marker, changed = cutoff(old, records[i + 1:])
                if changed or since != str(marker["id"] if marker else 0):
                    continue
            return "blocked"
    return None


class Superseded(ValueError):
    pass


def write_status(c, desired, last, expected=None, *, recheck_cost=(0, 0), guard=(0, 0), undo=False):
    route = f"repos/{ORG}/statuses/{c.head}"

    def snapshot(first=False, *, pre=False):
        # 撤销命中后续读同一快照。
        retry = pre and undo
        for delay in ((0, 0, .25, .5, 1, 2, 4, 8, 8) if retry else (0, 0)):
            if delay:
                require(remaining > 5 and monotonic() + delay + 20 < deadline, "撤销预算不足")
                sleep(delay)
            try:
                start, when = remaining, monotonic()
                rows = history(c)
                top = next(rows, None)
                if retry:
                    require(top and top not in expected, "等待回写")
                    if undo == "lost" and top["state"] == OK and matches(c, top) and not written(top, c.status(OK)):
                        chain = list(rows)
                        if chain and written(chain[0], c.status(OK)) and chain[1:] == expected:
                            raise Superseded([top, *chain])
                    require(written(top, c.status(OK)) and top["id"]
                            and (last is None or top["id"] == last["id"]), "撤销前状态已变")
                require(top or pre and last is None, "状态历史暂缺")
                if (pre and top and top["state"] == OK and desired["state"] == WAIT
                        and (undo or expected is None and last == top)):
                    try:
                        with hold_back(3 + start - remaining, 15 + monotonic() - when):
                            return [top, *rows]
                    except Exception:
                        if not undo:
                            verify_base(c)
                        require(previous_candidate(c.head, c.base, top) and latest(c) == top, "撤销时状态已变")
                        call(route, shared_pending(c.head))
                        raise
                return top if first else [top, *rows] if top else []
            except Superseded:
                raise
            except Exception as error:
                failed = error
        raise failed

    before = snapshot(pre=True)
    if not undo:
        require((before[0] if before else None) == last and (expected is None or before == expected),
                "回写前历史已变")
    failure = c.status(FAIL) if c.merge else dict(
        shared_pending(c.head), state=FAIL, description="Independent review blocked this commit")
    if blocker(c, before):
        desired = failure
    if desired["state"] == OK:
        # 回写与复核不能占用撤销额度。
        requests, seconds = recheck_cost
        require(remaining >= 16 + guard[0] + 2 * requests and monotonic() + 60 + 2 * seconds < deadline,
                "无复核及撤销余量")
    saved = None
    try:
        with hold_back(*guard):
            for attempt in range(2):
                try:
                    reply = call(route, desired)
                    if isinstance(reply, dict) and reply.get("id"):
                        saved = reply
                    break
                except Exception:
                    if attempt or not undo or snapshot() != before:
                        break
            after = snapshot()
        require(written(after[0], desired) and (not saved or after[0]["id"] == saved["id"]), "回写未确认")
        if after[1:] == before:
            if saved and written(saved, desired):
                return after[0]
        elif desired["state"] != OK:
            blocked = blocker(c, after)
            if desired["state"] != (FAIL if blocked else WAIT):
                if not blocked:
                    verify_base(c)
                restore = failure if blocked else c.status(WAIT, renew=True)
                require(snapshot(True) == after[0], "状态已变")
                restored = call(route, restore)
                require(written(restored, restore) and snapshot(True)["id"] == restored["id"], "恢复阻断失败")
        raise CandidateChanged("历史已变")
    except Exception:
        if desired["state"] == OK:
            write_status(c, c.status(WAIT, renew=True), saved, before, undo="lost")
        raise


def reconcile(n, expected_head, *, observed=None):
    c = observed if observed is not None else candidate(n)
    require(c.number == n and c.head == expected_head, "PR 列表与候选不一致")
    verify_base(c)
    start = remaining
    records = full_history(c)
    pages = max(0, start - remaining - 1)
    # 外层预留异常撤销，内层保护回写后的回滚。
    with hold_back(5 * pages, 0):
        return decide(c, records, (18 + 3 * pages, 55))


def decide(c, records, guard):
    prior = records[0] if records else None
    blocked = blocker(c, records)
    if blocked and prior["state"] == FAIL:
        return blocked
    verify_tree(c)
    marker, changed = cutoff(c, records)
    result = receipt(c)
    state, evidence = result
    bound, returned = return_cutoff(c, evidence, marker, records)
    if blocked:
        state = FAIL
    elif changed or returned or (bound and not fresh_code_review(c, evidence, bound.get("created_at"))):
        state = WAIT
    # 轮询或撤销不重置重审时间。
    renew = changed or returned or (marker is not None and marker is prior)
    desired = c.status(state, renew=renew and state == WAIT)
    if state == FAIL and not blocked:
        desired["target_url"] += "#since-" + str(marker["id"] if marker else 0)
    unchanged = prior and actions(prior) and prior["state"] == state and (
        matches(c, prior) if state == OK else written(prior, desired) and not returned)

    def confirm(rows):
        require_unique(unique_head(c))
        confirm_candidate(c)
        require(list(history(c)) == rows and receipt(c) == result, "状态已变")

    before, started = remaining, monotonic()
    if not unchanged or state == OK:
        confirm(records)
    if unchanged:
        return "unchanged"
    try:
        cost = before - remaining, monotonic() - started
        saved = write_status(c, desired, prior, records, recheck_cost=cost, guard=guard if state == OK else (0, 0))
    except Superseded as race:
        confirm(race.args[0])
        return "unchanged"
    try:
        with hold_back(*guard):
            confirm_candidate(c)
            if state == OK:
                require_unique(unique_head(c))
                require(receipt(c) == result, "摘要已变")
                verify_base(c)
    except Exception as error:
        if state == OK:
            renew = isinstance(error, (UnclearBinding, CandidateChanged)) or (
                isinstance(error, UnconfirmedCandidate) and (error.head != c.head or error.base != c.base))
            try:
                with hold_back(*guard):
                    verify_base(c)
            except Exception:
                renew = True
            undo = write_status(c, c.status(WAIT, renew=renew), saved, records, undo=True)
            if isinstance(error, CandidateChanged):
                error.undo = undo
        raise
    return state


def previous_candidate(head, base, last, states=(OK, WAIT)):
    if not last or last["state"] not in states:
        return None
    match = re.fullmatch(
        r"Codex (?:success|pending|failure|new review required) on PR #([1-9][0-9]*), "
        r"(?:base ([0-9a-f]{40}), )?candidate ([0-9a-f]{40})",
        last.get("description") or "")
    if match:
        old = Candidate(int(match[1]), match[2] or base, head, match[3])
        if matches(old, last):
            return old
    return None


def suspended(n, head, base, last):
    old = previous_candidate(head, base, last)
    if old and old.number == n and old.base == base:
        return old.status(WAIT, renew=needs_new_review(old, last))
    return dict(context=CONTEXT, state=WAIT, description=f"Recheck required on PR #{n}",
                target_url=f"https://github.com/{ORG}/pull/{n}/files")


def revocation_view(pr):
    n, base, head = refs(pr)
    try:
        return detail(n), False
    except Exception:
        current = next(p for p in pulls_main() if p["number"] == n)
        require(current["base"]["sha"] == base, "补查基线已变")
        if current["head"]["sha"] != head:
            # 列表只用于撤销本 PR 旧成功，不能确认新候选。
            require(eligible(pr) and eligible(current, allow_draft=True), "补查归属不明")
            key = Candidate(n, base, head, "")
            last = latest(key)
            old = previous_candidate(head, base, last, (OK,))
            if old and old.number == n:
                revoke(key, current, last, shared_pending(head))
            raise UnclearBinding("补查源已变")
        return current, True


def revoke(key, current, last, desired):
    require(current["number"] == key.number and current["base"]["repo"]["id"] == SOURCE
            and current["base"]["ref"] == "main" and current["base"]["sha"] == key.base, "PR 基线已变")
    verify_base(key)
    require(latest(key) == last, "撤销前状态已变")
    write_status(key, desired, last)


def detail_key(pr):
    if eligible(pr):
        return listed_candidate(pr) or Candidate(*refs(pr), "")


def confirmed_candidate(pr):
    if pr and pr.get("mergeable") is True and eligible(pr):
        return listed_candidate(pr)
    return None


def retire_replacement(key, current, from_list, last, old, observations):
    if not old and (last is not None or not eligible(current)):
        return
    desired = shared_pending(key.head)
    switched = any(c and c.head == key.head and c != old for c in observations)
    if (old and not from_list and not switched and eligible(current) and old.number == key.number
            and old.base == key.base == current["base"]["sha"] and listed_candidate(current) in (None, old)):
        # 保留重审时间，换源后重查摘要。
        if last["state"] == WAIT:
            return
        key, desired = old, old.status(WAIT)
    revoke(key, current, last, desired)


def retire(pr, observed=None, *, replacement=None, confirmed=(), moves=0, views=None):
    n, base, head = refs(pr)
    require(type(n) is int and n > 0 and SHA.fullmatch(head), "无效提交")
    key = Candidate(n, base, head, "")
    previous = confirmed_candidate(replacement)
    try:
        try:
            last = latest(key)
        finally:
            current, from_list = revocation_view(pr)
            require(current["number"] == n, "PR 编号不符")
            if views is not None:
                views.append(current)
            replacement = current if current["head"]["sha"] != head else None
        old = previous_candidate(head, base, last)
        if moves and not replacement:
            retire_replacement(key, current, from_list, last, old, confirmed)
            return
        # 草稿转待审时即使候选不明也须记录。
        seen = observed and observed.number == n and observed.base == base and observed.head == head
        first = last is None and (seen or eligible(pr) or (not replacement and eligible(current)))
        if first or (old and (not replacement or old.number == n)):
            revoke(key, current, last, shared_pending(head))
    finally:
        # 旧源状态缺失也须跟进最新源。
        if replacement:
            require(moves < 4, "频繁换源")
            seen = confirmed_candidate(replacement)
            retire(replacement, detail_key(replacement), confirmed=(*confirmed, previous, seen),
                   moves=moves + 1, views=views)


def withdraw(pr, observed=None, *, rechecked=None, transient=None, intermediate=(), **options):
    views = []
    try:
        withdraw_current(views, pr, observed, rechecked=rechecked, intermediate=intermediate, **options)
    finally:
        if views:
            current = views[-1]
            n, base = pr["number"], pr["base"]["sha"]
            done = {pr["head"]["sha"], current["head"]["sha"]}
            failed = False
            for c in (observed, rechecked, transient, *intermediate, *map(detail_key, views[:-1])):
                if not c or c.number != n or c.base != base or c.head in done:
                    continue
                try:
                    require(SHA.fullmatch(c.head), "无效提交")
                    done.add(c.head)
                    last = latest(c)
                    old = previous_candidate(c.head, base, last)
                    if last is None or (old and old.number == n):
                        revoke(c, current, last, shared_pending(c.head))
                except Exception:
                    failed = True
            require(not failed, "撤销不全")


def withdraw_current(views, pr, observed, *, undo=None, hint=None, switched=False, shared=False, unconfirmed=False, rechecked=None,
                     intermediate=()):
    n, head = pr["number"], pr["head"]["sha"]
    require(type(n) is int and n > 0 and SHA.fullmatch(head), "无效提交")
    current, from_list = revocation_view(pr)
    shared = shared or from_list
    require(current["number"] == n, "PR 已变")
    views.append(current)
    seen = observed or hint
    if current["head"]["sha"] != head:
        retire(pr, seen, replacement=current, confirmed=(observed, rechecked, *intermediate), views=views)
        return
    if not eligible(current):
        retire(pr, seen, confirmed=(observed, rechecked, *intermediate), views=views)
        return
    base = current["base"]["sha"]
    key = listed_candidate(current) or Candidate(n, base, head, "")
    last = latest(key)
    if last and last["state"] not in (OK, WAIT):
        return
    merge = current.get("merge_commit_sha")
    old = previous_candidate(head, base, last)
    keep_marker = (unconfirmed and old is not None and old.number == n and old.base == base
                   and observed in (None, old)
                   and any(needs_new_review(old, item) for item in history(key)))
    if not shared:
        try:
            shared = not unique_head(key, last, check_merge=not keep_marker)
        except UnclearBinding as change:
            views.insert(-1, change.view)
            try:
                fresh = detail(n)
                moved = fresh["number"] == n and fresh["head"]["sha"] != head
            except Exception:
                moved = False
            if moved:
                views.append(fresh)
                retire(pr, seen, replacement=fresh, confirmed=(observed, rechecked, *intermediate), views=views)
                return
            shared = True
        except Exception:
            shared = True
    if shared:
        status = shared_pending(head)
        if last and written(last, status):
            return
    elif current.get("mergeable") is True and SHA.fullmatch(merge or ""):
        c = Candidate(n, base, head, merge)
        # 首次比较两次观测。
        same = (not unconfirmed and observed == c) if not last else matches(c, last) and seen in (None, c)
        same = (same and not switched) or (keep_marker and old == c)
        if last and last["state"] == WAIT and (same or last == undo and needs_new_review(c, last)):
            return
        status = c.status(WAIT, renew=not same)
    elif keep_marker:
        # 保留原门槛，但不能让成功继续生效。
        if last["state"] == WAIT:
            return
        status = old.status(WAIT)
    else:
        changed = switched or any(c and c.merge and not matches(c, last) for c in (seen, key))
        status = suspended(n, head, base, {} if changed or not last else last)
        if last and written(last, status):
            return
    require(read("/git/ref/heads/main")["object"]["sha"] == os.environ["GITHUB_SHA"] == base
            and latest(key) == last, "回写前基线或状态已变")
    write_status(key, status, last)


def priority(commit, number=None):
    items = (commit.get("status") or {}).get("contexts") or []
    rows = [s for s in items if (s.get("context") or "").lower() == CONTEXT.lower()]
    if len(rows) == 1:
        if rows[0].get("state") in ("PENDING", "FAILURE", "ERROR", "EXPECTED"):
            return None
        link = rows[0].get("targetUrl")
        match = re.fullmatch(rf"https://github[.]com/{ORG}/pull/([1-9][0-9]*)/files(?:#run-[0-9a-f]{{32}})?", link or "")
        if number and match and match[1] != str(number):
            return None
    return bool(rows)


class Deferred(ValueError):
    pass


def reserve(requests=110):
    if remaining <= requests or monotonic() + 100 >= deadline:
        raise Deferred


def offset(count, span=1):
    return (int(os.environ.get("GITHUB_RUN_NUMBER", "1")) - 1) // span % (count or 1)


def rotate(items, size=32, span=1):
    start = offset((len(items) + size - 1) // size, span) * size
    return items[start:start + size]


def batch_suffix(status):
    suffix = re.search(r"#history-[0-9a-f]{64}(?:-[1-9][0-9]?)?\Z", status.get("target_url") or "")
    return suffix[0] if suffix else ""


class HistoryPending(ValueError):
    def __init__(self, candidate):
        super().__init__("历史待查")
        self.candidate = candidate


def previous_heads(pr, events):
    n, base, source = refs(pr)
    cursors = {"commits": None, "pushes": None}
    while cursors:
        if any(cursors.values()):
            reserve()
        data = call("graphql", {"query": PRIOR, "variables": dict(cursors, number=n)})
        require(not data.get("errors"), "无法查询旧提交")
        snapshot = data["data"]["repository"]["pullRequest"]
        check_source(snapshot, n, base, source, eligible(pr))
        for field, cursor in list(cursors.items()):
            page = snapshot[field]
            for node in page["nodes"]:
                if field == "commits":
                    yield node["commit"]
                    continue
                commit = node["beforeCommit"]
                yield commit
                if commit:
                    events.append((node["id"], commit["oid"]))
            info = page["pageInfo"]
            if info["hasNextPage"] is False:
                del cursors[field]
            else:
                require(info["hasNextPage"] is True and info["endCursor"] and info["endCursor"] != cursor, "旧提交分页异常")
                cursors[field] = info["endCursor"]


def comparison(base, tip, number):
    reserve(65)  # 同后续状态查询
    row = read(f"/compare/{base}...{tip}?per_page=100&page={number}")
    size = row["total_commits"]
    require(row["base_commit"]["sha"] == base and type(size) is int and size >= 0, "祖先基线或数量异常")
    return row


def ancestors(base, tip, first, segment):
    total, seen = first["total_commits"], set()
    if not total:
        require(first["status"] in ("identical", "behind") and not first["commits"], "无效空比较")
        return
    start = segment * 1000
    stop = min(total, start + 1000)
    for index in range(start, stop, 100):
        part = first if not index else comparison(base, tip, index // 100 + 1)
        require(part["total_commits"] == total, "祖先数量已变")
        for row in part["commits"]:
            require(row["sha"] not in seen, "祖先页重复")
            seen.add(row["sha"])
            yield dict(oid=row["sha"], node=row.get("node_id"))
        require(len(part["commits"]) == min(100, total - index), "祖先记录缺失")
    require((tip in seen) == (stop == total), "祖先末页异常")


def retire_previous(pr, outer):
    n, base, source = refs(pr)
    require(SHA.fullmatch(source), "无效提交")
    observed = unconfirmed = change = None
    if eligible(pr) and (remaining < 20 or monotonic() + 45 >= deadline):
        return None, None, True
    incomplete = defer = False
    heads, events, intermediate = {}, [], []

    def collect(rows):
        nonlocal incomplete
        for commit in rows:
            if not commit or not SHA.fullmatch(commit["oid"]):
                incomplete = True
            elif commit["oid"] != source and (commit.get("status") or commit["oid"] not in heads):
                heads[commit["oid"]] = commit

    def stamp(kind, group):
        batch = json.dumps([n, base, source, events, kind, group])
        return "#history-" + hashlib.sha256(batch.encode()).hexdigest()

    try:
        collect(previous_heads(pr, events))
    except UnclearBinding as error:
        change = error
    except Deferred:
        defer = True
    except Exception:
        incomplete = True
    key = Candidate(n, base, source, "")
    checkpoint, verified = None, set()
    tips = list(dict.fromkeys(tip for _, tip in events))
    start = remaining
    try:
        markers = full_history(key) if heads or tips else []
        for row in markers:
            suffix = batch_suffix(row)
            if suffix and actions(row) and row["state"] == WAIT:
                plain = dict(row, target_url=row["target_url"][:-len(suffix)])
                if previous_candidate(source, base, plain) or shared_pending(source).items() <= plain.items():
                    verified.add(suffix)
    except Exception:
        incomplete, markers = True, []
    pages_cost = max(0, start - remaining - 1)
    blocked = markers and markers[0]["state"] == FAIL and blocker(key, markers)
    # 完成后轮查历史，处理延迟回写。
    completed, span = [], outer
    while tips and not blocked:
        part = tips[:32]
        length = next((i for i in range(1, len(part)+1) if stamp("tips", part[:i]) in verified), 0)
        if not length:
            break
        completed.append(part[:length])
        tips = tips[length:]
    first_pages = {}
    final_batch = bool(tips and completed)
    if blocked:
        span *= max(1, (len(tips)+31)//32)
        tips = rotate(tips, span=outer)
        # 失败时按成本轮换，不写进度。
        cost = 0
        for tip in tips:
            try:
                page = comparison(base, tip, 1)
                cost += page["total_commits"]
                first_pages[tip] = page
            except Exception:
                incomplete = True
        if cost > 1000:
            tip = tips[offset(len(tips), span)]
            span *= len(tips)
            tips = [tip]
    elif not tips and completed:
        span *= len(completed)
        tips = completed[offset(len(completed), outer)]
    scanned, volume = [], 0
    for tip in tips[:32]:
        try:
            first = first_pages.get(tip) or comparison(base, tip, 1)
            total = first["total_commits"]
            segments = max(1, (total + 999) // 1000)
            segment = offset(segments, span)
            span *= segments
            if segments > 1 and not blocked:
                for part in range(segments):
                    mark = stamp("compare", (tip, total, part))
                    if mark not in verified:
                        segment, checkpoint = part, mark
                        break
            collect(ancestors(base, tip, first, segment))
            if checkpoint:
                break
            scanned.append(tip)
            volume += total
        except Deferred:
            defer = True
            break
        except Exception:
            incomplete = True
        if volume >= 1000 and not blocked:
            break
    if not checkpoint and (final_batch or len(scanned) < len(tips)):
        checkpoint = stamp("tips", scanned)
    known, unknown, cached = [], [], []
    clues = {}
    nodes = [h for h in heads if heads[h].get("node")]
    for i in range(0, len(nodes), 100):
        extra = nodes[i:i+100]
        try:
            query = "query($ids:[ID!]!){nodes(ids:$ids){... on Commit{oid status{contexts{context state targetUrl}}}}}"
            reserve(20)
            ids = [heads[h]["node"] for h in extra]
            data = call("graphql", dict(query=query, variables=dict(ids=ids)))
            rows = data["data"]["nodes"]
            require(not data.get("errors") and [r["oid"] for r in rows] == extra, "祖先状态缺失")
            for row in rows:
                if row["status"] is not None:
                    items = row["status"]["contexts"]
                    require(type(items) is list and all(isinstance(s["context"], str) and s["context"]
                            and isinstance(s["state"], str) and s["state"] for s in items), "状态缺失")
            clues.update((r["oid"], r) for r in rows if priority(r, n))
        except Deferred:
            defer = True
            break
        except Exception:
            known.extend(extra)
            incomplete = True
    for head, item in heads.items():
        urgent = priority(item, n)
        if urgent is not None:
            (known if urgent else unknown).append(head)
    heads.update(clues)
    urgent = list(dict.fromkeys(known + list(clues)))
    budget = remaining - 60 - 10 * pages_cost
    width = min(64 if remaining >= 160 else 32 if remaining >= 128 else 16, max(1, budget))

    def progress(group, success):
        rows = [heads[h] for h in group] if success else group
        return stamp("states", rows) + f"-{len(group)}"

    sizes = sorted({int(v.split("-")[2]) for v in verified if v.count("-") == 2}, reverse=True)

    def resume(queue, success):
        while sizes and not blocked and queue:
            size = next((i for i in sizes if i <= len(queue) and progress(queue[:i], success) in verified), 0)
            if not size:
                break
            cached.extend(queue[:size])
            queue = queue[size:]
        return queue

    urgent = resume(urgent, True)
    unknown = resume([h for h in resume(unknown, False) if h not in clues], False)
    queue = list(dict.fromkeys(urgent + unknown))
    if blocked and queue:
        groups = (len(queue) + width - 1) // width
        start = (offset(groups, span) * width + offset(width, span * groups)) % len(queue)
        queue = queue[start:] + queue[:start]
    group = queue[:width]
    # 草稿持续轮查，待审 PR 至多隔轮刷新。
    ready = eligible(pr)
    paused = ready and not group and markers and batch_suffix(markers[0]) in verified
    refresh = [] if paused and not offset(2, span) else rotate(cached, 1, span * (2 if ready else 1))
    lookups = list(dict.fromkeys(group + refresh))

    def checked(done):
        return progress(done[:len(urgent)], True) if urgent else progress(done, False)

    if len(group) < len(queue):
        checkpoint = checked(group)
    for i, head in enumerate(lookups):
        if i and (remaining < 65 + 10 * pages_cost or monotonic() + 70 >= deadline):
            if i < len(group) or (group and not checkpoint):
                checkpoint = checked(group[:i])
            break
        if remaining < 20 or monotonic() + 45 >= deadline:
            defer = True
            break
        key = Candidate(n, base, head, "")
        try:
            last = latest(key)
        except Exception:
            incomplete = True
            continue
        old = previous_candidate(head, base, last)
        if old and old.number == n and last["state"] == OK:
            try:
                current, from_list = revocation_view(pr)
            except Exception:
                incomplete = True
                continue
            if current["head"]["sha"] != source:
                if not change:
                    change = CandidateChanged("撤销时换源", confirmed_candidate(current))
                moved = detail_key(current)
                if moved:
                    intermediate.append(moved)
                if moved and moved.head == head:
                    continue
            try:
                revoke(key, current, last, shared_pending(head))
            except Exception:
                incomplete = True
            seen = None if from_list else confirmed_candidate(current)
            if seen:
                incomplete |= observed not in (None, seen)
                observed = seen
            elif eligible(current):
                if observed and listed_candidate(current) not in (None, observed):
                    incomplete = True
                unconfirmed = unconfirmed or current
    if change:
        change.intermediate = intermediate
        raise change
    require(not incomplete and (not defer or eligible(pr)), "旧状态不完整")
    if defer:
        return observed, unconfirmed, True
    if group and not checkpoint and not blocked and (start - remaining > 16 or remaining < 110 + 10 * pages_cost):
        checkpoint = checked(group)
    if checkpoint:
        require(not blocked, "保留旧阻断")
        key = Candidate(n, base, source, "")
        last = latest(key)
        current = detail(n)
        if current["head"]["sha"] != source:
            change = CandidateChanged("核验期间换源", confirmed_candidate(current))
            change.detail = detail_key(current)
            raise change
        require(eligible(current, allow_draft=True), "PR 已变")
        key = confirmed_candidate(current) or key
        if last and last["state"] == FAIL:
            require(actions(last) and key.merge and not blocker(key, markers), "保留旧阻断")
        same = (key.merge and observed in (None, key) and unconfirmed is None
                and listed_candidate(pr) in (None, key) and (not last or matches(key, last)) and unique_head(key))
        status = key.status(WAIT) if same else shared_pending(source)
        status["target_url"] += checkpoint
        revoke(key, current, last, status)
        if same:
            raise HistoryPending(key)
        raise ValueError("历史待查")
    return observed, unconfirmed, False


def withdraw_after_list_error():
    for item in pages("/issues?state=open"):
        if not item.get("pull_request"):
            continue
        try:
            n = item["number"]
            require(type(n) is int and n > 0, "无效 PR 编号")
            pr = detail(n)
            require(pr["number"] == n, "PR 编号不符")
            if pr["state"] == "open" and pr["base"]["ref"] == "main":
                if eligible(pr):
                    withdraw(pr, hint=listed_candidate(pr), shared=True)
                else:
                    retire(pr)
        except Exception as error:
            print(f"无法撤销旧记录 ({type(error).__name__})", file=sys.stderr)


@contextmanager
def hold_back(requests, seconds):
    global remaining, deadline
    saved = min(remaining, requests)
    remaining -= saved
    deadline -= seconds
    try:
        yield
    finally:
        remaining += saved
        deadline += seconds


def review_pull(pr, pulls, outer):
    failed = False
    n = pr["number"]
    try:
        prior, uncertain, defer = None, None, False
        with hold_back(14, 25):
            if owned(pr):
                prior, uncertain, defer = retire_previous(pr, outer)
    except Exception as error:
        failed = True
        print(f"PR #{n} 无法确认旧提交 ({type(error).__name__})", file=sys.stderr)
        try:
            progress = error.candidate if isinstance(error, HistoryPending) else None
            withdraw(pr, progress, shared=progress is None, rechecked=getattr(error, "observed", None),
                     transient=getattr(error, "detail", None), intermediate=getattr(error, "intermediate", ()))
        except Exception:
            print(f"PR #{n} 请人工复核现有状态", file=sys.stderr)
        return failed
    if not eligible(pr):
        try:
            hint = Candidate(n, pr["base"]["sha"], pr["head"]["sha"], "") if uncertain else None
            retire(pr, prior or hint)
        except Exception as error:
            failed = True
            print(f"PR #{n} 无法核对旧绑定 ({type(error).__name__})", file=sys.stderr)
        return failed
    listed = listed_candidate(pr)
    observed = prior
    try:
        require_unique(sum(p["head"]["sha"] == pr["head"]["sha"] for p in pulls) == 1)
        if uncertain is not None:
            raise UnconfirmedCandidate(uncertain)
        observed = candidate(n)
        if prior and prior != observed:
            raise CandidateChanged("候选已变", prior)
        if listed is not None and listed != observed:
            raise UnconfirmedCandidate(pr)
        # 缺额度仍核对归属并撤销。
        require(not defer, "等待历史额度")
        with hold_back(14, 25):
            outcome = reconcile(n, pr["head"]["sha"], observed=observed)
        print(f"PR #{n} {outcome}")
    except Exception as error:
        failed = True
        try:
            seen = observed or listed
            switched = isinstance(error, CandidateChanged)
            unconfirmed = False
            if isinstance(error, UnconfirmedCandidate):
                switched = error.head != pr["head"]["sha"] or error.base != pr["base"]["sha"]
                unconfirmed = not switched
                if error.observed:
                    switched = switched or (seen is not None and seen != error.observed)
                    seen = seen or error.observed
            withdraw(pr, observed, hint=seen, switched=switched, shared=isinstance(error, UnclearBinding),
                     undo=getattr(error, "undo", None),
                     unconfirmed=unconfirmed, transient=getattr(error, "detail", None),
                     rechecked=error.observed if isinstance(error, CandidateChanged) else None)
        except Exception:
            print(f"PR #{n} 请人工复核现有状态", file=sys.stderr)
        print(f"PR #{n} 无法核验 ({type(error).__name__})", file=sys.stderr)
    return failed


def main():
    global remaining, deadline
    remaining, deadline = REQUESTS, monotonic() + 310
    require(os.environ.get("GITHUB_REPOSITORY") == ORG
            and os.environ.get("GITHUB_REPOSITORY_ID") == str(SOURCE)
            and os.environ.get("GITHUB_REF") == "refs/heads/main"
            and os.environ.get("GITHUB_EVENT_NAME") in {"issue_comment", "schedule", "workflow_dispatch", "workflow_run"}
            and os.environ.get("GH_TOKEN"), "只允许在组织 main 执行")
    repo = read("")
    require(repo["id"] == SOURCE and repo["full_name"] == ORG and repo["default_branch"] == "main"
            and repo["private"] is False and repo["fork"] is True
            and repo["parent"]["id"] == FORK and repo["parent"]["full_name"] == PERSONAL,
            "仓库关系已变化")
    failed = False
    try:
        pulls = list(pulls_main())
    except Exception as error:
        print(f"无法列出 PR ({type(error).__name__})", file=sys.stderr)
        withdraw_after_list_error()
        return 1
    outside, ready, other, queue = [], [], [], []
    for p in pulls:
        group = outside if not owned(p) else ready if eligible(p) else other
        group.append(p)
    groups = [g for g in (outside, ready, other) if g]
    span = len(groups)
    start = offset(span)
    for group in groups[start:] + groups[:start]:
        i = offset(len(group), span)
        queue.extend((p, span * len(group)) for p in group[i:] + group[:i])
    for index, (pr, outer) in enumerate(queue):
        later = len(queue) - index - 1

        def hold(total, cap):
            if not index:
                return min(cap * later, total // 3)
            fair = total * later // (later + 1)
            return min(cap * later, fair) if owned(pr) else fair

        with hold_back(hold(remaining, 16), hold(max(0, deadline - monotonic()), 14)):
            failed |= review_pull(pr, pulls, outer)
    return int(failed)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        sys.exit(f"核验中止 ({type(error).__name__})")
