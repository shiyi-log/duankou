#!/usr/bin/env python3
"""等候组织私有镜像控制器快进个人 main，独立核验公开仓库状态。"""

import json
import os
import re
import subprocess
import time


SOURCE = "shiyi-work/duankou"
TARGET = "shiyi-log/duankou"
IDS = {SOURCE: 1503368162, TARGET: 1447253309}
WAIT_SECONDS = 20 * 60
INTERVAL = 30


class Retry(Exception):
    """请求结果不明或镜像仍在追赶，下次读取最新状态。"""


def api(repo, path="", method="GET", **body):
    if repo not in IDS or (repo == TARGET and method != "GET"):
        raise RuntimeError("只允许在组织仓库写入")
    args = ["gh", "api", "--hostname", "github.com", "-X", method, f"repos/{repo}{path}"]
    if body:
        args.extend(["--input", "-"])
    try:
        result = subprocess.run(
            args, env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"],
                       "GH_TOKEN": os.environ["GITHUB_TOKEN"]},
            input=json.dumps(body) if body else None, text=True, capture_output=True, timeout=30,
        )
    except subprocess.TimeoutExpired:
        raise Retry("GitHub 请求超时") from None
    if result.returncode:
        status = re.search(r"http (\d{3})", (result.stdout + result.stderr).lower())
        code = status.group(1) if status else "未知"
        reason = f"GitHub {method} {repo}{path} 请求失败，HTTP {code}"
        if code in {"409", "429", "500", "502", "503", "504", "未知"}:
            raise Retry(reason)
        raise RuntimeError(reason)
    if method == "DELETE" and not result.stdout.strip():  # GitHub 删除附件返回 204。
        return None
    return json.loads(result.stdout)


def tip(repo):
    info = api(repo)
    if (info["id"] != IDS[repo] or info["full_name"] != repo or info["visibility"] != "public"
            or info["default_branch"] != "main"
            or (repo == SOURCE and (info.get("parent") or {}).get("id") != IDS[TARGET])):
        raise RuntimeError(f"{repo} 身份、可见范围、默认分支或 Fork 关系不符")
    ref = api(repo, "/git/ref/heads/main")
    obj = ref["object"]
    if ref["ref"] != "refs/heads/main" or obj["type"] != "commit" or not re.fullmatch("[0-9a-f]{40}", obj["sha"]):
        raise RuntimeError(f"{repo} main 引用无效")
    return obj["sha"]


def check_main():
    old, new = tip(TARGET), tip(SOURCE)
    if old != new:
        diff = api(SOURCE, f"/compare/{old}...{new}?per_page=1")
        if diff["status"] != "ahead" or diff["merge_base_commit"]["sha"] != old:
            raise RuntimeError(f"无法快进，个人 {old}，组织 {new}。请核对分叉")
        raise Retry(f"等待镜像控制器将个人 main 从 {old} 快进到 {new}")
    if tip(TARGET) != new or tip(SOURCE) != new:
        raise Retry("核验期间 main 已变化")
    return new


def wait_for(check):
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        try:
            return check()
        except Retry as error:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(f"等待镜像超时，请核对组织控制器并补跑。最后状态为 {error}") from None
            print(error, flush=True)
            time.sleep(min(INTERVAL, remaining))


def sync():
    if os.getenv("GITHUB_REPOSITORY") != SOURCE or os.getenv("GITHUB_REF") != "refs/heads/main":
        raise RuntimeError("只能从组织仓库 main 执行")
    if not os.getenv("GITHUB_TOKEN"):
        raise RuntimeError("缺少 GitHub 读取令牌")
    head = wait_for(check_main)
    print(f"两端 main 一致 {head}")
    return head


if __name__ == "__main__":
    try:
        sync()
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from None
