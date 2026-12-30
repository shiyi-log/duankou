"""One conditional write, then read-only verification of the exact release bundle."""

from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
import re
from zipfile import ZIP_DEFLATED, ZipFile

from scripts import artifact_scope as scope
from scripts.release import VERSION_PATTERN, digest, filenames, require, verify


@dataclass(frozen=True)
class Bundle:
    repository: str
    run: str
    attempt: str
    tag: str
    revision: str

    @property
    def key(self):
        return f"{scope.PREFIX}{self.run}/{self.attempt}/duankou-{self.tag}-{self.revision}.zip"

    def metadata(self, checksum):
        return {"repository": self.repository, "run": self.run, "attempt": self.attempt,
                "tag": self.tag, "revision": self.revision, "sha256": checksum}


def identity(env):
    prefix = scope.run_prefix(env)
    tag, revision = env["RELEASE_TAG"], env["REVISION"]
    repository = env["GITHUB_REPOSITORY_ID"]
    run, attempt = env["GITHUB_RUN_ID"], env["GITHUB_RUN_ATTEMPT"]
    require(env["GITHUB_EVENT_NAME"] == "workflow_dispatch"
            and re.fullmatch("v" + VERSION_PATTERN, tag) and revision == env["GITHUB_SHA"]
            and env["ARTIFACT_NAME"] == f"duankou-{tag}-{revision}", "发行来源、版本或提交不符")
    if env["ARTIFACT_OP"] == "release-download":
        # The original attempt is pinned by the successful build, never inferred from S3.
        attempt = scope.original_attempt(env["ARTIFACT_ID"], prefix, attempt)
    bundle = Bundle(repository, run, attempt, tag, revision)
    if env["ARTIFACT_OP"] == "release-download":
        require(env["ARTIFACT_ID"] == bundle.key and re.fullmatch("[0-9a-f]{64}", env["EXPECTED_SHA256"]),
                "缺少可信的原对象键或完整摘要")
    return bundle


def check_inventory(store, bucket, bundle, *, present):
    """Do not select a winner among attempts or skip an incomplete listing."""
    found = False
    for key in scope.keys(store, bucket, scope.PREFIX):
        # A manual release run is locked to one tag and one revision.
        if key.startswith(scope.PREFIX + bundle.run + "/") or key.rsplit("/", 1)[-1].startswith(f"duankou-{bundle.tag}-"):
            require(present and not found and key == bundle.key, "同版制品已存在或有冲突")
            found = True
    require(found == present, "对象缺失或未完成列举")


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
