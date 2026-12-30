"""One conditional write per key. The caller serializes releases and checks build history."""

from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
from io import BytesIO
import json
import os
from os.path import samestat
from pathlib import Path
import re
import secrets
import stat
from time import sleep
from zipfile import ZIP_DEFLATED, ZipFile

from scripts import artifact_scope as scope
from scripts.release import digest, filenames, names, require, verify as verify_release


def verify(files, tag, revision):
    def unique_fields(pairs):
        fields = dict(pairs)
        require(len(fields) == len(pairs), "发行清单包含重复字段")
        return fields

    doc = json.loads(files["manifest.json"], object_pairs_hook=unique_fields)
    verify_release(files, tag, revision)
    package, _ = names(tag)
    item = doc["assets"]["python"]
    checks = doc["checksums"]
    require(set(doc) == set("schemaVersion project repository version tag revision releaseId publishedAt "
                                 "draft prerelease channel verificationSource assets checksums".split())
            and type(doc["schemaVersion"]) is int and doc["schemaVersion"] == 1
            and doc["releaseId"] == "duankou-" + tag and doc["channel"] == "stable"
            and doc["verificationSource"] == "heyue-release-storage"
            and re.fullmatch(r"[0-9]{4}(-[0-9]{2}){2}T[0-9]{2}(:[0-9]{2}){2}Z", doc["publishedAt"])
            and set(doc["assets"]) == {"python"} and set(item) == {"name", "size", "path", "sha256"}
            and type(item["size"]) is int and item["path"] == package
            and set(checks) == {"name", "entries", "sha256"} and checks["name"] == "SHA256SUMS",
            "发行清单格式不符")


def assets_digest(files, tag, revision):
    checksum = hashlib.sha256(b"duankou-release-assets-v1\0")

    def add(value):
        checksum.update(len(value).to_bytes(8, "big"))
        checksum.update(value)

    add(tag.encode("ascii"))
    add(revision.encode("ascii"))
    for name in sorted(files):
        add(name.encode("ascii"))
        add(files[name])
    return checksum.hexdigest()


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
    op = env["ARTIFACT_OP"]
    tag, revision = env["RELEASE_TAG"], env["REVISION"]
    repository = env["GITHUB_REPOSITORY_ID"]
    run, attempt = env["GITHUB_RUN_ID"], env["GITHUB_RUN_ATTEMPT"]
    require(env["GITHUB_EVENT_NAME"] == "workflow_dispatch"
            and tag == "v" + scope.project_version() and revision == env["GITHUB_SHA"]
            and env["ARTIFACT_NAME"] == f"duankou-{tag}-{revision}", "发行来源、版本或提交不符")
    if op in ("release-recover", "release-download"):
        attempt = scope.original_attempt(env.get("ARTIFACT_ID", ""), prefix, attempt)
    require(attempt == "1", "重试与单次构建要求冲突，仅可重试发布原制品")
    bundle = Bundle(repository, run, attempt, tag, revision)
    if op not in ("release-check", "release-prepare"):
        require(env.get("ARTIFACT_ID") == bundle.key and re.fullmatch("[0-9a-f]{64}", env.get("EXPECTED_SHA256", "")),
                "缺少可信的原对象键或完整摘要")
    return bundle


def inventory(store, bucket, bundle, *, present):
    """Reject competing attempts."""
    found = False
    for key in scope.keys(store, bucket, scope.PREFIX):
        _, run, _, name = key.rsplit("/", 3)
        release = scope.RELEASE.fullmatch(name)
        if release and (run == bundle.run or release[1] == bundle.tag):
            require(present and not found and key == bundle.key, "同版制品已存在或有冲突")
            found = True
    return found


def check_inventory(store, bucket, bundle, *, present, settling=False, interrupted=()):
    # Restart an interrupted listing from page one. Only a lost PUT can settle.
    delays = (0, 1, 2, 4) if settling else (0, 1, 2)
    for delay in delays:
        if delay:
            sleep(delay)
        try:
            found = inventory(store, bucket, bundle, present=present)
        except interrupted:
            if delay == delays[-1]:
                raise
            continue
        if found == present:
            return
        if not settling:
            break
    raise RuntimeError("对象缺失")


def pack(directory, bundle, expected):
    require(directory.is_dir() and not directory.is_symlink(), "需要构建输出目录")
    names = sorted(filenames(bundle.tag))
    files = {}
    with ExitStack() as handles:
        root = scope.directory_fd(handles, directory)
        require(sorted(os.listdir(root)) == names, "附件缺失或未知")
        for name in names:
            before = os.lstat(name, dir_fd=root)
            require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1, "附件必须是独立普通文件")
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)
            with os.fdopen(fd, "rb") as stream:
                require(samestat(before, os.fstat(fd)), "附件已替换")
                files[name] = stream.read()
                now = os.lstat(name, dir_fd=root)
                require(samestat(before, now) and now.st_ctime_ns == before.st_ctime_ns
                        and len(files[name]) == before.st_size, "附件已变")
        require(sorted(os.listdir(root)) == names and
                samestat(directory.lstat(), os.fstat(root)), "构建目录已变")
    verify(files, bundle.tag, bundle.revision)
    require(assets_digest(files, bundle.tag, bundle.revision) == expected, "构建摘要不符")
    result = BytesIO()
    with ZipFile(result, "w", compression=ZIP_DEFLATED) as archive:
        # Bind the pinned digest to this PUT even for identical concurrent builds.
        # The nonce belongs only to the transport ZIP, not the published assets.
        archive.comment = secrets.token_hex(16).encode("ascii")
        for name in sorted(files):
            archive.writestr(name, files[name])
    return result.getvalue()


def read_zip(store, bucket, bundle, expected, interrupted):
    for attempt in range(3):
        body = None
        try:
            response = store.get_object(Bucket=bucket, Key=bundle.key)
            body = response["Body"]
            require(response["Metadata"] == bundle.metadata(expected), "原对象来源或摘要元数据不符")
            data = body.read()
        except interrupted:
            if attempt == 2:
                raise
        else:
            require(len(data) == response["ContentLength"] and digest(data) == expected, "原对象长度或摘要不符")
            return data
        finally:
            if body is not None:
                body.close()
        sleep(2 ** attempt)


def unpack(data, bundle):
    with ZipFile(BytesIO(data)) as archive:
        names = [scope.member_name(e) for e in archive.infolist()]
        require(sorted(names) == sorted(filenames(bundle.tag)), "ZIP 附件缺失、重复或未知")
        files = {name: archive.read(name) for name in names}
    verify(files, bundle.tag, bundle.revision)
    return files


def read_back(store, bucket, bundle, expected, interrupted, *, settling=False):
    check_inventory(store, bucket, bundle, present=True, settling=settling, interrupted=interrupted)
    # A lost write can settle while GET still reports absence. Only retry the pinned key.
    errors = interrupted + (FileNotFoundError,) if settling else interrupted
    files = unpack(read_zip(store, bucket, bundle, expected, errors), bundle)
    check_inventory(store, bucket, bundle, present=True, interrupted=interrupted)
    return files


def evidence(env, bundle, expected):
    with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print("artifact-id=" + bundle.key, file=output)
        print("artifact-sha256=" + expected, file=output)


def local_bundle(env, bundle, store, interrupted):
    """Pin the preparation output before any write. A failed writer cannot send it twice."""
    name = f"duankou-{bundle.run}-{bundle.attempt}.zip"
    require(Path(env["RUNNER_TEMP"]).is_absolute(), "缺少受信临时目录")
    with ExitStack() as stack:
        root = scope.directory_fd(stack, scope.local_path(env["RUNNER_TEMP"]))
        if env["ARTIFACT_OP"] == "release-prepare":
            data = pack(scope.local_path(env["ARTIFACT_PATH"]), bundle, env.get("BUILD_ASSETS_SHA256"))
            with scope.new_file(root, name) as output:
                require(output.write(data) == len(data), "预备制品写入不完整")
                output.flush()
                os.fsync(output.fileno())
            return evidence(env, bundle, digest(data))

        before = os.lstat(name, dir_fd=root)
        require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1, "预备制品类型不符")
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)
        with os.fdopen(fd, "rb") as stream:
            require(samestat(before, os.fstat(fd)), "预备制品已替换")
            data = stream.read()
        require(digest(data) == env["EXPECTED_SHA256"], "预备制品摘要不符")
        unpack(data, bundle)
        check_inventory(store, env["ARTIFACT_BUCKET"], bundle, present=False, interrupted=interrupted)
        scope.new_file(root, name + ".used").close()
        return data


def run(store, env, uncertain, interrupted):
    bundle = identity(env)
    bucket = env["ARTIFACT_BUCKET"]
    op = env["ARTIFACT_OP"]
    if op == "release-check":
        check_inventory(store, bucket, bundle, present=False, interrupted=interrupted)
        return
    if op == "release-recover":
        require(env.get("WRITE_STATE") == "success", "缺少原构建写入状态")
        expected = env["EXPECTED_SHA256"]
        read_back(store, bucket, bundle, expected, interrupted, settling=True)
        return evidence(env, bundle, expected)
    if op == "release-download":
        directory = scope.local_path(env["ARTIFACT_PATH"])
        if directory.exists():
            raise FileExistsError(directory)
        files = read_back(store, bucket, bundle, env["EXPECTED_SHA256"], interrupted)
        with ExitStack() as handles:
            parent = scope.directory_fd(handles, directory.parent)
            # Never expose a partial dist. Failed writes stay in a private sibling
            # on this runner, outside the output path and the next attempt.
            staging = ".duankou-" + secrets.token_hex(16)
            os.mkdir(staging, 0o700, dir_fd=parent)
            destination = scope.directory_fd(handles, Path(staging), parent)
            written = {}
            for name, data in files.items():
                with scope.new_file(destination, name) as output:
                    require(output.write(data) == len(data), "附件写入不完整")
                    output.flush()
                    written[name] = os.fstat(output.fileno())

            def check_entries(name):
                for filename, expected in written.items():
                    current = os.lstat(filename, dir_fd=destination)
                    require(samestat(current, expected) and current.st_size == len(files[filename])
                            and current.st_ctime_ns == expected.st_ctime_ns
                            and current.st_mtime_ns == expected.st_mtime_ns, "发行附件已变")
                root = scope.local_path(directory.parent / name)
                require(set(os.listdir(destination)) == set(files)
                        and samestat(root.lstat(), os.fstat(destination)), "发行目录已变")

            def verify_directory(name):
                check_entries(name)
                for filename, expected in written.items():
                    fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=destination)
                    with os.fdopen(fd, "rb") as stream:
                        require(samestat(os.fstat(fd), expected) and stream.read() == files[filename],
                                "发行附件回读失败")
                check_entries(name)

            verify_directory(staging)
            try:
                scope.rename_exclusive(parent, staging, parent, directory.name)
                verify_directory(directory.name)
            except BaseException:
                # Quarantine our directory only. Restore a replacement caught during rename.
                owned = os.fstat(destination)
                try:
                    if samestat(os.lstat(directory.name, dir_fd=parent), owned):
                        scope.rename_exclusive(parent, directory.name, parent, staging)
                        if not samestat(os.lstat(staging, dir_fd=parent), owned):
                            scope.rename_exclusive(parent, staging, parent, directory.name)
                except FileNotFoundError:
                    pass
                raise
        return

    require(op in ("release-prepare", "release-stage", "release-upload") and env["ARTIFACT_DAYS"] == "30",
            "正式制品操作或保留期不符")
    data = local_bundle(env, bundle, store, interrupted)
    if op == "release-prepare":
        return
    expected = env["EXPECTED_SHA256"]
    settling = False
    try:
        store.put_object(Bucket=bucket, Key=bundle.key, Body=data, IfNoneMatch="*",
                         Metadata=bundle.metadata(expected), Tagging="retention=30",
                         ServerSideEncryption="AES256", ChecksumAlgorithm="SHA256")
    except uncertain + interrupted:
        settling = True
        print("未收到上传回执，只读核验本次构建的原对象")
    if op == "release-stage":
        # The runner records stage outcome. No post-PUT output file is needed.
        return
    read_back(store, bucket, bundle, expected, interrupted, settling=settling)
    evidence(env, bundle, expected)
