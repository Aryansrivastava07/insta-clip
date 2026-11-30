import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
import database
import application_store as store
import applications as jobs
import job_automation as automation


class ApplicationTests(unittest.TestCase):
    def test_board_import_profile_and_single_submission(self):
        jobs.save_profile(jobs.ApplicantSettings(profile={"First Name": "Asha"}, boards=["acme"],
                          role="designer", location="remote", submit=True), self.user)
        response = Mock()
        response.json.return_value = {"jobs": [
            {"id": 991, "title": "Product Designer", "location": {"name": "Remote"}},
            {"id": 992, "title": "Designer", "location": {"name": "London"}}]}
        with patch.object(automation.requests, "get", return_value=response):
            self.assertEqual(automation.import_boards(self.uid)["added"], 1)
            self.assertEqual(automation.import_boards(self.uid)["added"], 0)
        key = "gh-acme-991"
        question = {"label": "Given name", "name": "first_name", "required": True}
        store.modify(self.uid, lambda s: s["leads"][key].update(questions=[question]))
        def submit(lead, profile, claim):
            self.assertEqual(automation.form_answer(question, lead, profile), "Asha")
            self.assertTrue(claim())
            self.assertFalse(claim())
            return "confirmed"
        with patch.object(automation, "submit_form", side_effect=submit) as send:
            automation.apply_matches(self.uid, "2026-11-30")
            send.assert_not_called()
            store.modify(self.uid, lambda s: s.update(enabled=True))
            automation.apply_matches(self.uid, "2026-11-30")
            automation.apply_matches(self.uid, "2026-11-30")
            send.assert_called_once()
        self.assertEqual(store.read(self.uid)[1]["leads"][key]["status"], "Filed")

    def test_uncertain_submission_and_missing_answers(self):
        key = self.key
        def setup(s):
            s.update(enabled=True, automation={"boards":["acme"], "role":"designer", "submit":True})
            s["leads"][key].update(board="acme", board_open=True, board_job={"role":"Designer"},
                                   questions=[{"label":"Email", "required":True}])
        store.modify(self.uid, setup)
        def uncertain(lead, profile, claim):
            self.assertTrue(claim())
            raise TimeoutError()
        with patch.object(automation, "submit_form", side_effect=uncertain) as send:
            automation.apply_matches(self.uid, jobs.today())
            send.assert_not_called()
            store.modify(self.uid, lambda s: s.update(profile={"Email":"me@example.org"}))
            automation.apply_matches(self.uid, jobs.today())
            automation.apply_matches(self.uid, jobs.today())
            send.assert_called_once()
        self.assertEqual(store.read(self.uid)[1]["leads"][key]["status"], "Check confirmation")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, value in {"DB_PATH": Path(tmp.name) / "test.db", "DATA_DIR": Path(tmp.name),
                            "USE_PRISMA": False}.items():
            p = patch.object(database, name, value)
            p.start()
            self.addCleanup(p.stop)
        database.init_db()
        self.uid = database.db_create_user("tester", "hash")
        self.user = database.db_get_user_by_id(self.uid)
        self.post = "https://job-boards.greenhouse.io/acme/jobs/123"
        for code in ["a", "b"]:
            database.db_save_reel(self.uid, code, "https://instagram.com/reel/" + code, "acme",
                                  "Acme is hiring a designer. Apply here: " + self.post, "", "", "", "[]", None, "[]")
        jobs.discover(self.uid)
        self.key = next(iter(store.read(self.uid)[1]["leads"]))

    def test_dedup_answers_filing_and_export(self):
        lead = store.read(self.uid)[1]["leads"][self.key]
        self.assertEqual(set(lead["sources"]), {"a", "b"})
        question = {"label": "Notice period", "required": True}
        jobs.save_questions(self.uid, self.key, self.post, [question])
        jobs.edit(self.key, jobs.Edit(action="answer", label="Notice period", value="30 days", remember=True), self.user)
        state = store.read(self.uid)[1]
        self.assertEqual(state["profile"]["Notice period"], "30 days")
        self.assertEqual(jobs.next_action(state["leads"][self.key], state["profile"]), "Review draft")
        jobs.edit(self.key, jobs.Edit(action="filed", value="ABC", resume_version="v2"), self.user)
        jobs.discover(self.uid)
        state = store.read(self.uid)[1]
        self.assertFalse(jobs.due_leads(state, "2099-01-01"))
        self.assertEqual(jobs.rows(state, True)[1][8:10], ["ABC", "v2"])
        self.assertEqual(len(jobs.rows(state, False)), 1)
        other = database.db_create_user("other", "hash")
        self.assertFalse(jobs.snapshot(other, {"username": "other"})["leads"])

    def test_morning_catch_up_and_retry(self):
        now = datetime(2026, 11, 29, 10, tzinfo=jobs.IST)
        sync = Mock(return_value={"new_indexed": 1, "unavailable_chats": 0})
        store.modify(self.uid, lambda s: s.update(enabled=True, inbox_enabled=True, email="me@example.com"))
        with patch.object(jobs, "load_questions", return_value=[]), patch.object(jobs, "send_email") as send:
            send.side_effect = OSError()
            with self.assertRaises(OSError):
                jobs.tick(self.user, now, sync)
            self.assertIn("failed", store.read(self.uid)[1]["delivery"])
            store.modify(self.uid, lambda s: s["morning_run"].update(until=0))
            send.side_effect = None
            jobs.tick(self.user, now, sync)
            jobs.tick(self.user, now, sync)
            self.assertEqual(send.call_count, 2)
            self.assertEqual(sync.call_count, 1)
            self.assertIn("1 job application", send.call_args.args[1])

    def test_disabled_or_snoozed(self):
        sync = Mock()
        jobs.tick(self.user, datetime(2026, 11, 29, 10, tzinfo=jobs.IST), sync)
        sync.assert_not_called()
        jobs.edit(self.key, jobs.Edit(action="snooze"), self.user)
        self.assertEqual(jobs.due_leads(store.read(self.uid)[1], jobs.today()), [])
        jobs.edit(self.key, jobs.Edit(action="check"), self.user)
        self.assertIn("Check submission confirmation", jobs.digest_text(store.read(self.uid)[1], jobs.today()))

    def test_external_jobs_run_independently_and_morning_retry_deduplicates(self):
        now = datetime(2026, 11, 29, 23, tzinfo=jobs.IST)
        store.modify(self.uid, lambda s: s.update(enabled=True, inbox_enabled=True, email="me@example.com"))
        sync = Mock(return_value={"new_indexed": 1, "unavailable_chats": 0})
        with patch.object(jobs, "prepare"), patch.object(jobs, "send_email") as send:
            jobs.tick(self.user, now, sync, task="nightly")
            send.assert_not_called()
            morning = datetime(2026, 11, 30, 9, tzinfo=jobs.IST)
            jobs.tick(self.user, morning, sync, task="morning")
            jobs.tick(self.user, morning, sync, task="morning")
            send.assert_called_once()
            sync.assert_called_once()


    def test_paused_inbox_preserves_morning_digest(self):
        store.modify(self.uid, lambda s: s.update(enabled=True, email="me@example.com"))
        sync = Mock()
        with patch.object(jobs, "prepare"), patch.object(jobs, "send_email") as send:
            jobs.tick(self.user, datetime(2026, 11, 30, 9, tzinfo=jobs.IST), sync)
        sync.assert_not_called()
        send.assert_called_once()
        self.assertTrue(store.read(self.uid)[1]["last_email_at"])

    def test_links_escape_content_and_identify_job(self):
        state = store.read(self.uid)[1]
        state["leads"][self.key]["job"]["company"] = "<Company & Co>"
        with patch.dict(os.environ, {"APP_BASE_URL": "https://example.org/"}):
            text, html = jobs.digest_content(state, "2099-01-01")
        link = "https://example.org/#applications/" + self.key
        self.assertIn(link, text)
        self.assertIn('href="' + link + '"', html)
        self.assertIn("&lt;Company &amp; Co&gt;", html)

    def test_queued_test_uses_saved_recipient_and_preserves_digest_slot(self):
        store.modify(self.uid, lambda s: s.update(email="saved@example.com", morning_run={"done": "2026-11-30"}))
        with patch.dict(os.environ, {"JOB_SCHEDULER": "external", "EXTERNAL_EMAIL_ENABLED": "true",
                                     "JOB_WORKFLOW_TOKEN": ""}), patch.object(jobs, "send_email") as send:
            self.assertEqual(jobs.request_test_email(self.user)["test_state"], "queued")
            jobs.request_test_email(self.user)
            send.assert_not_called()
            jobs.process_test_email(self.uid)
            jobs.process_test_email(self.uid)
            send.assert_called_once()
            self.assertEqual(send.call_args.args[0], "saved@example.com")
            state = store.read(self.uid)[1]
            self.assertEqual(state["test_email"]["status"], "sent")
            self.assertEqual(state["last_email_kind"], "Test")
            self.assertEqual(state["morning_run"], {"done": "2026-11-30"})
