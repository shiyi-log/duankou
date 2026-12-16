#!/usr/bin/env python3
"""从固定 Git 提交构建 Fuwu 发行制品。"""

import argparse
from datetime import datetime, timezone
import gzip
import hashlib
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import tarfile


PROJECT = "duankou"
REPOSITORY = "shiyi-log/duankou"
VERSION_PATTERN = r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
RUNTIME_FILES = (
    "LICENSE",
    "README.md",
    "VERSION",
    "container_discovery.py",
    "directory_discovery.py",
    "directory_inventory.py",
    "directory_usage.py",
    "directory_watch.py",
    "fuwu_catalog.py",
    "fuwu_launch_agent.py",
    "fuwu_update.py",
    "local_port_manager.py",
    "portctl.py",
    "project_discovery.py",
    "resource_discovery.py",
    "resource_monitor.py",
    "resource_store.py",
    "server.py",
    "usage_monitor.py",
    "web/app.css",
    "web/app.js",
    "web/favicon.svg",
    "web/index.html",
    "web/ports.js",
    "web/resources.css",
    "web/resources.html",
    "web/resources.js",
    "web/scan-poller.js",
)


def git(repository, *args):
    result = subprocess.run(["git", "-C", str(repository), *args], capture_output=True)
    if result.returncode:
        raise ValueError("无法读取指定 Git 提交")
    return result.stdout


def source_files(repository, revision):
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("revision 必须是完整的小写 Git SHA")
    resolved = git(repository, "rev-parse", "--verify", revision + "^{commit}").decode().strip()
    if resolved != revision:
        raise ValueError("revision 必须指向提交")

    files = {}
    tree = git(repository, "ls-tree", "-r", "-z", revision, "--", *RUNTIME_FILES)
    for entry in tree.split(b"\0")[:-1]:
        metadata, raw_name = entry.split(b"\t", 1)
        mode, kind, object_id = metadata.decode().split()
        name = raw_name.decode("utf-8")
        if name not in RUNTIME_FILES or kind != "blob" or mode not in {"100644", "100755"}:
            raise ValueError(f"发行文件必须是普通文件：{name}")
        files[name] = git(repository, "cat-file", "blob", object_id)
    missing = set(RUNTIME_FILES) - files.keys()
    if missing:
        raise ValueError("提交缺少发行文件：" + ", ".join(sorted(missing)))
    return files


def archive_bytes(files):
    result = io.BytesIO()
    # 固定归档顺序和元数据，使同一提交重复打包时得到相同的摘要。
    with gzip.GzipFile(filename="", mode="wb", fileobj=result, mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w", format=tarfile.USTAR_FORMAT) as archive:
            for name, body in sorted(files.items()):
                member = tarfile.TarInfo(name)
                member.size = len(body)
                member.mode = 0o644
                archive.addfile(member, io.BytesIO(body))
    return result.getvalue()


def build_release(repository, revision, output, tag=None):
    files = source_files(repository, revision)
    version = files["VERSION"].decode("ascii").strip()
    if not re.fullmatch(VERSION_PATTERN, version):
        raise ValueError("VERSION 必须是三段数字版本")
    if tag is not None and tag != f"v{version}":
        raise ValueError("发行标签与 VERSION 不一致")
    timestamp = int(git(repository, "show", "-s", "--format=%ct", revision))
    published_at = datetime.fromtimestamp(timestamp, timezone.utc).isoformat().replace("+00:00", "Z")

    name = f"{PROJECT}-python-{version}.tar.gz"
    asset = archive_bytes(files)
    digest = hashlib.sha256(asset).hexdigest()
    checksums = f"{digest}  {name}\n".encode("ascii")
    manifest = {
        "schemaVersion": 1,
        "project": PROJECT,
        "repository": REPOSITORY,
        "version": version,
        "tag": f"v{version}",
        "revision": revision,
        "releaseId": f"{PROJECT}-v{version}",
        "publishedAt": published_at,
        "draft": False,
        "prerelease": False,
        "channel": "stable",
        "verificationSource": "heyue-release-storage",
        "assets": {"python": {"name": name, "path": name, "size": len(asset), "sha256": digest}},
        "checksums": {
            "name": "SHA256SUMS",
            "sha256": hashlib.sha256(checksums).hexdigest(),
            "entries": {name: digest},
        },
    }
    # 每次构建使用全新的目录，已有发行制品不会被覆盖。
    output.mkdir(parents=True)
    try:
        (output / name).write_bytes(asset)
        (output / "SHA256SUMS").write_bytes(checksums)
        encoded = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
        (output / "manifest.json").write_text(encoded, encoding="utf-8")
    except OSError:
        shutil.rmtree(output)
        raise
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--repo", default=Path(__file__).resolve().parents[1], type=Path)
    parser.add_argument("--tag")
    args = parser.parse_args(argv)
    try:
        manifest = build_release(args.repo, args.revision, args.output, args.tag)
    except (ValueError, OSError) as error:
        parser.exit(1, f"无法构建发行包：{error}\n")
    print(manifest["assets"]["python"]["name"])


if __name__ == "__main__":
    main()
