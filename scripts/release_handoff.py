"""release.yml serializes builds. Only release_history issues .ready after checking prior runs.
IfNoneMatch protects the original key only.
"""

from contextlib import ExitStack
from dataclasses import asdict, dataclass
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
        return asdict(self) | {"sha256": checksum}


def identity(env):
    prefix = scope.run_prefix(env)
    op = env["ARTIFACT_OP"]
    tag, revision = env["RELEASE_TAG"], env["REVISION"]
    run, attempt = env["GITHUB_RUN_ID"], env["GITHUB_RUN_ATTEMPT"]
    require(env["GITHUB_EVENT_NAME"] == "workflow_dispatch"
            and tag == "v" + scope.project_version() and revision == env["GITHUB_SHA"]
            and env["ARTIFACT_NAME"] == f"duankou-{tag}-{revision}", "发行来源、版本或提交不符")
    if op in ("release-recover", "release-download"):
        attempt = scope.original_attempt(env.get("ARTIFACT_ID", ""), prefix, attempt)
    else:
        require(env.get("GITHUB_WORKFLOW_REF") == scope.SOURCE + "/.github/workflows/release.yml@refs/heads/main"
                and env.get("GITHUB_WORKFLOW_SHA") == revision and env.get("GITHUB_JOB") == "build", "非串行构建")
    require(attempt == "1", "重试冲突")
    bundle = Bundle(env["GITHUB_REPOSITORY_ID"], run, attempt, tag, revision)
    if op not in ("release-check", "release-prepare"):
        require(env.get("ARTIFACT_ID") == bundle.key and re.fullmatch("[0-9a-f]{64}", env.get("EXPECTED_SHA256", "")),
                "对象键或摘要错误")
    return bundle


def inventory(store, bundle, *, present):
    found = False
    for key in scope.keys(store, scope.BUCKET, scope.PREFIX):
        _, run, _, name = key.rsplit("/", 3)
        release = scope.RELEASE.fullmatch(name)
        if release and (run == bundle.run or release[1] == bundle.tag):
            require(present and not found and key == bundle.key, "同版制品已存在或有冲突")
            found = True
    return found


def check_inventory(store, bundle, interrupted, present=False, settling=False):
    delays = (0, 1, 2, 4) if settling else (0, 1, 2)
    for delay in delays:
        if delay:
            sleep(delay)
        try:
            found = inventory(store, bundle, present=present)
        except interrupted:
            if delay == delays[-1]:
                raise
            continue
        if found == present:
            return
        if not settling:
            break
    raise RuntimeError("对象缺失")


def read_file(root, name, before=None):
    before = before or os.lstat(name, dir_fd=root)
    require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1, "需要独立普通文件")
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)
    with os.fdopen(fd, "rb") as stream:
        require(samestat(before, os.fstat(fd)), "附件已替换")
        require(before.st_size <= scope.MAX_BYTES, "附件超限")
        data = stream.read(before.st_size + 1)
        now = os.lstat(name, dir_fd=root)
        require(samestat(before, now) and now.st_ctime_ns == before.st_ctime_ns
                and len(data) == before.st_size, "附件已变")
        return data


def pack(directory, bundle, expected):
    names = filenames(bundle.tag)
    with ExitStack() as handles:
        root = scope.directory_fd(handles, directory)
        require(set(os.listdir(root)) == names, "附件缺失或未知")
        files = {name: read_file(root, name) for name in names}
        require(set(os.listdir(root)) == names and samestat(directory.lstat(), os.fstat(root)), "构建目录已变")
    require(sum(map(len, files.values())) <= scope.MAX_BYTES, "附件超限")
    verify(files, bundle.tag, bundle.revision)
    require(assets_digest(files, bundle.tag, bundle.revision) == expected, "构建摘要不符")
    result = BytesIO()
    with ZipFile(result, "w", compression=ZIP_DEFLATED) as archive:
        # Separate identical builds.
        archive.comment = secrets.token_hex(16).encode("ascii")
        for name in sorted(files):
            archive.writestr(name, files[name])
    require(result.tell() <= scope.MAX_BYTES, "ZIP 超限")
    return result.getvalue()


def read_zip(store, bundle, expected, interrupted):
    for attempt in range(3):
        body = None
        try:
            response = store.get_object(Bucket=scope.BUCKET, Key=bundle.key)
            body = response["Body"]
            require(response["Metadata"] == bundle.metadata(expected), "元数据不符")
            size = response.get("ContentLength")
            scope.remaining(scope.MAX_BYTES, size)
            data = bytearray()
            while chunk := body.read(min(1 << 20, size + 1 - len(data))):
                scope.remaining(size, len(data) + len(chunk))
                data.extend(chunk)
        except interrupted:
            if attempt == 2:
                raise
        else:
            require(len(data) == size and digest(data) == expected, "长度或摘要不符")
            return data
        finally:
            if body is not None:
                body.close()
        sleep(2 ** attempt)


def unpack(data, bundle):
    with ZipFile(BytesIO(data)) as archive:
        entries = archive.infolist()
        names = [scope.member_name(e) for e in entries]
        require(sorted(names) == sorted(filenames(bundle.tag)), "ZIP 附件异常")
        scope.remaining(scope.MAX_BYTES, sum(e.file_size for e in entries))
        files = {}
        for entry in entries:
            with archive.open(entry) as stream:
                data = stream.read(entry.file_size + 1)
                require(len(data) == entry.file_size, "附件不完整")
                files[entry.filename] = data
    verify(files, bundle.tag, bundle.revision)
    return files


def read_back(store, bundle, expected, interrupted, *, settling=False):
    check_inventory(store, bundle, interrupted, present=True, settling=settling)
    errors = interrupted + (FileNotFoundError,) if settling else interrupted
    files = unpack(read_zip(store, bundle, expected, errors), bundle)
    check_inventory(store, bundle, interrupted, present=True)
    return files


def evidence(env, bundle, expected):
    with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print(f"artifact-id={bundle.key}\nartifact-sha256={expected}", file=output)


def local_bundle(env, bundle, store, interrupted):
    name = f"duankou-{bundle.run}-{bundle.attempt}.zip"
    require(Path(env["RUNNER_TEMP"]).is_absolute(), "临时目录错误")
    with ExitStack() as stack:
        root = scope.directory_fd(stack, scope.local_path(env["RUNNER_TEMP"]))
        check = env["ARTIFACT_OP"] == "release-check"
        claim = f"duankou-{bundle.tag}.checked"
        proof = name + ".ready" if check else claim
        require(read_file(root, proof) == bundle.key.encode(), "构建历史不符")
        if check:
            check_inventory(store, bundle, interrupted)
            return scope.rename_exclusive(root, proof, root, claim)
        if env["ARTIFACT_OP"] == "release-prepare":
            data = pack(scope.local_path(env["ARTIFACT_PATH"]), bundle, env.get("BUILD_ASSETS_SHA256"))
            with scope.new_file(root, name) as output:
                require(output.write(data) == len(data), "预备制品写入不完整")
                output.flush()
                os.fsync(output.fileno())
            return evidence(env, bundle, digest(data))

        data = read_file(root, name)
        require(digest(data) == env["EXPECTED_SHA256"], "预备制品摘要不符")
        unpack(data, bundle)
        check_inventory(store, bundle, interrupted)
        scope.new_file(root, claim + ".used").close()
        return data


def publish_directory(directory, files):
    with ExitStack() as handles, ExitStack() as cleanup:
        parent = scope.directory_fd(handles, directory.parent)
        staging, vault, owner = scope.private_dir(handles, parent, ".duankou-")
        dest, owned, written = None, None, {}

        def unchanged(key, held=None):
            fd, before = written[key]
            now = os.lstat(held or key, dir_fd=vault if held else dest)
            if not (samestat(now, before) and now.st_nlink == 1 and now.st_size == before.st_size
                    and now.st_mtime_ns == before.st_mtime_ns):
                return False
            if held:
                return now.st_size <= len(files[key]) and os.pread(fd, now.st_size, 0) == files[key][:now.st_size]
            return now.st_ctime_ns == before.st_ctime_ns

        def discard():
            if not scope.same(parent, staging, owner):
                return
            if entries := os.listdir(vault):
                if entries != ["bundle"] or not owned or not scope.same(vault, "bundle", owned):
                    return
                if dest is not None and (set(os.listdir(dest)) != written.keys() or not all(map(unchanged, written))):
                    return
                for key in written:
                    with scope.isolate(dest, key, vault) as held:
                        require(unchanged(key, held), "附件已变")
                        os.unlink(held, dir_fd=vault)
                scope.remove_empty(vault, "bundle", owned)
            scope.remove_empty(parent, staging, owner)

        cleanup.callback(discard)
        os.mkdir("bundle", 0o700, dir_fd=vault)
        owned = os.lstat("bundle", dir_fd=vault)
        dest = scope.directory_fd(handles, Path("bundle"), vault)
        require(samestat(owned, os.fstat(dest)), "目录已变")
        for name, data in files.items():
            output = handles.enter_context(scope.new_file(dest, name))
            fd = output.fileno()
            try:
                require(output.write(data) == len(data), "附件写入不完整")
                output.flush()
            finally:
                written[name] = fd, os.fstat(fd)

        def check_files(name):
            root = scope.local_path(directory.parent / name)
            require(samestat(root.lstat(), os.fstat(dest)) and set(os.listdir(dest)) == files.keys()
                    and all(map(unchanged, written)), "附件已变")

        def verify_dir(name):
            check_files(name)
            for key, data in files.items():
                require(read_file(dest, key, written[key][1]) == data, "发行附件回读失败")
            check_files(name)

        target = directory.name

        def withdraw():
            if scope.same(parent, target, owned):
                scope.rename_exclusive(parent, target, vault, "bundle")
                if not scope.same(vault, "bundle", owned):
                    scope.rename_exclusive(vault, "bundle", parent, target)

        verify_dir(Path(staging) / "bundle")
        try:
            scope.rename_exclusive(vault, "bundle", parent, target)
            verify_dir(target)
            require(scope.same(parent, staging, owner), "暂存目录已变")
            scope.remove_empty(parent, staging, owner)
            check_files(target)
            cleanup.pop_all()
        except BaseException:
            try:
                withdraw()
            except FileNotFoundError:
                if not scope.same(parent, staging, owner):
                    staging, vault, owner = scope.private_dir(handles, parent, ".duankou-")
                withdraw()
            raise


class Contended(Exception):
    pass


def run(store, env, uncertain, interrupted):
    bundle = identity(env)
    op = env["ARTIFACT_OP"]
    if op == "release-recover":
        require(env.get("WRITE_STATE") == "success", "缺少原构建写入状态")
        expected = env["EXPECTED_SHA256"]
        read_back(store, bundle, expected, interrupted, settling=True)
        return evidence(env, bundle, expected)
    if op == "release-download":
        directory = scope.local_path(env["ARTIFACT_PATH"])
        if directory.exists():
            raise FileExistsError(directory)
        files = read_back(store, bundle, env["EXPECTED_SHA256"], interrupted)
        return publish_directory(directory, files)

    require(op == "release-check" or op in ("release-prepare", "release-stage", "release-upload")
            and env["ARTIFACT_DAYS"] == "30",
            "操作或保留期不符")
    data = local_bundle(env, bundle, store, interrupted)
    if op in ("release-check", "release-prepare"):
        return
    expected = env["EXPECTED_SHA256"]
    settling = verify_now = False
    try:
        store.put_object(Bucket=scope.BUCKET, Key=bundle.key, Body=data, IfNoneMatch="*",
                         Metadata=bundle.metadata(expected), Tagging="retention=30",
                         ServerSideEncryption="AES256", ChecksumAlgorithm="SHA256")
    except Contended:
        settling = verify_now = True
    except uncertain + interrupted:
        settling = True
        print("只读核验原对象")
    if verify_now or op == "release-upload":
        read_back(store, bundle, expected, interrupted, settling=settling)
    if op == "release-upload":
        evidence(env, bundle, expected)
