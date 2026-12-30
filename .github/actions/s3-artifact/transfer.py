"""Run-scoped private artifact transport. Credentials exist only in this step."""
from contextlib import ExitStack
import errno
import fnmatch
import glob
import hashlib
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
from types import SimpleNamespace
import zipfile

# python -I excludes the checkout. Import only the project's trusted release modules.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
try:
    from scripts import artifact_scope as scope, release_handoff
finally:
    sys.path.pop(0)

env = os.environ


def check_name(name):
    if not name or name in (".", "..") or re.search(r'[\\/:*?"<>|\x00-\x1f]', name):
        raise ValueError("Invalid artifact name")
    return name


def digest(path):
    # The project's offline checks also run on Python 3.9.
    checksum = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def member_parts(name):
    parts = name.split("/")
    if any(part in ("", ".", "..") or ":" in part or "\\" in part for part in parts):
        raise ValueError("Unsafe or nonportable archive path")
    return parts


def files(paths):
    selected, roots = set(), []
    for line in paths.splitlines():
        if not line.strip():
            continue
        path = Path(os.path.abspath(line.strip()))
        if glob.has_magic(str(path.parent)):
            raise ValueError("Only filename globs are supported")
        wildcard = glob.has_magic(path.name)
        base = path if not wildcard and path.is_dir() else path.parent
        roots.append(base)
        for item in base.glob(path.name) if wildcard else [path]:
            if item.is_symlink():
                raise ValueError("Symlink input is not allowed")
            for f in item.rglob("*") if item.is_dir() else [item]:
                if f.is_symlink():
                    raise ValueError("Refusing symlink inside artifact")
                if not f.is_file() or any(p.startswith(".") for p in f.relative_to(base).parts):
                    continue
                if not f.resolve().is_relative_to(base.resolve()):
                    raise ValueError("File leaves artifact root")
                selected.add(f)
    if selected:
        root = Path(os.path.commonpath(roots))
        for f in sorted(selected):
            if f.suffix.lower() in (".key", ".p12", ".pfx", ".jks", ".keystore") or f.name in ("id_rsa", "id_ed25519"):
                raise ValueError("Unexpected key material")
            relative = f.relative_to(root).as_posix()
            member_parts(relative)
            yield f, relative


def require_new_object(params, **kwargs):
    # upload_file does not expose the conditional-write header in ExtraArgs.
    params["IfNoneMatch"] = "*"


def protect_writes(client):
    for operation in ("PutObject", "CompleteMultipartUpload"):
        client.meta.events.register("before-parameter-build.s3." + operation, require_new_object)


def verify_destination(bucket, prefix):
    if bucket != scope.BUCKET or prefix != scope.run_prefix(env):
        raise ValueError("Unexpected artifact destination")


def upload(s3, bucket, prefix, tmp):
    verify_destination(bucket, prefix)
    name = check_name(env["ARTIFACT_NAME"])
    key = prefix + env["GITHUB_RUN_ATTEMPT"] + "/" + name + ".zip"
    days = int(env["ARTIFACT_DAYS"])
    if days not in (1, 3, 7, 14, 30, 90):
        raise ValueError("Unsupported retention period")
    level = int(env["ARTIFACT_LEVEL"])
    archive = tmp / "artifact.zip"
    method = zipfile.ZIP_DEFLATED if level else zipfile.ZIP_STORED
    with zipfile.ZipFile(archive, "w", method, compresslevel=level) as z:
        for f, relative in files(env["ARTIFACT_PATH"]):
            if not f.samefile(archive):
                z.write(f, relative)
        if not z.namelist():
            policy = env["ARTIFACT_MISSING"]
            if policy == "error":
                raise FileNotFoundError("No matching artifact files")
            if policy != "ignore":
                print("::warning::No matching artifact files")
            return
    sha = digest(archive)
    metadata = {"sha256": sha, "revision": env["GITHUB_SHA"]}
    s3.upload_file(str(archive), bucket, key, ExtraArgs={
        "Metadata": metadata, "Tagging": f"retention={days}",
        "ServerSideEncryption": "AES256", "ChecksumAlgorithm": "SHA256",
    })
    with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        print("artifact-id=" + key, file=out)
    print(f"Uploaded {key} (sha256 {sha})")


def select(objects, prefix, attempt, name, pattern, exact):
    # A publisher-only retry must use the earlier successful build from this run.
    chosen = {}
    for key in objects:
        match = re.fullmatch(re.escape(prefix) + r"([1-9][0-9]*)/([^/]+)\.zip", key)
        if not match or int(match[1]) > attempt:
            continue
        label = check_name(match[2])
        if exact and key != exact or name and label != name:
            continue
        if pattern and not fnmatch.fnmatchcase(label, pattern):
            continue
        chosen[label] = max(chosen.get(label, (0, "")), (int(match[1]), key))
    if not chosen:
        raise FileNotFoundError("No matching objects in this workflow run")
    return {label: pair[1] for label, pair in sorted(chosen.items())}


def stage_archive(archive, root, staging, staged):
    if root.is_symlink():
        raise ValueError("Refusing symlink extraction root")
    root = root.resolve()
    with zipfile.ZipFile(archive) as z:
        for entry in z.infolist():
            # Producers write regular file entries only.
            if entry.is_dir() or (entry.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError("Unexpected archive entry type")
            parts = member_parts(entry.filename)
            target = root.joinpath(*parts)
            if target.resolve() != target or target in staged or target.is_relative_to(staging):
                raise ValueError("Linked or duplicate output path")
            if target.exists():
                raise FileExistsError("Artifact output already exists")
            pending = staging / str(len(staged))
            with z.open(entry) as src, pending.open("xb") as dst:
                shutil.copyfileobj(src, dst)
            staged[target] = pending


def undo_output(path, identity, directory=False):
    # Never unlink a replacement or follow a redirected parent during rollback.
    try:
        if path.resolve() == path and os.path.samestat(path.lstat(), identity):
            if directory:
                try:
                    path.rmdir()
                except OSError as error:
                    if error.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                        raise
            else:
                path.unlink()
    except FileNotFoundError:
        pass


def commit_download(dest, staged):
    # Validate the entire namespace before creating any output, including merged ZIPs.
    if any(parent in staged for target in staged for parent in target.parents):
        raise ValueError("File and directory output conflict")
    with ExitStack() as rollback:
        for target, pending in staged.items():
            parent = dest
            for part in target.parent.relative_to(dest).parts:
                parent /= part
                try:
                    parent.mkdir()
                except FileExistsError:
                    if parent.is_symlink() or not parent.is_dir():
                        raise
                else:
                    rollback.callback(undo_output, parent, parent.lstat(), directory=True)
            if target.resolve() != target:
                raise ValueError("Redirected output path")
            identity = pending.stat()
            os.link(pending, target)
            rollback.callback(undo_output, target, identity)
        rollback.pop_all()


def download(s3, bucket, prefix, tmp):
    verify_destination(bucket, prefix)
    name, exact = env["ARTIFACT_NAME"], env["ARTIFACT_ID"]
    pattern = env["ARTIFACT_PATTERN"]
    if not name and not pattern and not exact:
        raise ValueError("An artifact name, key or explicit pattern is required")
    if exact:
        scope.original_attempt(exact, prefix, env["GITHUB_RUN_ATTEMPT"])
        check_name(exact.rsplit("/", 1)[1][:-4])
    objects = select(scope.keys(s3, bucket, prefix), prefix, int(env["GITHUB_RUN_ATTEMPT"]), name, pattern, exact)
    dest = Path(env["ARTIFACT_PATH"])
    if dest.is_symlink():
        raise ValueError("Refusing symlink destination")
    flat = bool(name or exact or env["ARTIFACT_MERGE"].lower() == "true")
    dest = dest.resolve()
    staged = {}
    with ExitStack() as cleanup:
        staging = None
        for label, key in objects.items():
            archive = tmp / "artifact.zip"
            info = s3.head_object(Bucket=bucket, Key=key).get("Metadata") or {}
            if not re.fullmatch(r"[a-f0-9]{64}", info.get("sha256", "")):
                raise ValueError("Missing or invalid SHA-256 metadata")
            if info.get("revision") != env["GITHUB_SHA"]:
                raise ValueError("Artifact revision mismatch")
            s3.download_file(bucket, key, str(archive))
            if digest(archive) != info.get("sha256"):
                raise ValueError("Artifact checksum mismatch")
            if staging is None:
                dest.mkdir(parents=True, exist_ok=True)
                staging = Path(cleanup.enter_context(tempfile.TemporaryDirectory(dir=dest)))
            stage_archive(archive, dest if flat else dest / label, staging, staged)
        commit_download(dest, staged)
    for key in objects.values():
        print("Verified " + key)


def reject_redirect(response, **kwargs):
    # Botocore's S3 redirector can retry even with total_max_attempts=1.
    if response is None:
        return
    http, parsed = response
    error = parsed.get("Error", {})
    if (300 <= http.status_code < 400
            or http.headers.get("x-amz-bucket-region", scope.REGION) != scope.REGION
            or error.get("Region", scope.REGION) != scope.REGION
            or error.get("Code") in ("301", "400", "PermanentRedirect", "AuthorizationHeaderMalformed",
                                     "IllegalLocationConstraintException")):
        raise ValueError("Unexpected S3 redirect or region")


def main():
    scope.run_prefix(env)
    sys.path.insert(0, env["ARTIFACT_LIB"])
    import boto3
    from botocore.config import Config
    from botocore.exceptions import ConnectionClosedError, IncompleteReadError, ReadTimeoutError, ResponseStreamingError
    if not all(env.get(k) for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")):
        raise ValueError("Missing temporary AWS credentials")

    def client(attempts):
        retries = {"mode": "standard", "total_max_attempts": attempts}
        s3 = boto3.client("s3", region_name=scope.REGION, config=Config(retries=retries))
        s3.meta.events.register_first("needs-retry.s3", reject_redirect)
        return s3

    uncertain = (ConnectionClosedError, ReadTimeoutError, TimeoutError, ConnectionError)
    # StreamingBody reports early EOF separately from a protocol interruption.
    run(storage(client), uncertain, uncertain + (ResponseStreamingError, IncompleteReadError))


def storage(client):
    reader = client(5)
    if env["ARTIFACT_OP"] == "release-upload":
        writer = client(1)

        def put_object(**request):
            try:
                return writer.put_object(**request)
            except writer.exceptions.ClientError as exc:
                reply = exc.response
                if (exc.operation_name == "PutObject" and reply.get("Error", {}).get("Code") == "InternalError"
                        and reply.get("ResponseMetadata", {}).get("HTTPStatusCode") == 500):
                    raise ConnectionError("Uncertain PUT") from exc
                raise

        return SimpleNamespace(get_paginator=reader.get_paginator, get_object=reader.get_object,
                               put_object=put_object)
    protect_writes(reader)
    return reader


def run(s3, uncertain=(TimeoutError, ConnectionError), interrupted=(TimeoutError, ConnectionError)):
    prefix = scope.run_prefix(env)
    if env["ARTIFACT_OP"] in ("release-check", "release-upload", "release-download"):
        return release_handoff.run(s3, env, uncertain, interrupted)
    bucket = scope.BUCKET
    op = env["ARTIFACT_OP"]
    if op not in ("upload", "download", "check-new"):
        raise ValueError("Invalid artifact operation")
    if op == "check-new":
        # Only used inside the serialized, single-build release workflow.
        # Retry its failed publisher; never rebuild an already stored bundle.
        suffix = "/" + check_name(env["ARTIFACT_NAME"]) + ".zip"
        for key in scope.keys(s3, bucket, scope.PREFIX):
            if key.endswith(suffix):
                run = key.removeprefix(scope.PREFIX).split("/", 1)[0]
                raise RuntimeError(f"Bundle already exists, re-run the failed jobs of run {run}")
        return
    with tempfile.TemporaryDirectory(dir=env["RUNNER_TEMP"]) as folder:
        {"upload": upload, "download": download}[op](s3, bucket, prefix, Path(folder))


if __name__ == "__main__":
    main()
