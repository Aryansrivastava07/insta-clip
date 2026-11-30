import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
import applications
import collector
import database
import main as app_main
from auth import get_current_user


class TelegramAndPwaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_dir = Path(tmp.name)
        for name, value in {"DB_PATH": self.tmp_dir / "test.db", "DATA_DIR": self.tmp_dir, "USE_PRISMA": False}.items():
            cfg = patch.object(database, name, value)
            cfg.start()
            self.addCleanup(cfg.stop)
        env = patch.dict(
            os.environ,
            TELEGRAM_BOT_TOKEN="123456:TEST-TOKEN",
            TELEGRAM_BOT_HANDLE="instaclip_test_bot",
            TELEGRAM_WEBHOOK_SECRET="tg-secret",
            JOB_SCHEDULER="external",
        )
        env.start()
        self.addCleanup(env.stop)

        database.init_db()
        self.uid = database.db_create_user("alice", "hash")
        self.bob = database.db_create_user("bob", "hash")
        self.active_uid = self.uid
        app_main.app.dependency_overrides[get_current_user] = lambda: {
            "id": self.active_uid,
            "username": "alice" if self.active_uid == self.uid else "bob",
            "ig_session_id": None,
            "gemini_api_key": None,
        }
        self.addCleanup(app_main.app.dependency_overrides.clear)
        self.api = TestClient(app_main.app)

    def send_tg(self, chat_id, text, msg_id=1, secret="tg-secret", entities=None):
        msg = {
            "message_id": msg_id,
            "chat": {"id": chat_id, "type": "private"},
            "date": int(time.time()),
            "text": text,
        }
        if entities:
            msg["entities"] = entities
        return self.api.post(
            "/webhooks/telegram",
            json={"update_id": msg_id, "message": msg},
            headers={"X-Telegram-Bot-Api-Secret-Token": secret},
        )

    def test_pwa_manifest_sw_and_removed_insta_bot(self):
        manifest_res = self.api.get("/manifest.webmanifest")
        self.assertEqual(manifest_res.status_code, 200)
        manifest = manifest_res.json()
        self.assertEqual(manifest["share_target"]["action"], "/")
        self.assertEqual(manifest["share_target"]["params"]["url"], "share_url")

        sw_res = self.api.get("/sw.js")
        self.assertEqual(sw_res.status_code, 200)
        self.assertEqual(sw_res.headers.get("service-worker-allowed"), "/")

        # Meta Instagram webhook and old IG sync are removed
        self.assertEqual(self.api.get("/webhooks/instagram").status_code, 404)
        self.assertEqual(self.api.post("/webhooks/instagram", json={}).status_code, 404)
        self.assertEqual(self.api.post("/api/reels/sync").status_code, 410)

    @patch.object(collector, "send_telegram_message")
    @patch.object(app_main, "_enrich_with_web", return_value=([], []))
    @patch.object(app_main, "generate_embedding", return_value=[0.1, 0.2])
    @patch.object(app_main, "extract_reel_metadata_and_video", return_value={"success": False, "video_path": None})
    @patch.object(applications, "load_questions", return_value=[])
    def test_telegram_link_isolation_expiry_unlink_and_dedup(self, _mock_q, _mock_dl, _mock_emb, _mock_web, mock_reply):
        self.assertEqual(self.send_tg(777, "/start", secret="wrong").status_code, 403)

        info = self.api.get("/api/collector").json()
        self.assertTrue(info["telegram_configured"])
        self.assertEqual(info["channel"], "telegram")
        self.assertEqual(info["telegram_handle"], "instaclip_test_bot")

        code = self.api.post("/api/collector/code").json()["code"]
        self.send_tg(777, f"/start {code}", msg_id=10).raise_for_status()

        state = self.api.get("/api/collector").json()
        self.assertEqual(state["candidate"], "tg:777")
        self.api.post("/api/collector/confirm", json={"sender": "tg:777"}).raise_for_status()

        # Share an Instagram reel with job text; duplicate message_id should only index once
        reel_msg = "Backend Engineer role at Acme! Apply at https://boards.greenhouse.io/acme/jobs/123 https://www.instagram.com/reel/AbCdEf123/?igsh=xyz"
        for _ in range(2):
            self.send_tg(777, reel_msg, msg_id=11).raise_for_status()

        shares = self.api.get("/api/collector").json()["shares"]
        self.assertEqual(len(shares), 2)
        reels = database.db_get_user_reels(self.uid)
        self.assertTrue(any(r["reel_id"] == "AbCdEf123" for r in reels))
        self.assertTrue(mock_reply.called)

        # Bob cannot steal Alice's linked Telegram chat 777
        self.active_uid = self.bob
        bob_code = self.api.post("/api/collector/code").json()["code"]
        self.send_tg(777, bob_code, msg_id=12).raise_for_status()
        self.assertEqual(self.api.post("/api/collector/confirm", json={"sender": "tg:777"}).status_code, 409)
        self.assertEqual(self.api.get("/api/collector").json()["shares"], [])

        # Expiry blocks linking
        collector.sql("UPDATE collector_links SET expires=0 WHERE user_id=$1", self.bob)
        self.send_tg(888, bob_code, msg_id=13).raise_for_status()
        self.assertFalse(self.api.get("/api/collector").json()["candidate"])
        self.assertEqual(self.api.post("/api/collector/confirm", json={"sender": "tg:888"}).status_code, 409)

        # Alice unlinking stops new shares from being stored
        self.active_uid = self.uid
        self.api.delete("/api/collector/link").raise_for_status()
        self.send_tg(777, "https://www.instagram.com/reel/IgnoredAfterUnlink/", msg_id=14).raise_for_status()
        self.assertEqual(len(self.api.get("/api/collector").json()["shares"]), 2)

    @patch.object(app_main, "_enrich_with_web", return_value=([], []))
    @patch.object(app_main, "generate_embedding", return_value=[0.1, 0.2])
    @patch.object(app_main, "extract_reel_metadata_and_video", return_value={"success": False, "video_path": None})
    @patch.object(applications, "load_questions", return_value=[{"label": "Email", "name": "email", "type": "input_text", "required": True, "options": []}])
    @patch.object(app_main, "fetch_greenhouse_job_info", return_value={"company": "Acme", "role": "ML Intern", "location": "Remote", "how_to_apply": "https://boards.greenhouse.io/acme/jobs/999"})
    def test_index_shared_greenhouse_and_instagram_share_redirect(self, _mock_gh, _mock_q, _mock_dl, _mock_emb, _mock_web):
        res = self.api.post(
            "/api/reels/index-shared",
            json={"url": "https://boards.greenhouse.io/acme/jobs/999", "title": "ML Intern at Acme"},
        )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["kind"], "job_share")
        self.assertTrue(body["job_discovered"])

        apps = self.api.get("/api/applications").json()
        self.assertTrue(any(lead["posting"] == "https://boards.greenhouse.io/acme/jobs/999" for lead in apps["leads"]))

        mock_resp = MagicMock()
        mock_resp.url = "https://www.instagram.com/reel/Zyx987WvU/"
        with patch.object(app_main.requests, "get", return_value=mock_resp):
            res2 = self.api.post(
                "/api/reels/index-shared",
                json={"text": "Check this reel https://www.instagram.com/share/reel/BAL123abc"},
            )
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res2.json()["reel_id"], "Zyx987WvU")
        self.assertEqual(res2.json()["kind"], "reel")
