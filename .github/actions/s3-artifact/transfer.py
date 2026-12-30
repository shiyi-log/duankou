"""Run-scoped private artifact transport. Credentials exist only in this step."""
from contextlib import ExitStack
import errno
import fnmatch
import glob
import hashlib
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import sys
import tempfile
from time import sleep
from types import SimpleNamespace
import zipfile

# Restore checkout under python -I.
PROJECT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT))
try:
    from scripts import artifact_scope as scope, release_handoff
finally:
    sys.path.pop(0)

env = os.environ
TRANSPORT_ERRORS = (TimeoutError, ConnectionError)


def hash_stream(source):
    source.seek(0)
    checksum = hashlib.sha256()
    for chunk in iter(lambda: source.read(1024 * 1024), b""):
        checksum.update(chunk)
    source.seek(0)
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
        path = Path(line.strip()).absolute()
        if not path.is_relative_to(PROJECT):
            raise ValueError("Outside checkout")
        scope.local_path(path)
        if glob.has_magic(str(path.parent)):
            raise ValueError("Only filename globs are supported")
        wildcard = glob.has_magic(path.name)
        base = path if not wildcard and path.is_dir() else path.parent
        roots.append(base)
        try:
            (base if wildcard else path).lstat()
        except FileNotFoundError:
            continue
        # glob and rglob suppress directory errors.
        entries = [f for f in base.iterdir() if fnmatch.fnmatch(f.name, path.name)] if wildcard else [path]
        while entries:
            f = entries.pop()
            mode = f.lstat().st_mode
            if stat.S_ISLNK(mode):
                raise ValueError("Symlink input")
            if stat.S_ISDIR(mode):
                entries.extend(f.iterdir())
            elif not stat.S_ISREG(mode) or not f.resolve().is_relative_to(base.resolve()):
                raise ValueError("Unexpected file or location")
            elif not any(p.startswith(".") for p in f.relative_to(PROJECT).parts):
                selected.add(f)
    if selected:
        root = Path(os.path.commonpath(roots))
        for f in sorted(selected):
            if (f.suffix.lower() in (".key", ".pem", ".p12", ".pfx", ".jks", ".keystore", ".ppk",
                                     ".log", ".ini", ".conf", ".cfg", ".env")
                    or f.name.lower() in ("credentials", "config", "id_rsa", "id_ecdsa", "id_ed25519",
                                          "id_ecdsa_sk", "id_ed25519_sk", "id_dsa")):
                raise ValueError("Unexpected private artifact input")
            relative = f.relative_to(root).as_posix()
            member_parts(relative)
            yield f, relative


ARMOR_MARKER = b"-----BEGIN "


def add_input(archive, path, relative, expected):
    # Re-open every component without following links. Inspect the bytes actually archived.
    with ExitStack() as stack:
        parent = scope.directory_fd(stack, path.parent)
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(path.name, flags, dir_fd=parent)
        source = stack.enter_context(os.fdopen(fd, "rb"))
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise ValueError("Expected regular input with a single link")
        checksum = hashlib.sha256()
        tail = b""
        with archive.open(relative, "w", force_zip64=before.st_size >= zipfile.ZIP64_LIMIT) as target:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                window = tail + chunk
                if ARMOR_MARKER in window:
                    raise ValueError("Unexpected armored input")
                tail = window[-(len(ARMOR_MARKER) - 1):]
                checksum.update(chunk)
                target.write(chunk)
        if checksum.hexdigest() != expected:
            raise ValueError("Unapproved content")
        after = os.fstat(fd)
        if (not os.path.samestat(before, scope.local_path(path).lstat())
                or before.st_ctime_ns != after.st_ctime_ns or before.st_size != source.tell()):
            raise ValueError("Changed input during packaging")


def require_new_object(params, **kwargs):
    # ExtraArgs omits IfNoneMatch.
    params["IfNoneMatch"] = "*"


def protect_writes(client):
    for operation in ("PutObject", "CompleteMultipartUpload"):
        client.meta.events.register("before-parameter-build.s3." + operation, require_new_object)


def verify_destination(bucket, prefix):
    if bucket != scope.BUCKET or prefix != scope.run_prefix(env):
        raise ValueError("Unexpected artifact destination")


def provenance(attempt):
    return dict(repository=env["GITHUB_REPOSITORY_ID"], run=env["GITHUB_RUN_ID"],
                attempt=attempt, version=scope.project_version(), revision=env["GITHUB_SHA"])


def verify_upload(response, expected, size):
    body = response["Body"]
    try:
        if response.get("Metadata") != expected:
            raise ValueError("Upload metadata mismatch")
        length = response.get("ContentLength")
        if type(length) is not int or length != size or not length:
            raise ValueError("Upload length mismatch")
        checksum = hashlib.sha256()
        received = 0
        while True:
            chunk = body.read(1024 * 1024)
            if not isinstance(chunk, bytes) or received + len(chunk) > size:
                raise ValueError("Invalid upload body")
            if not chunk:
                break
            checksum.update(chunk)
            received += len(chunk)
        if received != size or checksum.hexdigest() != expected["sha256"]:
            raise ValueError("Upload checksum mismatch")
    finally:
        body.close()


def confirm_upload(s3, bucket, key, expected, size, lost, interrupted):
    # The write is never retried. Only the exact object can supply a receipt.
    for attempt in range(3):
        try:
            response = s3.get_object(Bucket=bucket, Key=key)
            verify_upload(response, expected, size)
            return
        except FileNotFoundError as missing:
            if lost is None:
                raise
            if attempt == 2:
                raise lost from missing
        except interrupted:
            if attempt == 2:
                raise
        sleep(2 ** attempt)


def upload(s3, bucket, prefix, tmp, uncertain=TRANSPORT_ERRORS, interrupted=TRANSPORT_ERRORS):
    verify_destination(bucket, prefix)
    # No archive pathname can be reopened or replaced between hash and send.
    with tempfile.TemporaryFile(dir=tmp) as archive:
        send_bundle(s3, bucket, prefix, archive, uncertain, interrupted)


def send_bundle(s3, bucket, prefix, archive, uncertain, interrupted):
    name = scope.check_name(env["ARTIFACT_NAME"])
    if scope.RELEASE.fullmatch(name + ".zip"):
        raise ValueError("Reserved release name")
    key = prefix + env["GITHUB_RUN_ATTEMPT"] + "/" + name + ".zip"
    days = int(env["ARTIFACT_DAYS"])
    if days not in (1, 3, 7, 14, 30, 90):
        raise ValueError("Unsupported retention period")
    level = int(env["ARTIFACT_LEVEL"])
    method = zipfile.ZIP_DEFLATED if level else zipfile.ZIP_STORED
    approved = {}
    for line in env.get("APPROVED_INPUTS", "").splitlines():
        sha, path = line.split("  ", 1)
        if path in approved or not re.fullmatch("[0-9a-f]{64}", sha):
            raise ValueError("Invalid approval")
        approved[path] = sha
    with zipfile.ZipFile(archive, "w", method, compresslevel=level) as z:
        for f, relative in files(env["ARTIFACT_PATH"]):
            expected = approved.pop(f.relative_to(PROJECT).as_posix(), None)
            if not expected:
                raise ValueError("Unapproved input")
            add_input(z, f, relative, expected)
        if approved:
            raise ValueError("Missing approved inputs")
        if not z.namelist():
            policy = env["ARTIFACT_MISSING"]
            if policy == "error":
                raise FileNotFoundError("No matching artifact files")
            if policy != "ignore":
                print("::warning::No matching artifact files")
            return
    size = archive.tell()
    sha = hash_stream(archive)
    # A previous upload of identical bytes at the same key must not count.
    metadata = dict(provenance(env["GITHUB_RUN_ATTEMPT"]), sha256=sha, upload=secrets.token_hex(16))
    lost = None
    try:
        s3.upload_fileobj(archive, bucket, key, ExtraArgs={
            "Metadata": metadata.copy(), "Tagging": f"retention={days}",
            "ServerSideEncryption": "AES256", "ChecksumAlgorithm": "SHA256",
        })
    except uncertain as error:
        lost = error
    confirm_upload(s3, bucket, key, metadata, size, lost, interrupted)
    with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        print(f"artifact-id={key}\nartifact-sha256={sha}", file=out)
    print("Upload verified")


def select(objects, prefix, attempt, name, pattern, exact):
    # Publisher retries reuse an earlier build.
    chosen = {}
    for key in objects:
        match = key.startswith(prefix) and scope.KEY.fullmatch(key)
        if not match or int(match[1]) > attempt:
            continue
        label = scope.check_name(match[2])
        if exact and key != exact or name and label != name:
            continue
        if pattern and not fnmatch.fnmatchcase(label, pattern):
            continue
        chosen[label] = max(chosen.get(label, (0, "")), (int(match[1]), key))
    if not chosen:
        raise FileNotFoundError("No matching objects in this workflow run")
    return {label: pair[1] for label, pair in sorted(chosen.items())}


def stage_archive(archive, root, private, source, staged, folders, cleanup):
    with zipfile.ZipFile(archive) as z:
        entries = z.infolist()
        if not entries:
            raise ValueError("Empty artifact archive")
        for entry in entries:
            if entry.is_dir() or (entry.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError("Unexpected archive entry type")
            parts = member_parts(entry.filename)
            target = scope.local_path(root.joinpath(*parts))
            if (target in staged or target in folders or any(target.is_relative_to(p) for p in private)
                    or any(parent in staged for parent in target.parents)):
                raise ValueError("Conflicting output paths")
            folders.update(target.parents)
            if target.exists():
                raise FileExistsError("Artifact output already exists")
            pending = str(len(staged))
            with z.open(entry) as src, scope.new_file(source, pending) as dst:
                identity = os.fstat(dst.fileno())
                cleanup.callback(discard_staging, source, pending, identity, source)
                checksum = hashlib.sha256()

                def write(chunk):
                    checksum.update(chunk)
                    if dst.write(chunk) != len(chunk):
                        raise OSError("Short staging write")

                shutil.copyfileobj(src, SimpleNamespace(write=write))
            staged[target] = pending, identity, entry.file_size, checksum.digest()


def private_dir(handles, root):
    # The runner and processes with its UID are trusted.
    name = secrets.token_hex(16)
    os.mkdir(name, 0o700, dir_fd=root)
    fd = scope.directory_fd(handles, Path(name), root)
    info = os.fstat(fd)
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Unexpected directory owner or mode")
    return name, fd, info


def remove_empty(root, name, info):
    if not os.path.samestat(os.lstat(name, dir_fd=root), info):
        raise ValueError("Quarantine changed")
    os.rmdir(name, dir_fd=root)


def verify(parent, name, item, handles, links=1):
    _, identity, size, expected = item
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    handles.callback(os.close, fd)
    before = os.fstat(fd)
    if not os.path.samestat(before, identity) or before.st_size != size or before.st_nlink != links:
        raise ValueError("Changed output file")
    checksum = hashlib.sha256()
    while chunk := os.read(fd, min(size + 1, 1024 * 1024)):
        checksum.update(chunk)
        size -= len(chunk)
    if size or checksum.digest() != expected or os.fstat(fd).st_ctime_ns != before.st_ctime_ns:
        raise ValueError("Changed output contents")
    return before


def undo_output(parent, name, identity, quarantine, directory=False, item=None):
    held = secrets.token_hex(16)
    try:
        if not os.path.samestat(os.stat(name, dir_fd=parent, follow_symlinks=False), identity):
            return
        if quarantine is None:
            raise RuntimeError("Rollback unavailable: output still present")
        scope.rename_exclusive(parent, name, quarantine, held)
    except FileNotFoundError:
        try:
            current = os.lstat(name, dir_fd=parent)
        except FileNotFoundError:
            return
        if os.path.samestat(current, identity):
            raise RuntimeError("Rollback failed: output still present")
        return
    removed = False
    try:
        info = os.lstat(held, dir_fd=quarantine)
        if os.path.samestat(info, identity):
            # An in-place edit keeps the inode. Restore it on any uncertainty.
            if item:
                with ExitStack() as handles:
                    verify(quarantine, held, item, handles, info.st_nlink)
            (os.rmdir if directory else os.unlink)(held, dir_fd=quarantine)
            removed = True
    except OSError as error:
        if not directory or error.errno not in (errno.ENOTEMPTY, errno.EEXIST):
            raise
    finally:
        if not removed:
            scope.rename_exclusive(quarantine, held, parent, name)


def discard_staging(*args):
    try:
        undo_output(*args)
    except OSError:
        undo_output(*args)  # Retry cleanup once but abort the batch.
        raise


def commit_download(dest, root, source, staged, cleanup, staging, private, quarantine, guard):
    folders = {}

    def rearm():
        # rmdir may have succeeded before raising. Reuse only a live binding.
        nonlocal quarantine
        name, info = private, os.fstat(quarantine)
        previous, quarantine = quarantine, None
        try:
            same = os.path.samestat(os.lstat(name, dir_fd=root), info)
        except FileNotFoundError:
            same = False
        if same:
            quarantine = previous
        else:
            name, quarantine, info = private_dir(guard, root)
        guard.callback(remove_empty, root, name, info)

    def open_parent(path, create=False):
        # Keep identities, not a descriptor per directory. Recheck every hop.
        fd = os.dup(root)
        folder = Path()
        try:
            for part in path.parent.parts:
                folder /= part
                if create and folder not in folders:
                    try:
                        os.lstat(part, dir_fd=fd)
                    except FileNotFoundError:
                        # Capture ownership before exposing a new directory.
                        tmp = secrets.token_hex(16)
                        os.mkdir(tmp, dir_fd=source)
                        info = os.lstat(tmp, dir_fd=source)
                        rollback.callback(undo, folder, info, True)
                        try:
                            scope.rename_exclusive(source, tmp, fd, part)
                        except BaseException:
                            undo_output(source, tmp, info, quarantine, True)
                            raise
                        folders[folder] = info
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = child
                info = os.fstat(fd)
                if not os.path.samestat(folders.setdefault(folder, info), info):
                    raise ValueError("Changed output directory")
            return fd
        except BaseException:
            os.close(fd)
            raise

    def undo(path, identity, directory=False):
        try:
            fd = open_parent(path)
        except ValueError:
            return  # A replacement no longer belongs to this batch.
        except OSError as error:
            if error.errno in (errno.ENOENT, errno.ELOOP, errno.ENOTDIR):
                return
            raise
        try:
            undo_output(fd, path.name, identity, quarantine, directory, staged.get(dest / path))
        finally:
            os.close(fd)

    with ExitStack() as rollback:
        for target, item in staged.items():
            pending, identity, _, _ = item
            relative = target.relative_to(dest)
            with ExitStack() as handles:
                fd = open_parent(relative, create=True)
                handles.callback(os.close, fd)
                # Pin the expected inode through link and immediate rollback.
                verify(source, pending, item, handles)

                def undo_link():
                    # Even if link raised, it may have linked a swapped entry.
                    # Require both names to identify that entry before rollback.
                    linked = identity
                    try:
                        current = os.lstat(pending, dir_fd=source)
                        if os.path.samestat(current, os.lstat(target.name, dir_fd=fd)):
                            linked = current
                    except OSError:
                        pass
                    undo_output(fd, target.name, linked, quarantine,
                                item=item if os.path.samestat(linked, identity) else None)

                try:
                    os.link(pending, target.name, src_dir_fd=source, dst_dir_fd=fd, follow_symlinks=False)
                except FileExistsError:
                    raise
                except BaseException:
                    undo_link()
                    raise
                try:
                    if not os.path.samestat(os.lstat(pending, dir_fd=source), identity):
                        raise ValueError("Staging changed during link")
                    verify(fd, target.name, item, handles, links=2)
                    if not os.path.samestat(scope.local_path(target).lstat(), identity):
                        raise ValueError("Redirected output path")
                except BaseException:
                    undo_link()
                    raise
                rollback.callback(undo, relative, identity)
        # Unlinking staged names changes ctime. Verify the final files after
        # cleanup, while rollback is still armed and root is still open.
        for pending, identity, _, _ in staged.values():
            if not os.path.samestat(os.lstat(pending, dir_fd=source), identity):
                raise ValueError("Changed staged file")
        cleanup.close()
        try:
            os.lstat(staging.name, dir_fd=root)
        except FileNotFoundError:
            pass
        else:
            raise ValueError("Staging directory not removed")
        rollback.callback(rearm)
        guard.close()
        verified = {}
        for target, item in staged.items():
            with ExitStack() as handles:
                parent = open_parent(target.relative_to(dest))
                handles.callback(os.close, parent)
                verified[target] = verify(parent, target.name, item, handles)
        for target, before in verified.items():
            current = scope.local_path(target).lstat()
            if not os.path.samestat(before, current) or current.st_ctime_ns != before.st_ctime_ns:
                raise ValueError("Changed output path")
        rollback.pop_all()


def download(s3, bucket, prefix, tmp):
    verify_destination(bucket, prefix)
    name, exact = env["ARTIFACT_NAME"], env["ARTIFACT_ID"]
    pattern = env["ARTIFACT_PATTERN"]
    if not name and not pattern and not exact:
        raise ValueError("An artifact name, key or explicit pattern is required")
    if exact:
        scope.original_attempt(exact, prefix, env["GITHUB_RUN_ATTEMPT"])
    dest = scope.local_path(env["ARTIFACT_PATH"])
    if dest.exists() and not dest.is_dir():
        raise NotADirectoryError(dest)
    objects = select(scope.keys(s3, bucket, prefix), prefix, int(env["GITHUB_RUN_ATTEMPT"]), name, pattern, exact)
    pinned = env.get("EXPECTED_SHA256", "")
    if pinned and (len(objects) != 1 or not re.fullmatch(r"[0-9a-f]{64}", pinned)):
        raise ValueError("Expected one artifact and a full checksum")
    flat = bool(name or exact or env["ARTIFACT_MERGE"].lower() == "true")
    staged, folders = {}, set()
    with ExitStack() as handles, ExitStack() as guard, ExitStack() as cleanup:
        staging = None
        for label, key in objects.items():
            info = s3.head_object(Bucket=bucket, Key=key).get("Metadata") or {}
            if not re.fullmatch(r"[a-f0-9]{64}", info.get("sha256", "")):
                raise ValueError("Missing or invalid SHA-256 metadata")
            attempt = scope.original_attempt(key, prefix, env["GITHUB_RUN_ATTEMPT"])
            expected = dict(provenance(attempt), sha256=info["sha256"], upload=info.get("upload"))
            if info != expected or not re.fullmatch("[0-9a-f]{32}", info.get("upload") or ""):
                raise ValueError("Artifact provenance mismatch")
            if pinned and info["sha256"] != pinned:
                raise ValueError("Unexpected artifact checksum")
            with tempfile.TemporaryFile(dir=tmp) as archive:
                s3.download_fileobj(bucket, key, archive)
                if hash_stream(archive) != info.get("sha256"):
                    raise ValueError("Artifact checksum mismatch")
                if staging is None:
                    root = scope.directory_fd(handles, dest, create=True)
                    # Reserve rollback space before exposing any output.
                    private, quarantine, owner = private_dir(handles, root)
                    guard.callback(remove_empty, root, private, owner)
                    tmp_name, source, info = private_dir(handles, root)
                    staging = dest / tmp_name
                    cleanup.callback(discard_staging, root, tmp_name, info, quarantine, True)
                stage_archive(archive, dest if flat else dest / label, (staging, dest / private),
                              source, staged, folders, cleanup)
        commit_download(dest, root, source, staged, cleanup, staging, private, quarantine, guard)
    print(f"Downloaded and verified: {len(objects)}")


def reject_redirect(response, **kwargs):
    # Redirects bypass total_max_attempts.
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
    if env["ARTIFACT_OP"] == "release-prepare":
        return run(None)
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
    wrapped = ()
    if env["ARTIFACT_OP"] == "upload":
        from boto3.exceptions import S3UploadFailedError
        wrapped = S3UploadFailedError
    from botocore.exceptions import ConnectTimeoutError, EndpointConnectionError
    uncertain += (ConnectTimeoutError, EndpointConnectionError)
    # A truncated PUT response can follow a committed write. Bound recovery to
    # these SDK errors independently of any read-only exceptions.
    stream = ResponseStreamingError, IncompleteReadError
    run(storage(client, wrapped), uncertain + stream, uncertain + stream)


def service_code(error):
    r = error.response
    return r.get("ResponseMetadata", {}).get("HTTPStatusCode"), r.get("Error", {}).get("Code")


def transient(error):
    return service_code(error) in {
        (400, "RequestTimeout"), (408, "RequestTimeout"), (500, "InternalError"), (502, "BadGateway"),
        (503, "SlowDown"), (503, "ServiceUnavailable"), (504, "GatewayTimeout")
    }


def storage(client, wrapped=()):
    if env["ARTIFACT_OP"] == "upload":
        # No SDK retries for writes. confirm_upload bounds all GET attempts.
        store = client(1)
        protect_writes(store)

        def get_object(**request):
            try:
                return store.get_object(**request)
            except store.exceptions.NoSuchKey as missing:
                raise FileNotFoundError(request["Key"]) from missing
            except store.exceptions.ClientError as error:
                if error.operation_name == "GetObject" and transient(error):
                    raise ConnectionError("Retry read") from error
                raise

        errors = (store.exceptions.ClientError,) + ((wrapped,) if wrapped else ())

        def upload_fileobj(*args, **kwargs):
            try:
                return store.upload_fileobj(*args, **kwargs)
            except errors as failure:
                error = (failure.__cause__ or failure.__context__) if isinstance(failure, wrapped) else failure
                if (isinstance(error, store.exceptions.ClientError)
                        and error.operation_name in ("PutObject", "CompleteMultipartUpload")
                        and transient(error)):
                    raise ConnectionError("Uncertain upload") from failure
                raise

        return SimpleNamespace(upload_fileobj=upload_fileobj, get_object=get_object)
    reader = client(5)
    if env["ARTIFACT_OP"] in ("release-upload", "release-stage", "release-recover", "release-download"):
        from contextlib import contextmanager

        @contextmanager
        def service(store, operation):
            try:
                yield
            except store.exceptions.ClientError as exc:
                if exc.operation_name == operation:
                    if transient(exc):
                        raise ConnectionError(operation) from exc
                    if operation == "GetObject" and service_code(exc) == (404, "NoSuchKey"):
                        raise FileNotFoundError(operation) from exc
                raise

        def put_object(**request):
            with service(writer, "PutObject"):
                return writer.put_object(**request)

        def get_object(**request):
            with service(reader, "GetObject"):
                return reader.get_object(**request)

        def paginator(name):
            def paginate(**request):
                with service(reader, "ListObjectsV2"):
                    yield from reader.get_paginator(name).paginate(**request)
            return SimpleNamespace(paginate=paginate)

        if env["ARTIFACT_OP"] in ("release-recover", "release-download"):
            return SimpleNamespace(get_paginator=paginator, get_object=get_object)
        writer = client(1)
        return SimpleNamespace(get_paginator=paginator, get_object=get_object, put_object=put_object)
    protect_writes(reader)
    return reader


def run(s3, uncertain=TRANSPORT_ERRORS, interrupted=TRANSPORT_ERRORS):
    prefix = scope.run_prefix(env)
    if env["ARTIFACT_OP"] in ("release-check", "release-prepare", "release-stage", "release-recover",
                              "release-upload", "release-download"):
        return release_handoff.run(s3, env, uncertain, interrupted)
    bucket = scope.BUCKET
    op = env["ARTIFACT_OP"]
    if op not in ("upload", "download", "check-new"):
        raise ValueError("Invalid artifact operation")
    if op == "check-new":
        suffix = "/" + scope.check_name(env["ARTIFACT_NAME"]) + ".zip"
        for key in scope.keys(s3, bucket, scope.PREFIX):
            if key.endswith(suffix):
                run = key.removeprefix(scope.PREFIX).split("/", 1)[0]
                raise RuntimeError(f"Bundle already exists, re-run the failed jobs of run {run}")
        return
    with tempfile.TemporaryDirectory(dir=env["RUNNER_TEMP"]) as folder:
        if op == "upload":
            return upload(s3, bucket, prefix, Path(folder), uncertain, interrupted)
        download(s3, bucket, prefix, Path(folder))


if __name__ == "__main__":
    main()
