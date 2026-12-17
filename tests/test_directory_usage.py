import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from directory_usage import DEFERRED_ERROR, LIMIT_ERROR, measure_directories


def registered(path):
    current = path.stat()
    return str(path), (current.st_dev, current.st_ino)


def blocks(*paths):
    return sum(path.lstat().st_blocks * 512 for path in paths)


class DirectoryUsageTests(unittest.TestCase):
    def setUp(self):
        space = tempfile.TemporaryDirectory()
        self.addCleanup(space.cleanup)
        self.root = Path(space.name).resolve()
        self.first = self.root / "项目"
        self.second = self.root / "开发副本"
        self.first.mkdir()
        self.second.mkdir()

    def test_nested_directories_and_hard_links_are_counted_once_per_scope(self):
        child = self.first / "child"
        child.mkdir()
        shared = child / "shared"
        shared.write_bytes(b"a" * 32768)
        os.link(shared, child / "again")
        os.link(shared, self.first / "same")
        os.link(shared, self.second / "other")
        private = self.second / "private"
        private.write_bytes(b"b" * 16384)
        roots = {
            "child": registered(child), "parent": registered(self.first),
            "alias": registered(self.first), "copy": registered(self.second),
        }
        with patch("directory_usage.os.scandir", wraps=os.scandir) as scanner:
            results, summary = measure_directories(roots)
        self.assertEqual(scanner.call_count, 3)
        self.assertEqual(results["child"]["bytes"], blocks(child, shared))
        self.assertEqual(results["parent"]["bytes"], blocks(self.first, child, shared))
        self.assertEqual(results["alias"], results["parent"])
        self.assertEqual(results["copy"]["bytes"], blocks(self.second, shared, private))
        self.assertEqual(summary, {"status": "ok", "bytes": blocks(
            self.first, self.second, child, shared, private,
        ), "error": None})

    def test_sparse_files_symlinks_and_fifo_only_use_metadata(self):
        sparse = self.first / "thin"
        with sparse.open("wb") as output:
            output.seek(128 * 1024 * 1024)
            output.write(b"end")
        (self.second / "outside").write_bytes(b"x" * 16384)
        link = self.first / "link"
        link.symlink_to(self.second)
        circular = self.first / "cycle"
        circular.symlink_to(self.first)
        fifo = self.first / "pipe"
        os.mkfifo(fifo)
        with patch("builtins.open", side_effect=AssertionError), patch("pathlib.Path.open", side_effect=AssertionError):
            results, summary = measure_directories({"root": registered(self.first)})
        self.assertEqual(results["root"]["bytes"], blocks(self.first, sparse, link, circular, fifo))
        self.assertEqual(summary, results["root"])

    def test_missing_replaced_or_unconfirmed_roots_do_not_affect_valid_total(self):
        original = registered(self.first)
        self.first.rename(self.root / "old")
        self.first.mkdir()
        link = self.root / "alias"
        link.symlink_to(self.second)
        roots = {
            "missing": (str(self.root / "missing"), original[1]),
            "replaced": original, "unconfirmed": (str(self.first), (None, None)),
            "linked": registered(link), "valid": registered(self.second),
        }
        results, summary = measure_directories(roots)
        for key in ("missing", "replaced", "unconfirmed", "linked"):
            self.assertEqual(results[key]["status"], "unavailable")
            self.assertIsNone(results[key]["bytes"])
        self.assertEqual(summary["status"], "partial")
        self.assertEqual(summary["bytes"], blocks(self.second))
        self.assertNotIn(str(self.root), repr(results))

    def test_recheck_after_scan_excludes_moved_roots_and_preserves_shared_blocks(self):
        shared = self.first / "shared"
        shared.write_bytes(b"a" * 8192)
        os.link(shared, self.second / "other")
        (self.first / "extra").write_bytes(b"b" * 16384)
        roots = {"moved": registered(self.first), "valid": registered(self.second)}
        scandir = os.scandir

        def move_after_open(fd):
            if self.first.exists():
                self.first.rename(self.root / "moved")
            return scandir(fd)

        with patch("directory_usage.os.scandir", side_effect=move_after_open):
            results, summary = measure_directories(roots)
        self.assertEqual(results["moved"]["status"], "unavailable")
        self.assertEqual(summary["bytes"], blocks(self.second, self.second / "other"))
        self.assertEqual(summary["status"], "partial")

    def test_unreadable_child_preserves_independent_successful_measurements(self):
        child = self.first / "private"
        child.mkdir()
        (child / "sensitive_filename").write_bytes(b"x" * 4096)
        registered_child = self.first / "visible"
        registered_child.mkdir()
        (registered_child / "copy").write_bytes(b"y" * 4096)
        roots = {"parent": registered(self.first), "visible": registered(registered_child)}
        original = os.open

        def denied(name, flags, **kwargs):
            if name == "private":
                raise PermissionError("sensitive_filename")
            return original(name, flags, **kwargs)

        with patch("directory_usage.os.open", side_effect=denied):
            results, summary = measure_directories(roots)
        self.assertEqual(results["parent"]["status"], "partial")
        self.assertIsNone(results["parent"]["bytes"])
        self.assertEqual(results["visible"]["status"], "ok")
        self.assertEqual(summary["status"], "partial")
        self.assertEqual(summary["bytes"], blocks(registered_child, registered_child / "copy"))
        self.assertNotIn("sensitive_filename", repr((results, summary)))

    def test_child_replaced_by_symlink_between_stat_and_open(self):
        child = self.first / "sub"
        child.mkdir()
        (self.second / "outside").write_bytes(b"x" * 4096)
        original = os.open

        def change(name, flags, **kwargs):
            if name == "sub":
                child.rmdir()
                child.symlink_to(self.second)
            return original(name, flags, **kwargs)

        with patch("directory_usage.os.open", side_effect=change):
            results, summary = measure_directories({"root": registered(self.first)})
        self.assertEqual(results["root"]["status"], "partial")
        self.assertIsNone(summary["bytes"])

    def test_other_device_is_skipped_before_open(self):
        other = self.first / "volume"
        other.mkdir()
        other_info = other.stat()
        fake_info = os.stat_result((
            other_info.st_mode, other_info.st_ino, other_info.st_dev + 1, *other_info[3:],
        ))
        child = MagicMock()
        child.stat.return_value = fake_info
        with patch("directory_usage.os.scandir") as scanner:
            scanner.return_value.__enter__.return_value = [child]
            _, summary = measure_directories({"root": registered(self.first)})
        child.stat.assert_called_once_with(follow_symlinks=False)
        self.assertEqual(summary["bytes"], blocks(self.first))
        self.assertEqual(scanner.call_count, 1)

    def test_limits_cancellation_and_empty_scope(self):
        file = self.first / "file"
        file.touch()
        os.link(file, self.first / "copy")
        for limits in ({"max_seconds": 0}, {"max_entries": 1}, {"max_links": 0}):
            results, summary = measure_directories({"root": registered(self.first)}, **limits)
            self.assertEqual(results["root"]["status"], "partial")
            self.assertEqual(summary["status"], "partial")
            self.assertIsNone(summary["bytes"])
        with patch("directory_usage.os.scandir", side_effect=AssertionError):
            results, summary = measure_directories({"root": registered(self.first)}, cancelled=lambda: True)
        self.assertEqual(summary["status"], "cancelled")
        self.assertEqual(results["root"], summary)
        self.assertEqual(measure_directories({}), ({}, {"bytes": 0, "status": "ok", "error": None}))

    def test_cancel_during_recursion_closes_open_directories(self):
        child = self.first / "child"
        child.mkdir()
        (child / "file").touch()
        opened = []
        original = os.open

        def track(name, flags, **kwargs):
            fd = original(name, flags, **kwargs)
            opened.append(fd)
            return fd

        with patch("directory_usage.os.open", side_effect=track):
            results, summary = measure_directories(
                {"root": registered(self.first)}, cancelled=lambda: len(opened) >= 2,
            )
        self.assertEqual(summary["status"], "cancelled")
        self.assertEqual(results["root"], summary)
        self.assertEqual(len(opened), 2)
        for fd in opened:
            with self.assertRaises(OSError):
                os.fstat(fd)

    def test_priority_moves_a_deferred_group_ahead_without_double_counting(self):
        for i in range(4):
            (self.first / str(i)).touch()
        parent = self.second / "parent"
        child = parent / "child"
        child.mkdir(parents=True)
        payload = child / "file"
        payload.write_bytes(b"test")
        roots = {"large": registered(self.first), "child": registered(child), "parent": registered(parent)}
        first, _ = measure_directories(roots, max_entries=3)
        self.assertNotIn("deferred", first["large"])
        self.assertEqual(first["large"]["status"], "partial")
        for item in ("child", "parent"):
            self.assertEqual(first[item], {
                "status": "partial", "bytes": None, "error": DEFERRED_ERROR, "deferred": True,
            })

        # 子目录优先级最高时也必须先统计它的父目录，不能按绝对路径深度将大目录插到前面。
        priority = {item: roots[item] for item in ("child", "large", "parent")}
        with patch("directory_usage.os.scandir", wraps=os.scandir) as scanner:
            second, summary = measure_directories(priority, max_entries=3)
        self.assertEqual(scanner.call_count, 3)
        self.assertEqual(second["child"]["bytes"], blocks(child, payload))
        self.assertEqual(second["parent"]["bytes"], blocks(parent, child, payload))
        self.assertEqual(summary["bytes"], second["parent"]["bytes"])
        self.assertEqual(summary["status"], "partial")
        self.assertNotIn("deferred", second["large"])

    def test_exact_budget_and_interrupted_nested_roots(self):
        nested = self.first / "nested"
        nested.mkdir()
        (nested / "file").touch()
        roots = {"parent": registered(self.first), "nested": registered(nested), "after": registered(self.second)}
        partial, _ = measure_directories(roots, max_entries=1)
        for item in ("parent", "nested"):
            self.assertEqual(partial[item]["status"], "partial")
            self.assertNotIn("deferred", partial[item])
        self.assertTrue(partial["after"]["deferred"])
        exact, _ = measure_directories(roots, max_entries=2)
        self.assertEqual(exact["parent"]["status"], "ok")
        self.assertTrue(exact["after"]["deferred"])

    def test_budget_interruption_overrides_an_earlier_partial_entry_error(self):
        first = self.first / "unreadable"
        second = self.first / "after"
        first.touch()
        second.touch()
        first_entry = MagicMock()
        first_entry.name = "unreadable"
        first_entry.stat.side_effect = PermissionError("private file")
        second_entry = MagicMock()
        second_entry.name = "after"
        second_entry.stat.return_value = second.lstat()
        scanner = MagicMock()
        scanner.__enter__.return_value = [first_entry, second_entry]
        scanner.__exit__.return_value = False
        with patch("directory_usage.os.scandir", return_value=scanner):
            results, _ = measure_directories({"root": registered(self.first)}, max_entries=1)
        self.assertEqual(results["root"]["error"], LIMIT_ERROR)
        self.assertTrue(results["root"]["retry_after_limit"])
