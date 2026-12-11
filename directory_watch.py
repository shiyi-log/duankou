"""使用 macOS FSEvents 监听已登记目录，只上报目录编号和活动时间。"""

import ctypes
import fcntl
import functools
import os
import stat
import sys
import threading
import time


_EVENT_CALLBACK = ctypes.CFUNCTYPE(
    None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p,
    ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_uint64),
)
_SINCE_NOW = (1 << 64) - 1
_STREAM_FLAGS = 0x02 | 0x04 | 0x08 | 0x10  # 不延迟、监听根变化、排除自身、逐文件事件。
_LOSS_FLAGS = 0x01 | 0x02 | 0x04 | 0x08  # 需重新扫描、用户端丢失、内核丢失、事件编号回绕。
_ROOT_CHANGE = 0x20
_UNMOUNT = 0x80
_ACTIVITY_FLAGS = ((0x100, "created"), (0x800, "renamed"), (0x1000, "modified"))
_POLL_INTERVAL = 0.25
_PATH_CHECK_INTERVAL = 2
_POLL_GAP_LIMIT = 5


class DirectoryWatchError(RuntimeError):
    """系统无法创建或继续运行目录监听。"""


def _bind(library, name, arguments, result=None):
    function = getattr(library, name)
    function.argtypes = arguments
    function.restype = result
    return function


@functools.lru_cache(maxsize=1)
def _frameworks():
    if sys.platform != "darwin":
        raise DirectoryWatchError("目录监听需要 macOS FSEvents")
    cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    fs = ctypes.CDLL("/System/Library/Frameworks/CoreServices.framework/CoreServices")
    pointer = ctypes.c_void_p
    _bind(cf, "CFStringCreateWithFileSystemRepresentation", [pointer, ctypes.c_char_p], pointer)
    _bind(cf, "CFArrayCreate", [pointer, ctypes.POINTER(pointer), ctypes.c_long, pointer], pointer)
    _bind(cf, "CFRelease", [pointer])
    _bind(cf, "CFRunLoopGetCurrent", [], pointer)
    _bind(cf, "CFRunLoopRunInMode", [pointer, ctypes.c_double, ctypes.c_ubyte], ctypes.c_int)
    _bind(
        fs, "FSEventStreamCreate",
        [pointer, _EVENT_CALLBACK, pointer, pointer, ctypes.c_uint64, ctypes.c_double, ctypes.c_uint32],
        pointer,
    )
    _bind(fs, "FSEventStreamScheduleWithRunLoop", [pointer, pointer, pointer])
    _bind(fs, "FSEventStreamStart", [pointer], ctypes.c_ubyte)
    for name in ("FSEventStreamStop", "FSEventStreamInvalidate", "FSEventStreamRelease"):
        _bind(fs, name, [pointer])
    mode = pointer.in_dll(cf, "kCFRunLoopDefaultMode").value
    callbacks = ctypes.addressof(ctypes.c_byte.in_dll(cf, "kCFTypeArrayCallBacks"))
    return cf, fs, mode, callbacks


class _EventStream:
    def __init__(self, paths, on_batch):
        self.cf, self.fs, self.mode, callbacks = _frameworks()
        self.callback = _EVENT_CALLBACK(
            lambda _stream, _context, count, names, flags, _ids: on_batch(
                self._decode(count, names, flags)
            )
        )
        self.stream = None
        strings = []
        array = None
        try:
            for path in paths:
                value = self.cf.CFStringCreateWithFileSystemRepresentation(None, os.fsencode(path))
                if not value:
                    raise DirectoryWatchError("无法读取 FSEvents 目录名称")
                strings.append(value)
            values = (ctypes.c_void_p * len(strings))(*strings)
            array = self.cf.CFArrayCreate(None, values, len(strings), callbacks)
            if not array:
                raise DirectoryWatchError("无法构造 FSEvents 监听目录")
            self.stream = self.fs.FSEventStreamCreate(
                None, self.callback, None, array, _SINCE_NOW, 0.5, _STREAM_FLAGS,
            )
        finally:
            if array:
                self.cf.CFRelease(array)
            for value in strings:
                self.cf.CFRelease(value)
        if not self.stream:
            raise DirectoryWatchError("无法创建 FSEvents 事件流")
        self.fs.FSEventStreamScheduleWithRunLoop(
            self.stream, self.cf.CFRunLoopGetCurrent(), self.mode,
        )
        if not self.fs.FSEventStreamStart(self.stream):
            self.fs.FSEventStreamInvalidate(self.stream)
            self.fs.FSEventStreamRelease(self.stream)
            self.stream = None
            raise DirectoryWatchError("无法启动 FSEvents 事件流")

    @staticmethod
    def _decode(count, names, flags):
        paths = ctypes.cast(names, ctypes.POINTER(ctypes.c_char_p))
        return [(os.fsdecode(paths[index] or b"/"), flags[index]) for index in range(count)]

    def poll(self):
        if self.cf.CFRunLoopRunInMode(self.mode, _POLL_INTERVAL, False) == 1:
            raise DirectoryWatchError("FSEvents 事件流已停止")

    def close(self):
        if self.stream:
            self.fs.FSEventStreamStop(self.stream)
            self.fs.FSEventStreamInvalidate(self.stream)
            self.fs.FSEventStreamRelease(self.stream)
            self.stream = None


def _contains(root, path):
    return path == root or path.startswith(root.rstrip("/") + "/")


def _physical_directory(path):
    fd = os.open(
        path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
    )
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError(path)
        # 按卷的实际拼写匹配事件，同时保留区分大小写的卷上的不同目录。
        if sys.platform == "darwin":
            spelling = fcntl.fcntl(fd, fcntl.F_GETPATH, b"\0" * 1024)
            path = os.fsdecode(spelling.split(b"\0", 1)[0])
        return path, info.st_dev, info.st_ino
    finally:
        os.close(fd)


def _check_roots(roots):
    available = {}
    for resource_id, path in roots.items():
        try:
            if os.path.realpath(path) != path:
                continue
            available[resource_id] = (path, *_physical_directory(path))
        except OSError:
            continue
    return available


class DirectoryWatcher:
    """在单独线程中管理目录监听及事件流重建。"""

    def __init__(self, on_event, on_gap):
        self._on_event = on_event
        self._on_gap = on_gap
        self._condition = threading.Condition()
        self._roots = {}
        self._excluded = set()
        self._status = {}
        self._thread = None
        self._stopped = False
        self._recheck = False
        self._last_heartbeat = None

    def sync_roots(self, roots):
        normalized = {}
        for resource_id, path in roots.items():
            value = os.path.normpath(os.fspath(path))
            if not os.path.isabs(value) or "\0" in value:
                raise ValueError("监听目录必须是有效的绝对路径")
            normalized[resource_id] = value
        with self._condition:
            if self._stopped or self._roots == normalized:
                return
            self._status = {
                resource_id: self._status.get(resource_id, "pending")
                if self._roots.get(resource_id) == path else "pending"
                for resource_id, path in normalized.items()
            }
            self._roots = normalized
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="directory-fsevents", daemon=True)
                self._thread.start()
            self._condition.notify_all()

    def status(self):
        with self._condition:
            return dict(self._status)

    def exclude_root(self, path):
        """排除台账自身的数据目录，避免把写库记录为目录活动。"""
        path = os.path.realpath(os.fspath(path))
        try:
            path = _physical_directory(path)[0]
        except OSError:
            pass
        with self._condition:
            self._excluded.add(path)

    def stop(self):
        with self._condition:
            self._stopped = True
            self._condition.notify_all()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=3)

    def _report_gap(self, ids, reason):
        if ids:
            try:
                self._on_gap(tuple(sorted(ids)), reason)
            except Exception:
                # 回调失败不能停止其他目录的监听。
                pass

    def _publish_status(self, target, status):
        failures = {}
        with self._condition:
            for resource_id, value in status.items():
                if self._roots.get(resource_id) != target[resource_id]:
                    continue
                previous = self._status.get(resource_id)
                self._status[resource_id] = value
                if value != "watching" and value != previous:
                    failures.setdefault(value, set()).add(resource_id)
        for reason, ids in failures.items():
            self._report_gap(ids, reason)

    def _heartbeat(self, ids):
        now = time.time()
        previous = self._last_heartbeat
        self._last_heartbeat = now
        if previous is not None and not 0 <= now - previous <= _POLL_GAP_LIMIT:
            self._report_gap(ids, "watch_interrupted")
        return now

    def _handle_batch(self, requested, subscribed, events):
        with self._condition:
            if self._stopped:
                return
            roots = {
                resource_id: path
                for resource_id, path in subscribed.items()
                if self._roots.get(resource_id) == requested[resource_id]
            }
            excluded = tuple(self._excluded)
        observed_at = self._heartbeat(roots.keys())
        activities = set()
        gaps = {}
        for path, flags in events:
            matching = {resource_id for resource_id, root in roots.items() if _contains(root, path)}
            if flags & (_ROOT_CHANGE | _UNMOUNT):
                affected = {
                    resource_id for resource_id, root in roots.items() if _contains(path, root)
                }
                if affected:
                    gaps.setdefault("root_changed", set()).update(affected)
                continue
            if flags & _LOSS_FLAGS:
                affected = matching | {
                    resource_id for resource_id, root in roots.items() if _contains(path, root)
                }
                gaps.setdefault("events_dropped", set()).update(affected or roots.keys())
                continue
            if any(_contains(root, path) for root in excluded):
                continue
            for bit, name in _ACTIVITY_FLAGS:
                if flags & bit:
                    activities.update((resource_id, name) for resource_id in matching)
        interrupted = set()
        for reason, ids in gaps.items():
            interrupted.update(ids)
            self._report_gap(ids, reason)
        if "root_changed" in gaps:
            self._recheck = True

        for resource_id, kind in sorted(activities):
            if resource_id not in interrupted:
                try:
                    self._on_event(resource_id, kind, observed_at)
                except Exception:
                    self._report_gap({resource_id}, "events_dropped")

    def _run(self):
        source = None
        subscribed = {}
        last_roots = {}
        next_check = 0
        try:
            while True:
                with self._condition:
                    if self._stopped:
                        return
                    targets = dict(self._roots)
                now = time.monotonic()
                if targets != last_roots or self._recheck or now >= next_check:
                    last_roots = targets
                    self._recheck = False
                    next_check = now + _PATH_CHECK_INTERVAL
                    available = _check_roots(targets)
                    if available != subscribed or (available and source is None):
                        if source:
                            source.close()
                            source = None
                            self._report_gap(subscribed.keys() & available.keys(), "watch_interrupted")
                        subscribed = available
                        if available:
                            paths = {resource_id: item[1] for resource_id, item in available.items()}
                            try:
                                source = _EventStream(
                                    sorted(set(paths.values())),
                                    lambda events, requested=targets, roots=paths: self._handle_batch(
                                        requested, roots, events,
                                    ),
                                )
                            except (AttributeError, OSError, DirectoryWatchError):
                                source = None
                        self._last_heartbeat = None
                    status = {
                        resource_id: (
                            ("watching" if source is not None else "watch_unavailable")
                            if resource_id in available else "directory_unavailable"
                        )
                        for resource_id in targets
                    }
                    self._publish_status(targets, status)
                if source is None:
                    with self._condition:
                        if not self._stopped and self._roots == last_roots:
                            self._condition.wait(timeout=_PATH_CHECK_INTERVAL if targets else None)
                    continue
                try:
                    self._heartbeat(subscribed.keys())
                    source.poll()
                except DirectoryWatchError:
                    source.close()
                    source = None
                    self._publish_status(targets, dict.fromkeys(subscribed, "watch_unavailable"))
        finally:
            if source:
                source.close()
