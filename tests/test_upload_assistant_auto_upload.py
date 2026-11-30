import json
import sqlite3
from contextlib import contextmanager
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parent
if not (root / "upload_assistant_auto_upload.py").is_file():
    root = root.parent
sys.path.insert(0, str(root))
from upload_assistant_auto_upload import build_ua_args, history_status, is_forbidden_source, parse_trackers, read_view, site_check_outcome, store_tracker_result, tracker_result_is_retryable, tracker_urls, validate_qbit_url, view_match


@contextmanager
def database_connection(path):
    connection = sqlite3.connect(path)
    try:
        yield connection
        connection.commit()
    finally:
        connection.close()


class UploadAssistantAutoUploadTests(unittest.TestCase):
    def test_blocks_exact_and_subdomain_matches(self):
        excluded = ["source.example.test", "another.test"]
        self.assertTrue(is_forbidden_source(["https://source.example.test/announce"], excluded))
        self.assertTrue(is_forbidden_source(["https://tracker.another.test/announce"], excluded))

    def test_allows_unrelated_tracker(self):
        self.assertFalse(is_forbidden_source(["https://tracker.safe.test/announce"], ["source.example.test"]))

    def test_normalizes_default_tracker_list(self):
        self.assertEqual(parse_trackers(" AITHER, BHD ,AITHER "), ["AITHER", "BHD"])

    def test_rejects_qbittorrent_endpoint_outside_private_networks(self):
        with self.assertRaises(ValueError):
            validate_qbit_url("https://example.test/proxy/key")

    def test_site_check_is_non_publishing_and_live_run_seeds(self):
        check = build_ua_args(Path("/ua"), Path("/source"), "AITHER", site_check=True)
        live = build_ua_args(Path("/ua"), Path("/source"), "AITHER", site_check=False)
        self.assertIn("--site-check", check)
        self.assertIn("--no-seed", check)
        self.assertIn("--skip-imagehost-upload", check)
        self.assertNotIn("--no-seed", live)
        self.assertNotIn("--skip-imagehost-upload", live)

    def test_rejects_forbidden_tracker_after_a_general_view_match(self):
        item = {"progress": 1, "category": "movies", "tags": ""}
        view = {
            "categories": [],
            "excludeCategories": [],
            "tags": [],
            "excludeTags": [],
            "trackers": [],
            "excludeTrackers": ["source.example.test"],
        }
        self.assertFalse(view_match(item, view, ["https://tracker.source.example.test/announce"]))

    def test_reads_view_with_source_exclusions(self):
        filters = {
            "expr": "",
            "status": ["completed"],
            "excludeStatus": [],
            "categories": [],
            "excludeCategories": [],
            "tags": [],
            "excludeTags": [],
            "trackers": [],
            "excludeTrackers": ["source.example.test"],
        }
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "qui.db"
            with database_connection(database) as db:
                db.execute("CREATE TABLE filter_views (name TEXT, filters TEXT)")
                db.execute("INSERT INTO filter_views VALUES (?, ?)", ("can upload", json.dumps(filters)))
            self.assertEqual(read_view(database, "can upload", ["source.example.test"])["excludeTrackers"], ["source.example.test"])

    def test_site_check_requires_exact_tracker_name_and_record(self):
        with tempfile.TemporaryDirectory() as directory:
            run_dir = Path(directory)
            data = run_dir / "data"
            data.mkdir()
            database = data / "upload_assistant.sqlite3"
            with database_connection(database) as db:
                db.execute("CREATE TABLE history_items (id INTEGER, path TEXT, site_check INTEGER, infohash TEXT)")
                db.execute("CREATE TABLE history_trackers (item_id INTEGER, tracker TEXT, status TEXT)")
                db.execute("INSERT INTO history_items VALUES (1, ?, 1, ?)", ("/source/file.mkv", "a" * 40))
                db.execute("INSERT INTO history_trackers VALUES (1, ?, ?)", ("ABC", "skipped"))
            log = run_dir / "check.log"
            log.write_text("ABCD: no potential dupes found\n")
            self.assertEqual(site_check_outcome(run_dir, Path("/source/file.mkv"), "ABC", log), "retry:site-check-incomplete")
            log.write_text("ABC: no potential dupes found\n")
            self.assertEqual(site_check_outcome(run_dir, Path("/source/file.mkv"), "ABC", log), "ready")
            with database_connection(database) as db:
                db.execute("UPDATE history_trackers SET status=?", ("failed",))
            log.write_text("Metadata service returned HTTP 401\n")
            self.assertTrue(site_check_outcome(run_dir, Path("/source/file.mkv"), "ABC", log).startswith("retry:"))
            log.write_text("ABC: HTTP 401 Unauthorized\n")
            self.assertEqual(site_check_outcome(run_dir, Path("/source/file.mkv"), "ABC", log), "failed:site-check-auth")
            with database_connection(database) as db:
                db.execute("UPDATE history_trackers SET status=?", ("dupe",))
            log.write_text("Found potential dupes on ABC\n")
            self.assertEqual(site_check_outcome(run_dir, Path("/source/file.mkv"), "ABC", log), "skipped:dupe")
            with database_connection(database) as db:
                db.execute("UPDATE history_trackers SET status=?", ("skipped",))
            log.write_text("Skipped due to specific tracker conditions: ABC\n")
            self.assertEqual(site_check_outcome(run_dir, Path("/source/file.mkv"), "ABC", log), "skipped:tracker-rules")

    def test_retries_only_safe_precheck_failures(self):
        self.assertTrue(tracker_result_is_retryable("retry:site-check-command"))
        self.assertFalse(tracker_result_is_retryable("skipped:dupe"))
        self.assertFalse(tracker_result_is_retryable("unknown:upload"))

    def test_retryable_precheck_does_not_become_a_terminal_tracker_state(self):
        state = {"AITHER": "claimed"}
        store_tracker_result(state, "AITHER", "retry:site-check-command")
        self.assertNotIn("AITHER", state)
        store_tracker_result(state, "AITHER", "skipped:dupe")
        self.assertEqual(state["AITHER"], "skipped:dupe")

    def test_tracker_lookup_with_empty_tracker_set_fails_closed(self):
        with patch("upload_assistant_auto_upload.qbit_json", return_value=[]):
            with self.assertRaises(RuntimeError):
                tracker_urls({"hash": "a" * 40}, "http://127.0.0.1")

    def test_history_status_includes_upload_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory) / "data"
            data.mkdir()
            database = data / "upload_assistant.sqlite3"
            with database_connection(database) as db:
                db.execute("CREATE TABLE history_items (id INTEGER, path TEXT, site_check INTEGER, infohash TEXT)")
                db.execute("CREATE TABLE history_trackers (item_id INTEGER, tracker TEXT, status TEXT)")
                db.execute("INSERT INTO history_items VALUES (1, ?, 0, ?)", ("/source/file.mkv", "a" * 40))
                db.execute("INSERT INTO history_trackers VALUES (1, ?, ?)", ("AITHER", "success"))
            self.assertEqual(history_status(Path(directory), Path("/source/file.mkv"), "AITHER", False), ("success", "a" * 40))

    def test_refuses_view_without_source_exclusions(self):
        filters = {
            "expr": "",
            "status": ["completed"],
            "excludeStatus": [],
            "categories": [],
            "excludeCategories": [],
            "tags": [],
            "excludeTags": [],
            "trackers": [],
            "excludeTrackers": [],
        }
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "qui.db"
            with database_connection(database) as db:
                db.execute("CREATE TABLE filter_views (name TEXT, filters TEXT)")
                db.execute("INSERT INTO filter_views VALUES (?, ?)", ("can upload", json.dumps(filters)))
            with self.assertRaises(RuntimeError):
                read_view(database, "can upload", ["source.example.test"])


if __name__ == "__main__":
    unittest.main()
