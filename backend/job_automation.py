"""Public employer-board discovery and candidate-side Greenhouse applications."""
import base64
import hashlib
import json
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

import requests

from application_store import modify, read
from job_review import FACT_FIELDS, ready
from job_crawler import GH_URL_RE, _clean_html, canonical_job_url, location_matches, role_matches, valid_https_url


PROFILE_FIELDS = ("First Name", "Last Name", "Email", "Phone", "LinkedIn Profile",
                  "Website", "Resume", "Cover Letter", *FACT_FIELDS)


def matches(settings, board, title, location):
    role = settings.get("role", "").strip().casefold()
    return (board in settings.get("boards", []) and role and role in title.casefold()
            and settings.get("location", "").casefold() in location.casefold())


def board_rows(provider, board):
    endpoints = {
        "Greenhouse": f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs",
        "Lever": f"https://api.lever.co/v0/postings/{board}?mode=json",
        "Ashby": f"https://api.ashbyhq.com/posting-api/job-board/{board}",
    }
    response = requests.get(endpoints[provider], timeout=15)
    response.raise_for_status()
    data = response.json()
    rows = data if provider == "Lever" else data["jobs"]
    if not isinstance(rows, list):
        raise ValueError("Invalid board response")
    for row in rows:
        if provider == "Greenhouse":
            number = str(row["id"])
            if not number.isdigit():
                continue
            url = f"https://job-boards.greenhouse.io/{board}/jobs/{number}"
            title, location = row["title"], (row.get("location") or {}).get("name", "")
        elif provider == "Lever":
            number, url = str(row["id"]), row["hostedUrl"]
            title, location = row["text"], row.get("categories", {}).get("location", "")
        else:
            if not row.get("isListed", True):
                continue
            url = row["jobUrl"]
            number = urlsplit(url).path.rstrip("/").split("/")[-1]
            title, location = row["title"], row.get("location", "")
        if re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", number) and valid_https_url(url) and isinstance(title, str) and isinstance(location, str):
            metadata = {"company": row.get("company_name") or board, "role": title, "location": location}
            description = row.get("descriptionPlain") or row.get("description") or ""
            sections = " ".join(part.get("content", "") for part in (row.get("lists") or []) if isinstance(part, dict))
            if description or sections:
                metadata["requirements"] = _clean_html(description + " " + sections, limit=16000)
            yield number, url, metadata, row.get("updated_at") or row.get("publishedAt")


def import_boards(uid, only=None):
    prefs = read(uid)[1].get("automation", {})
    errors, added = [], 0
    for provider, field in (("Greenhouse", "boards"), ("Lever", "lever_boards"), ("Ashby", "ashby_boards")):
        for board in prefs.get(field, []):
            source = f"{provider}/{board}"
            if only and source != only:
                continue
            now = datetime.now(timezone.utc).isoformat()
            try:
                rows = list(board_rows(provider, board))
                error = ""
            except (requests.RequestException, KeyError, TypeError, ValueError, AttributeError):
                rows, error = [], "Source request or response parsing failed."
                errors.append(board if provider == "Greenhouse" else source)

            def merge(state):
                if board not in state.get("automation", {}).get(field, []):
                    return 0
                health = state.setdefault("feed_health", {}).setdefault(source, {})
                health.update(last_attempt_at=now, error=error, status="error" if error else "success",
                              records_seen=len(rows), new_records=0, duplicates=0)
                ids = {row[0] for row in rows}
                for saved in state.get("leads", {}).values():
                    if any(r.get("source") == source and r.get("source_job_id") not in ids for r in saved.get("source_records", [])):
                        if saved.get("verification", {}).get("status") == "Open":
                            saved["verification"].update(status="Unverified", last_verified_at=now,
                                evidence="Board sync could not confirm this listing.")
                if error:
                    return 0
                health["last_success_at"] = now
                leads = state.setdefault("leads", {})
                urls = {canonical_job_url(v.get("posting", "")): v for v in leads.values()}
                for number, url, job, updated in rows:
                    key = f"{'gh' if provider == 'Greenhouse' else provider.lower()}-{board}-{number}"
                    lead = leads.get(key) or next((v for v in leads.values()
                        if (provider == "Greenhouse" and (v.get("board"), v.get("board_id")) == (board, number))
                        or any((r.get("source"), r.get("source_job_id")) == (source, number)
                               for r in v.get("source_records", []))), None) or urls.get(canonical_job_url(url))
                    if lead is None:
                        if not role_matches(prefs.get("role", ""), job["role"], skills=prefs.get("skills", "")) or not location_matches(prefs.get("location", ""), job["location"]):
                            continue
                        lead = leads[key] = dict(id=key, posting=url, job=job, status="Open", sources={},
                            answers={}, questions=[], snooze="", applied="", confirmation="", resume="", first_seen_at=now)
                        urls[canonical_job_url(url)] = lead
                        health["new_records"] += 1
                    else:
                        health["duplicates"] += 1
                    records = lead.setdefault("source_records", [])
                    record = next((r for r in records if r["source"] == source and r["source_job_id"] == number), None)
                    if record is None:
                        record = dict(source=source, kind="employer_board", source_job_id=number,
                                      source_url=url, application_url=url, first_seen_at=now)
                        records.append(record)
                    record["last_seen_at"] = now
                    record["source_updated_at"] = updated
                    lead.update(board_job=job, listing_version=updated, board_open=True)
                    if provider == "Greenhouse":
                        lead.update(board=board, board_id=number)
                    lead["verification"] = dict(status="Open", official_application_url=url, requisition_id=number,
                        last_verified_at=now, evidence=f"The {source} public board listed this requisition.")
                return health["new_records"]
            added += modify(uid, merge)
    return {"added": added, "unavailable": errors}


def form_answer(question, lead, profile):
    label = question["label"]
    if label in lead["answers"]:
        answer = lead["answers"][label]
    else:
        values = {k.strip().casefold(): v for k, v in profile.items()}
        aliases = {"first_name": "First Name", "last_name": "Last Name", "phone": "Phone",
                   "email": "Email", "resume": "Resume", "resume_text": "Resume",
                   "cover_letter": "Cover Letter", "cover_letter_text": "Cover Letter"}
        answer = values.get(label.strip().casefold()) or values.get(aliases.get(question.get("name"), "").casefold(), "")
    if isinstance(answer, str) and answer.strip().casefold() in {"unknown", "not sure", "not known", "unsure"}:
        return ""
    return answer


def eligible(state, lead):
    prefs = state.get("automation", {})
    job = lead.get("board_job", {}) or lead.get("job", {})
    if not ready(state, lead):
        return False
    if not (lead.get("board_open") and state.get("enabled") and prefs.get("submit") and lead.get("status") == "Open"):
        return False
    verification = lead.get("verification") or {}
    official = GH_URL_RE.fullmatch(verification.get("official_application_url") or "")
    target = GH_URL_RE.fullmatch(lead.get("posting") or "")
    if not official or not target or official.groups() != target.groups():
        return False
    if ((lead.get("board") and lead["board"] != target[1])
            or (lead.get("board_id") and lead["board_id"] != target[2])):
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
        observed = form.locator("input:visible, textarea:visible, select:visible").evaluate_all(
            """els => els.filter(e => !['button','submit','reset'].includes(e.type)).map(e => [e.id, e.name])""")
        known = {q.get("name") for q in lead["questions"] if q.get("name")}
        if any(not any(field in known for field in pair) for pair in observed):
            return "The employer form has changed. Review the additional controls."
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
            attachment = {"name": name + ".txt", "mimeType": "text/plain", "buffer": value.encode()}
            if name in {"resume", "resume_text"} and lead.get("selected_resume"):
                file = lead["selected_resume"]
                attachment = {"name": file["filename"], "mimeType": file["mime_type"],
                              "buffer": base64.b64decode(file["content_b64"])}
            if not control.is_visible() and name in {"resume_text", "cover_letter_text"}:
                upload = form.locator(f'input[type=file][id="{name.removesuffix("_text")}"]')
                if upload.count() == 1:
                    upload.set_input_files(attachment)
                    continue
            if kind == "file" and q.get("name") in {"resume", "cover_letter"}:
                control.set_input_files(attachment)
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
            current["attempt"] = {"started_at": datetime.now(timezone.utc).isoformat(), "draft": fingerprint, "channel": "Greenhouse"}
            current.update(status="Check confirmation", automation_note="Submission attempted. Check employer confirmation before retrying.")
            return True
        try:
            result = submit_form({**lead, "selected_resume": state.get("resume_file")}, profile, lambda: modify(uid, claim))
        except Exception:
            result = "Open the employer form to finish or verify submission."
        def finish(s):
            current = s["leads"].get(key)
            if not current:
                return
            if result == "confirmed" and current["status"] == "Check confirmation":
                current["attempt"]["confirmation"] = "Employer confirmation page"
                current.update(status="Filed", applied=day, resume=lead.get("eligibility_review", {}).get("version", ""), confirmation="Employer confirmation page", automation_note="")
            elif result and current["status"] == "Open":
                current.update(automation_note=result, hold_draft=fingerprint)
        modify(uid, finish)
        attempted += 1
        if attempted == 5:
            break
