from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from directory_usage import DEFERRED_ERROR, LIMIT_ERROR, measure_directories
from resource_store import ResourceStore
from usage_monitor import INTERVAL, UsageMonitor


class UsageMonitorTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.path = self.root / "demo"
        self.path.mkdir()
        (self.path / "payload").write_bytes(b"x" * 8192)
        self.now = 1800000000
        self.store = ResourceStore(self.root / "store.db", clock=lambda: self.now)
        self.entry = self.store.create_resource({"kind": "directory", "name": "示例", "path": str(self.path)})
        self.monitor = self.make_monitor()

    def make_monitor(self, **kwargs):
        instance = UsageMonitor(self.store, clock=lambda: self.now, **kwargs)
        self.addCleanup(instance.stop)
        return instance

    def wait_for_result(self, instance):
        for _ in range(300):
            result = instance.snapshot()
            if not result["scan"]["scanning"]:
                return result
            time.sleep(0.01)
        self.fail("空间统计未结束")

    def test_reuses_fresh_sample_across_restarts_and_refreshes_on_schedule(self):
        self.assertTrue(self.monitor.request(automatic=True))
        result = self.wait_for_result(self.monitor)
        self.assertEqual(result["summary"]["bytes"], result["items"][self.entry["id"]]["bytes"])
        self.assertIsNone(result["summary"]["change_7d"])
        self.assertGreater(result["volume"]["total_bytes"], 0)
        other = self.make_monitor()
        self.assertFalse(other.request(automatic=True))
        self.now += INTERVAL
        self.assertTrue(other.request(automatic=True))
        self.assertEqual(len(self.wait_for_result(other)["summary"]["trend"]), 2)
        self.assertTrue(other.request())
        self.assertFalse(self.wait_for_result(other)["scan"]["scanning"])
        self.store.archive_resource(self.entry["id"])
        self.assertFalse(other.request())
        self.assertEqual(other.snapshot()["items"], {})
        self.assertIsNone(other.snapshot()["summary"])

    def test_ignores_duplicate_requests_and_detects_new_directory_during_scan(self):
        started = threading.Event()
        release = threading.Event()

        def slow(roots, *, cancelled, focus=None, pending=None):
            started.set()
            release.wait(2)
            return measure_directories(roots, cancelled=cancelled, focus=focus, pending=pending)

        monitor = self.make_monitor(calculate=slow)
        self.assertTrue(monitor.request())
        self.assertTrue(started.wait(2))
        self.assertFalse(monitor.request())
        self.assertTrue(monitor.snapshot()["scan"]["scanning"])
        extra = self.root / "extra"
        extra.mkdir()
        self.store.create_resource({"kind": "directory", "name": "额外目录", "path": str(extra)})
        release.set()
        failed = self.wait_for_result(monitor)
        self.assertIn("变化", failed["scan"]["error"])
        self.assertIsNone(failed["summary"])
        self.assertTrue(monitor.request(automatic=True))
        self.assertEqual(self.wait_for_result(monitor)["summary"]["measured_count"], 2)

    def test_error_preserves_existing_measurements_and_does_not_expose_paths(self):
        self.monitor.request()
        first = self.wait_for_result(self.monitor)
        self.now += 30

        def failed(*args, **kwargs):
            raise OSError(str(self.path))

        monitor = self.make_monitor(calculate=failed)
        with self.assertLogs(level="WARNING") as logs:
            self.assertTrue(monitor.request())
            result = self.wait_for_result(monitor)
        self.assertEqual(result["summary"], first["summary"])
        self.assertTrue(result["scan"]["error"])
        self.assertNotIn(str(self.path), result["scan"]["error"] + str(logs.output))
        with patch("usage_monitor.shutil.disk_usage", side_effect=OSError):
            self.assertIsNone(monitor.snapshot()["volume"])
        self.assertFalse(monitor.request(automatic=True))

    def test_empty_scope_prunes_expired_usage_history_without_spawning_worker(self):
        self.store.record_directory_usage(
            self.store.directory_usage_roots(), {self.entry["id"]: {"status": "ok", "bytes": 123}},
            {"status": "ok", "bytes": 123}, self.now - 32 * INTERVAL,
        )
        self.store.archive_resource(self.entry["id"])
        self.now = 1800000000
        self.assertFalse(self.monitor.request(automatic=True))
        self.assertFalse(self.monitor.snapshot()["scan"]["scanning"])
        with self.store._connection() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM directory_usage_samples").fetchone()[0], 0)

    def test_restarts_retry_oldest_limit_failure_first(self):
        other_path = self.root / "other"
        other_path.mkdir()
        self.store.create_resource({"kind": "directory", "name": "另一个目录", "path": str(other_path)})
        roots = self.store.directory_usage_roots()
        first, second = list(roots)
        failure = {"status": "partial", "bytes": None, "error": LIMIT_ERROR, "retry_after_limit": True}
        self.store.record_directory_usage(roots, dict.fromkeys(roots, failure), failure, self.now - 2000)
        self.store.record_directory_usage(
            roots, {first: failure, second: {"status": "partial", "bytes": None, "error": DEFERRED_ERROR,
                                          "deferred": True}}, failure, self.now - 1000,
        )
        started = []

        def observe(roots, *, cancelled, focus=None, pending=None):
            started.append(focus)
            return measure_directories(roots, cancelled=cancelled, focus=focus, pending=pending)

        monitor = self.make_monitor(calculate=observe)
        self.assertTrue(monitor.request(automatic=True))
        self.assertIsNone(self.wait_for_result(monitor)["scan"]["error"])
        self.assertEqual(started, [second])

    def test_restart_after_registration_change_runs_full_scan(self):
        roots = self.store.directory_usage_roots()
        failure = {"status": "partial", "bytes": None, "error": LIMIT_ERROR, "retry_after_limit": True}
        self.store.record_directory_usage(roots, dict.fromkeys(roots, failure), failure, self.now)
        new = self.root / "new"
        new.mkdir()
        self.store.create_resource({"kind": "directory", "name": "新增目录", "path": str(new)})
        monitor = self.make_monitor()
        self.assertTrue(monitor.request(automatic=True))
        result = self.wait_for_result(monitor)
        self.assertEqual(result["summary"]["measured_count"], 2)
        self.assertEqual(result["summary"]["status"], "ok")

    def test_stop_cancels_scan_without_overwriting_samples(self):
        started = threading.Event()

        def slow(roots, *, cancelled, focus=None, pending=None):
            started.set()
            for _ in range(100):
                if cancelled():
                    break
                time.sleep(0.01)
            return measure_directories(roots, cancelled=cancelled, focus=focus, pending=pending)

        monitor = self.make_monitor(calculate=slow)
        self.assertTrue(monitor.request())
        self.assertTrue(started.wait(2))
        monitor.stop()
        self.assertFalse(monitor.request())
        self.assertFalse(monitor.snapshot()["scan"]["scanning"])
        self.assertIsNone(monitor.snapshot()["summary"])

    def test_deferred_directory_runs_first_after_restart(self):
        # 第一棵目录树用尽条目预算。重启后优先处理上轮未打开的小目录。
        small = self.path / "small"
        small.mkdir()
        small_id = self.store.create_resource({"kind": "directory", "name": "小目录", "path": str(small)})["id"]
        roots = self.store.directory_usage_roots()
        ordered = {key: roots[key] for key in (self.entry["id"], small_id)}
        (self.path / "extra").touch()
        results = {
            self.entry["id"]: {
                "status": "partial", "bytes": None, "error": LIMIT_ERROR,
                "retry_after_limit": True,
            },
            small_id: {
                "status": "partial", "bytes": None, "error": DEFERRED_ERROR,
                "deferred": True,
            },
        }
        self.store.record_directory_usage(
            ordered, results, {"status": "partial", "bytes": None, "error": LIMIT_ERROR}, self.now,
        )
        monitor = self.make_monitor(calculate=lambda roots, **kw: measure_directories(roots, max_entries=1, **kw))
        self.assertFalse(monitor.request(automatic=True))
        self.now += 901
        self.assertTrue(monitor.request(automatic=True))
        snapshot = self.wait_for_result(monitor)
        self.assertEqual(snapshot["items"][small_id]["status"], "ok")
        self.assertEqual(snapshot["summary"]["measured_count"], 1)

    def test_multiple_large_roots_cannot_permanently_starve_the_last_directory(self):
        for name in ("more", "last"):
            path = self.root / name
            path.mkdir()
            self.store.create_resource({"kind": "directory", "name": name, "path": str(path)})
        order = list(self.store.directory_usage_roots())
        started = []

        attempts = {}

        def one_per_round(roots, *, cancelled, focus=None, pending=None):
            selected = focus or next(iter(roots))
            started.append(selected)
            attempts[selected] = attempts.get(selected, 0) + 1
            results = {}
            total = 0
            for key in roots:
                if key != selected:
                    results[key] = {
                        "status": "partial", "bytes": None,
                        "error": "本轮已达扫描上限，尚未开始统计", "deferred": True,
                    }
                elif key == order[0]:
                    results[key] = {
                        "status": "partial", "bytes": None, "error": "已达到扫描上限，未完成统计",
                        "retry_after_limit": True,
                    }
                else:
                    size = 1000 * attempts[key]
                    total += size
                    results[key] = {"status": "ok", "bytes": size}
            return results, {"status": "partial", "bytes": total, "error": "部分目录待重试"}

        for key in order:
            path = Path(self.store.directory_usage_roots()[key][0])
            (path / "extra").touch()
        monitor = self.make_monitor(calculate=one_per_round)
        for _ in range(len(order) + 2):
            self.assertTrue(monitor.request())
            self.wait_for_result(monitor)
            self.now += 901
        self.assertEqual(started[:len(order)], order)
        self.assertEqual(started[-2:], order[:2])
        usage = monitor.snapshot()["items"]
        self.assertEqual(usage[order[1]]["bytes"], 2000)
        self.assertEqual(usage[order[1]]["measured_at"], self.now - 901)
        self.assertTrue(usage[order[0]]["retry_after_limit"])

    def test_archiving_a_deferred_root_resets_the_queue(self):
        other_path = self.root / "other"
        other_path.mkdir()
        other = self.store.create_resource({
            "kind": "directory", "name": "另一个目录", "path": str(other_path),
        })
        roots = self.store.directory_usage_roots()

        def defer_all(roots, *, cancelled, focus=None, pending=None):
            results = {
                key: {"status": "partial", "bytes": None, "error": "本轮已达扫描上限，尚未开始统计",
                      "deferred": True}
                for key in roots
            }
            return results, {"status": "partial", "bytes": None, "error": "等待下轮"}

        monitor = self.make_monitor(calculate=defer_all)
        self.assertTrue(monitor.request())
        self.wait_for_result(monitor)
        self.store.archive_resource(other["id"])
        self.assertTrue(monitor.request())
        result = self.wait_for_result(monitor)
        self.assertEqual(result["scan"]["error"], None)
        self.assertEqual(set(result["items"]), {self.entry["id"]})

    def test_restart_waits_from_the_latest_failed_attempt_not_an_old_sample(self):
        key = self.entry["id"]
        roots = self.store.directory_usage_roots()
        previous_at = self.now - INTERVAL
        self.store.record_directory_usage(
            roots, {key: {"status": "ok", "bytes": 8192}},
            {"status": "ok", "bytes": 8192}, previous_at,
        )
        failed_at = self.now
        self.store.record_directory_usage(
            roots,
            {key: {"status": "partial", "bytes": None, "error": "已达到扫描上限，未完成统计",
                   "retry_after_limit": True}},
            {"status": "partial", "bytes": None, "error": "已达到扫描上限，未完成统计",
             "retry_after_limit": True},
            failed_at,
        )
        restarted = self.make_monitor()
        self.assertFalse(restarted.request(automatic=True))
        self.assertFalse(restarted.snapshot()["scan"]["scanning"])
        self.now = failed_at + 901
        self.assertTrue(restarted.request(automatic=True))
        self.assertTrue(self.wait_for_result(restarted)["items"][key]["bytes"] is not None)
