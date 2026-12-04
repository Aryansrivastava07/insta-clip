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
import job_crawler as crawler
import career_jobs


class ApplicationTests(unittest.TestCase):
    def test_hosted_board_keeps_requirements_beyond_intro_for_ranking(self):
        board = "https://job-boards.greenhouse.io/acme"
        intro = '&lt;div class="content-intro"&gt;About our company&lt;/div&gt;'
        payload = {"jobs": [{"title": "Backend Engineer", "absolute_url": board + "/jobs/123",
                             "content": intro + "&lt;p&gt;" + "Build services. " * 80 + "Rust&lt;/p&gt;",
                             "location": {"name": "Remote"}}]}
        with patch.object(career_jobs.requests, "get", return_value=Mock(json=lambda: payload)):
            items, pages, _ = career_jobs.crawl_career_sites({"career_sites": [board]})
        self.assertEqual(pages, 1)
        self.assertNotIn("About our company", items[0]["excerpt"])
        self.assertNotIn("Rust", items[0]["excerpt"])
        self.assertEqual(len(career_jobs.rank_matches(items, {"skills": "Rust"}, {})), 1)

    def test_career_index_traversal_and_profile_rematch(self):
        start = "https://employer.example/careers"
        listing = "https://employer.example/openings"
        posting = "https://ats.example/jobs/123"
        detail = {"url": posting, "structured": [{"@graph": [
            {"@type": "JobPosting", "title": "Python Engineer", "hiringOrganization": {"name": "Example"},
             "url": posting + "?utm_source=careers", "description": "Build Python and SQL services",
             "jobLocationType": "TELECOMMUTE"},
            {"@type": "JobPosting", "title": "Old Python Engineer", "url": "/jobs/expired",
             "validThrough": "2020-01-03", "jobLocationType": "TELECOMMUTE"}]}]}
        pages = {start: {"url": start, "anchors": [("/openings", "Current openings")]},
                 listing: {"url": listing, "anchors": [(start, "Careers"), (posting, "Python Engineer")]},
                 posting: detail}
        prefs = jobs.ApplicantSettings(profile={"Resume": "Python Engineer experienced in SQL"},
                                      role="Engineer", skills="Python, SQL", location="Remote", career_sites=[start])
        jobs.save_profile(prefs, self.user)
        with patch.object(career_jobs, "search_and_crawl_web", return_value=[]), \
             patch.object(career_jobs, "crawl_url", side_effect=lambda url, **kw: pages[url]) as fetch:
            report = jobs.import_career_jobs(self.uid)
            self.assertEqual((fetch.call_count, report["pages"], report["indexed"], report["added"]), (3, 3, 2, 1))
            self.assertEqual(jobs.import_career_jobs(self.uid)["added"], 0)
        openings = jobs.recent_openings()
        self.assertEqual([j["posting"] for j in openings], [posting])
        matched = next(v for v in store.read(self.uid)[1]["leads"].values() if v.get("match_rank"))
        self.assertIn("sql", matched["match_reasons"])
        other = database.db_create_user("second", "hash")
        second_user = database.db_get_user_by_id(other)
        jobs.save_profile(jobs.ApplicantSettings(profile={}, role="Designer"), second_user)
        self.assertFalse(jobs.queue(second_user)["leads"])
        jobs.save_profile(jobs.ApplicantSettings(profile={"Resume": "Python Engineer"}), second_user)
        self.assertEqual(len(jobs.queue(second_user)["leads"]), 1)
        self.assertNotIn("Resume", openings[0])

    def test_first_recipient_can_receive_dashboard_only_digest(self):
        now = datetime.now(jobs.IST)
        store.modify(self.uid, lambda s: s.update(enabled=True))
        with patch.object(jobs, "smtp_ready", return_value=True), patch.object(jobs, "send_email") as send:
            jobs.tick(self.user, now, None, task="morning")
            send.assert_not_called()
            jobs.preferences(jobs.Preferences(enabled=True, email="test@example.org"), self.user)
            jobs.tick(self.user, now, None, task="morning")
            jobs.tick(self.user, now, None, task="morning")
            send.assert_called_once()

    def approve(self, key):
        store.modify(self.uid, lambda s: s.setdefault("profile", {}).update(Resume="Verified applicant resume"))
        state = store.read(self.uid)[1]
        jobs.edit(key, jobs.Edit(action="review", review_version=jobs.review_version(state, state["leads"][key]), label="Eligible", value="Reviewed posting and candidate evidence."), self.user)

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
        self.approve(key)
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
                                   verification={"status":"Open", "official_application_url":self.post,
                                                 "requisition_id":"123"},
                                   questions=[{"label":"Email", "required":True}])
        store.modify(self.uid, setup)
        def uncertain(lead, profile, claim):
            self.assertTrue(claim())
            raise TimeoutError()
        with patch.object(automation, "submit_form", side_effect=uncertain) as send:
            automation.apply_matches(self.uid, jobs.today())
            send.assert_not_called()
            store.modify(self.uid, lambda s: s.update(profile={"Email":"me@example.org"}))
            self.approve(key)
            automation.apply_matches(self.uid, jobs.today())
            automation.apply_matches(self.uid, jobs.today())
            send.assert_called_once()
        self.assertEqual(store.read(self.uid)[1]["leads"][key]["status"], "Check confirmation")

    def test_auto_submit_requires_current_open_verification(self):
        key = self.key
        store.modify(self.uid, lambda s: s.update(
            enabled=True,
            automation={"boards":["acme"], "role":"designer", "submit":True},
        ))
        store.modify(self.uid, lambda s: s["leads"][key].update(
            board="acme", board_open=True, board_job={"role":"Designer"},
            questions=[{"label":"Email", "required":True}],
        ))
        with patch.object(automation, "submit_form") as send:
            automation.apply_matches(self.uid, jobs.today())
            send.assert_not_called()
            store.modify(self.uid, lambda s: s["leads"][key].update(
                verification={"status":"Open", "official_application_url":self.post},
            ))
            store.modify(self.uid, lambda s: s.update(profile={"Email":"Unknown"}))
            automation.apply_matches(self.uid, jobs.today())
            send.assert_not_called()
        state = store.read(self.uid)[1]
        self.assertFalse(automation.eligible(state, state["leads"][key]))
        self.approve(key)
        state = store.read(self.uid)[1]
        self.assertTrue(automation.eligible(state, state["leads"][key]))
        self.assertEqual(automation.form_answer(state["leads"][key]["questions"][0], state["leads"][key], state["profile"]), "")
        store.modify(self.uid, lambda s: s["leads"][key].update(
            verification={"status":"Closed", "official_application_url":self.post},
        ))
        state = store.read(self.uid)[1]
        self.assertFalse(automation.eligible(state, state["leads"][key]))

    def test_feed_sources_merge_by_listing_url_not_ambiguous_role(self):
        posting = self.post + "?utm_source=directory"
        report = {
            "jobs": [{
                "forum": "Himalayas",
                "forum_url": "https://himalayas.app/companies/acme/jobs/engineer",
                "posting": posting,
                "source_job_id": "himalayas-job-123",
                "source_updated_at": 1790000000,
                "job": {"company":"Acme", "role":"Software Engineer", "location":"India"},
                "board": "", "board_id": "", "contact_email":"",
            }],
            "openings": [],
            "forums_checked": 1,
            "unavailable": [],
            "sources": [{"source":"Himalayas", "status":"success", "records_seen":1, "error":""}],
        }
        with patch.object(jobs, "fetch_daily_forum_jobs", return_value=report):
            self.assertEqual(jobs.import_forum_jobs(self.uid)["added"], 0)
            leads = store.read(self.uid)[1]["leads"]
            original = next(lead for lead in leads.values() if lead["posting"] == self.post)
            self.assertEqual(len(original["source_records"]), 3)
            self.assertEqual(original["verification"]["status"], "Unverified")
            health = store.read(self.uid)[1]["feed_health"]["Himalayas"]
            self.assertEqual(health["last_success_at"], health["last_attempt_at"])
            self.assertEqual(health["duplicates"], 1)
            jobs.import_forum_jobs(self.uid)
            original = store.read(self.uid)[1]["leads"][original["id"]]
            self.assertEqual(len(original["source_records"]), 3)

            other_report = dict(report, jobs=[{
                **report["jobs"][0],
                "posting": "https://jobs.example/acme/software-engineer-2",
                "source_job_id": "himalayas-job-456",
            }])
            with patch.object(jobs, "fetch_daily_forum_jobs", return_value=other_report):
                result = jobs.import_forum_jobs(self.uid)
            self.assertEqual(result["added"], 1)
            last_success = store.read(self.uid)[1]["feed_health"]["Himalayas"]["last_success_at"]

            failed_report = dict(
                report,
                jobs=[],
                unavailable=["Himalayas"],
                forums_checked=0,
                sources=[{"source":"Himalayas", "status":"error", "records_seen":0, "error":"Source request or response parsing failed."}],
            )
            with patch.object(jobs, "fetch_daily_forum_jobs", return_value=failed_report):
                jobs.import_forum_jobs(self.uid)
            state = store.read(self.uid)[1]
            self.assertEqual(state["leads"][original["id"]]["status"], "Open")
            self.assertEqual(state["leads"][original["id"]]["verification"]["status"], "Unverified")
            self.assertEqual(state["feed_health"]["Himalayas"]["status"], "error")
            self.assertEqual(state["feed_health"]["Himalayas"]["last_success_at"], last_success)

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

    def test_employer_crawler_resolves_missing_reel_posting_and_lever_link(self):
        database.db_save_reel(
            self.uid, "reel_no_link", "https://instagram.com/reel/reel_no_link", "AcmeLabs",
            "AcmeLabs is hiring a Python AI Developer (Remote)", "", "", "",
            '["job"]', '{"company":"AcmeLabs","role":"Python AI Developer","location":"Remote"}', "[]"
        )
        database.db_save_reel(
            self.uid, "reel_lever", "https://instagram.com/reel/reel_lever", "BetaCorp",
            "BetaCorp hiring Backend Engineer", "", "", "",
            '["job"]', '{"company":"BetaCorp","role":"Backend Engineer","location":"Remote"}', "[]"
        )
        jobs.discover(self.uid)

        def fake_crawl(company, role, caption="", location=""):
            if "AcmeLabs" in company:
                return ("https://job-boards.greenhouse.io/acmelabs/jobs/777",
                        [{"title": "Python & AI Engineer", "url": "https://job-boards.greenhouse.io/acmelabs/jobs/777"}])
            return ("https://jobs.lever.co/betacorp/abc-123",
                    [{"title": "Backend Engineer", "url": "https://jobs.lever.co/betacorp/abc-123"}])

        with patch.object(jobs, "find_employer_posting", side_effect=fake_crawl):
            resolved = jobs.crawl_missing_postings(self.uid)
        self.assertEqual(resolved, 2)
        leads = store.read(self.uid)[1]["leads"]
        self.assertEqual(leads["reel_no_link"]["posting"], "https://job-boards.greenhouse.io/acmelabs/jobs/777")
        self.assertEqual(leads["reel_no_link"]["board"], "acmelabs")
        self.assertEqual(leads["reel_no_link"]["board_id"], "777")
        self.assertTrue(leads["reel_no_link"]["board_open"])
        self.assertEqual(leads["reel_lever"]["posting"], "https://jobs.lever.co/betacorp/abc-123")
        self.assertFalse(leads["reel_lever"].get("board"))

    def test_forum_crawler_filters_matches_auto_applies_and_includes_in_digest(self):
        jobs.save_profile(
            jobs.ApplicantSettings(
                profile={"First Name": "Asha", "Email": "asha@example.com"},
                boards=[],
                role="Python & AI Developer",
                skills="FastAPI, LangChain",
                location="Remote",
                forums_enabled=True,
                submit=True,
            ),
            self.user,
        )
        store.modify(self.uid, lambda s: s.update(enabled=True))

        remotive_res = Mock(ok=True)
        remotive_res.raise_for_status = Mock()
        remotive_res.json.return_value = {"jobs": [
            {"title": "Senior Python AI Engineer", "company_name": "NeuralCo",
             "candidate_required_location": "Remote", "url": "https://remotive.com/remote-jobs/neural-1",
             "tags": ["python", "ai"], "description": "Build LLM agents with FastAPI"},
            {"title": "Enterprise Java Developer", "company_name": "OldBank",
             "candidate_required_location": "Remote", "url": "https://remotive.com/remote-jobs/java-2",
             "tags": ["java"], "description": "Spring Boot"},
        ]}
        wwr_res = Mock(ok=True)
        wwr_res.raise_for_status = Mock()
        wwr_res.text = (
            "<rss><channel><item>"
            "<title>CloudAI: AI Platform Engineer</title>"
            "<link>https://weworkremotely.com/remote-jobs/cloudai-1</link>"
            "<region>Anywhere in the World</region>"
            "<category>Programming</category>"
            "<description>Python and FastAPI backend</description>"
            "</item></channel></rss>"
        )

        def fake_get(url, **kwargs):
            if "remotive.com" in url:
                return remotive_res
            if "weworkremotely.com" in url:
                return wwr_res
            raise crawler.requests.RequestException("offline mock")

        def fake_crawl_url(url, max_chars=2000):
            if "neural-1" in url:
                return {"url": url, "title": "Apply", "description": "", "snippet": "",
                        "links": ["https://job-boards.greenhouse.io/neuralco/jobs/888"]}
            return {"url": url, "title": "Apply", "description": "", "snippet": "", "links": []}

        with patch.object(crawler.requests, "get", side_effect=fake_get), \
             patch.object(crawler, "crawl_url", side_effect=fake_crawl_url), \
             patch.object(jobs, "load_questions", return_value=[{"label": "Email", "name": "email", "required": True, "options": []}]), \
             patch.object(automation, "submit_form", side_effect=lambda lead, profile, claim: "confirmed" if claim() else "") as send:
            report = jobs.refresh_boards(self.user)
            self.assertEqual(report["forum_added"], 2)
            self.assertEqual(report["forums_checked"], 2)
            lead = next(v for v in store.read(self.uid)[1]["leads"].values() if v.get("forum") == "Remotive")
            self.approve(lead["id"])
            automation.apply_matches(self.uid, jobs.today())
            send.assert_called_once()

        state = store.read(self.uid)[1]
        filed = [v for v in state["leads"].values() if v.get("forum") == "Remotive"]
        self.assertEqual(len(filed), 1)
        self.assertEqual(filed[0]["status"], "Filed")
        self.assertEqual(filed[0]["posting"], "https://job-boards.greenhouse.io/neuralco/jobs/888")

        text, html = jobs.digest_content(state, jobs.today())
        self.assertIn("Auto-applied today (1):", text)
        self.assertIn("NeuralCo", text)
        self.assertIn("via We Work Remotely", text)
        self.assertIn("https://weworkremotely.com/remote-jobs/cloudai-1", html)
