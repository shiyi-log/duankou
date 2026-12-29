"""One conditional write, then read-only verification of the exact release bundle."""

from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
import re
from zipfile import ZIP_DEFLATED, ZipFile

from scripts.release import VERSION_PATTERN, digest, filenames, require, verify
from scripts.sync_main import IDS, SOURCE


@dataclass(frozen=True)
class Bundle:
    repository: str
    run: str
    attempt: str
    tag: str
    revision: str

    @property
    def key(self):
        return f"v1/{self.repository}/{self.run}/{self.attempt}/duankou-{self.tag}-{self.revision}.zip"

    def metadata(self, checksum):
        return {"repository": self.repository, "run": self.run, "attempt": self.attempt,
                "tag": self.tag, "revision": self.revision, "sha256": checksum}


def identity(env):
    tag, revision = env["RELEASE_TAG"], env["REVISION"]
    repository = env["GITHUB_REPOSITORY_ID"]
    run, attempt = env["GITHUB_RUN_ID"], env["GITHUB_RUN_ATTEMPT"]
    require(env["GITHUB_REPOSITORY"] == SOURCE and repository == str(IDS[SOURCE])
            and env["GITHUB_EVENT_NAME"] == "workflow_dispatch" and env["GITHUB_REF"] == "refs/heads/main"
            and re.fullmatch("v" + VERSION_PATTERN, tag)
            and re.fullmatch("[a-f0-9]{40}", revision) and revision == env["GITHUB_SHA"]
            and all(re.fullmatch("[1-9][0-9]*", n) for n in (run, attempt))
            and env["ARTIFACT_NAME"] == f"duankou-{tag}-{revision}", "发行来源、版本或提交不符")
    if env["ARTIFACT_OP"] == "release-download":
        # The original attempt is pinned by the successful build, never inferred from S3.
        parts = env["ARTIFACT_ID"].split("/")
        require(len(parts) == 5 and re.fullmatch("[1-9][0-9]*", parts[3])
                and int(parts[3]) <= int(attempt), "原构建尝试号缺失或超前")
        attempt = parts[3]
    bundle = Bundle(repository, run, attempt, tag, revision)
    if env["ARTIFACT_OP"] == "release-download":
        require(env["ARTIFACT_ID"] == bundle.key and re.fullmatch("[0-9a-f]{64}", env["EXPECTED_SHA256"]),
                "缺少可信的原对象键或完整摘要")
    return bundle


def check_inventory(store, bucket, bundle, *, present):
    """Do not select a winner among attempts or skip an incomplete listing."""
    prefix = f"v1/{bundle.repository}/"
    found = False
    complete = False
    tokens = set()
    for page in store.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        items = page.get("Contents", [])
        require(not complete and type(page["IsTruncated"]) is bool and page["KeyCount"] == len(items),
                "对象列表不完整")
        complete = not page["IsTruncated"]
        if not complete:
            token = page["NextContinuationToken"]
            require(token and token not in tokens, "对象分页未前进")
            tokens.add(token)
        for item in items:
            key = item["Key"]
            require(key.startswith(prefix), "对象超出仓库范围")
            # A manual release run is locked to one tag and one revision.
            if key.startswith(prefix + bundle.run + "/") or key.rsplit("/", 1)[-1].startswith(f"duankou-{bundle.tag}-"):
                require(present and not found and key == bundle.key, "同版制品已存在或有冲突")
                found = True
    require(complete and found == present, "对象缺失或未完成列举")


def pack(directory, bundle):
    require(directory.is_dir() and not directory.is_symlink(), "需要构建输出目录")
    paths = list(directory.iterdir())
    require(all(not p.is_symlink() and p.is_file() for p in paths), "附件必须是普通文件")
    files = {p.name: p.read_bytes() for p in paths}
    verify(files, bundle.tag, bundle.revision)
    result = BytesIO()
    with ZipFile(result, "w", compression=ZIP_DEFLATED) as archive:
        for name in sorted(files):
            archive.writestr(name, files[name])
    return result.getvalue()


def read_back(store, bucket, bundle, expected):
    check_inventory(store, bucket, bundle, present=True)
    response = store.get_object(Bucket=bucket, Key=bundle.key)
    body = response["Body"]
    try:
        require(response["Metadata"] == bundle.metadata(expected), "原对象来源或摘要元数据不符")
        data = body.read()
    finally:
        body.close()
    require(len(data) == response["ContentLength"] and digest(data) == expected, "原对象长度或摘要不符")
    with ZipFile(BytesIO(data)) as archive:
        require(sorted(archive.namelist()) == sorted(filenames(bundle.tag)), "ZIP 附件缺失、重复或未知")
        files = {name: archive.read(name) for name in archive.namelist()}
    verify(files, bundle.tag, bundle.revision)
    check_inventory(store, bucket, bundle, present=True)
    return files


def run(store, env, uncertain):
    bundle = identity(env)
    bucket = env["ARTIFACT_BUCKET"]
    op = env["ARTIFACT_OP"]
    if op == "release-check":
        check_inventory(store, bucket, bundle, present=False)
        return
    directory = Path(env["ARTIFACT_PATH"])
    if op == "release-download":
        files = read_back(store, bucket, bundle, env["EXPECTED_SHA256"])
        directory.mkdir(exist_ok=False)
        for name, data in files.items():
            with (directory / name).open("xb") as output:
                output.write(data)
        return

    require(op == "release-upload" and env["ARTIFACT_DAYS"] == "30", "正式制品操作或保留期不符")
    data = pack(directory, bundle)
    expected = digest(data)
    check_inventory(store, bucket, bundle, present=False)
    try:
        store.put_object(Bucket=bucket, Key=bundle.key, Body=data, IfNoneMatch="*",
                         Metadata=bundle.metadata(expected), Tagging="retention=30",
                         ServerSideEncryption="AES256", ChecksumAlgorithm="SHA256")
    except uncertain:
        # A transport failure says nothing about whether S3 committed the write.
        print("未收到上传回执，只读核验本次构建的原对象")
    read_back(store, bucket, bundle, expected)
    with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print("artifact-id=" + bundle.key, file=output)
        print("artifact-sha256=" + expected, file=output)
