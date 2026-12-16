"""从配置的本机开发目录中只读发现项目，保留可供确认的依据。"""

import os
import stat
import time
from collections import deque
from pathlib import Path


TEMP_ROOT = Path("/private/tmp")
MAX_ENTRIES = 20000
MAX_DIRECTORIES = 3000
SCAN_SECONDS = 2.0
SKIP_NAMES = {
    "node_modules", "venv", "vendor", "__pycache__", "build", "dist", "target",
    "coverage", "pods", "deriveddata", "site-packages",
}
MANIFESTS = (
    "package.json", "pyproject.toml", "go.mod", "Cargo.toml", "pom.xml",
    "composer.json", "compose.yaml", "compose.yml", "docker-compose.yaml",
    "docker-compose.yml", "requirements.txt", "setup.py",
)


def default_roots():
    home = Path.home()
    return [
        str(home / "Documents"), str(home / "Documents/ChatGPT"),
        str(home / ".codex/worktrees"), str(home / ".codex/private"), str(TEMP_ROOT),
    ]


def _mode(path):
    try:
        return path.lstat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return 0


def _pointer(path):
    # 仅允许 Git 的小型纯文本指针，跳过符号链接、管道和其他特殊文件。
    if not stat.S_ISREG(_mode(path)):
        return ""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
            return ""
        data = os.read(fd, 4097)
    finally:
        os.close(fd)
    if len(data) > 4096 or b"\0" in data:
        return ""
    try:
        lines = data.decode().splitlines()
        return lines[0] if len(lines) == 1 else ""
    except UnicodeDecodeError:
        return ""


def worktree_main(git_file):
    # 工作树双向指针必须吻合，不能凭目录名或单向 .git 文件推断项目归属。
    line = _pointer(git_file)
    if not line.startswith("gitdir: "):
        return None
    admin = Path(os.path.normpath(git_file.parent / line[8:]))
    common = admin.parent.parent
    if admin.parent.name != "worktrees" or common.name != ".git":
        return None
    if not all(stat.S_ISDIR(_mode(p)) for p in (common, admin.parent, admin)):
        return None
    if admin.resolve() != admin or not stat.S_ISREG(_mode(common / "HEAD")):
        return None
    backlink = _pointer(admin / "gitdir")
    shared = _pointer(admin / "commondir")
    if not backlink or not shared or Path(os.path.normpath(admin / shared)) != common:
        return None
    reverse = Path(os.path.normpath(admin / backlink))
    if reverse.name == ".git" and stat.S_ISREG(_mode(reverse)) and reverse.samefile(git_file):
        return str(common.parent)
    return None


def _inspect(path, info, processes, containers, known, *, is_root):
    markers = []
    main_path = None
    category = "other"
    git_file = path / ".git"
    mode = _mode(git_file)
    if stat.S_ISDIR(mode) and stat.S_ISREG(_mode(git_file / "HEAD")):
        markers.append(".git")
        category = "main"
    elif stat.S_ISREG(mode):
        main_path = worktree_main(git_file)
        if main_path:
            category = "worktree"
            markers.append("Git 工作树")
        else:
            markers.append(".git 文件（主仓库未确认）")
    for name in MANIFESTS:
        if stat.S_ISREG(_mode(path / name)):
            markers.append(name)
    # 打开开发目录的终端并不能证明整个扫描根本身是一个项目。
    identity = (info.st_dev, info.st_ino)
    project = bool(markers)
    if is_root and not project and identity not in known:
        return None, False
    if path in processes:
        markers.append("进程工作目录")
    if path in containers:
        markers.append("容器工作目录或挂载")
    if not markers:
        if identity not in known:
            return None, False
        markers.append("登记目录文件身份")
    if category != "worktree":
        if TEMP_ROOT in path.parents:
            category = "temporary"
        elif Path.home() / ".codex/private" in path.parents:
            category = "test"
    return {
        "path": str(path), "name": path.name[:240], "category": category, "markers": markers,
        "main_path": main_path, "device": info.st_dev, "inode": info.st_ino,
    }, project


def discover_directories(roots, *, process_paths=(), container_paths=(), known_identities=()):
    """仅扫描根及其下两级。共享临时区只检查当前用户的一级子目录。"""
    source = {"provider": "directories", "label": "项目目录", "status": "ok"}
    if not roots:
        return [], source
    deadline = time.monotonic() + SCAN_SECONDS
    defaults = set(default_roots())
    home = Path.home().resolve()
    processes = {Path(p) for p in process_paths if p}
    containers = {Path(p) for p in container_paths if p}
    known = set(known_identities)
    queue = deque()
    seen = set()
    found = []
    entries = 0
    issues = set()
    unavailable = "部分目录不可访问，请检查扫描路径与权限"
    limit = "已达到目录扫描上限，请缩小扫描范围"
    for root in roots:
        if time.monotonic() >= deadline:
            issues.add(limit)
            break
        try:
            path = Path(root)
            if not path.is_absolute() or path.is_symlink():
                issues.add(unavailable)
                continue
            path = path.resolve(strict=True)
            if path == home or path in home.parents or not path.is_dir():
                issues.add(unavailable)
                continue
            queue.append((path, 0))
        except FileNotFoundError:
            if str(root) not in defaults:
                issues.add(unavailable)
        except (OSError, RuntimeError, ValueError):
            issues.add(unavailable)
    while queue:
        if time.monotonic() >= deadline or len(seen) >= MAX_DIRECTORIES:
            issues.add(limit)
            break
        path, depth = queue.popleft()
        try:
            info = path.lstat()
            key = info.st_dev, info.st_ino
            if not stat.S_ISDIR(info.st_mode) or key in seen:
                continue
            if depth and path.parent == TEMP_ROOT and info.st_uid != os.getuid():
                continue
            seen.add(key)
            if path != TEMP_ROOT:
                item, project = _inspect(
                    path, info, processes, containers, known, is_root=not depth or str(path) in defaults,
                )
                if item:
                    found.append(item)
                # 工作进程有时停在分组目录，仅在发现项目标记时跳过下级子包。
                if depth and project:
                    continue
            if entries > MAX_ENTRIES or depth >= 2 or (depth and path.parent == TEMP_ROOT):
                continue
            with os.scandir(path) as children:
                for child in children:
                    entries += 1
                    if entries > MAX_ENTRIES or time.monotonic() >= deadline:
                        issues.add(limit)
                        break
                    if child.name.startswith(".") or child.name.casefold() in SKIP_NAMES:
                        continue
                    try:
                        if child.is_dir(follow_symlinks=False):
                            child.name.encode("utf-8")
                            queue.append((Path(child.path), depth + 1))
                    except (OSError, UnicodeError):
                        issues.add(unavailable)
        except FileNotFoundError:
            # 扫描途中已删除的临时目录无需重试。
            continue
        except (OSError, RuntimeError, ValueError):
            issues.add(unavailable)
    if issues:
        source.update(status="unknown", error="；".join(sorted(issues)))
    return sorted(found, key=lambda item: item["path"]), source
