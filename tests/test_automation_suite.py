import base64
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
import application_store as store
import applications as apps_mod
import auth
import database
import job_crawler as crawler
import main as app_main
import referrals
import resume_manager


class AutomationSuiteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_dir = Path(tmp.name)
        for name, value in {
            "DB_PATH": self.tmp_dir / "test.db",
            "DATA_DIR": self.tmp_dir,
            "USE_PRISMA": False,
        }.items():
            p = patch.object(database, name, value)
            p.start()
            self.addCleanup(p.stop)
        env = patch.dict(os.environ, {"GEMINI_API_KEY": "", "JOB_SCHEDULER": "external"})
        env.start()
        self.addCleanup(env.stop)
        database.init_db()
        self.uid = database.db_create_user("asha", "hash")
        self.user = database.db_get_user_by_id(self.uid)
        app_main.app.dependency_overrides[auth.get_current_user] = lambda: self.user
        self.addCleanup(app_main.app.dependency_overrides.clear)
        self.api = TestClient(app_main.app)

    def test_hiring_email_extractor_and_role_aliases(self):
        text = "Contact noreply@example.com or sentry@sentry.io. Apply to talent@neuralcraft.ai or team@neuralcraft.ai."
        self.assertEqual(crawler.extract_hiring_email(text), "talent@neuralcraft.ai")
        self.assertTrue(crawler.role_matches("SDE", "Software Engineer - Backend"))
        self.assertTrue(crawler.role_matches("AI Developer", "Machine Learning Engineer (LLM)"))

    def test_new_ats_probers_and_himalayas_forum(self):
        workable_res = Mock(ok=True)
        workable_res.json.return_value = {
            "jobs": [{"title": "Backend Python Engineer", "city": "Bengaluru", "country": "India", "shortcode": "ABC123"}]
        }
        with patch.object(crawler.requests, "get", return_value=workable_res):
            items = crawler._probe_workable("acme", "Python", "Bengaluru")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["url"], "https://apply.workable.com/acme/j/ABC123/")

        himalayas_res = Mock(ok=True)
        himalayas_res.raise_for_status = Mock()
        himalayas_res.json.return_value = {
            "jobs": [{
                "title": "Python AI Engineer",
                "companyName": "OrbitAI",
                "locationRestrictions": [],
                "applicationLink": "https://orbitai.example/apply",
                "categories": ["Python", "AI"],
                "seniority": ["Entry-level"],
                "employmentType": "Full Time",
                "description": "Send resume to careers@orbitai.example to apply for Python FastAPI role.",
            }]
        }

        requests_seen = []

        def fake_get(url, **kwargs):
            requests_seen.append((url, kwargs))
            if "himalayas.app" in url:
                return himalayas_res
            raise crawler.requests.RequestException("offline")

        with patch.object(crawler.requests, "get", side_effect=fake_get), \
             patch.object(crawler, "resolve_direct_posting", side_effect=lambda u: u):
            report = crawler.fetch_daily_forum_jobs(
                {"role": "Python Engineer", "location": "Remote"},
                profile_skills="FastAPI",
                resume_text="Built FastAPI microservices in Python",
            )
        self.assertEqual(report["forums_checked"], 1)
        self.assertEqual(len(report["jobs"]), 1)
        self.assertEqual(report["jobs"][0]["contact_email"], "")
        himalayas_call = next(kwargs for url, kwargs in requests_seen if "himalayas.app" in url)
        self.assertEqual(himalayas_call["params"]["country"], "IN")
        self.assertEqual(himalayas_call["params"]["seniority"], "Entry-level")

    def test_himalayas_rejects_non_india_senior_and_expired_listings(self):
        forum = next(source for source in crawler.JOB_FORUMS if source.name == "Himalayas")
        response = Mock()
        response.json.return_value = {"jobs": [
            {"title":"Entry role", "companyName":"IndiaCo", "locationRestrictions":[],
             "seniority":["Entry-level"], "applicationLink":"https://himalayas.app/jobs/entry"},
            {"title":"Senior role", "companyName":"IndiaCo", "locationRestrictions":["India"],
             "seniority":["Senior"], "applicationLink":"https://himalayas.app/jobs/senior"},
            {"title":"Foreign role", "companyName":"AwayCo", "locationRestrictions":["United States"],
             "seniority":["Entry-level"], "applicationLink":"https://himalayas.app/jobs/foreign"},
            {"title":"Expired role", "companyName":"OldCo", "locationRestrictions":[],
             "seniority":["Entry-level"], "expiryDate":1,
             "applicationLink":"https://himalayas.app/jobs/expired"},
        ]}
        parsed = crawler._parse_forum_payload(forum, response)
        self.assertEqual([item["title"] for item in parsed], ["Entry role"])

    def test_docx_resume_upload_parse_download_and_profile_autofill(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                "<w:body>"
                "<w:p><w:r><w:t>Asha Rao</w:t></w:r></w:p>"
                "<w:p><w:r><w:t>Bengaluru | asha.rao@gmail.com | +91 9876543210 | linkedin.com/in/asharao</w:t></w:r></w:p>"
                "<w:p><w:r><w:t>Senior Python Backend Engineer with 4+ years experience in FastAPI, PostgreSQL, Docker, AWS.</w:t></w:r></w:p>"
                "</w:body></w:document>"
            )
            zf.writestr("word/document.xml", xml)

        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        res = self.api.post(
            "/api/applications/resume/upload",
            json={
                "filename": "Asha_Resume.docx",
                "mime_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "content_b64": b64,
            },
        )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["profile"]["First Name"], "Asha")
        self.assertEqual(body["profile"]["Last Name"], "Rao")
        self.assertEqual(body["profile"]["Email"], "asha.rao@gmail.com")
        self.assertIn("Python", body["parsed_resume"]["skills"])
        self.assertIn("FastAPI", body["parsed_resume"]["skills"])
        self.assertIn("Backend Engineer", body["parsed_resume"]["target_roles"])
        self.assertEqual(body["resume_file"]["filename"], "Asha_Resume.docx")

        dl = self.api.get("/api/applications/resume/download")
        self.assertEqual(dl.status_code, 200)
        self.assertEqual(dl.content, buf.getvalue())

    def test_linkedin_referral_search_and_1click_drafts(self):
        store.modify(self.uid, lambda s: s.update(
            profile={"First Name": "Asha", "Last Name": "Rao", "LinkedIn Profile": "https://linkedin.com/in/asharao",
                     "Resume": "Python FastAPI engineer"},
            parsed_resume={"name": "Asha Rao", "skills": ["Python", "FastAPI", "PostgreSQL"]},
            leads={
                "job-1": {
                    "id": "job-1",
                    "sources": {},
                    "posting": "https://jobs.lever.co/orbit/123",
                    "status": "Open",
                    "job": {"company": "OrbitAI", "role": "Backend Python Engineer", "location": "Remote"},
                    "answers": {},
                    "questions": [],
                    "snooze": "",
                    "applied": "",
                    "confirmation": "",
                    "resume": "",
                }
            },
        ))

        ddg_hr_html = (
            '<html><body>'
            '<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.linkedin.com%2Fin%2Fpriya-sharma-hr%2F">Priya Sharma - Technical Recruiter - OrbitAI | LinkedIn</a>'
            '<div class="result__snippet">Talent Acquisition Lead at OrbitAI hiring engineers.</div>'
            '</body></html>'
        )
        ddg_sr_html = (
            '<html><body>'
            '<a class="result__a" href="https://www.linkedin.com/in/rohan-mehta-eng/">Rohan Mehta - Staff Backend Engineer - OrbitAI | LinkedIn</a>'
            '<div class="result__snippet">Staff Engineer building Python systems at OrbitAI.</div>'
            '</body></html>'
        )

        def fake_ddg(url, params=None, **kwargs):
            q = (params or {}).get("q", "")
            text = ddg_hr_html if "Recruiter" in q else ddg_sr_html
            return Mock(ok=True, text=text)

        with patch.object(referrals.requests, "get", side_effect=fake_ddg):
            res = self.api.post("/api/applications/job-1/referrals", json={})
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(len(data["contacts"]), 2)
        self.assertEqual(data["contacts"][0]["name"], "Priya Sharma")
        self.assertEqual(data["contacts"][0]["category"], "HR / Recruiter")
        self.assertEqual(data["contacts"][1]["name"], "Rohan Mehta")
        self.assertEqual(data["contacts"][1]["category"], "Senior / Team")
        self.assertIn("Hi Priya,", data["dm_message"])
        self.assertLessEqual(len(data["connection_note"]), 295)

        # Switching selected contact personalizes message without hitting DDG again
        res2 = self.api.post("/api/applications/job-1/referrals", json={"contact_index": 1})
        self.assertEqual(res2.status_code, 200)
        self.assertIn("Hi Rohan,", res2.json()["dm_message"])

    def test_manual_and_auto_email_application_with_resume_attachment(self):
        resume_b64 = base64.b64encode(b"%PDF-1.4 sample resume content").decode("ascii")
        store.modify(self.uid, lambda s: s.update(
            enabled=True,
            automation={"role": "Python Engineer", "skills": "FastAPI", "location": "Remote", "auto_email_apply": True, "email_recipient": "hiring@orbitai.example"},
            smtp={"host": "smtp.gmail.com", "port": 587, "user": "asha@gmail.com", "password": "app-password", "from_email": "asha@gmail.com"},
            profile={"First Name": "Asha", "Last Name": "Rao", "Email": "asha@gmail.com", "Resume": "Python FastAPI engineer"},
            parsed_resume={"name": "Asha Rao", "skills": ["Python", "FastAPI"], "summary": "4 yrs building Python APIs."},
            resume_file={"filename": "Asha_CV.pdf", "mime_type": "application/pdf", "size": 30, "content_b64": resume_b64},
            leads={
                "lead-auto": {
                    "id": "lead-auto",
                    "sources": {},
                    "posting": "https://orbitai.example/jobs/1",
                    "contact_email": "hiring@orbitai.example",
                    "status": "Open",
                    "job": {"company": "OrbitAI", "role": "Python Engineer", "location": "Remote"},
                    "answers": {},
                    "questions": [],
                    "snooze": "",
                    "applied": "",
                    "confirmation": "",
                    "resume": "",
                }
            },
        ))

        store.modify(self.uid, lambda s: s["leads"]["lead-auto"].update(verification={"status":"Open", "official_application_url":"https://orbitai.example/jobs/1"}))
        state = store.read(self.uid)[1]
        version = apps_mod.review_version(state, state["leads"]["lead-auto"])
        self.api.post("/api/applications/lead-auto/edit", json={"action":"review", "review_version":version, "label":"Eligible", "value":"Checked listed skills and current resume."}).raise_for_status()
        sent_messages = []

        class FakeSMTP:
            def __init__(self, *args, **kwargs):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def starttls(self, **kwargs):
                pass
            def login(self, u, p):
                pass
            def send_message(self, msg):
                sent_messages.append(msg)

        with patch.object(resume_manager, "_IPv4SMTP", FakeSMTP):
            sent_count = resume_manager.auto_email_prospects(self.uid, "2026-12-03")
            # Second call deduplicates and sends 0
            sent_again = resume_manager.auto_email_prospects(self.uid, "2026-12-03")

        self.assertEqual(sent_count, 1)
        self.assertEqual(sent_again, 0)
        self.assertEqual(len(sent_messages), 1)
        msg = sent_messages[0]
        self.assertEqual(msg["To"], "hiring@orbitai.example")
        attachments = list(msg.iter_attachments())
        self.assertEqual(len(attachments), 1)
        self.assertEqual(attachments[0].get_filename(), "Asha_CV.pdf")

        lead = store.read(self.uid)[1]["leads"]["lead-auto"]
        self.assertEqual(lead["status"], "Filed")
        self.assertEqual(lead["confirmation"], "Auto-emailed hiring@orbitai.example")

    def test_external_runner_queues_email_on_errno_101_and_sends_later(self):
        resume_b64 = base64.b64encode(b"%PDF-1.4 resume").decode("ascii")
        store.modify(self.uid, lambda s: s.update(
            smtp={"host": "smtp.gmail.com", "port": 587, "user": "asha@gmail.com", "password": "pw", "from_email": "asha@gmail.com"},
            profile={"First Name": "Asha", "Email": "asha@gmail.com", "Resume": "Python engineer"},
            resume_file={"filename": "Asha.pdf", "mime_type": "application/pdf", "size": 15, "content_b64": resume_b64},
            leads={
                "lead-q": {
                    "id": "lead-q",
                    "sources": {},
                    "posting": "",
                    "status": "Open",
                    "job": {"company": "Company unspecified", "role": "Software Engineer 1", "location": "Remote"},
                    "answers": {},
                    "questions": [],
                    "snooze": "",
                    "applied": "",
                    "confirmation": "",
                    "resume": "",
                }
            },
        ))

        # Test updating company inline
        edit_res = self.api.post("/api/applications/lead-q/edit", json={"action": "company", "value": "Stripe"})
        self.assertEqual(edit_res.status_code, 200)
        self.assertEqual(store.read(self.uid)[1]["leads"]["lead-q"]["job"]["company"], "Stripe")

        # Simulate Render Free Tier Errno 101 network block during direct send -> should queue for external runner
        with patch.dict(os.environ, {"JOB_SCHEDULER": "external", "JOB_WORKFLOW_TOKEN": ""}), \
             patch.object(apps_mod, "send_application_email", side_effect=OSError(101, "Network is unreachable")):
            res = self.api.post("/api/applications/lead-q/send-email", json={
                "to_email": "jobs@stripe.com",
                "subject": "Application for Software Engineer 1",
                "body": "Hello Stripe team, please find my resume attached.",
            })
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["status"], "queued")
        queued_lead = store.read(self.uid)[1]["leads"]["lead-q"]
        self.assertEqual(queued_lead["queued_email"]["to_email"], "jobs@stripe.com")

        # Now external runner (GitHub Actions) processes queued email
        sent_msgs = []
        class FakeSMTP:
            def __init__(self, *a, **kw): pass
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def starttls(self, **kw): pass
            def login(self, u, p): pass
            def send_message(self, msg): sent_msgs.append(msg)

        with patch.object(resume_manager, "_IPv4SMTP", FakeSMTP):
            sent = resume_manager.process_queued_application_emails(self.uid)
        self.assertEqual(sent, 1)
        self.assertEqual(len(sent_msgs), 1)
        done_lead = store.read(self.uid)[1]["leads"]["lead-q"]
        self.assertEqual(done_lead["status"], "Filed")
        self.assertNotIn("queued_email", done_lead)
