"""独立调度目录空间统计，避免磁盘遍历阻塞资源探测和面板请求。"""

import logging
from pathlib import Path
import shutil
import threading
import time

from directory_usage import measure_directories
from resource_store import ResourceConflictError


INTERVAL = 24 * 60 * 60
RETRY_INTERVAL = 15 * 60


class UsageMonitor:
    def __init__(self, store, *, calculate=measure_directories, clock=time.time):
        self.store = store
        self.calculate = calculate
        self.clock = clock
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._worker = None
        self._roots = None
        self._deferred = []
        self._next_at = 0
        self._scan = {
            "scanning": False, "started_at": None, "finished_at": None,
            "interval_seconds": INTERVAL, "error": None,
        }

    def stop(self):
        self._stop.set()
        with self._lock:
            worker = self._worker
        if worker:
            worker.join(timeout=2)

    def snapshot(self):
        with self._lock:
            state = dict(self._scan)
        try:
            size = shutil.disk_usage(self.store.path.parent)
            volume = {"total_bytes": size.total, "free_bytes": size.free, "used_bytes": size.used}
        except OSError:
            volume = None
        return {**self.store.directory_usage(), "scan": state, "volume": volume}

    def request(self, *, automatic=False):
        """按上次样本时间和登记范围判断是否需要刷新，手动请求也只允许单次执行。"""
        with self._lock:
            if self._stop.is_set() or self._scan["scanning"]:
                return False
            now = self.clock()
            roots = self.store.directory_usage_roots()
            if not roots:
                if self._roots != {} or now >= self._next_at:
                    # 即使没有可统计目录，也定期清理过期历史样本。
                    self.store.record_directory_usage({}, {}, {}, now)
                    self._next_at = now + INTERVAL
                    self._scan["finished_at"] = now
                self._roots = {}
                self._deferred = []
                self._scan["error"] = None
                return False
            if self._roots is None:
                # 进程重启后复用上次统计，并优先轮转此前未开始的根目录。
                previous = self.store.directory_usage()
                self._deferred = [
                    key for key in roots if (item := previous["items"].get(key)) and item.get("deferred")
                ] + sorted(
                    (key for key in roots
                     if (item := previous["items"].get(key)) and item.get("retry_after_limit")),
                    key=lambda key: previous["items"][key].get("attempted_at", 0),
                )
                summary = previous["summary"]
                if summary:
                    interval = RETRY_INTERVAL if self._deferred else INTERVAL
                    self._roots = roots
                    last_attempt = summary.get("attempted_at", summary["measured_at"])
                    self._next_at = last_attempt + interval
                    self._scan["finished_at"] = summary["measured_at"]
            if automatic and self._roots == roots and 0 < self._next_at - now <= INTERVAL:
                return False
            if self._roots is not None and self._roots != roots:
                # 登记范围、归档状态或身份变化后，旧队列中的编号不能继续传给扫描器。
                self._deferred = []
                self._next_at = 0
            # 逐项优先处理等待的根，包括大型父目录内独立登记的子目录。
            focus = self._deferred[0] if self._deferred else None
            self._roots = roots
            self._scan.update(scanning=True, started_at=now, finished_at=None, error=None)
            worker = threading.Thread(target=self._measure, args=(roots, focus), name="directory-usage", daemon=True)
            try:
                worker.start()
            except RuntimeError:
                self._scan.update(scanning=False, error="暂时无法启动空间统计")
                self._next_at = now + RETRY_INTERVAL
                raise
            self._worker = worker
            return True

    def _measure(self, roots, focus=None):
        error = None
        try:
            pending = set(self._deferred)
            results, summary = self.calculate(
                roots, cancelled=self._stop.is_set, focus=focus, pending=pending,
            )
            if self._stop.is_set() or summary["status"] == "cancelled":
                return
            self.store.record_directory_usage(roots, results, summary, self.clock())
            if focus is None:
                self._deferred = [
                    key for key in roots if results[key].get("deferred")
                ] + [
                    key for key in roots if results[key].get("retry_after_limit")
                ]
            else:
                # 一个超大目录失败后，先沿用队列顺序让其他目录各获得一次机会，再重试它。
                queue = [key for key in self._deferred if key in roots and key != focus]
                if results[focus].get("retry_after_limit") or results[focus].get("deferred"):
                    if not queue:
                        # 其他目录均完成一次机会后，开始新轮次，再次优先照顾这些目录。
                        queue = [key for key in roots if key != focus]
                    queue.append(focus)
                self._deferred = queue
        except ResourceConflictError:
            error = "登记目录或文件身份已变化，本轮未写入，请重新统计"
        except Exception as exc:
            logging.warning("目录空间统计失败（%s）", type(exc).__name__)
            error = "本轮空间统计失败，已保留上次结果"
        finally:
            with self._lock:
                now = self.clock()
                self._scan.update(scanning=False, finished_at=now, error=error)
                self._next_at = now + (RETRY_INTERVAL if error or self._deferred else INTERVAL)
                self._worker = None
