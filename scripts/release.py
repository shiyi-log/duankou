"""按组织 main 的完整 SHA 发布稳定版，镜像只下载已发布的文件。"""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from scripts.package_release import PROJECT, REPOSITORY, VERSION_PATTERN, build_release
from scripts.sync_main import SOURCE, TARGET, Retry, api, check_main, tip, wait_for


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def git(*args):
    return subprocess.check_output(["git", *args], text=True, timeout=60).strip()


def tag_object(repo, tag, revision):
    """同时核对原始对象和剥离附注后的提交。网络错误不视作标签缺失。"""
    ref = f"refs/tags/{tag}"
    try:
        lines = git("ls-remote", f"https://github.com/{repo}.git", ref, ref + "^{}")
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise Retry(f"{repo} 标签查询失败") from exc
    refs = {name: oid for oid, name in (line.split() for line in lines.splitlines())}
    if not refs:
        return None
    require(ref in refs and refs.get(ref + "^{}", refs[ref]) == revision, f"{repo} 标签提交不符")
    return refs[ref]


def check_target_tag(tag, revision, oid):
    # 即使剥离附注后指向同一提交，两个不同的标签对象也不能互换。
    target = tag_object(TARGET, tag, revision)
    require(target in (None, oid), "个人标签对象与组织不一致")
    return target


def releases(repo):
    # 按标签查询的公开接口会漏掉草稿。列出当前身份可见的全部发行记录。
    page = 1
    while True:
        records = api(repo, f"/releases?per_page=100&page={page}")
        yield from records
        if len(records) < 100:
            return
        page += 1


def release(repo, tag):
    return next((record for record in releases(repo) if record["tag_name"] == tag), None)


def make_latest(tag):
    """补旧版时不改变组织 Latest。"""
    version = tuple(map(int, tag[1:].split(".")))
    stable = {r["tag_name"] for r in releases(SOURCE) if not r["draft"] and not r["prerelease"]}
    if stable:
        # 历史标签可以不规范，但不能覆盖版本未知或刚刚变化的 Latest。
        latest = api(SOURCE, "/releases/latest").get("tag_name")
        if latest not in stable or not re.fullmatch("v" + VERSION_PATTERN, latest):
            return "false"
    for existing in stable:
        if re.fullmatch("v" + VERSION_PATTERN, existing) and tuple(map(int, existing[1:].split("."))) > version:
            return "false"
    return "true"


def notes(tag, revision):
    changelog = git("show", f"{revision}:CHANGELOG.md")
    sections = re.split(r"^## ", changelog, flags=re.MULTILINE)
    matches = []
    for section in sections[1:]:
        title, _, body = section.partition("\n")
        if title.split(maxsplit=1)[:1] == [tag]:
            matches.append(body.strip())
    require(len(matches) == 1 and matches[0], "缺少唯一的版本变更说明")
    return {"name": f"本地端口管理器 {tag}", "body": matches[0], "prerelease": False}


def names(tag):
    return f"duankou-python-{tag[1:]}.tar.gz", f"duankou-{tag}-source.zip"


def filenames(tag):
    package, archive = names(tag)
    return {package, archive, archive + ".sha256", "manifest.json", "SHA256SUMS"}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def unique_fields(pairs):
    fields = dict(pairs)
    require(len(fields) == len(pairs), "发行清单包含重复字段")
    return fields


def verify(files, tag, revision):
    require(set(files) == filenames(tag), "发布附件清单不符")
    package, archive = names(tag)
    for asset, sums in ((package, "SHA256SUMS"), (archive, archive + ".sha256")):
        expected = f"{digest(files[asset])}  {asset}\n".encode()
        require(files[sums] == expected, f"{asset} 校验值不符")
    manifest = json.loads(files["manifest.json"], object_pairs_hook=unique_fields)
    item = manifest["assets"]["python"]
    require(
        manifest["project"] == PROJECT and manifest["repository"] == REPOSITORY
        and manifest["tag"] == tag and manifest["revision"] == revision and manifest["version"] == tag[1:]
        and manifest["draft"] is False and manifest["prerelease"] is False
        and item["name"] == package and item["size"] == len(files[package])
        and item["sha256"] == digest(files[package])
        and manifest["checksums"]["entries"] == {package: item["sha256"]}
        and manifest["checksums"]["sha256"] == digest(files["SHA256SUMS"]),
        "发行清单与锁定版本、提交或附件不符",
    )


def build(tag, revision, directory):
    build_release(Path.cwd(), revision, directory, tag)
    _, archive = names(tag)
    path = directory / archive
    git("archive", "--format=zip", f"--prefix=duankou-{tag}/", "-o", str(path), revision)
    (directory / (archive + ".sha256")).write_bytes(f"{digest(path.read_bytes())}  {archive}\n".encode())
    verify({p.name: p.read_bytes() for p in directory.iterdir()}, tag, revision)


def gh(repo, *args):
    require(repo == SOURCE or (repo == TARGET and args[0] == "api"), "个人仓库仅允许下载附件")
    token = os.environ["GITHUB_TOKEN"]
    env = {"HOME": os.environ["HOME"], "PATH": os.environ["PATH"], "GH_TOKEN": token}
    try:
        return subprocess.check_output(["gh", *args], env=env, timeout=90)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise Retry(f"{repo} 附件传输中断") from exc


def fetch(repo, record, tag):
    files = {}
    for asset in record["assets"]:
        name = asset["name"]
        require(name in filenames(tag) and name not in files and asset["state"] == "uploaded",
                f"{repo} 附件名称重复、未知或上传未完成")
        data = gh(repo, "api", f"repos/{repo}/releases/assets/{int(asset['id'])}",
                  "-H", "Accept: application/octet-stream")
        require(asset["size"] == len(data) and asset.get("digest") in (None, "sha256:" + digest(data)),
                f"{repo} {name} 下载校验失败")
        files[name] = data
    return files


def metadata(record):
    return {key: record[key] for key in ("name", "body", "prerelease")}


def read_draft(tag, release_id, details):
    current = release(SOURCE, tag)
    require(current and current["id"] == release_id and current["draft"] and metadata(current) == details,
            "草稿已发布、被替换或说明发生变化")
    return current


def upload_missing(tag, record, details, files, present, directory):
    # 以前回读过的附件必须保持原样。新附件逐个验证，防止下一次写入使用过期状态。
    expected = asset_snapshot(record)
    for name in sorted(files.keys() - present.keys()):
        current = read_draft(tag, record["id"], details)
        require(asset_snapshot(current) == expected and all(a["name"] != name for a in current["assets"]),
                "上传前草稿附件发生变化")
        gh(SOURCE, "release", "upload", tag, str(directory / name), "--repo", SOURCE)
        updated = read_draft(tag, record["id"], details)
        added = dict(updated, assets=[a for a in updated["assets"] if a["name"] == name])
        expected = sorted(expected + asset_snapshot(added))
        require(asset_snapshot(updated) == expected and fetch(SOURCE, added, tag) == {name: files[name]},
                "上传后草稿附件发生变化或校验失败")
    fresh = read_draft(tag, record["id"], details)
    require(asset_snapshot(fresh) == expected, "核验期间草稿附件发生变化")
    return fresh


def resume_draft(record, tag, revision, details, files):
    """仅清除 GitHub 上传失败后留下的空占位。绝不替换已上传文件。"""
    repo = SOURCE
    assets = record["assets"]
    names_seen = {asset["name"] for asset in assets}
    require(len(names_seen) == len(assets) and names_seen <= files.keys(), "草稿附件重复或未知")
    pending = [a for a in assets if a["state"] != "uploaded"]
    if not pending:
        return record
    require(record["draft"] and all(a["state"] == "starter" and a["size"] == 0 for a in pending),
            "拒绝删除非空或状态未知的附件")
    complete = dict(record, assets=[a for a in assets if a["state"] == "uploaded"])
    require(all(files[name] == data for name, data in fetch(repo, complete, tag).items()),
            "草稿已有附件内容不符")
    for asset in pending:
        fresh = release(repo, tag)
        require(fresh and fresh["draft"] and fresh["id"] == record["id"] and metadata(fresh) == details
                and tag_object(repo, tag, revision) == revision and asset in fresh["assets"],
                "草稿或待恢复的空附件发生变化")
        api(repo, f"/releases/assets/{int(asset['id'])}", "DELETE")
    return complete


def verify_main(revision, mirror=False):
    """锁定提交须仍在组织主线上。进行镜像时两端还须同步。"""
    head = check_main() if mirror else tip(SOURCE)
    if head != revision:
        comparison = api(SOURCE, f"/compare/{revision}...{head}?per_page=1")
        require(comparison["status"] == "ahead" and comparison["merge_base_commit"]["sha"] == revision,
                "锁定提交已不在组织 main 历史中")


def publish(tag, revision, directory):
    """组织仓库只补草稿缺失项。已有标签、说明、附件均不得覆盖。"""
    repo = SOURCE
    details = notes(tag, revision)
    files = {p.name: p.read_bytes() for p in directory.iterdir()}
    verify(files, tag, revision)
    verify_main(revision)
    record = release(repo, tag)
    if record:
        require(metadata(record) == details, f"{repo} 发行说明或预发布状态不符")
    oid = tag_object(repo, tag, revision)
    if oid is None:
        require(not record, "已有发行但标签缺失，停止自动修复")
        check_target_tag(tag, revision, revision)
        api(repo, "/git/refs", "POST", ref=f"refs/tags/{tag}", sha=revision)
        oid = tag_object(repo, tag, revision)
    require(oid == revision, f"{repo} 标签对象不符")
    check_target_tag(tag, revision, oid)
    if not record:
        record = api(repo, "/releases", "POST", tag_name=tag, target_commitish=revision, draft=True, **details)
    if record["draft"]:
        record = resume_draft(record, tag, revision, details, files)
    present = fetch(repo, record, tag)
    require(all(files[n] == data for n, data in present.items()), f"{repo} 已有附件内容不符")
    if record["draft"]:
        fresh = upload_missing(tag, record, details, files, present, directory)
        require(fetch(repo, fresh, tag) == files, "草稿或附件校验失败")
        latest = make_latest(tag)
        verify_main(revision)
        current = read_draft(tag, record["id"], details)
        require(asset_snapshot(current) == asset_snapshot(fresh), "核验期间草稿或附件发生变化")
        require(tag_object(repo, tag, revision) == oid, "发布前标签发生变化")
        check_target_tag(tag, revision, oid)
        api(repo, f"/releases/{record['id']}", "PATCH", draft=False, make_latest=latest)
    final = release(repo, tag)
    require(final and final["id"] == record["id"] and not final["draft"] and metadata(final) == details
            and fetch(repo, final, tag) == files and tag_object(repo, tag, revision) == revision,
            f"{repo} 发布后核验未通过")
    verify_main(revision)
    print(final["html_url"], tag, revision)
    for name in sorted(files):
        print(digest(files[name]), name)


def asset_snapshot(record):
    # 本轮下载本身会改变 download_count。只比较附件身份、状态和内容。
    return sorted((a["id"], a["name"], a["state"], a["size"], a.get("digest")) for a in record["assets"])


def audit_mirror(tag, revision):
    """镜像控制器独占目标写入。这里只读取双方已发布的公开版本。"""
    verify_main(revision, mirror=True)
    oid = tag_object(SOURCE, tag, revision)
    original = release(SOURCE, tag)
    require(oid and original and not original["draft"] and original["published_at"], "组织版本尚未发布")
    require(original["prerelease"] is False, "只允许核验已发布的稳定版")
    target_oid = check_target_tag(tag, revision, oid)
    mirrored = release(TARGET, tag)
    if not mirrored or mirrored["draft"]:
        raise Retry(f"等待组织镜像控制器发布个人仓库 {tag}")
    if target_oid is None:  # 两次读取之间控制器可能刚刚完成发布。
        target_oid = tag_object(TARGET, tag, revision)
    require(target_oid == oid and mirrored["published_at"] and metadata(mirrored) == metadata(original),
            "个人版本标签或发行说明、发布状态与组织不符")
    files = fetch(SOURCE, original, tag)
    verify(files, tag, revision)
    require(fetch(TARGET, mirrored, tag) == files, "两端附件清单或 SHA256 不一致")
    for repo, snapshot in ((SOURCE, original), (TARGET, mirrored)):
        current = release(repo, tag)
        require(current and current["id"] == snapshot["id"] and not current["draft"]
                and current["published_at"] == snapshot["published_at"] and metadata(current) == metadata(snapshot)
                and tag_object(repo, tag, revision) == oid and asset_snapshot(current) == asset_snapshot(snapshot),
                f"核验期间 {repo} 发行已变化")
    verify_main(revision, mirror=True)
    source_latest = api(SOURCE, "/releases/latest")["tag_name"]
    target_latest = api(TARGET, "/releases/latest")["tag_name"]
    if source_latest != target_latest:
        raise Retry(f"等待 Latest 同步，组织 {source_latest}，个人 {target_latest}")
    if api(SOURCE, "/releases/latest")["tag_name"] != source_latest:
        raise Retry("核验期间组织 Latest 已变化")
    print(original["html_url"], mirrored["html_url"], revision, oid)
    for name in sorted(files):
        print(digest(files[name]), name)


def run(step, tag, revision, directory):
    require(os.getenv("GITHUB_REPOSITORY") == SOURCE and os.getenv("GITHUB_REF") == "refs/heads/main",
            "只允许从组织 main 运行")
    require(re.fullmatch("v" + VERSION_PATTERN, tag) and re.fullmatch("[0-9a-f]{40}", revision),
            "需要稳定版标签和完整的小写 SHA")
    require(git("rev-parse", "HEAD") == os.environ["GITHUB_SHA"], "工作区提交与触发提交不一致")
    operation = os.getenv("OPERATION") if step == "gate" else step
    require(operation in ("publish", "build", "mirror"), "未知操作")
    if operation != "mirror":
        require(revision == os.environ["GITHUB_SHA"], "必须锁定触发工作流的 main 提交")
    else:
        git("merge-base", "--is-ancestor", revision, "HEAD")
    require("v" + git("show", f"{revision}:VERSION") == tag, "VERSION 与标签不一致")
    if step == "build":
        build(tag, revision, directory)
        return

    if step == "gate":
        head = tip(SOURCE)
        oid = tag_object(SOURCE, tag, revision)
        record = release(SOURCE, tag)
        if operation == "publish":
            require(head == revision, "组织 main 已更新，请重新核对发布提交")
            require(not oid and not record and not tag_object(TARGET, tag, revision),
                    "已有标签或发行，请重跑原工作流失败的作业或单独核验镜像")
            notes(tag, revision)
        else:
            require(oid and record and not record["draft"], "组织版本尚未发布")
    elif step == "publish":
        publish(tag, revision, directory)
    elif step == "mirror":
        audit_mirror(tag, revision)


def main():
    step = sys.argv[1]

    def execute():
        run(step, os.environ["RELEASE_TAG"], os.environ["REVISION"], Path("dist"))

    if step == "mirror":
        return wait_for(execute)
    for attempt in range(3):
        try:
            return execute()
        except Retry as error:
            if attempt == 2:
                raise SystemExit(f"请求重试耗尽，{error}") from None
            time.sleep(5 * (attempt + 1))


if __name__ == "__main__":
    main()
