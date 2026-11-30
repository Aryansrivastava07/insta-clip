import hashlib
import hmac
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
import collector
import database
from auth import get_current_user


class CollectorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, value in {"DB_PATH": Path(tmp.name)/"test.db", "DATA_DIR": Path(tmp.name), "USE_PRISMA": False}.items():
            cfg = patch.object(database, name, value)
            cfg.start()
            self.addCleanup(cfg.stop)
        env = patch.dict(os.environ, META_APP_SECRET="test-secret", META_VERIFY_TOKEN="verify",
                         META_IG_ACCOUNT_ID="20", META_IG_HANDLE="collector")
        env.start()
        self.addCleanup(env.stop)
        database.init_db()
        self.uid = database.db_create_user("alice", "hash")
        self.bob = database.db_create_user("bob", "hash")
        app = FastAPI()
        app.include_router(collector.router)
        app.dependency_overrides[get_current_user] = lambda: {"id": self.uid}
        self.api = TestClient(app)

    def deliver(self, sender, message, stamp=None, recipient="20", signed=True):
        body = json.dumps({"object":"instagram","entry":[{"id":"20","messaging":[{
            "sender":{"id":sender}, "recipient":{"id":recipient}, "timestamp":stamp or int(time.time()*1000),
            "message":message}]}]}).encode()
        sig = hmac.new(b"test-secret", body, hashlib.sha256).hexdigest() if signed else "x"
        return self.api.post("/webhooks/instagram", content=body, headers={"X-Hub-Signature-256":"sha256="+sig})

    def link(self, sender):
        code = self.api.post("/api/collector/code").json()["code"]
        self.deliver(sender, {"mid":"code"+sender, "text":code}).raise_for_status()
        self.assertEqual(self.api.get("/api/collector").json()["candidate"],sender)
        return self.api.post("/api/collector/confirm",json={"sender":sender})

    def test_delivery_isolation_and_retries(self):
        self.link("101").raise_for_status()
        msg = {"mid":"message-a","attachments":[{"type":"ig_reel","payload":{"title":"First","url":"https://example.com/video"}}]}
        for _ in range(2):
            self.deliver("101", msg).raise_for_status()
        self.assertEqual(len(self.api.get("/api/collector").json()["shares"]),1)
        self.uid = self.bob
        self.assertEqual(self.link("101").status_code,409)
        self.assertEqual(self.api.get("/api/collector").json()["shares"],[])
        self.link("102").raise_for_status()
        self.deliver("102",{"mid":"message-b","is_unsupported":True}).raise_for_status()
        self.api.delete("/api/collector/link").raise_for_status()
        self.deliver("102",{"mid":"later","text":"https://instagram.com/reel/example/"}).raise_for_status()
        self.assertEqual(len(self.api.get("/api/collector").json()["shares"]),1)

    def test_signatures_expiry_and_recipient(self):
        self.assertEqual(self.api.get("/webhooks/instagram",params={"hub.mode":"subscribe","hub.verify_token":"verify","hub.challenge":"123"}).text,"123")
        self.assertEqual(self.api.get("/webhooks/instagram").status_code,403)
        code = self.api.post("/api/collector/code").json()["code"]
        msg = {"mid":"m","text":code}
        self.assertEqual(self.deliver("101",msg,signed=False).status_code,403)
        self.deliver("101",msg,recipient="wrong").raise_for_status()
        collector.sql("UPDATE collector_links SET expires=0 WHERE user_id=$1",self.uid)
        self.deliver("101",msg).raise_for_status()
        self.assertFalse(self.api.get("/api/collector").json()["candidate"])
        self.assertEqual(self.api.post("/api/collector/confirm",json={"sender":"101"}).status_code,409)
