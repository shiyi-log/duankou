from contextlib import contextmanager, suppress
import ctypes
import os
import sys
from pathlib import Path
import re
import secrets
import stat
from zipfile import ZIP_STORED, ZIP_DEFLATED

from scripts.package_release import VERSION_PATTERN
from scripts.sync_main import IDS, SOURCE


RELEASE = re.compile(rf"duankou-(v{VERSION_PATTERN})-[a-f0-9]{{40}}\.zip")
VERSION_FILE = Path(__file__).resolve().parents[1] / "VERSION"
BUCKET = "shiyi-work-repos-apse1"
REGION = "ap-southeast-1"
PREFIX = f"duankou/v1/{IDS[SOURCE]}/"
NUMBER = r"[1-9][0-9]*"
KEY = re.compile(re.escape(PREFIX) + rf"{NUMBER}/({NUMBER})/([^/]+)\.zip")


MAX_BYTES = 64 << 20
MAX_FILES = 4096


def remaining(limit, size):
    if type(size) is not int or not 0 <= size <= limit:
        raise ValueError("Artifact limit")
    return limit - size


def project_version():
    if not stat.S_ISREG(VERSION_FILE.lstat().st_mode):
        raise ValueError("Invalid VERSION")
    version = VERSION_FILE.read_text(encoding="ascii").strip()
    if not re.fullmatch(VERSION_PATTERN, version):
        raise ValueError("Invalid VERSION")
    return version


def local_path(name):
    path = Path(name).absolute()
    if ".." in path.parts:
        raise ValueError("Parent path")
    for item in (*reversed(path.parents), path):
        try:
            if stat.S_ISLNK(item.lstat().st_mode):
                raise ValueError("Symlink in artifact path")
        except FileNotFoundError:
            break
    return path


def directory_fd(stack, path, parent=None, *, create=False):
    owned = None
    try:
        for part in path.parts:
            if create:
                with suppress(FileExistsError):
                    os.mkdir(part, dir_fd=parent)
            parent = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            previous, owned = owned, parent
            if previous is not None:
                os.close(previous)
        if owned is not None:
            stack.callback(os.close, owned)
        return parent
    except BaseException:
        if owned is not None:
            os.close(owned)
        raise


def private_dir(handles, root, prefix=""):
    name = prefix + secrets.token_hex(16)
    os.mkdir(name, 0o700, dir_fd=root)
    fd = directory_fd(handles, Path(name), root)
    info = os.fstat(fd)
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Unsafe directory")
    return name, fd, info


def rename_exclusive(src_fd, src_name, dst_fd, dst_name):
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename, flags = libc.renameatx_np, 4  # RENAME_EXCL
    else:
        rename, flags = libc.renameat2, 1  # RENAME_NOREPLACE
    if rename(src_fd, os.fsencode(src_name), dst_fd, os.fsencode(dst_name), flags):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def same(root, name, info):
    try:
        return os.path.samestat(os.lstat(name, dir_fd=root), info)
    except FileNotFoundError:
        return False


@contextmanager
def isolate(root, name, vault):
    held = ".gc-" + secrets.token_hex(16)
    try:
        rename_exclusive(root, name, vault, held)
        yield held
    except BaseException:
        try:
            os.lstat(name, dir_fd=root)
        except FileNotFoundError:
            with suppress(FileNotFoundError):
                rename_exclusive(vault, held, root, name)
        raise


def remove_empty(root, name, info):
    with isolate(root, name, root) as held:
        if not same(root, held, info):
            raise ValueError("Directory replaced")
        os.rmdir(held, dir_fd=root)


def new_file(parent, name):
    fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
    return os.fdopen(fd, "w+b", buffering=0)


def member_name(entry):
    if (entry.filename != entry.orig_filename or entry.is_dir() or entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
            or entry.external_attr & 0x18
            or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG)):
        raise ValueError("Unexpected ZIP entry")
    return entry.filename


def check_name(name, error=ValueError):
    if not name or name in (".", "..") or re.search(r'[\\/:*?"<>|\x00-\x1f]', name):
        raise error("Invalid artifact name")
    return name


def run_prefix(env):
    if (env.get("ARTIFACT_BUCKET") != BUCKET or env.get("ARTIFACT_REGION") != REGION
            or env.get("GITHUB_REPOSITORY") != SOURCE or env.get("GITHUB_REPOSITORY_ID") != str(IDS[SOURCE])
            or env.get("GITHUB_REF") != "refs/heads/main"
            or env.get("GITHUB_EVENT_NAME") not in ("workflow_dispatch", "push")
            or not re.fullmatch("[a-f0-9]{40}", env.get("GITHUB_SHA", ""))
            or not all(re.fullmatch(NUMBER, env.get(k, "")) for k in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"))):
        raise ValueError("Invalid context")
    return PREFIX + env["GITHUB_RUN_ID"] + "/"


def original_attempt(key, prefix, current):
    match = key.startswith(prefix) and KEY.fullmatch(key)
    if not match or int(match[1]) > int(current):
        raise ValueError("Invalid object key")
    check_name(match[2])
    return match[1]


def keys(store, bucket, prefix):
    if bucket != BUCKET or not re.fullmatch(re.escape(PREFIX) + f"(?:{NUMBER}/)?", prefix):
        raise ValueError("Invalid scope")
    complete = False
    token, tokens, seen = None, set(), set()
    for page in store.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        items = page.get("Contents", [])
        if (complete or type(page.get("IsTruncated")) is not bool or not isinstance(items, list)
                or type(page.get("KeyCount")) is not int or page["KeyCount"] != len(items)
                or page.get("Name") != bucket or page.get("Prefix") != prefix
                or page.get("CommonPrefixes") or page.get("Delimiter") or "StartAfter" in page
                or page.get("ContinuationToken") != token
                or ("NextContinuationToken" in page) != page["IsTruncated"]):
            raise RuntimeError("对象列表不完整")
        complete = not page["IsTruncated"]
        if not complete:
            token = page.get("NextContinuationToken")
            if not isinstance(token, str) or not token or token in tokens:
                raise RuntimeError("对象分页未前进")
            tokens.add(token)
        for item in items:
            key = item.get("Key")
            match = isinstance(key, str) and key.startswith(prefix) and KEY.fullmatch(key)
            if not match or key in seen:
                raise RuntimeError("对象超出仓库范围或重复")
            check_name(match[2], RuntimeError)
            seen.add(key)
            yield key
    if not complete:
        raise RuntimeError("对象列表不完整")
