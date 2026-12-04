import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
import applications as app
import application_store as store
import career_jobs
import search
import collector
import database
import job_automation
import job_review
import resume_manager
from fastapi import HTTPException


class WorkspaceRoadmapTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.enterContext(patch.multiple(database, USE_PRISMA=False, DB_PATH=self.folder / "test.db", DATA_DIR=self.folder))
        database.init_db()
        self.alice = database.db_create_user("alice", "unused")
        self.bob = database.db_create_user("bob", "unused")

    def test_live_board_shape_to_searchable_library(self):
        rows = [{"id": n, "title": title, "location": {"name": city},
                 "absolute_url": f"https://job-boards.greenhouse.io/acme/jobs/{n}",
                 "content": "Build Python services", "first_published": "2026-12-01T12:00:00Z"}
                for n, title, city in [(123, "Software Engineer Intern", "Bangalore"),
                                       (124, "Senior Engineer", "Bangalore"),
                                       (125, "Software Engineer Intern", "London")]]
        response = Mock()
        response.json.return_value = {"jobs": rows}
        with patch.object(career_jobs, "PUBLIC_BOARDS", ("acme",)), patch.object(career_jobs.requests, "get", return_value=response):
            self.assertEqual(app.import_career_jobs(self.alice)["added"], 1)
            self.assertEqual(app.import_career_jobs(self.alice)["added"], 0)
        matches = search.search_reels(self.alice, "", tag_filter="crawler", jobs_only=True,
                                      job_filters={"location": "Bangalore", "employment_type": "internship"})
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["reel_url"], rows[0]["absolute_url"])
        self.assertEqual(matches[0]["posted_on"], "2026-12-01")
        self.assertEqual(matches[0]["kind"], "crawler_job")
        self.assertEqual(len(search.search_reels(self.alice, "internships")), 1)
        self.assertFalse(database.db_get_user_reels(self.alice))
        self.assertFalse(search.library_jobs(self.bob))
        store.modify(self.alice, lambda state: state.update(automation={"role": "Dentist"}))
        app.match_cached_openings(self.alice)
        self.assertFalse(search.library_jobs(self.alice))

    def test_directory_library_keeps_attribution_and_expiry(self):
        key = collector.capture_lead(self.alice, "manual", "sample", "https://example.org/jobs/1", "role")
        def add_source(state):
            lead = state["leads"][key]
            lead.update(forum="Himalayas", job={"role":"Analyst"}, source_records=[{
                "kind":"directory", "source":"Himalayas", "source_url":"https://himalayas.app/companies/acme/jobs/analyst",
                "application_url":"https://example.org/jobs/1?ref=himalayas"}])
        store.modify(self.alice, add_source)
        row, = search.library_jobs(self.alice)
        self.assertEqual(row["source"], "Himalayas")
        self.assertTrue(row["reel_url"].endswith("?ref=himalayas"))
        store.modify(self.alice, lambda state: state["leads"][key]["source_records"][0].update(source_expiry_at=1))
        self.assertFalse(search.library_jobs(self.alice))

    def test_photo_only_duplicate_and_private_job(self):
        collector.sql("INSERT INTO collector_links(user_id,sender,linked_ms) VALUES($1,$2,$3)", self.alice, "tg:12", 0)
        update = {"message": {"chat":{"id":12}, "message_id":123, "photo":[{"file_id":"private-image"}]}}
        collector.process_telegram_update(update)
        collector.process_telegram_update(update)
        leads = store.read(self.alice)[1]["leads"]
        self.assertEqual(len(leads), 1)
        key, lead = next(iter(leads.items()))
        self.assertEqual(lead["verification"]["status"], "Unverified")
        self.assertEqual(len(lead["source_records"]), 1)
        self.assertEqual(lead["source_records"][0]["media_id"], "private-image")
        with self.assertRaises(HTTPException):
            app.edit(key, app.Edit(action="role", value="Engineer"), {"id": self.bob})
        app.edit(key, app.Edit(action="role", value="Engineer"), {"id": self.alice})
        self.assertFalse(store.read(self.bob)[1])

    def test_independent_boards_and_source_identity(self):
        post = "https://boards.greenhouse.io/acme/jobs/45?utm_source=share"
        key = collector.capture_lead(self.alice, "telegram", "m1", post, "Acme role")
        app.save_profile(app.ApplicantSettings(profile={}, boards=["acme"], lever_boards=["outage"],
                         ashby_boards=["beta"], role="Engineer"), {"id":self.alice})
        def fetch(url, **kwargs):
            if "lever" in url:
                raise job_automation.requests.Timeout()
            response = Mock()
            response.json.return_value = {"jobs": [{"id":45,"title":"Engineer","location":{"name":"Pune"}}]
                if "greenhouse" in url else [{"title":"Engineer","location":"Remote","jobUrl":"https://jobs.ashbyhq.com/beta/b123"}]}
            return response
        with patch.object(job_automation.requests, "get", side_effect=fetch):
            self.assertEqual(job_automation.import_boards(self.alice)["added"], 1)
            self.assertEqual(job_automation.import_boards(self.alice)["added"], 0)
        state = store.read(self.alice)[1]
        self.assertEqual(len(state["leads"]), 2)
        self.assertEqual(len(state["leads"][key]["source_records"]), 2)
        self.assertEqual(state["feed_health"]["Lever/outage"]["status"], "error")
        response = Mock()
        response.json.return_value = {"jobs":[]}
        with patch.object(job_automation.requests, "get", return_value=response):
            job_automation.import_boards(self.alice, "Greenhouse/acme")
        self.assertEqual(store.read(self.alice)[1]["leads"][key]["verification"]["status"], "Unverified")
        app.clear_source(app.SourceRequest(source="Ashby/beta"), {"id":self.bob})
        self.assertEqual(len(store.read(self.alice)[1]["leads"]), 2)
        app.clear_source(app.SourceRequest(source="Ashby/beta"), {"id":self.alice})
        self.assertEqual(len(store.read(self.alice)[1]["leads"]), 1)

    def test_eligibility_conflict_referral_wait_and_revision(self):
        post = "https://job-boards.greenhouse.io/acme/jobs/12"
        key = collector.capture_lead(self.alice, "manual", "m", post, "Requires 2 years of professional experience")
        app.save_questions(self.alice, key, post, [{"name":"email","label":"Email","required":True}])
        def configure(s):
            s.update(enabled=True, profile={"Resume":"A", "Internships":"3 years"},
                     automation={"role":"Engineer","submit":True,"boards":["acme"]})
            s["leads"][key]["board_job"] = {"role":"Engineer","location":"Pune"}
        store.modify(self.alice, configure)
        def get():
            state = store.read(self.alice)[1]
            return state, state["leads"][key]
        def review():
            app.edit(key, app.Edit(action="review", review_version=app.review_version(*get()), label="Eligible", value="Confirmed employer requirements"), {"id":self.alice})
        review()
        self.assertEqual(job_review.assessment(*get())["status"], "Unknown")
        store.modify(self.alice, lambda s:s["profile"].update({"Full-time years":"1"}))
        self.assertEqual(job_review.assessment(*get())["status"], "Ineligible")
        store.modify(self.alice, lambda s:s["profile"].update({"Full-time years":"2"}))
        review()
        self.assertTrue(job_automation.eligible(*get()))
        app.edit(key, app.Edit(action="referral_first", value="3"), {"id":self.alice})
        self.assertFalse(job_automation.eligible(*get()))
        app.edit(key, app.Edit(action="release"), {"id":self.alice})
        self.assertTrue(job_automation.eligible(*get()))
        store.modify(self.alice, lambda s:s["profile"].update(Resume="B"))
        self.assertFalse(job_automation.eligible(*get()))
        store.modify(self.alice, lambda s:s.update(parsed_resume={"full_time_years":"1"}))
        self.assertIn("reconcile", job_review.assessment(*get())["gaps"][0])

    def test_stale_tab_cannot_approve_replaced_resume(self):
        key = collector.capture_lead(self.alice, "manual", "review", "https://example.org/jobs/1", "Role")
        store.modify(self.alice, lambda state: state.update(profile={"Resume": "First version"}))
        viewed = app.snapshot(self.alice, {"username": "alice"})["leads"][0]
        store.modify(self.alice, lambda state: state["profile"].update(Resume="Replacement version"))
        with self.assertRaises(HTTPException) as error:
            app.edit(key, app.Edit(action="review", label="Eligible", value="Reviewed first version",
                                   review_version=viewed["review_version"]), {"id": self.alice})
        self.assertEqual(error.exception.status_code, 409)
        self.assertNotIn("eligibility_review", store.read(self.alice)[1]["leads"][key])

    def test_vault_and_history_survive_database_reinitialization(self):
        for text in ["first resume", "second resume"]:
            resume_manager.save_resume_to_workspace(self.alice, "resume.txt", "text/plain", text.encode(), {"raw_text":text})
        key = collector.capture_lead(self.alice,"manual","first","https://example.org/jobs/1","opening")
        app.edit(key, app.Edit(action="filed", value="ref-123", resume_version="v1"), {"id":self.alice})
        database.db_save_reel(self.alice, "abc", "https://instagram.com/reel/abc","user", "caption", "", "", "", "[]", None, "[]")
        versions = store.read(self.alice)[1]["resume_versions"]
        first = next(iter(versions))
        with self.assertRaises(HTTPException):
            app.select_resume_version(first, {"id":self.bob})
        # Use the SQLite backup API to include committed WAL pages.
        import sqlite3
        from contextlib import closing
        copy = self.folder / "copy.db"
        with closing(database.get_sqlite_conn()) as live, closing(sqlite3.connect(copy)) as backup:
            live.backup(backup)
        with patch.object(database, "DB_PATH", copy):
            database.init_db()
            database.init_db()
            app.select_resume_version(first, {"id":self.alice})
            self.assertEqual(app.download_resume({"id":self.alice}).body, b"first resume")
            self.assertIn("ref-123", str(app.rows(store.read(self.alice)[1], True)))
            self.assertEqual(database.db_get_user_reels(self.alice)[0]["reel_id"], "abc")
            self.assertEqual(len(store.read(self.alice)[1]["resume_versions"]), 2)

    def test_himalayas_cache_withdrawal_and_history(self):
        guid = "https://himalayas.app/companies/acme/jobs/engineer"
        posting = "https://example.org/jobs/12?ref=himalayas"
        report = {"jobs":[{"posting":posting, "forum":"Himalayas", "forum_url":guid,
                           "source_job_id":guid, "job":{"role":"Engineer"}}],
                  "sources":[{"source":"Himalayas","status":"success"}],
                  "forums_checked":1,"unavailable":[]}
        with patch.object(app, "fetch_daily_forum_jobs", return_value=report):
            app.import_forum_jobs(self.alice)
            key = next(iter(store.read(self.alice)[1]["leads"]))
            report["jobs"] = []
            with patch.object(app.requests, "get", side_effect=app.requests.Timeout()):
                app.import_forum_jobs(self.alice)
            self.assertEqual(len(app.snapshot(self.alice, {"username":"alice"})["leads"]),1)
            with patch.object(app.requests, "get", return_value=Mock(status_code=410)) as check:
                app.import_forum_jobs(self.alice)
                check.assert_called_once_with(guid.replace(".app/", ".app/jobs/api/"), timeout=8, allow_redirects=False)
            self.assertFalse(app.snapshot(self.alice, {"username":"alice"})["leads"])
            self.assertIn(key,store.read(self.alice)[1]["leads"])
            app.edit(key,app.Edit(action="filed",value="saved confirmation"),{"id":self.alice})
            self.assertEqual(app.snapshot(self.alice,{"username":"alice"})["leads"][0]["confirmation"], "saved confirmation")

    def test_match_alert_once_to_linked_owner(self):
        collector.sql("INSERT INTO collector_links(user_id,sender,linked_ms) VALUES($1,$2,$3)", self.alice, "tg:12", 0)
        post = "https://job-boards.greenhouse.io/acme/jobs/112"
        key = collector.capture_lead(self.alice,"manual","eng",post,"Engineer")
        app.save_profile(app.ApplicantSettings(profile={}, role="Engineer", telegram_matches=True), {"id":self.alice})
        app.edit(key, app.Edit(action="role",value="Engineer"),{"id":self.alice})
        with patch.object(collector, "send_telegram_message") as send:
            app.alert_verified_matches(self.alice)
            send.assert_not_called()
            app.save_questions(self.alice,key,post,[])
            app.alert_verified_matches(self.alice)
            app.alert_verified_matches(self.alice)
            send.assert_called_once()
            self.assertEqual(send.call_args.args[0],"12")

class GreenhouseBrowserFixtureTests(unittest.TestCase):
    def test_review_confirmation_and_changed_form(self):
        from playwright.sync_api import BrowserType, Route, sync_playwright
        with sync_playwright() as pw:
            bundled = Path(pw.chromium.executable_path).exists()
        channel = {} if bundled else {"channel":"chrome"}
        if not bundled and not any(Path(path).exists() for path in (
                r"C:\Program Files\Google\Chrome\Application\chrome.exe", "/usr/bin/google-chrome",
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")):
            self.skipTest("Install Playwright Chromium or Google Chrome to run the browser fixture.")
        post = "https://job-boards.greenhouse.io/fixture/jobs/123"
        profile = {"Email":"fixture@example.org"}
        lead = {"posting":post, "questions":[{"name":"email","label":"Email","required":True}], "answers":{}}
        form = ('<form onsubmit="event.preventDefault(); this.replaceChildren(\'Your application was submitted\')">'
                '<label>Email<input id="email" name="email" required></label>{}<button>Submit application</button></form>')
        launch = BrowserType.launch
        for extra, expected in [("", "confirmed"), ('<input id="unexpected" required>', "changed")]:
            with self.subTest(expected=expected):
                claims = []
                def fixture(route):
                    self.assertEqual(route.request.url, post)
                    route.fulfill(content_type="text/html", body=form.format(extra))
                with patch.object(Route, "continue_", fixture), patch.object(BrowserType, "launch", lambda browser: launch(browser, **channel)):
                    result = job_automation.submit_form(lead, profile, lambda: claims.append(True) or True)
                self.assertIn(expected, result)
                self.assertEqual(len(claims), int(expected == "confirmed"))
        with sync_playwright() as pw:
            browser = pw.chromium.launch(**channel)
            page = browser.new_page()
            page.route("**/*", lambda route: route.fulfill(content_type="text/html", body=form.format("")))
            page.goto(post)
            script = (Path(__file__).resolve().parents[1] / "autofill-extension/fill.js").read_text(encoding="utf8")
            page.add_script_tag(content=script.split('document.getElementById("form").onsubmit')[0])
            count = page.evaluate("draft=>fillApplication(draft,null)", {
                "posting":post, "fields":[{"name":"email", "label":"Email", "value":profile["Email"]}]})
            self.assertEqual(count, 1)
            self.assertEqual(page.locator("#email").input_value(), profile["Email"])
            self.assertEqual(page.locator("form button").count(), 1)
            browser.close()
