"""Confirm no earlier attempt started this version's formal build, even if no ZIP survived."""

import os
import re

from scripts.release import VERSION_PATTERN, require
from scripts.sync_main import IDS, SOURCE, api


BUILD_STEP = "从锁定的提交构建并核对正式附件"


def records(path, field):
    """Read a stable, complete list. A missing page is not proof of absence."""
    total = None
    seen = set()
    for page in range(1, 1001):
        result = api(SOURCE, f"{path}?per_page=100&page={page}")
        if total is None:
            total = result["total_count"]
        items = result[field]
        require(type(result["total_count"]) is int and result["total_count"] == total and total >= 0
                and type(items) is list and len(items) == min(100, total - len(seen)), "运行记录不完整")
        for item in items:
            require(type(item["id"]) is int and item["id"] > 0 and item["id"] not in seen, "运行记录重复")
            seen.add(item["id"])
            yield item
        if len(seen) == total:
            return
    raise RuntimeError("运行记录超出核验范围")


def verify_skipped(run, attempt):
    jobs = records(f"/actions/runs/{run}/attempts/{attempt}/jobs", "jobs")
    builds = [j for j in jobs if j["name"] == "build"]
    require(len(builds) == 1, "无法确认原构建作业")
    job = builds[0]
    require(type(job["run_id"]) is int and job["run_id"] == run
            and type(job["run_attempt"]) is int and job["run_attempt"] == attempt
            and job["status"] == "completed" and type(job.get("steps")) is list
            and job["conclusion"] in ("skipped", "failure", "cancelled", "timed_out"),
            "原构建作业来源或完成状态不符")
    if job["conclusion"] == "skipped" and not job["steps"]:
        return
    steps = [s["conclusion"] for s in job["steps"] if s["name"] == BUILD_STEP]
    require(steps == ["skipped"],
            f"运行 {run} 第 {attempt} 次尝试已进入正式构建或证据不完整，禁止重复构建")


def check(env):
    tag, revision = env["RELEASE_TAG"], env["REVISION"]
    current, attempt, number = (int(env[k]) for k in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_RUN_NUMBER"))
    require(env["GITHUB_REPOSITORY"] == SOURCE and env["GITHUB_REPOSITORY_ID"] == str(IDS[SOURCE])
            and env["GITHUB_EVENT_NAME"] == "workflow_dispatch" and env["GITHUB_REF"] == "refs/heads/main"
            and re.fullmatch("v" + VERSION_PATTERN, tag) and re.fullmatch("[0-9a-f]{40}", revision)
            and env["GITHUB_SHA"] == revision and min(current, attempt, number) > 0, "正式构建来源不符")
    # An older rerun sees no gap when a later build has disappeared from the tail.
    # Only a fresh dispatch supplies a new sequence number. Publisher retries skip this guard.
    require(attempt == 1, "禁止重跑构建作业。仅发布中断时单独重试原发布作业")
    runs = list(records("/actions/workflows/release.yml/runs", "workflow_runs"))
    # The workflow's run_number is monotonic across dispatches, unchanged by retries.
    require(len(runs) == number, "当前派发并非最新或运行记录不完整")
    require(all(type(r["run_number"]) is int and type(r["run_attempt"]) is int and r["run_attempt"] > 0
                for r in runs) and sorted(r["run_number"] for r in runs) == list(range(1, len(runs) + 1)),
            "缺少发布运行历史")
    found = False
    for run in runs:
        require(run["repository"]["id"] == IDS[SOURCE], "运行仓库不符")
        # Missing dispatch metadata cannot establish that a prior build was out of scope.
        branch = run.get("head_branch")
        if run.get("event") == "push":
            require(run["status"] == "completed" and run["head_repository"]["id"] == IDS[SOURCE]
                    and isinstance(branch, str) and re.fullmatch("v" + VERSION_PATTERN, branch)
                    and branch != tag, "旧版标签发布无法排除同版构建")
            continue
        require(run.get("event") == "workflow_dispatch" and isinstance(branch, str)
                and re.fullmatch(r"\S+", branch), "无法确认发布运行来源")
        if branch != "main":
            continue
        require(run["head_repository"]["id"] == IDS[SOURCE], "运行来源仓库不符")
        title = run["display_title"]
        if run["id"] == current:
            require(run["run_number"] == number and run["run_attempt"] == attempt
                    and title == f"publish {tag} @ {revision}" and run["head_sha"] == revision
                    and run["status"] == "in_progress", "当前发布运行不符")
            found = True
            continue
        if (title.startswith(f"publish {tag} @ ")
                or not re.fullmatch(rf"(?:mirror|publish) v{VERSION_PATTERN} @ [a-f0-9]{{40}}", title)):
            # An unrecognized historical title cannot establish a different tag.
            require(run["status"] == "completed",
                    "同版本发布仍在进行或缺少尝试记录")
            previous = run["run_attempt"]
        else:
            continue
        for prior in range(1, previous + 1):
            verify_skipped(run["id"], prior)
    require(found, "缺少当前发布运行")


if __name__ == "__main__":
    check(os.environ)
