"""只读估算已登记目录分配的空间。APFS 克隆的共享块无法按文件编号去重。"""

from collections import defaultdict
import os
from pathlib import Path
import stat
import time


_OPEN_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_ROOT_ERROR = "目录不可访问或文件身份已变化"
_PARTIAL_ERROR = "部分条目无法读取或在扫描时发生变化"
LIMIT_ERROR = "已达到扫描上限，未完成统计"
DEFERRED_ERROR = "本轮已达扫描上限，尚未开始统计"
SKIPPED_ERROR = "本轮优先统计其他目录"


def _result(status, size=None, error=None):
    return {"status": status, "bytes": size, "error": error}


def _identity(info):
    return info.st_dev, info.st_ino


def _verified(path, expected):
    try:
        if not path.is_absolute() or path == Path("/") or path == Path.home().resolve():
            return False
        info = path.lstat()
        return stat.S_ISDIR(info.st_mode) and _identity(info) == expected and path.resolve(strict=True) == path
    except (OSError, RuntimeError, ValueError):
        return False


class _StopScan(Exception):
    pass


class _Scan:
    def __init__(self, cancelled, max_seconds, max_entries, max_links):
        self.cancelled = cancelled
        self.deadline = time.monotonic() + max_seconds
        self.remaining = max_entries
        self.max_links = max_links
        self.roots = defaultdict(set)
        self.started = set()
        self.finished = set()
        self.errors = {}
        self.links = {}
        self.groups = defaultdict(int)

    def check(self):
        if self.cancelled():
            raise _StopScan("cancelled", "已取消空间统计")
        if time.monotonic() >= self.deadline:
            raise _StopScan("partial", LIMIT_ERROR)

    def scan_order(self, paths, roots):
        # 每组沿用组内最靠前的优先级，组内先扫描父目录。按文件身份兼容不同的路径拼写。
        groups = defaultdict(list)
        for item, path in paths.items():
            self.check()
            key = roots[item][1]
            for parent in path.parents:
                try:
                    identity = _identity(parent.stat())
                except OSError:
                    break
                if identity[0] != key[0]:
                    break
                if identity in self.roots:
                    key = identity
            groups[key].append(item)
        for group in groups.values():
            yield from sorted(group, key=lambda item: len(paths[item].parts))

    def account(self, info, owners):
        # POSIX st_blocks 的单位是 512 字节，稀疏文件只计实际分配的块。
        size = info.st_blocks * 512
        if info.st_nlink > 1 and not stat.S_ISDIR(info.st_mode):
            key = _identity(info)
            previous = self.links.get(key)
            if previous:
                old_owners, old_size = previous
                if owners <= old_owners:
                    return
                self.groups[old_owners] -= old_size
                owners = old_owners | owners
            elif len(self.links) >= self.max_links:
                raise _StopScan("partial", LIMIT_ERROR)
            self.links[key] = owners, size
        self.groups[owners] += size

    def walk(self, name, key, parent_fd=None, ancestors=frozenset(), depth=0):
        roots = self.roots.get(key, ())
        owners = ancestors.union(roots) if roots else ancestors
        try:
            # 子目录相对父描述符打开，防止枚举和递归之间被替换成链接。
            fd = os.open(name, _OPEN_DIRECTORY, dir_fd=parent_fd)
            try:
                info = os.fstat(fd)
                if _identity(info) != key:
                    raise OSError(_ROOT_ERROR)
                self.started.update(roots)
                self.account(info, owners)
                with os.scandir(fd) as entries:
                    for entry in entries:
                        self.check()
                        if self.remaining <= 0:
                            raise _StopScan("partial", LIMIT_ERROR)
                        self.remaining -= 1
                        if self.remaining % 1024 == 0:
                            time.sleep(0.002)
                        try:
                            child = entry.stat(follow_symlinks=False)
                        except OSError:
                            self.mark_partial(owners, _PARTIAL_ERROR)
                            continue
                        if child.st_dev != key[0]:
                            continue
                        if not stat.S_ISDIR(child.st_mode):
                            self.account(child, owners)
                        elif depth >= 64:
                            self.mark_partial(owners, LIMIT_ERROR)
                        else:
                            self.walk(entry.name, _identity(child), fd, owners, depth + 1)
            finally:
                os.close(fd)
        except OSError:
            self.mark_partial(ancestors, _PARTIAL_ERROR)
            for item in roots:
                self.errors[item] = _result("unavailable", error=_ROOT_ERROR)
        self.finished.update(roots)

    def mark_partial(self, owners, message):
        for item in owners:
            self.errors[item] = _result("partial", error=message)


def measure_directories(
    roots, *, cancelled=lambda: False, focus=None, pending=None, max_seconds=300, max_entries=5_000_000,
    max_links=500_000,
):
    """每个目录单独计量，合计只包含完整结果，跨目录的硬链接和父子目录只计一次。"""
    scan = _Scan(cancelled, max_seconds, max_entries, max_links)
    paths = {}
    interrupted = None
    try:
        pending = set(pending or ())
        if pending - roots.keys() or (focus is not None and focus not in roots):
            raise ValueError("优先统计的目录不在本轮登记快照中")
        for item, (value, key) in roots.items():
            scan.check()
            path = Path(value)
            if not _verified(path, key):
                scan.errors[item] = _result("unavailable", error=_ROOT_ERROR)
                continue
            if focus is not None and item != focus and item in pending:
                scan.errors[item] = dict(_result("partial", error=DEFERRED_ERROR), deferred=True)
                continue
            if focus is not None and item != focus:
                scan.errors[item] = dict(_result("partial", error=SKIPPED_ERROR), skipped=True)
                continue
            paths[item] = path
            scan.roots[key].add(item)
        for item in scan.scan_order(paths, roots):
            if item not in scan.finished:
                scan.check()
                if scan.remaining <= 0:
                    raise _StopScan("partial", LIMIT_ERROR)
                scan.walk(paths[item], roots[item][1])
    except _StopScan as stop:
        status, error = stop.args
        interrupted = _result(status, error=error)
        for item in roots.keys() - scan.finished:
            if status == "partial" and item not in scan.started:
                scan.errors.setdefault(item, dict(_result("partial", error=DEFERRED_ERROR), deferred=True))
            elif status == "partial" and item in scan.started:
                result = scan.errors.setdefault(item, _result("partial", error=LIMIT_ERROR))
                result.update(error=LIMIT_ERROR, retry_after_limit=True)
            else:
                scan.errors.setdefault(item, interrupted)

    for item, result in scan.errors.items():
        if result.get("error") == LIMIT_ERROR and item in scan.started:
            result["retry_after_limit"] = True

    for item in scan.finished:
        if not _verified(paths[item], roots[item][1]):
            scan.errors[item] = _result("unavailable", error=_ROOT_ERROR)

    # 文件按所属根目录集合分组，最后排除失败目录，避免丢失与成功目录共享的部分。
    sizes = dict.fromkeys(scan.finished - scan.errors.keys(), 0)
    total = 0
    for owners, size in scan.groups.items():
        valid = owners.intersection(sizes)
        if valid:
            total += size
            for item in valid:
                sizes[item] += size
    results = {item: _result("ok", size) for item, size in sizes.items()}
    results.update(scan.errors)
    if interrupted and interrupted["status"] == "cancelled":
        summary = interrupted
    elif scan.errors:
        if sizes:
            summary = _result("partial", total, "只合计已完整统计的目录")
        else:
            summary = interrupted or _result("unavailable", error="没有可完整统计的目录")
    else:
        summary = _result("ok", total)
    return results, summary
