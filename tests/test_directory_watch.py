import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from directory_watch import DirectoryWatcher


class DirectoryEventTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.gaps = []
        self.watcher = DirectoryWatcher(
            lambda *event: self.events.append(event),
            lambda *gap: self.gaps.append(gap),
        )
        self.addCleanup(self.watcher.stop)
        self.roots = {"parent": "/work/app", "nested": "/work/app/module", "other": "/work/app2"}
        self.watcher._roots = self.roots.copy()

    def test_nested_roots_receive_activity_without_file_paths(self):
        with patch("directory_watch.time.time", return_value=1234.5):
            self.watcher._handle_batch(self.roots, self.roots, [
                ("/work/app/module/first.txt", 0x100 | 0x1000),
                ("/work/app/module/second.txt", 0x100),
                ("/work/app2/private.txt", 0x200),
                ("/work/appending/outside.txt", 0x800),
            ])
        self.assertEqual(self.events, [
            ("nested", "created", 1234.5),
            ("nested", "modified", 1234.5),
            ("parent", "created", 1234.5),
            ("parent", "modified", 1234.5),
        ])
        self.assertEqual(self.gaps, [])

    def test_lost_events_break_activity_only_for_affected_roots(self):
        self.watcher._handle_batch(self.roots, self.roots, [
            ("/work/app", 0x01),
            ("/work/app/module/new.txt", 0x100),
            ("/work/app2/next.txt", 0x800),
        ])
        self.assertEqual(self.gaps, [(("nested", "parent"), "events_dropped")])
        self.assertEqual([(resource, kind) for resource, kind, _ in self.events], [("other", "renamed")])

    def test_gap_after_sleep_precedes_next_observed_change(self):
        with patch("directory_watch.time.time", side_effect=[10, 40]):
            self.watcher._heartbeat(self.roots.keys())
            self.watcher._handle_batch(self.roots, self.roots, [("/work/app/file", 0x1000)])
        self.assertEqual(self.gaps, [(("nested", "other", "parent"), "watch_interrupted")])
        self.assertEqual(self.events, [("parent", "modified", 40)])

    def test_event_for_removed_subscription_is_ignored(self):
        self.watcher._roots.pop("nested")
        self.watcher._handle_batch(self.roots, self.roots, [("/work/app/module/file", 0x100)])
        self.assertEqual([(resource, kind) for resource, kind, _ in self.events], [("parent", "created")])

    def test_unrelated_disk_unmount_has_no_effect_and_nested_move_preserves_parent_watch(self):
        self.watcher._handle_batch(self.roots, self.roots, [
            ("/Volumes/Detached", 0x80),
            ("/work/app/module", 0x20),
            ("/work/app/another.txt", 0x1000),
        ])
        self.assertEqual(self.gaps, [(("nested",), "root_changed")])
        self.assertEqual([(resource, kind) for resource, kind, _ in self.events], [("parent", "modified")])

    def test_application_data_directory_is_excluded_but_neighbor_is_recorded(self):
        self.watcher.exclude_root("/work/app/state")
        self.watcher._handle_batch(self.roots, self.roots, [
            ("/work/app/state/resources.sqlite3", 0x1000),
            ("/work/app/state/resources.sqlite3-wal", 0x100),
            ("/work/app/state-copy/data", 0x800),
        ])
        self.assertEqual([(resource, kind) for resource, kind, _ in self.events], [("parent", "renamed")])

    def test_paths_with_distinct_physical_spelling_are_not_merged(self):
        requested = {"uppercase": "/work/App", "lowercase": "/work/app"}
        self.watcher._roots = requested.copy()
        self.watcher._handle_batch(requested, requested, [("/work/App/code", 0x1000)])
        self.assertEqual([(resource, kind) for resource, kind, _ in self.events], [("uppercase", "modified")])


@unittest.skipUnless(sys.platform == "darwin", "需要 macOS FSEvents")
class DirectoryWatchMacTests(unittest.TestCase):
    def test_uses_physical_spelling_for_equivalent_directory_name(self):
        with tempfile.TemporaryDirectory() as directory:
            base = pathlib.Path(directory).resolve()
            real = base / "Caf\N{LATIN SMALL LETTER E WITH ACUTE}"
            real.mkdir()
            alias = base / "Caf\N{LATIN SMALL LETTER E}\N{COMBINING ACUTE ACCENT}"
            if not alias.is_dir():
                self.skipTest("当前卷按 Unicode 表示区分两个名称")
            event = threading.Event()
            watcher = DirectoryWatcher(lambda *_: event.set(), lambda *_: None)
            try:
                watcher.sync_roots({"alias": alias})
                self.assert_watch_status(watcher, {"alias": "watching"})
                self.external_write(real / "change", "test")
                self.assertTrue(event.wait(5))
            finally:
                watcher.stop()

    def test_receives_file_changes_and_reconfigures_roots(self):
        with tempfile.TemporaryDirectory() as directory:
            base = pathlib.Path(directory).resolve()
            first = base / "first"
            second = base / "second"
            first.mkdir()
            second.mkdir()
            signals = threading.Condition()
            events = []

            def record(*event):
                with signals:
                    events.append(event)
                    signals.notify_all()

            watcher = DirectoryWatcher(record, lambda *_: None)
            try:
                watcher.sync_roots({"first": first})
                self.assert_watch_status(watcher, {"first": "watching"})
                self.external_write(first / "change", "draft")
                with signals:
                    self.assertTrue(signals.wait_for(
                        lambda: any(event[:2] == ("first", "created") for event in events), timeout=5,
                    ))
                self.external_write(first / "change", "updated")
                subprocess.run([
                    sys.executable, "-c",
                    "from pathlib import Path; import sys; Path(sys.argv[1]).rename(sys.argv[2])",
                    str(first / "change"), str(first / "moved"),
                ], check=True, timeout=5)
                with signals:
                    self.assertTrue(signals.wait_for(
                        lambda: any(event[:2] == ("first", "renamed") for event in events), timeout=5,
                    ))

                watcher.sync_roots({"second": second})
                self.assert_watch_status(watcher, {"second": "watching"})
                self.external_write(first / "ignored", "off")
                self.external_write(second / "change", "draft")
                with signals:
                    self.assertTrue(signals.wait_for(
                        lambda: any(event[:2] == ("second", "created") for event in events), timeout=5,
                    ))
                    second_index = next(i for i, event in enumerate(events) if event[0] == "second")
                    self.assertTrue(all(event[0] == "second" for event in events[second_index:]))
                    self.assertTrue(any(event[:2] == ("first", "modified") for event in events))
            finally:
                watcher.stop()

    def test_missing_directory_reports_gap_then_can_be_watched(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = pathlib.Path(directory).resolve() / "missing"
            gaps = []
            watcher = DirectoryWatcher(lambda *_: None, lambda *gap: gaps.append(gap))
            try:
                watcher.sync_roots({"missing": missing})
                self.assert_watch_status(watcher, {"missing": "directory_unavailable"})
                self.assertEqual(gaps, [(("missing",), "directory_unavailable")])
                missing.mkdir()
                self.assert_watch_status(watcher, {"missing": "watching"})
            finally:
                watcher.stop()

    def assert_watch_status(self, watcher, expected):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if watcher.status() == expected:
                return
            time.sleep(0.05)
        self.assertEqual(watcher.status(), expected)

    @staticmethod
    def external_write(path, content):
        subprocess.run([
            sys.executable, "-c",
            "from pathlib import Path; import sys; Path(sys.argv[1]).write_text(sys.argv[2])",
            str(path), content,
        ], check=True, timeout=5)


if __name__ == "__main__":
    unittest.main()
