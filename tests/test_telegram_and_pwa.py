import json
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
import application_store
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
        # Ensure Meta collector vars aren't leaking from environment
        for key in ("META_IG_ACCOUNT_ID", "META_APP_SECRET", "META_VERIFY_TOKEN", "META_IG_HANDLE"):
            if key in os.environ:
                p = patch.dict(os.environ, {key: ""})
                p.start()
                self.addCleanup(p.stop)

        database.init_db()
        self.uid = database.db_create_user("alice", "hash")
        app_main.app.dependency_overrides[get_current_user] = lambda: {
            "id": self.uid,
            "username": "alice",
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

    def test_pwa_manifest_and_sw(self):
        manifest_res = self.api.get("/manifest.webmanifest")
        self.assertEqual(manifest_res.status_code, 200)
        manifest = manifest_res.json()
        self.assertEqual(manifest["share_target"]["action"], "/")
        self.assertEqual(manifest["share_target"]["params"]["url"], "share_url")

        sw_res = self.api.get("/sw.js")
        self.assertEqual(sw_res.status_code, 200)
        self.assertEqual(sw_res.headers.get("service-worker-allowed"), "/")

    @patch.object(collector, "send_telegram_message")
    @patch.object(app_main, "generate_embedding", return_value=[0.1, 0.2])
    @patch.object(app_main, "extract_reel_metadata_and_video", return_value={"success": False, "video_path": None})
    @patch.object(applications, "load_questions", return_value=[])
    def test_telegram_link_share_reel_and_dedup(self, _mock_q, _mock_dl, _mock_emb, mock_reply):
        # Invalid webhook secret rejected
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
        self.assertEqual(len(shares), 2)  # 2 URLs in message 11, deduplicated on repeat delivery

        reels = database.db_get_user_reels(self.uid)
        self.assertTrue(any(r["reel_id"] == "AbCdEf123" for r in reels))
        self.assertTrue(mock_reply.called)

    @patch.object(app_main, "generate_embedding", return_value=[0.1, 0.2])
    @patch.object(app_main, "extract_reel_metadata_and_video", return_value={"success": False, "video_path": None})
    @patch.object(applications, "load_questions", return_value=[{"label": "Email", "name": "email", "type": "input_text", "required": True, "options": []}])
    @patch.object(app_main, "fetch_greenhouse_job_info", return_value={"company": "Acme", "role": "ML Intern", "location": "Remote", "how_to_apply": "https://boards.greenhouse.io/acme/jobs/999"})
    def test_index_shared_greenhouse_and_instagram_share_redirect(self, _mock_gh, _mock_q, _mock_dl, _mock_emb):
        # 1. Share a direct Greenhouse link via PWA / Add modal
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

        # 2. Share an Instagram /share/reel/... redirect URL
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
