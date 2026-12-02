import os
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
import media_text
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

    def test_extract_missing_isolates_engine_failures(self):
        with patch.object(media_text, "_speech", return_value="Hello founders"), \
             patch.object(media_text, "_screen", side_effect=RuntimeError("no tessdata")):
            out = media_text.extract_missing(Path("dummy.mp4"), speech=True, screen=True)
        self.assertEqual(out, {"transcript": "Hello founders"})

    def test_retry_transcript_and_mp4_upload_recovery(self):
        database.db_save_reel(
            self.uid,
            "Retry123",
            "https://www.instagram.com/reel/Retry123/",
            "creator",
            "Apply for Python role",
            "Hiring Python dev",
            "Transcript unavailable (AI processing error: 404 NOT_FOUND).",
            "On-screen text unavailable",
            "[]",
            None,
            "[]",
        )
        # Cached MP4 allows retry-transcript to recover speech + OCR without Gemini key
        cached = self.tmp_dir / "temp_media" / "stream_Retry123.mp4"
        cached.write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom")

        headers = {"Authorization": f"Bearer {self.token}"}
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}), \
             patch.object(app_main, "_enrich_with_web", return_value=([], [])), \
             patch.object(app_main, "extract_missing", return_value={"transcript": "Spoken audio text", "on_screen_text": "Apply by Friday"}):
            res = self.api.post("/api/reels/Retry123/retry-transcript", headers=headers)
        self.assertEqual(res.status_code, 200)
        saved = next(r for r in database.db_get_user_reels(self.uid) if r["reel_id"] == "Retry123")
        self.assertEqual(saved["transcript"], "Spoken audio text")
        self.assertIn("Apply by Friday", saved["on_screen_text"])

        # Non-MP4 upload is rejected
        bad = self.api.post("/api/reels/Retry123/media-text", headers=headers, content=b"not-an-mp4")
        self.assertEqual(bad.status_code, 422)

        # Valid MP4 upload updates only recovered fields and preserves existing usable transcript
        with patch.object(app_main, "extract_missing", return_value={"transcript": "No speech detected.", "on_screen_text": "Slide title: Backend Intern"}):
            ok = self.api.post(
                "/api/reels/Retry123/media-text",
                headers=headers,
                content=b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom",
            )
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["updated"], ["on_screen_text"])
        saved2 = next(r for r in database.db_get_user_reels(self.uid) if r["reel_id"] == "Retry123")
        self.assertEqual(saved2["transcript"], "Spoken audio text")
        self.assertEqual(saved2["on_screen_text"], "Slide title: Backend Intern")

    def test_fetch_instagram_embed_context_extracts_video_url_and_oembed(self):
        embed_resp = MagicMock(
            ok=True,
            text='<div class="Caption">nn__nitish BMW hiring</div>'
                 '<a href="https://instagram.com/nn__nitish/?utm_source=ig_embed"></a>'
                 '\\"video_url\\":\\"https:\\\\\\/\\\\\\/cdn.example.com\\\\\\/clip.mp4?a=1\\u0026b=2\\"',
        )
        oembed_resp = MagicMock(
            ok=True,
            json=lambda: {"title": "BMW MASS HIRING ALERT", "author_name": "nn__nitish", "thumbnail_url": "https://cdn.example.com/t.jpg"},
        )
        with patch.object(enricher.requests, "get", side_effect=[embed_resp, oembed_resp]) as fetch:
            ctx = enricher.fetch_instagram_embed_context("https://www.instagram.com/reel/Df935_ehwH6/")
        self.assertNotIn("User-Agent", fetch.call_args_list[0].kwargs.get("headers", {}))
        self.assertEqual(ctx["creator"], "nn__nitish")
        self.assertEqual(ctx["video_url"], "https://cdn.example.com/clip.mp4?a=1&b=2")
        self.assertEqual(ctx["thumbnail"], "https://cdn.example.com/t.jpg")

    def test_download_rejects_html_returned_in_place_of_media(self):
        target = self.tmp_dir / "reel.mp4"
        response = MagicMock(status_code=200)
        response.__enter__.return_value = response
        response.iter_content.return_value = [b"<html>Sign in to Instagram</html>"]
        with patch.object(processor, "is_safe_public_url", return_value=True), \
             patch.object(processor.requests, "get", return_value=response):
            self.assertFalse(processor._download_embed_video("https://media.cdninstagram.com/reel", target))
        self.assertFalse(target.exists())

    def test_search_parses_reordered_attributes_and_keeps_page_evidence(self):
        results = MagicMock(ok=True, url="https://html.duckduckgo.com/html/",
                            text="<a href='//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.org%2Fjobs' class='result__a'>Jobs</a>")
        page = {"title": "Jobs", "url": "https://example.org/jobs", "description": "Careers",
                "snippet": "Applications close on Friday."}
        with patch.object(enricher.requests, "get", return_value=results), \
             patch.object(enricher, "is_safe_public_url", return_value=True), \
             patch.object(enricher, "crawl_url", return_value=page) as crawl:
            pages = enricher.search_and_crawl_web("engineering jobs")
        crawl.assert_called_once_with(page["url"], max_chars=1500)
        self.assertIn(page["snippet"], processor._format_crawled_context(pages, []))

    def test_video_versions_in_embed_can_supply_missing_mp4(self):
        source = 'https://media.cdninstagram.com/clip.mp4?x=1&y=2'
        html = '{"video_versions": [{"width": 720, "url": "' + source.replace("&", "&amp;") + '"}]}'
        with patch.object(enricher.requests, "get", side_effect=[
            MagicMock(ok=True, text=html), MagicMock(ok=True, json=lambda: {"title": "Demo", "author_name": "creator"})
        ]):
            self.assertEqual(enricher.fetch_instagram_embed_context("https://instagram.com/reel/demo/")["video_url"], source)
