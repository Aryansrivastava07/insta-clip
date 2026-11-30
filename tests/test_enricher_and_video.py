import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
import auth
import database
import enricher
import main as app_main
import processor
import search


class EnricherAndVideoTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_dir = Path(tmp.name)
        for mod, attrs in [
            (database, {"DB_PATH": self.tmp_dir / "test.db", "DATA_DIR": self.tmp_dir, "USE_PRISMA": False}),
            (processor, {"TEMP_DIR": self.tmp_dir / "temp_media"}),
        ]:
            for name, value in attrs.items():
                p = patch.object(mod, name, value)
                p.start()
                self.addCleanup(p.stop)
        (self.tmp_dir / "temp_media").mkdir(parents=True, exist_ok=True)
        database.init_db()
        self.uid = database.db_create_user("alice", "hash")
        self.token = auth.create_access_token(self.uid, "alice")
        self.api = TestClient(app_main.app)

    def test_extract_urls_and_ssrf_guard(self):
        text = (
            "Check linktr.ee/careerhub and https://l.instagram.com/?u=https%3A%2F%2Fboards.greenhouse.io%2Facme%2Fjobs%2F42 "
            "or https://www.instagram.com/reel/AbCd/"
        )
        urls = enricher.extract_urls(text)
        self.assertEqual(urls, ["https://boards.greenhouse.io/acme/jobs/42", "https://linktr.ee/careerhub"])

        self.assertFalse(enricher.is_safe_public_url("http://127.0.0.1:8000/secret"))
        self.assertFalse(enricher.is_safe_public_url("http://localhost/admin"))
        self.assertFalse(enricher.is_safe_public_url("http://169.254.169.254/latest/meta-data/"))

    def test_natural_query_filters_employer_location_mode_and_skills(self):
        for code, mode, skill in [("one", "Remote", "Python"), ("two", "Hybrid", "Python"),
                                  ("three", "Remote", "Figma")]:
            database.db_save_reel(self.uid, code, "https://instagram.com/reel/" + code, "creator",
                                  f"Company: Acme | Role: Engineer | Location: Pune\n{mode}\nSkills: {skill}",
                                  "", "", "", "[]", None, "[]")
        with patch.object(search, "generate_embedding", return_value=[]):
            results = search.search_reels(self.uid, "Show me remote Python jobs at Acme in Pune")
        self.assertEqual([r["reel_id"] for r in results], ["one"])

    def test_crawl_url_and_search_attaches_links(self):
        mock_res = MagicMock()
        mock_res.ok = True
        mock_res.url = "https://example.org/careers"
        mock_res.headers = {"content-type": "text/html; charset=utf-8"}
        mock_res.text = (
            "<html><head><title>Acme Careers</title>"
            "<meta name='description' content='Hiring Python Engineers remote'></head>"
            "<body><a href='https://boards.greenhouse.io/acme/jobs/555'>Apply now</a>"
            "<p>Join our engineering team.</p></body></html>"
        )
        with patch.object(enricher, "is_safe_public_url", return_value=True), \
             patch.object(enricher.requests, "get", return_value=mock_res):
            crawled = enricher.crawl_url("https://example.org/careers")

        self.assertEqual(crawled["title"], "Acme Careers")
        self.assertIn("Hiring Python Engineers remote", crawled["description"])
        self.assertIn("https://boards.greenhouse.io/acme/jobs/555", crawled["links"])

        database.db_save_reel(
            self.uid,
            "ReelXYZ",
            "https://www.instagram.com/reel/ReelXYZ/",
            "creator",
            "See bio link",
            "Hiring summary",
            "Apply on our site",
            "Links: https://example.org/careers | https://boards.greenhouse.io/acme/jobs/555",
            '["jobs"]',
            None,
            "[]",
        )
        results = search.search_reels(self.uid, "")
        self.assertEqual(len(results), 1)
        self.assertIn("https://example.org/careers", results[0]["links"])
        self.assertIn("https://boards.greenhouse.io/acme/jobs/555", results[0]["links"])

    def test_video_stream_endpoint_requires_auth_and_serves_cached_mp4(self):
        database.db_save_reel(
            self.uid,
            "Vid123",
            "https://www.instagram.com/reel/Vid123/",
            "creator",
            "test",
            "summary",
            "transcript",
            "",
            "[]",
            None,
            "[]",
        )
        sample_mp4 = self.tmp_dir / "temp_media" / "stream_Vid123.mp4"
        sample_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom")

        self.assertEqual(self.api.get("/api/reels/Vid123/video").status_code, 401)
        res = self.api.get(f"/api/reels/Vid123/video?token={self.token}")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers.get("content-type"), "video/mp4")
        self.assertTrue(res.content.startswith(b"\x00\x00\x00\x18ftypmp42"))
