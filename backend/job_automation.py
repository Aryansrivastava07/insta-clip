"""Public employer-board discovery and candidate-side Greenhouse applications."""
import hashlib
import json
import re
from urllib.parse import urlsplit

import requests

from application_store import modify, read
from job_crawler import GH_URL_RE, location_matches, role_matches


PROFILE_FIELDS = ("First Name", "Last Name", "Email", "Phone", "LinkedIn Profile",
                  "Website", "Location", "Resume", "Cover Letter")


def matches(settings, board, title, location):
    role = settings.get("role", "").strip().casefold()
    return (board in settings.get("boards", []) and role and role in title.casefold()
            and settings.get("location", "").casefold() in location.casefold())


def import_boards(uid):
    settings = read(uid)[1].get("automation", {})
    errors = []
    added = 0
    for board in settings.get("boards", []):
        try:
            response = requests.get(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs", timeout=15)
            response.raise_for_status()
            jobs = response.json()["jobs"]
        except (requests.RequestException, ValueError, KeyError):
            errors.append(board)
            continue

        def merge(state):
            count = 0
            leads = state.setdefault("leads", {})
            prefs = state.get("automation", {})
            existing = {v["posting"].replace("https://boards.greenhouse.io/", "https://job-boards.greenhouse.io/").rstrip("/"): v for v in leads.values()}
            current_ids = {str(j.get("id")) for j in jobs}
            for saved in leads.values():
                if saved.get("board") == board:
                    saved["board_open"] = saved.get("board_id") in current_ids
            for j in sorted(jobs, key=lambda row: row.get("updated_at") or "", reverse=True):
                title, location = j.get("title") or "", (j.get("location") or {}).get("name") or ""
                if not matches(prefs, board, title, location) or not str(j.get("id", "")).isdigit():
                    continue
                key = f"gh-{board}-{j['id']}"
                posting = f"https://job-boards.greenhouse.io/{board}/jobs/{j['id']}"
                metadata = {"company": j.get("company_name") or board, "role": title, "location": location}
                lead = leads.get(key) or existing.get(posting) or existing.get(j.get("absolute_url"))
                if lead is None:
                    lead = leads[key] = dict(id=key, posting=posting, sources={}, job=metadata, status="Open",
                                             answers={}, questions=[], snooze="", applied="", confirmation="", resume="")
                    count += 1
                lead.update(board=board, board_open=True, board_id=str(j["id"]), board_job=metadata)
                if count >= 20:
                    break
            return count
        added += modify(uid, merge)
    return {"added": added, "unavailable": errors}


def form_answer(question, lead, profile):
    label = question["label"]
    if label in lead["answers"]:
        return lead["answers"][label]
    values = {k.strip().casefold(): v for k, v in profile.items()}
    aliases = {"first_name": "First Name", "last_name": "Last Name", "phone": "Phone",
               "email": "Email", "resume": "Resume", "resume_text": "Resume",
               "cover_letter": "Cover Letter", "cover_letter_text": "Cover Letter"}
    return values.get(label.strip().casefold()) or values.get(aliases.get(question.get("name"), "").casefold(), "")


def eligible(state, lead):
    prefs = state.get("automation", {})
    job = lead.get("board_job", {}) or lead.get("job", {})
    if not (lead.get("board_open") and state.get("enabled") and prefs.get("submit") and lead.get("status") == "Open"):
        return False
    board = lead.get("board")
    title = job.get("role", "")
    location = job.get("location", "")
    if board and board in prefs.get("boards", []):
        return matches(prefs, board, title, location)
    gh_match = GH_URL_RE.match(lead.get("posting", ""))
    has_gh = bool((board and lead.get("board_id")) or gh_match)
    if has_gh and (lead.get("sources") or lead.get("forum") or lead.get("discovered_by")):
        if lead.get("sources") and not (prefs.get("role") or prefs.get("skills")):
            return True
        return (role_matches(prefs.get("role", ""), title, skills=prefs.get("skills", ""))
                and location_matches(prefs.get("location", ""), location))
    return False


def submit_form(lead, profile, claim):
    """Return a hold reason before submission. Claim durably before the irreversible click."""
    from playwright.sync_api import sync_playwright

    board, board_id = lead.get("board", ""), lead.get("board_id", "")
    if (not board or not board_id) and (gh_match := GH_URL_RE.match(lead.get("posting", ""))):
        board, board_id = gh_match.groups()
    url = f"https://job-boards.greenhouse.io/{board}/jobs/{board_id}"
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(service_workers="block")
        def route_request(route):
            dest = urlsplit(route.request.url)
            if dest.scheme == "https" and (dest.hostname or "").endswith((".greenhouse.io", ".greenhousecdn.com")):
                route.continue_()
            else:
                route.abort()
        context.route("**/*", route_request)
        page = context.new_page()
        page.set_default_timeout(5000)
        page.goto(url, wait_until="domcontentloaded", timeout=25000)
        if page.url.split("?")[0].rstrip("/") != url:
            return "Review the employer's redirected posting."
        submit = page.get_by_role("button", name=re.compile(r"^submit application$", re.I))
        if submit.count() != 1:
            return "Open the employer form to continue."
        form = submit.locator("xpath=ancestor::form[1]")
        if not form.count():
            return "Review the employer form."
        for q in lead["questions"]:
            value = form_answer(q, lead, profile)
            if not value:
                if q["required"]:
                    return "Answer " + q["label"]
                continue
            name = q.get("name", "")
            control = form.locator(f'[id="{name}"],[name="{name}"]') if re.fullmatch(r"[\w-]+", name) else form.get_by_label(q["label"], exact=True)
            if control.count() != 1:
                control = form.get_by_label(q["label"], exact=False)
            if control.count() != 1:
                if q["required"]:
                    return "Complete on employer site: " + q["label"]
                continue
            kind = control.get_attribute("type") or ""
            if not control.is_visible() and name in {"resume_text", "cover_letter_text"}:
                upload = form.locator(f'input[type=file][id="{name.removesuffix("_text")}"]')
                if upload.count() == 1:
                    upload.set_input_files({"name": name + ".txt", "mimeType": "text/plain", "buffer": value.encode()})
                    continue
            if kind == "file" and q.get("name") in {"resume", "cover_letter"}:
                control.set_input_files({"name": q["name"] + ".txt", "mimeType": "text/plain",
                                         "buffer": value.encode()})
            elif control.get_attribute("role") == "combobox":
                control.fill(value)
                option = page.get_by_role("option", name=value, exact=True)
                if option.count() != 1:
                    return "Review selection: " + q["label"]
                option.click()
            elif control.evaluate("el => el.tagName") == "SELECT":
                control.select_option(label=value)
            elif kind in {"", "text", "email", "tel", "url", "number"}:
                control.fill(value)
            elif q["required"]:
                return "Complete on employer site: " + q["label"]
        if (page.locator('iframe[src*="captcha" i], [data-sitekey]').count()
                or not form.evaluate("el => el.checkValidity()") or not submit.is_enabled()):
            return "Complete validation on the employer site."
        confirmation = page.get_by_text(re.compile(r"thank you for applying|your application (has been|was) (submitted|received)", re.I)).first
        if confirmation.is_visible():
            return "Review the existing employer confirmation."
        if not claim():
            return ""
        submit.click()
        confirmation.wait_for(timeout=12000)
        return "confirmed"


def apply_matches(uid, day, unavailable=()):
    state = read(uid)[1]
    attempted = 0
    for key, lead in state.get("leads", {}).items():
        if lead.get("board") in unavailable or not eligible(state, lead) or lead.get("snooze", "") > day or not lead["questions"]:
            continue
        profile = state.get("profile", {})
        if any(q["required"] and not form_answer(q, lead, profile) for q in lead["questions"]):
            continue
        draft = json.dumps([lead["questions"], lead["answers"], profile], sort_keys=True)
        fingerprint = hashlib.sha256(draft.encode()).hexdigest()
        if lead.get("hold_draft") == fingerprint and lead.get("automation_note"):
            continue
        def claim(s):
            current = s["leads"].get(key)
            if (not current or not eligible(s, current) or current.get("snooze", "") > day
                    or current != lead or s.get("profile", {}) != profile):
                return False
            current.update(status="Check confirmation", automation_note="Submission attempted. Check employer confirmation before retrying.")
            return True
        try:
            result = submit_form(lead, profile, lambda: modify(uid, claim))
        except Exception:
            result = "Open the employer form to finish or verify submission."
        def finish(s):
            current = s["leads"].get(key)
            if not current:
                return
            if result == "confirmed" and current["status"] == "Check confirmation":
                current.update(status="Filed", applied=day, confirmation="Employer confirmation page", automation_note="")
            elif result and current["status"] == "Open":
                current.update(automation_note=result, hold_draft=fingerprint)
        modify(uid, finish)
        attempted += 1
        if attempted == 5:
            break
