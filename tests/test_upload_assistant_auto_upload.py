import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

root = Path(__file__).resolve().parent
if not (root / "upload_assistant_auto_upload.py").is_file():
    root = root.parent
sys.path.insert(0, str(root))
from upload_assistant_auto_upload import build_ua_args, history_status, is_forbidden_source, parse_trackers, read_view, site_check_passed, validate_qbit_url, view_match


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
            with sqlite3.connect(database) as db:
                db.execute("CREATE TABLE filter_views (name TEXT, filters TEXT)")
                db.execute("INSERT INTO filter_views VALUES (?, ?)", ("can upload", json.dumps(filters)))
            self.assertEqual(read_view(database, "can upload", ["source.example.test"])["excludeTrackers"], ["source.example.test"])

    def test_site_check_passes_only_for_the_selected_tracker(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "check.log"
            log.write_text("AITHER: no potential dupes found\n")
            self.assertTrue(site_check_passed(log, "AITHER"))
            self.assertFalse(site_check_passed(log, "BHD"))
            log.write_text("AITHER: possible dupe found\n")
            self.assertFalse(site_check_passed(log, "AITHER"))

    def test_history_status_includes_upload_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory) / "data"
            data.mkdir()
            database = data / "upload_assistant.sqlite3"
            with sqlite3.connect(database) as db:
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
            with sqlite3.connect(database) as db:
                db.execute("CREATE TABLE filter_views (name TEXT, filters TEXT)")
                db.execute("INSERT INTO filter_views VALUES (?, ?)", ("can upload", json.dumps(filters)))
            with self.assertRaises(RuntimeError):
                read_view(database, "can upload", ["source.example.test"])


if __name__ == "__main__":
    unittest.main()
