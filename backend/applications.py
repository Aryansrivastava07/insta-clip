"""Job discovery, held application drafts and the morning reminder."""
import base64
import csv
import hashlib
import io
import json
import logging
import os
import re
import smtplib
import ssl
import threading
import time
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from html import escape, unescape
from urllib.parse import quote, urlsplit
from uuid import uuid4

import requests
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from typing import Literal

from auth import get_current_user
from application_store import account_ids, modify, read, active_openings, store_openings
from job_review import assessment, candidate_facts, expired, review_version
from career_jobs import crawl_career_sites, crawl_public_boards, rank_matches
from database import db_get_user_by_id, db_get_user_reels
from jobs import job_for_reel
from job_automation import PROFILE_FIELDS, apply_matches, form_answer, import_boards
from job_crawler import (
    JOB_FORUMS,
    canonical_job_url,
    extract_hiring_email,
    fetch_daily_forum_jobs,
    find_employer_posting,
    normalize_gh_url,
    parse_gh_parts,
    role_matches, location_matches,
    valid_https_url,
)
from referrals import draft_referral_messages, find_company_referrals
from resume_manager import (
    EMAIL_FIND_RE,
    MAX_RESUME_BYTES,
    auto_email_prospects,
    draft_application_email,
    parse_resume,
    process_queued_application_emails,
    save_resume_to_workspace,
    remember_resume,
    send_application_email,
    smtp_sender_ready,
)

router = APIRouter(prefix="/api/applications")
IST = timezone(timedelta(hours=5, minutes=30))
GH = re.compile(r"https://(?:job-boards|boards)\.greenhouse\.io/([\w-]+)/jobs/(\d+)/?(?:[?#].*)?$", re.I)
COLUMNS = ("Company", "Role", "Location", "Deadline", "Status", "Posting", "Source reel",
           "Applied on", "Confirmation", "Resume version", "Next reminder")
LOG = logging.getLogger(__name__)


def today():
    return datetime.now(IST).date().isoformat()


def valid_url(url):
    try:
        u = urlsplit(url)
        return u.scheme == "https" and bool(u.hostname) and not u.username and not u.password
    except ValueError:
        return False


def discover(uid):
    candidates = []
    for reel in db_get_user_reels(uid):
        job = job_for_reel(reel)
        if job is None:
            continue
        # Only take links explicitly presented as application instructions or hosted job forms.
        instructions = job.get("how_to_apply", "")
        caption = reel.get("caption") or ""
        urls = re.findall(r"https://[^\s<>\"']+", instructions)
        urls += re.findall(r"(?:apply(?: here| now| at)?\s*[:→-]?\s*)(https://[^\s<>\"']+)", caption, re.I)
        urls += re.findall(r"https://(?:job-boards|boards)\.greenhouse\.io/[\w-]+/jobs/\d+", caption)
        urls = [u.rstrip(".,;)") for u in urls]
        posting = next((u for u in urls if valid_url(u)), "")
        if GH.fullmatch(posting):
            posting = posting.split("?")[0].split("#")[0].rstrip("/")
        contact_email = extract_hiring_email(instructions, caption, reel.get("on_screen_text") or "", reel.get("summary") or "")
        candidates.append((reel, job, posting, contact_email))

    def merge(state):
        leads = state.setdefault("leads", {})
        for reel, job, posting, contact_email in candidates:
            key = reel["reel_id"]
            source_url = reel.get("reel_url") or ""
            source_host = (urlsplit(source_url).hostname or "").lower()
            source_name = "Instagram Reel" if source_host.endswith("instagram.com") else "Shared link"
            canonical_posting = canonical_job_url(posting)
            source_record = {
                "kind": "reel" if source_name == "Instagram Reel" else "share",
                "source": source_name,
                "source_url": source_url,
                "application_url": posting,
                "source_job_id": key,
                "attribution": source_name,
                "first_seen_at": reel.get("created_at") or datetime.now(timezone.utc).isoformat(),
            }
            existing = next((v for v in leads.values() if key in v["sources"] or any(r.get("reel_id") == key or (r.get("source_url") == source_url and source_url and r.get("kind") in {"manual", "telegram", "reel", "share"}) for r in v.get("source_records", [])) or
                             (canonical_posting and canonical_job_url(v.get("posting", "")) == canonical_posting)), None)
            if existing:
                existing["sources"][key] = reel["reel_url"]
                records = existing.setdefault("source_records", [])
                if not any(record.get("source_job_id") == key for record in records):
                    records.append(source_record)
                existing["job"].update(job)
                if not existing["posting"]:
                    existing["posting"] = posting
                if contact_email and not existing.get("contact_email"):
                    existing["contact_email"] = contact_email
                continue
            leads[key] = {"id": key, "sources": {key: reel["reel_url"]}, "source_records": [source_record],
                          "first_seen_at": source_record["first_seen_at"], "job": job, "posting": posting,
                          "status": "Open", "answers": {}, "questions": [], "snooze": "", "applied": "",
                          "confirmation": "", "resume": "",
                          **({"contact_email": contact_email} if contact_email else {})}
    modify(uid, merge)


def missing(lead, profile):
    return [q for q in lead["questions"] if q["required"] and not
            form_answer(q, lead, profile)]


def next_action(lead, profile):
    if lead["status"] != "Open":
        return lead["status"]
    if lead.get("referral_until", "") > today():
        return "Referral wait until " + lead["referral_until"]
    if lead.get("verification", {}).get("status") == "Closed":
        return "Posting closed"
    if lead.get("automation_note"):
        return lead["automation_note"]
    if not lead["posting"]:
        return "Choose posting"
    pending = missing(lead, profile)
    if pending:
        return "Answer " + pending[0]["label"]
    return "Review draft" if lead["questions"] else "Review posting"


def due_leads(state, day):
    due = [v for v in state.get("leads", {}).values() if not expired(v) and v["status"] == "Open" and v.get("board_open") is not False and v["snooze"] <= day]
    def priority(lead):
        raw = lead["job"].get("deadline", "").strip()
        for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d %B %Y", "%d %b %Y", "%B %d, %Y"):
            try:
                return (0, datetime.strptime(raw, fmt).date().isoformat())
            except ValueError:
                continue
        return (1 if raw else 2, raw.casefold())
    return sorted(due, key=priority)


class EmployerQuestions(list):
    """Keep the employer payload version alongside the editable questions."""


def load_questions(url):
    match = GH.fullmatch(url)
    if not match:
        return []
    board, number = match.groups()
    res = requests.get(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{number}",
                       params={"questions": "true"}, timeout=12)
    res.raise_for_status()
    payload = res.json()
    questions = EmployerQuestions()
    questions.listing_version = hashlib.sha256(json.dumps([payload.get(k) for k in
        ("title", "content", "location", "updated_at", "questions")], sort_keys=True).encode()).hexdigest()
    questions.requirements = re.sub(r"<[^>]*>", " ", unescape(payload.get("content") or ""))[:16000]
    for q in payload.get("questions", []):
        label = q.get("label")
        if not label:
            continue
        fields = q.get("fields", [])
        field = next((f for f in fields if f.get("type") in ("input_text", "textarea")), fields[0] if fields else {})
        questions.append({"label": label, "name": field.get("name", ""), "type": field.get("type", ""),
                          "required": bool(q.get("required")), "options": [str(v["label"]) for v in field.get("values", [])]})
    return questions


def save_questions(uid, key, posting, questions):
    gh = parse_gh_parts(posting)
    def update(s):
        item = s.get("leads", {}).get(key)
        if item and item["posting"] == posting:
            item["questions"] = questions
            if isinstance(questions, EmployerQuestions):
                item["employer_version"] = questions.listing_version
                item["employer_requirements"] = questions.requirements
            if gh:
                item.setdefault("board", gh[0])
                item.setdefault("board_id", gh[1])
                item["board_open"] = True
                item.setdefault("board_job", dict(item.get("job", {})))
                item["verification"] = {
                    "status": "Open",
                    "official_application_url": posting,
                    "requisition_id": gh[1],
                    "last_verified_at": datetime.now(timezone.utc).isoformat(),
                    "evidence": "The employer's Greenhouse public API returned this requisition.",
                }
    modify(uid, update)


def crawl_missing_postings(uid):
    """Search ATS boards and the web for direct employer links on open leads missing a posting URL."""
    reels_by_id = {r["reel_id"]: r.get("caption") or "" for r in db_get_user_reels(uid)}
    resolved = 0
    for item in list(read(uid)[1].get("leads", {}).values()):
        if item["status"] != "Open" or item["posting"] or item.get("candidates"):
            continue
        job = item.get("job", {})
        company = job.get("company", "")
        role = job.get("role", "")
        location = job.get("location", "")
        captions = " ".join(reels_by_id.get(rid, "") for rid in item.get("sources", {}))
        best_url, candidates = find_employer_posting(company, role, caption=captions, location=location)
        if not best_url and not candidates:
            continue
        def attach(s, lead_id=item["id"], posting=best_url, cands=candidates):
            lead = s.get("leads", {}).get(lead_id)
            if not lead or lead["posting"]:
                return False
            if cands:
                lead["candidates"] = cands[:6]
            if posting and not any(v["posting"] == posting for v in s["leads"].values()):
                lead["posting"] = normalize_gh_url(posting)
                lead["discovered_by"] = "crawler"
                if gh := parse_gh_parts(lead["posting"]):
                    lead["board"], lead["board_id"] = gh
                    lead["board_open"] = True
                    lead["board_job"] = dict(lead.get("job", {}))
                return True
            return False
        if modify(uid, attach):
            resolved += 1
    return resolved


def discovery_targets(state):
    prefs = dict(state.get("automation", {}))
    profile = state.get("profile", {})
    parsed = state.get("parsed_resume", {})
    if not prefs.get("role"):
        prefs["role"] = ", ".join(parsed.get("target_roles") or [])
    if not prefs.get("skills"):
        prefs["skills"] = profile.get("Skills") or ", ".join(parsed.get("skills") or [])
    if not prefs.get("location"):
        prefs["location"] = profile.get("Location", "")
    return prefs


def import_forum_jobs(uid, resolve_links=True, only=None):
    """Fetch matching daily jobs from public job forums and enqueue unique leads."""
    state = read(uid)[1]
    prefs = discovery_targets(state)
    if not prefs.get("forums_enabled", True):
        return {"added": 0, "forums_checked": 0, "unavailable": []}
    report = fetch_daily_forum_jobs(
        {**prefs, "only_source": only},
        profile_skills=prefs.get("skills", ""),
        limit=25,
        resolve_links=resolve_links,
        resume_text=state.get("profile", {}).get("Resume", ""),
    )
    store_openings([row for row in report.get("openings", []) if not row.get("forum")], today())
    attempted_at = datetime.now(timezone.utc).isoformat()
    status_checks = {}
    if any(row.get("source") == "Himalayas" and row.get("status") == "success" for row in report.get("sources", [])):
        seen = {j.get("source_job_id") for j in report["jobs"] if j.get("forum") == "Himalayas"}
        records = sorted((r for lead in state.get("leads", {}).values() if lead["status"] == "Open"
            for r in lead.get("source_records", []) if r.get("source") == "Himalayas" and not r.get("withdrawn")
            and r.get("source_job_id") not in seen), key=lambda r: r.get("checked_at", ""))
        for record in records[:10]:
            guid = record.get("source_job_id") or ""
            match = re.fullmatch(r"https://himalayas\.app(/companies/[\w-]+/jobs/[\w-]+)/?", guid)
            if not match:
                continue
            try:
                response = requests.get("https://himalayas.app/jobs/api" + match[1], timeout=8, allow_redirects=False)
                if response.status_code in (404, 410):
                    status_checks[guid] = {"withdrawn": True}
                elif response.status_code == 200:
                    payload = response.json()
                    job = payload.get("job", payload)
                    if job.get("guid") == guid:
                        status_checks[guid] = {"source_expiry_at": job.get("expiryDate")}
            except (ValueError, requests.RequestException, AttributeError):
                pass
            status_checks.setdefault(guid, {})["checked_at"] = attempted_at

    def merge(s):
        leads = s.setdefault("leads", {})
        existing_urls = {
            canonical_job_url(v.get("posting", "")): v
            for v in leads.values() if canonical_job_url(v.get("posting", ""))
        }
        added = 0
        duplicates = 0
        for current in leads.values():
            for record in current.get("source_records", []):
                if record.get("source") == "Himalayas":
                    record.update(status_checks.get(record.get("source_job_id"), {}))
        source_counts = {}
        for item in report["jobs"]:
            if not valid_https_url(item.get("posting", "")):
                continue
            posting = item["posting"] if item.get("forum") == "Himalayas" else normalize_gh_url(item["posting"])
            canonical = canonical_job_url(posting)
            source_name = item.get("forum") or "Job feed"
            source_url = item.get("forum_url") or posting
            source_job_id = item.get("source_job_id") or ""
            source_record = {
                "kind": "directory",
                "source": source_name,
                "source_url": source_url,
                "application_url": item["posting"],
                "source_job_id": source_job_id,
                "attribution": "Himalayas API" if source_name == "Himalayas" else source_name,
                "first_seen_at": attempted_at,
                "source_updated_at": item.get("source_updated_at"),
                "source_expiry_at": item.get("source_expiry_at"),
            }
            job = item["job"]
            counts = source_counts.setdefault(source_name, {"new_records": 0, "duplicates": 0})
            lead = next((v for v in leads.values() if item.get("board") and item.get("board_id") and
                         (v.get("board"), v.get("board_id")) == (item["board"], item["board_id"])), None) or (existing_urls.get(canonical) if canonical else None)
            if lead is None and not canonical:
                identity = json.dumps([source_name, source_job_id, source_url, job], sort_keys=True)
                lead = leads.get("forum-" + hashlib.sha1(identity.encode()).hexdigest()[:12])
            if lead is None and source_job_id:
                lead = next((
                    current for current in leads.values()
                    if any(
                        source.get("source") == source_name
                        and source.get("source_job_id") == source_job_id
                        for source in current.get("source_records", [])
                    )
                ), None)
            if lead is not None:
                sources = lead.setdefault("source_records", [])
                lead.setdefault("verification", {
                    "status": "Unverified",
                    "official_application_url": "",
                    "requisition_id": "",
                    "last_verified_at": None,
                    "evidence": "Listing source is known; employer status has not been verified.",
                })
                previous_source = next((
                    source for source in sources
                    if source.get("source") == source_name and (source_job_id and source.get("source_job_id") == source_job_id
                        or not source_job_id and source.get("source_url") == source_url)
                ), None)
                if previous_source:
                    previous_source.update(source_url=source_url, application_url=item["posting"])
                    previous_source.pop("withdrawn", None)
                    previous_source["last_seen_at"] = attempted_at
                    for field in ("source_updated_at", "source_expiry_at"):
                        if source_record[field] is not None:
                            previous_source[field] = source_record[field]
                else:
                    sources.append(source_record)
                for field, value in job.items():
                    if value and not (lead.get("job") or {}).get(field):
                        lead.setdefault("job", {})[field] = value
                if item.get("excerpt") and not lead.get("excerpt"):
                    lead["excerpt"] = item["excerpt"]
                duplicates += 1
                counts["duplicates"] += 1
                existing_urls[canonical] = lead
                continue
            identity = canonical or json.dumps([source_name, source_job_id, source_url, job], sort_keys=True)
            key = "forum-" + hashlib.sha1(identity.encode()).hexdigest()[:12]
            if key in leads:
                key = "forum-" + hashlib.sha1((canonical + source_name).encode()).hexdigest()[:12]
            lead = {
                "id": key,
                "sources": {},
                "source_records": [source_record],
                "first_seen_at": attempted_at,
                "verification": {
                    "status": "Unverified",
                    "official_application_url": "",
                    "requisition_id": "",
                    "last_verified_at": None,
                    "evidence": "Imported from a public directory; employer listing not yet verified.",
                },
                "forum": source_name,
                "forum_url": source_url,
                "excerpt": item.get("excerpt", ""),
                "discovered_by": "forum",
                "posting": posting,
                "status": "Open",
                "job": job,
                "answers": {},
                "questions": [],
                "snooze": "",
                "applied": "",
                "confirmation": "",
                "resume": "",
                **({"contact_email": item["contact_email"]} if item.get("contact_email") else {}),
            }
            if item.get("board") and item.get("board_id"):
                lead.update(board=item["board"], board_id=item["board_id"], board_job=dict(job))
            leads[key] = lead
            existing_urls[canonical] = lead
            added += 1
            counts["new_records"] += 1

        health = s.setdefault("feed_health", {})
        for result in report.get("sources", []):
            name = result["source"]
            previous = health.get(name, {})
            successful = result["status"] == "success"
            record = {
                **previous,
                "status": result["status"],
                "last_attempt_at": attempted_at,
                "records_seen": result.get("records_seen", 0),
                "new_records": source_counts.get(name, {}).get("new_records", 0),
                "duplicates": source_counts.get(name, {}).get("duplicates", 0),
                "error": result.get("error", ""),
            }
            if successful:
                record["last_success_at"] = attempted_at
                record["snapshot_at"] = result.get("snapshot_at")
            health[name] = record
        return added, duplicates
    added, duplicates = modify(uid, merge)
    return {
        "added": added,
        "duplicates": duplicates,
        "forums_checked": report["forums_checked"],
        "unavailable": report["unavailable"],
    }


def recent_openings():
    now = datetime.now(IST).date()
    return active_openings(now.isoformat(), (now - timedelta(days=30)).isoformat())


def merge_career_matches(state, items):
    leads = state.setdefault("leads", {})
    existing = {normalize_gh_url(v["posting"]): v for v in leads.values() if v.get("posting")}
    existing.update((lead["forum_url"], lead) for lead in leads.values() if lead.get("forum") and lead.get("forum_url"))
    for lead in leads.values():
        lead.pop("match_reasons", None)
        lead.pop("match_rank", None)
        lead.pop("fit_evidence", None)
    def eligibility_order(item):
        lead = existing.get(item["posting"]) or {"job": item, "excerpt": item.get("description") or item["excerpt"]}
        return {"Eligible": 0, "Unknown": 1, "Ineligible": 2}[assessment(state, lead)["status"]]
    if not state.get("automation", {}).get("forums_enabled", True):
        items = [item for item in items if not item.get("public_board")]
    ranked = rank_matches(items, discovery_targets(state), state.get("profile", {}), eligibility_order)
    added = 0
    for position, (_, item, reasons) in enumerate(ranked[:50], 1):
        posting = item["posting"]
        lead = existing.get(posting)
        if lead and lead.get("match_rank"):
            continue
        if lead is None:
            key = "career-" + hashlib.sha256(posting.encode()).hexdigest()[:20]
            lead = leads[key] = dict(id=key, sources={}, discovered_by="career site", posting=posting, first_seen_at=datetime.now(timezone.utc).isoformat(),
                                     status="Open", answers={}, questions=[], snooze="", applied="", confirmation="", resume="")
            added += 1
        if lead.get("discovered_by") == "career site":
            lead.update(job={k: item[k] for k in ("role", "company", "location", "skills", "deadline")},
                        excerpt=item["excerpt"], forum_url=item["source"], posted_on=item.get("posted_on", ""))
            if item.get("public_board"):
                lead.update(public_board=item["public_board"], catalog_checked_on=item["catalog_checked_on"])
            if item.get("contact_email") and not lead.get("contact_email"):
                lead["contact_email"] = item["contact_email"]
        prefs = state.get("automation", {})
        evidence = []
        for reason in reasons:
            if reason in {"Early-career title", "India location"}:
                evidence.append(reason)
                continue
            if reason == item["role"]:
                source = prefs.get("role") or prefs.get("skills") or "resume job title"
            elif reason == item["location"]:
                source = prefs.get("location") or state.get("profile", {}).get("Location", "")
            else:
                source = "saved skills"
            evidence.append(f"{reason} (matched against {source})")
        lead.update(match_rank=position, match_reasons=reasons, fit_evidence=evidence)
    return added


def import_career_jobs(uid):
    state = read(uid)[1]
    prefs = discovery_targets(state)
    profile = state.get("profile", {})
    items, pages, failed = [], 0, []
    if prefs.get("career_sites") or prefs.get("role") or prefs.get("skills"):
        items, pages, failed = crawl_career_sites(prefs)
    if not prefs.get("career_sites") and prefs.get("forums_enabled", True):
        public, checked, unavailable = crawl_public_boards(prefs, profile)
        items.extend(public)
        pages += checked
        failed.extend(unavailable)
    store_openings(items, today())
    catalog = recent_openings()
    added = modify(uid, lambda s: merge_career_matches(s, catalog))
    return {"pages": pages, "indexed": len(items), "added": added, "unavailable": failed}


def prepare(uid, *, career_search=False):
    discover(uid)
    report = import_boards(uid)
    crawl_missing_postings(uid)
    forum_report = import_forum_jobs(uid)
    if career_search and read(uid)[1].get("automation", {}).get("forums_enabled", True):
        import_career_jobs(uid)
    unavailable_notes = []
    if report["unavailable"]:
        unavailable_notes.append("Could not refresh employer boards: " + ", ".join(report["unavailable"]))
    if forum_report.get("unavailable") and forum_report.get("forums_checked") == 0:
        unavailable_notes.append("Daily job forums were temporarily unreachable.")
    if unavailable_notes:
        modify(uid, lambda s: s.update(sync_note=" ".join(unavailable_notes)))
    for item in list(read(uid)[1].get("leads", {}).values()):
        if item["status"] != "Open" or not GH.fullmatch(item["posting"]):
            continue
        def mark_unverified(state, key=item["id"]):
            lead = state.get("leads", {}).get(key)
            if not lead or lead.get("posting") != item["posting"]:
                return
            verification = dict(lead.get("verification") or {})
            verification.update(
                status="Unverified", last_verified_at=datetime.now(timezone.utc).isoformat(),
                evidence="The employer listing could not be checked; access errors do not imply closure.",
            )
            lead["verification"] = verification

        try:
            save_questions(uid, item["id"], item["posting"], load_questions(item["posting"]))
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code in (404, 410):
                def close_listing(state, key=item["id"]):
                    lead = state.get("leads", {}).get(key)
                    if lead and lead.get("posting") == item["posting"]:
                        lead["board_open"] = False
                        lead["verification"] = {
                            "status": "Closed",
                            "official_application_url": item["posting"],
                            "requisition_id": (parse_gh_parts(item["posting"]) or ("", ""))[1],
                            "last_verified_at": datetime.now(timezone.utc).isoformat(),
                            "evidence": f"Employer's Greenhouse API returned HTTP {exc.response.status_code}.",
                        }
                modify(uid, close_listing)
            else:
                LOG.info("Posting verification unavailable for account %s", uid)
                modify(uid, mark_unverified)
        except (requests.RequestException, ValueError):
            LOG.info("Posting verification unavailable for account %s", uid)
            modify(uid, mark_unverified)

    alert_verified_matches(uid)
    modify(uid, prune_cache)
    apply_matches(uid, today(), report["unavailable"])
    user_row = db_get_user_by_id(uid) or {}
    auto_email_prospects(uid, today(), gemini_api_key=user_row.get("gemini_api_key"))


def alert_verified_matches(uid):
    from collector import sql, send_telegram_message
    prefs = read(uid)[1].get("automation", {})
    if not prefs.get("telegram_matches") or not (prefs.get("role") or prefs.get("skills")):
        return
    linked = sql("SELECT sender FROM collector_links WHERE user_id=$1", uid, rows=True)
    sender = (linked[0].get("sender") or "") if linked else ""
    if not sender.startswith("tg:"):
        return
    def claim(state):
        alerts = []
        for lead in state.get("leads", {}).values():
            verification = lead.get("verification", {})
            job = lead.get("board_job") or lead.get("job", {})
            if (lead.get("match_alerted") or lead["status"] != "Open" or expired(lead)
                    or verification.get("status") != "Open" or not verification.get("official_application_url")
                    or not role_matches(prefs.get("role", ""), job.get("role", ""), skills=prefs.get("skills", ""))
                    or not location_matches(prefs.get("location", ""), job.get("location", ""))):
                continue
            lead["match_alerted"] = True
            alerts.append(f"{job.get('role')} at {job.get('company')}\n{verification['official_application_url']}")
        return alerts
    for message in modify(uid, claim):
        send_telegram_message(sender[3:], message)


def smtp_ready():
    if os.getenv("JOB_SCHEDULER") == "external":
        return os.getenv("EXTERNAL_EMAIL_ENABLED", "").lower() == "true"
    return bool(os.getenv("SMTP_HOST") and os.getenv("SMTP_FROM"))


def sheet_id(user):
    return json.loads(os.getenv("JOB_SHEETS", "{}")).get(user["username"], "")


def reminder_status(state):
    test = state.get("test_email", {})
    test_state = test.get("status", "")
    if test_state == "sending" and test.get("started", 0) + 300 < time.time():
        test_state = "unconfirmed"
    return {"last_sync_at": state.get("last_sync_at"), "last_email_at": state.get("last_email_at"),
            "last_email_kind": state.get("last_email_kind"), "test_state": test_state,
            "inbox_enabled": state.get("inbox_enabled", False),
            "test_requested_at": test.get("requested_at"), "sync": state.get("sync_note", ""),
            "delivery": state.get("delivery", "")}


def record_sync(uid):
    modify(uid, lambda s: s.update(last_sync_at=datetime.now(IST).isoformat()))


def prune_cache(state, source=None):
    days = state.get("automation", {}).get("retention_days", 0)
    if not days and source is None:
        return
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    for key, lead in list(state.get("leads", {}).items()):
        records = lead.get("source_records", [])
        def remove(record):
            if source is not None:
                return record.get("source") == source
            if record.get("kind") not in {"directory", "employer_board"} and not lead.get("forum"):
                return False
            seen = record.get("last_seen_at") or record.get("first_seen_at")
            return isinstance(seen, str) and seen < cutoff
        kept = [r for r in records if not remove(r)]
        if len(kept) == len(records):
            continue
        if not kept and not lead.get("sources") and lead["status"] == "Open" and not any(
                lead.get(k) for k in ("answers", "attempt", "applied", "queued_email", "eligibility_review", "referrals", "referral_until", "email_sent_at", "snooze")):
            del state["leads"][key]
        else:
            lead["source_records"] = kept


def snapshot(uid, user):
    state = read(uid)[1]
    profile = state.get("profile", {})
    resume_file = state.get("resume_file")
    smtp_cfg = state.get("smtp") or {}
    return {"enabled": state.get("enabled", False), "email": state.get("email", ""), "smtp_ready": smtp_ready(),
            "smtp_configured": smtp_sender_ready(state),
            "smtp_sender": {
                "host": smtp_cfg.get("host", ""),
                "port": smtp_cfg.get("port", 587),
                "user": smtp_cfg.get("user", ""),
                "from_email": smtp_cfg.get("from_email", ""),
                "has_password": bool(smtp_cfg.get("password")),
            },
            **reminder_status(state), "digest": state.get("digest", ""),
            "sheet": sheet_id(user), "sheet_note": state.get("sheet_note", ""),
            "automation": state.get("automation", {}), "profile_fields": PROFILE_FIELDS,
            "resume_version": state.get("resume_version"),
            "resume_versions": {key: v["filename"] for key, v in state.get("resume_versions", {}).items()},
            "parsed_resume": state.get("parsed_resume", {}),
            "candidate_facts": candidate_facts(state),
            "feed_names": [f.name for f in JOB_FORUMS],
            "feed_health": state.get("feed_health", {}),
            "resume_file": {k: v for k, v in resume_file.items() if k != "content_b64"} if resume_file else None,
            "discovery": discovery_status(state),
            "profile": profile, "due": len(due_leads(state, today())),
            "leads": [dict(v, review_version=review_version(state, v), eligibility=assessment(state, v), filled_answers={q["label"]: form_answer(q, v, profile) for q in v["questions"]}, action=next_action(v, profile)) for v in state.get("leads", {}).values() if v["status"] != "Open" or not expired(v)]}


def match_cached_openings(uid):
    catalog = recent_openings()
    if catalog:
        modify(uid, lambda state: merge_career_matches(state, catalog))


@router.get("")
def queue(user=Depends(get_current_user)):
    uid = user["id"]
    discover(uid)
    modify(uid, prune_cache)
    match_cached_openings(uid)
    return snapshot(uid, user)


@router.get("/morning")
def morning_update(user=Depends(get_current_user)):
    state = read(user["id"])[1]
    return {"day": state.get("digest_day", ""), "digest": state.get("digest", ""),
            "enabled": state.get("enabled", False), **reminder_status(state)}


@router.get("/autofill.zip")
def extension_download(user=Depends(get_current_user)):
    folder = Path(__file__).resolve().parent.parent / "autofill-extension"
    data = io.BytesIO()
    with ZipFile(data, "w", ZIP_DEFLATED) as archive:
        for name in ("manifest.json", "background.js", "fill.html", "fill.js"):
            archive.write(folder / name, name)
    return Response(data.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": "attachment; filename=instaclip-autofill.zip"})


class ApplicantSettings(BaseModel):
    profile: dict[str, str]
    boards: list[str] = Field(default_factory=list, max_length=5)
    lever_boards: list[str] = Field(default_factory=list, max_length=10)
    ashby_boards: list[str] = Field(default_factory=list, max_length=10)
    disabled_sources: list[str] = Field(default_factory=list, max_length=20)
    retention_days: int = Field(default=0, ge=0, le=730)
    telegram_matches: bool = False
    email_recipient: str = Field(default="", max_length=254)
    career_sites: list[str] = Field(default_factory=list, max_length=10)
    role: str = Field(default="", max_length=100)
    location: str = Field(default="", max_length=100)
    skills: str = Field(default="", max_length=300)
    forums_enabled: bool = True
    himalayas_enabled: bool = True
    submit: bool = False
    auto_email_apply: bool = False
    auto_email_max: int = Field(default=3, ge=1, le=10)
    smtp_host: str = Field(default="", max_length=120)
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_user: str = Field(default="", max_length=254)
    smtp_password: str = Field(default="", max_length=256)
    smtp_from: str = Field(default="", max_length=254)


@router.put("/profile")
def save_profile(req: ApplicantSettings, user=Depends(get_current_user)):
    boards = list(dict.fromkeys(b.strip().lower() for b in req.boards if b.strip()))
    if any(not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", b) for b in req.lever_boards + req.ashby_boards):
        raise HTTPException(422, "Enter employer board names.")
    if req.email_recipient and not EMAIL_FIND_RE.fullmatch(req.email_recipient):
        raise HTTPException(422, "Enter a valid automatic email recipient.")
    sites = list(dict.fromkeys(url.strip() for url in req.career_sites if url.strip()))
    if any(len(url) > 2048 or not valid_https_url(url) for url in sites):
        raise HTTPException(422, "Enter a public HTTPS URL for each career site.")
    if any(not re.fullmatch(r"[a-z0-9_-]{1,80}", b) for b in boards):
        raise HTTPException(422, "Enter Greenhouse board names, separated by commas.")
    if req.submit and boards and not req.role.strip():
        raise HTTPException(422, "Enter a target role to enable automated board submissions.")
    if req.submit and not boards and not (req.forums_enabled and (req.role.strip() or req.skills.strip())):
        raise HTTPException(422, "Enter a target role/skills for daily job forums or select at least one employer board.")
    if any(k not in PROFILE_FIELDS or len(v) > 30000 for k, v in req.profile.items()):
        raise HTTPException(422, "Invalid application profile field.")
    def save(s):
        profile = s.setdefault("profile", {})
        resume_changed = "Resume" in req.profile and req.profile["Resume"].strip() != profile.get("Resume", "")
        if resume_changed:
            remember_resume(s)
            s.pop("resume_file", None)
            s.pop("parsed_resume", None)
        for key, value in req.profile.items():
            if value.strip():
                profile[key] = value.strip()
            else:
                profile.pop(key, None)
        if resume_changed:
            remember_resume(s)
        if req.telegram_matches and not s.get("automation", {}).get("telegram_matches"):
            for lead in s.get("leads", {}).values():
                if lead.get("verification", {}).get("status") == "Open":
                    lead["match_alerted"] = True
        s["automation"] = dict(
            boards=boards, lever_boards=list(dict.fromkeys(req.lever_boards)), ashby_boards=list(dict.fromkeys(req.ashby_boards)),
            retention_days=req.retention_days, disabled_sources=req.disabled_sources, telegram_matches=req.telegram_matches, email_recipient=req.email_recipient.lower(),
            career_sites=sites,
            role=req.role.strip(),
            location=req.location.strip(),
            skills=req.skills.strip(),
            forums_enabled=req.forums_enabled,
            himalayas_enabled=req.himalayas_enabled,
            submit=req.submit,
            auto_email_apply=req.auto_email_apply,
            auto_email_max=req.auto_email_max,
        )
        if req.smtp_host.strip() or req.smtp_user.strip() or req.smtp_from.strip() or req.smtp_password:
            smtp_cfg = s.setdefault("smtp", {})
            if req.smtp_host.strip():
                smtp_cfg["host"] = req.smtp_host.strip()
            smtp_cfg["port"] = req.smtp_port
            if req.smtp_user.strip():
                smtp_cfg["user"] = req.smtp_user.strip()
            if req.smtp_from.strip():
                smtp_cfg["from_email"] = req.smtp_from.strip()
            elif req.smtp_user.strip() and not smtp_cfg.get("from_email"):
                smtp_cfg["from_email"] = req.smtp_user.strip()
            if req.smtp_password:
                smtp_cfg["password"] = req.smtp_password
    modify(user["id"], save)
    return {"saved": True}


class SourceRequest(BaseModel):
    source: str = Field(max_length=110)


@router.post("/sources/sync")
def sync_source(req: SourceRequest, user=Depends(get_current_user)):
    uid = user["id"]
    prefs = read(uid)[1].get("automation", {})
    if req.source in {f.name for f in JOB_FORUMS}:
        if req.source in prefs.get("disabled_sources", []) or not prefs.get("forums_enabled", True) or (
                req.source == "Himalayas" and not prefs.get("himalayas_enabled", True)):
            raise HTTPException(409, "Enable this source before syncing.")
        return import_forum_jobs(uid, only=req.source)
    configured = {f"{provider}/{b}" for provider, field in (("Greenhouse", "boards"), ("Lever", "lever_boards"),
                  ("Ashby", "ashby_boards")) for b in prefs.get(field, [])}
    if req.source not in configured:
        raise HTTPException(404, "Source is not configured.")
    report = import_boards(uid, req.source)
    alert_verified_matches(uid)
    return report


@router.post("/sources/clear")
def clear_source(req: SourceRequest, user=Depends(get_current_user)):
    def clear(state):
        state.get("feed_health", {}).pop(req.source, None)
        prune_cache(state, source=req.source)
    modify(user["id"], clear)
    return {"cleared": True}


@router.post("/discover")
def refresh_boards(user=Depends(get_current_user)):
    uid = user["id"]
    discover(uid)
    board_report = import_boards(uid)
    crawled = crawl_missing_postings(uid)
    forum_report = import_forum_jobs(uid)
    careers = import_career_jobs(uid)
    for item in list(read(uid)[1].get("leads", {}).values()):
        if item["status"] == "Open" and GH.fullmatch(item["posting"]) and not item["questions"]:
            try:
                save_questions(uid, item["id"], item["posting"], load_questions(item["posting"]))
            except requests.RequestException:
                continue
    alert_verified_matches(uid)
    return {
        "added": board_report["added"] + forum_report["added"] + careers["added"],
        "career_pages": careers["pages"], "career_indexed": careers["indexed"],
        "board_added": board_report["added"],
        "forum_added": forum_report["added"],
        "crawled": crawled,
        "forums_checked": forum_report["forums_checked"],
        "unavailable": board_report["unavailable"] + forum_report["unavailable"] + careers["unavailable"],
    }


def discovery_status(state):
    run = state.get("discovery", {})
    if run.get("status") == "running" and time.time() - run["started"] > 1800:
        return {"status": "error", "message": "Discovery was interrupted. Start a new search."}
    return run


@router.get("/discovery")
def get_discovery(user=Depends(get_current_user)):
    return discovery_status(read(user["id"])[1])


@router.post("/discovery", status_code=202)
def start_discovery(tasks: BackgroundTasks, user=Depends(get_current_user)):
    uid = user["id"]
    run = {"status": "running", "id": uuid4().hex, "started": time.time()}
    def claim(state):
        current = discovery_status(state)
        if current.get("status") == "running":
            return current
        state["discovery"] = run
        return run
    claimed = modify(uid, claim)
    if claimed["id"] == run["id"]:
        def work():
            try:
                result = {"status": "done", **refresh_boards({"id": uid})}
            except Exception:
                LOG.exception("Job discovery failed for account %s", uid)
                result = {"status": "error", "message": "Discovery ended early. Saved openings are available. Retry the search."}
            def finish(state):
                if state.get("discovery", {}).get("id") == run["id"]:
                    state["discovery"] = {**run, **result}
            modify(uid, finish)
        tasks.add_task(work)
    return claimed


class Preferences(BaseModel):
    enabled: bool
    inbox_enabled: bool | None = None
    email: str = Field(default="", max_length=254)


@router.put("/settings")
def preferences(req: Preferences, user=Depends(get_current_user)):
    email = req.email.strip()
    if email and not re.fullmatch(r"[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+", email):
        raise HTTPException(422, "Enter one valid email address.")
    if email and not smtp_ready():
        raise HTTPException(422, "Configure email on the reminder runner before saving a recipient.")
    def save(s):
        if req.inbox_enabled is not None and req.inbox_enabled != s.get("inbox_enabled", False):
            s.update(inbox_enabled=req.inbox_enabled, sync_note="Instagram inbox sync enabled." if req.inbox_enabled
                     else "Instagram inbox sync paused. Reminders use saved jobs.")
        if email != s.get("email"):
            s.pop("test_email", None)
            # A dashboard-only digest can still be emailed by today's catch-up run.
            day = today()
            if (email and not s.get("email") and s.get("morning_run", {}).get("done") == day
                    and s.get("delivery") == f"Morning digest ready in InstaClip for {day}."):
                s.pop("morning_run")
        s.update(enabled=req.enabled, email=email)
    modify(user["id"], save)
    return {"saved": True}


class Edit(BaseModel):
    action: Literal["posting", "answer", "snooze", "resume", "filed", "skip", "check", "contact_email", "company", "review", "referral_first", "release", "role", "location"]
    value: str = Field(default="", max_length=12000)
    label: str = Field(default="", max_length=300)
    remember: bool = False
    resume_version: str = Field(default="", max_length=200)
    review_version: str = Field(default="", max_length=64)


@router.post("/{key}/edit")
def edit(key: str, req: Edit, user=Depends(get_current_user)):
    uid = user["id"]
    value = req.value.strip()
    if req.action == "posting" and not valid_url(value):
        raise HTTPException(422, "Enter an HTTPS link to the employer posting.")
    if req.action == "contact_email" and value and not EMAIL_FIND_RE.fullmatch(value):
        raise HTTPException(422, "Enter a valid hiring contact email address.")
    if req.action == "company" and not value:
        raise HTTPException(422, "Enter a company name.")
    def change(s):
        lead = s.get("leads", {}).get(key)
        if not lead:
            raise HTTPException(404, "Application not found.")
        lead.pop("automation_note", None)
        if req.action == "review":
            if req.label not in {"Eligible", "Ineligible", "Unknown"} or not value:
                raise HTTPException(422, "Record the mandatory requirements and supporting evidence.")
            version = review_version(s, lead)
            if req.review_version != version:
                raise HTTPException(409, "Refresh the posting and resume before saving this review.")
            lead["eligibility_review"] = dict(status=req.label, evidence=value[:2000], version=version)
            return False
        if req.action in {"referral_first", "release"}:
            if lead["status"] != "Open" or lead.get("attempt") or lead.get("queued_email"):
                raise HTTPException(409, "This application is already in progress.")
            if req.action == "release":
                lead.pop("referral_until", None)
            else:
                if not re.fullmatch(r"[0-9]{1,2}", value) or not 1 <= int(value) <= 90:
                    raise HTTPException(422, "Choose a wait of 1 to 90 days.")
                lead["referral_until"] = (datetime.now(timezone.utc).date() + timedelta(days=int(value))).isoformat()
            return False
        if req.action in {"role", "location"}:
            if not value:
                raise HTTPException(422, "Enter a value.")
            lead.setdefault("job", {})[req.action] = value[:200]
            return False
        if req.action == "company":
            lead.setdefault("job", {})["company"] = value[:200]
            lead.pop("referrals", None)
            return False
        if req.action == "contact_email":
            if value:
                lead["contact_email"] = value.lower()
            else:
                lead.pop("contact_email", None)
            return False
        if req.action == "posting":
            canonical_posting = canonical_job_url(value)
            duplicate = next((v for v in s["leads"].values()
                              if canonical_posting and v["id"] != key and canonical_job_url(v.get("posting", "")) == canonical_posting), None)
            if duplicate:
                if lead["status"] != "Open" or any(lead.get(k) for k in ("attempt", "applied", "queued_email", "referral_until", "eligibility_review")):
                    raise HTTPException(409, "Another record tracks this posting. Keep the application history here.")
                duplicate["sources"].update(lead["sources"])
                duplicate["answers"] = {**lead["answers"], **duplicate["answers"]}
                duplicate_sources = duplicate.setdefault("source_records", [])
                for source in lead.get("source_records", []):
                    if not any(
                        existing_source.get("source_job_id") == source.get("source_job_id")
                        and existing_source.get("source") == source.get("source")
                        for existing_source in duplicate_sources
                    ):
                        duplicate_sources.append(source)
                del s["leads"][key]
                return True
            if lead["posting"] != value:
                lead.update(
                    posting=value,
                    questions=[],
                    answers={},
                    board_open=False,
                    verification={
                        "status": "Unverified",
                        "official_application_url": "",
                        "requisition_id": "",
                        "last_verified_at": None,
                        "evidence": "The application URL changed and must be checked against the employer listing.",
                    },
                )
                lead.pop("board", None)
                lead.pop("board_id", None)
                lead.pop("employer_requirements", None)
                lead.pop("employer_version", None)
                lead.pop("board_job", None)
        elif req.action == "answer":
            if not req.label.strip() or not value:
                raise HTTPException(422, "Enter a question and its answer.")
            lead["answers"][req.label] = value
            if req.remember:
                s.setdefault("profile", {})[req.label] = value
        elif req.action == "snooze":
            lead["snooze"] = (datetime.now(IST).date() + timedelta(days=1)).isoformat()
        elif req.action == "resume":
            if lead.get("applied") or lead.get("attempt"):
                raise HTTPException(409, "An existing application attempt requires manual follow-up.")
            lead.update(status="Open", snooze="", applied="", confirmation="")
        elif req.action == "filed":
            lead.update(status="Filed", applied=lead["applied"] or today(), confirmation=value, resume=req.resume_version)
        else:
            lead["status"] = "Check confirmation" if req.action == "check" else "Skipped"
    if modify(uid, change):
        return {"message": "This posting is already tracked. Its source reels have been grouped."}
    if req.action == "posting" and GH.fullmatch(value):
        try:
            save_questions(uid, key, value, load_questions(value))
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code in (404, 410):
                gh = parse_gh_parts(value)
                modify(uid, lambda s: s.get("leads", {}).get(key, {}).update(
                    board_open=False,
                    verification={
                        "status": "Closed",
                        "official_application_url": value,
                        "requisition_id": gh[1] if gh else "",
                        "last_verified_at": datetime.now(timezone.utc).isoformat(),
                        "evidence": f"Employer's Greenhouse API returned HTTP {exc.response.status_code}.",
                    },
                ))
                return {"message": "Posting saved, but the employer API reports it closed."}
            return {"message": "Posting saved. Employer status could not be verified yet."}
        except (requests.RequestException, ValueError):
            return {"message": "Posting saved. Employer status could not be verified yet."}
    return {"saved": True}


class ResumeUploadReq(BaseModel):
    filename: str = Field(default="resume.pdf", max_length=160)
    mime_type: str = Field(default="application/pdf", max_length=120)
    content_b64: str = Field(default="", max_length=6_000_000)
    raw_text: str = Field(default="", max_length=60000)


@router.post("/resume/upload")
def upload_resume(req: ResumeUploadReq, user=Depends(get_current_user)):
    uid = user["id"]
    raw_bytes = None
    if req.content_b64.strip():
        try:
            raw_bytes = base64.b64decode(req.content_b64.strip(), validate=True)
        except Exception:
            raise HTTPException(422, "Invalid resume file encoding.")
        if len(raw_bytes) > MAX_RESUME_BYTES:
            raise HTTPException(413, "Resume file must be 4 MB or smaller.")
    if not raw_bytes and not req.raw_text.strip():
        raise HTTPException(422, "Upload a PDF, DOCX, or TXT resume, or paste your resume text.")

    parsed = parse_resume(
        filename=req.filename,
        raw_bytes=raw_bytes,
        raw_text=req.raw_text,
        gemini_api_key=user.get("gemini_api_key"),
    )
    if not (parsed.get("raw_text") or "").strip():
        raise HTTPException(422, "Could not read text from that resume file. Try a text-based PDF, DOCX, or paste text.")
    saved = save_resume_to_workspace(uid, req.filename, req.mime_type, raw_bytes, parsed)
    return {"status": "success", **saved}


@router.get("/resume/download")
def download_resume(user=Depends(get_current_user)):
    state = read(user["id"])[1]
    resume_file = state.get("resume_file")
    if not resume_file or not resume_file.get("content_b64"):
        raise HTTPException(404, "No resume file stored yet.")
    raw = base64.b64decode(resume_file["content_b64"])
    filename = re.sub(r'[^A-Za-z0-9._-]', "_", resume_file.get("filename") or "resume.pdf")
    return Response(
        raw,
        media_type=resume_file.get("mime_type") or "application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/resume/versions/{version}")
def select_resume_version(version: str, user=Depends(get_current_user)):
    def select(state):
        saved = state.get("resume_versions", {}).get(version)
        if not saved:
            raise HTTPException(404, "Resume version not found.")
        remember_resume(state)
        state.setdefault("profile", {})["Resume"] = saved["text"]
        state.update(resume_version=version, parsed_resume=saved["parsed"], resume_file=saved["file"])
    modify(user["id"], select)
    return {"selected": version}


@router.delete("/resume")
def delete_resume(user=Depends(get_current_user)):
    def clear(s):
        s.pop("resume_file", None)
        s.pop("parsed_resume", None)
        s.pop("resume_versions", None)
        s.pop("resume_version", None)
        s.get("profile", {}).pop("Resume", None)
    modify(user["id"], clear)
    return {"deleted": True}


class ReferralReq(BaseModel):
    contact_index: int | None = None
    refresh: bool = False


@router.post("/{key}/referrals")
def get_or_build_referrals(key: str, req: ReferralReq, user=Depends(get_current_user)):
    uid = user["id"]
    state = read(uid)[1]
    lead = state.get("leads", {}).get(key)
    if not lead:
        raise HTTPException(404, "Application not found.")
    profile = state.get("profile", {})
    parsed_resume = state.get("parsed_resume")
    gemini_key = user.get("gemini_api_key")

    if lead.get("applied") or lead["status"] == "Filed":
        job = lead.get("job") or {}
        message = f"Hi, I applied for {job.get('role') or 'the opening'} at {job.get('company') or 'your company'}. Could you point me to the right person to follow up with?"
        return {"dm_message": message, "connection_note": message[:295], "contacts": []}
    cached = lead.get("referrals")
    if cached and not req.refresh:
        contacts = cached.get("contacts") or []
        if req.contact_index is not None and 0 <= req.contact_index < len(contacts):
            drafts = draft_referral_messages(
                lead.get("job") or {},
                profile,
                lead.get("posting", ""),
                contacts[req.contact_index],
                parsed_resume,
                gemini_key,
            )
            result = {**cached, **drafts, "selected_index": req.contact_index}
            modify(uid, lambda s: s.get("leads", {}).get(key, {}).update(referrals=result))
            return result
        return cached

    result = find_company_referrals(
        job=lead.get("job") or {},
        profile=profile,
        posting=lead.get("posting", ""),
        parsed_resume=parsed_resume,
        gemini_api_key=gemini_key,
    )
    result["updated_at"] = datetime.now(IST).isoformat()
    result["selected_index"] = 0 if result.get("contacts") else None

    def save(s):
        cur = s.get("leads", {}).get(key)
        if cur:
            cur["referrals"] = result

    modify(uid, save)
    return result


@router.post("/{key}/email-draft")
def get_email_draft(key: str, user=Depends(get_current_user)):
    state = read(user["id"])[1]
    lead = state.get("leads", {}).get(key)
    if not lead:
        raise HTTPException(404, "Application not found.")
    if lead.get("applied") or lead.get("attempt") or lead["status"] != "Open":
        raise HTTPException(409, "Use the referral follow-up for this application.")
    job = lead.get("job") or {}
    to_email = (lead.get("contact_email") or job.get("contact_email") or "").strip()
    draft = draft_application_email(
        job=job,
        profile=state.get("profile", {}),
        parsed_resume=state.get("parsed_resume"),
        posting=lead.get("posting", ""),
        excerpt=lead.get("excerpt", ""),
        gemini_api_key=user.get("gemini_api_key"),
    )
    resume_file = state.get("resume_file")
    return {
        "to_email": to_email,
        "subject": draft["subject"],
        "body": draft["body"],
        "has_resume_file": bool(resume_file and resume_file.get("content_b64")),
        "resume_filename": (resume_file or {}).get("filename") or ("Resume.txt" if state.get("profile", {}).get("Resume") else ""),
        "smtp_configured": smtp_sender_ready(state),
    }


class SendAppEmailReq(BaseModel):
    to_email: str = Field(..., max_length=254)
    subject: str = Field(..., min_length=2, max_length=200)
    body: str = Field(..., min_length=10, max_length=15000)


@router.post("/{key}/send-email")
def send_app_email(key: str, req: SendAppEmailReq, user=Depends(get_current_user)):
    uid = user["id"]
    to_email = req.to_email.strip().lower()
    if not EMAIL_FIND_RE.fullmatch(to_email):
        raise HTTPException(422, "Enter a valid recipient email address.")

    state = read(uid)[1]
    lead = state.get("leads", {}).get(key)
    if not lead:
        raise HTTPException(404, "Application not found.")
    if lead["status"] != "Open" or lead.get("attempt") or lead.get("applied") or lead.get("queued_email") or lead.get("referral_until", "") > today():
        raise HTTPException(409, "This application is on hold or already submitted.")
    if not smtp_sender_ready(state):
        raise HTTPException(422, "Configure your sender SMTP credentials (e.g. Gmail App Password) in Resume & Auto first.")

    resume_name = (state.get("resume_file") or {}).get("filename") or "Resume text"
    def claim(current):
        item = current.get("leads", {}).get(key)
        if item != lead or current.get("profile") != state.get("profile") or current.get("resume_file") != state.get("resume_file"):
            raise HTTPException(409, "The application changed. Review the latest draft.")
        item["attempt"] = dict(channel="Email", recipient=to_email, started_at=datetime.now(IST).isoformat())
        item["status"] = "Check confirmation"
    modify(uid, claim)
    try:
        send_application_email(
            to_email=to_email,
            subject=req.subject,
            body=req.body,
            profile=state.get("profile", {}),
            resume_file=state.get("resume_file"),
            smtp_config=state.get("smtp"),
        )
    except OSError as exc:
        if os.getenv("JOB_SCHEDULER") == "external" and exc.errno in {101, 111, 10051, 10061}:
            def queue_it(s):
                cur = s.get("leads", {}).get(key)
                if cur:
                    cur["contact_email"] = to_email
                    cur["queued_email"] = {
                        "to_email": to_email,
                        "subject": req.subject.strip(),
                        "body": req.body.strip(),
                        "status": "queued",
                        "resume_version": review_version(state, lead),
                        "queued_at": datetime.now(IST).isoformat(),
                    }
                    cur["automation_note"] = f"Email to {to_email} queued for external GitHub Actions runner."
            modify(uid, queue_it)
            repo = os.getenv("JOB_WORKFLOW_REPO", "")
            token = os.getenv("JOB_WORKFLOW_TOKEN")
            if token and re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
                try:
                    requests.post(
                        f"https://api.github.com/repos/{repo}/actions/workflows/job-reminders.yml/dispatches",
                        headers={"Authorization": f"Bearer {token}"},
                        json={"ref": os.getenv("JOB_WORKFLOW_REF", "main"), "inputs": {"task": "test-email"}},
                        timeout=10,
                        allow_redirects=False,
                    )
                except requests.RequestException:
                    pass
            return {
                "status": "queued",
                "to_email": to_email,
                "resume": resume_name,
                "message": f"Queued for external runner (host blocked direct SMTP port: {exc}). Or use Open in Gmail for instant send!",
            }
        raise HTTPException(
            502,
            f"SMTP network error ({exc}). Your cloud host may block outbound SMTP ports 587/465 — click 'Open in Gmail' to send immediately.",
        )
    except Exception as exc:
        raise HTTPException(502, f"Email could not be sent: {exc}")

    day = today()

    def finish(s):
        cur = s.get("leads", {}).get(key)
        if cur:
            cur.pop("queued_email", None)
            cur.update(
                contact_email=to_email,
                status="Filed",
                applied=cur.get("applied") or day,
                confirmation=f"Emailed {to_email}",
                email_sent_at=datetime.now(IST).isoformat(),
                resume=resume_name,
                automation_note="",
            )

    modify(uid, finish)
    return {"status": "sent", "to_email": to_email, "resume": resume_name}


def rows(state, filed):
    result = [list(COLUMNS)]
    for v in state.get("leads", {}).values():
        if (v["status"] == "Filed") != filed:
            continue
        job = v["job"]
        result.append([job.get("company", ""), job.get("role", ""), job.get("location", ""),
                       job.get("deadline", ""), next_action(v, state.get("profile", {})), v["posting"],
                       " ".join(v["sources"].values()), v["applied"], v["confirmation"], v["resume"], v["snooze"]])
    return result


@router.get("/export.csv")
def export(filed: bool = True, user=Depends(get_current_user)):
    discover(user["id"])
    out = io.StringIO()
    writer = csv.writer(out)
    for row in rows(read(user["id"])[1], filed):
        writer.writerow(["'" + v if v.lstrip().startswith(("=", "+", "-", "@")) else v for v in row])
    name = "Filed applications" if filed else "Pipeline"
    return Response("\ufeff" + out.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}.csv"'})


def sync_sheet(user):
    """Write only the two managed tabs in the operator-mapped spreadsheet."""
    sid = sheet_id(user)
    if not sid:
        return
    from google.auth import default
    from google.auth.transport.requests import AuthorizedSession
    credentials, _ = default(scopes=["https://www.googleapis.com/auth/spreadsheets"])
    state = read(user["id"])[1]
    url = f"https://sheets.googleapis.com/v4/spreadsheets/{sid}"
    with AuthorizedSession(credentials) as session:
        meta = session.get(url, params={"fields": "sheets.properties(sheetId,title)"}, timeout=20)
        meta.raise_for_status()
        tabs = {s["properties"]["title"]: s["properties"]["sheetId"] for s in meta.json()["sheets"]}
        ops = []
        for title, filed in [("Pipeline", False), ("Filed applications", True)]:
            if title not in tabs:
                tabs[title] = max(tabs.values(), default=0) + 1
                ops.append({"addSheet": {"properties": {"sheetId": tabs[title], "title": title,
                                                       "gridProperties": {"frozenRowCount": 1}}}})
            values = [{"values": [{"userEnteredValue": {"stringValue": cell}} for cell in row]}
                      for row in rows(state, filed)]
            ops.append({"updateCells": {"range": {"sheetId": tabs[title], "startRowIndex": 0,
                                                 "startColumnIndex": 0, "endColumnIndex": len(COLUMNS)},
                                        "rows": values, "fields": "userEnteredValue"}})
        res = session.post(url + ":batchUpdate", json={"requests": ops}, timeout=30)
        res.raise_for_status()


@router.post("/sheet")
def publish(user=Depends(get_current_user)):
    if not sheet_id(user):
        raise HTTPException(422, "Connect a tracker spreadsheet on the server first.")
    try:
        sync_sheet(user)
    except Exception:
        raise HTTPException(502, "Could not sync the sheet. Check the spreadsheet ID and editor access.")
    return {"saved": True}


def send_email(address, body, date_key, uid, *, html=None, subject="Your InstaClip job reminders"):
    missing = [key for key in ("SMTP_HOST", "SMTP_FROM") if not os.getenv(key)]
    if os.getenv("SMTP_USER") and not os.getenv("SMTP_PASSWORD"):
        missing.append("SMTP_PASSWORD")
    if missing:
        raise ValueError("Missing reminder runner settings: " + ", ".join(missing))
    msg = EmailMessage()
    msg["From"] = os.environ["SMTP_FROM"]
    msg["To"] = address
    msg["Subject"] = subject
    msg["Message-ID"] = f"<instaclip-{uid}-{date_key}@{msg['From'].split('@')[-1].strip('>')}>"
    msg.set_content(body)
    if html:
        msg.add_alternative(html, subtype="html")
    context = ssl.create_default_context()
    port = int(os.getenv("SMTP_PORT", "587"))
    connection = smtplib.SMTP_SSL if port == 465 else smtplib.SMTP
    tls_options = {"context": context} if port == 465 else {}
    with connection(os.environ["SMTP_HOST"], port, timeout=20, **tls_options) as smtp:
        if port != 465:
            smtp.starttls(context=context)
        if os.getenv("SMTP_USER"):
            smtp.login(os.environ["SMTP_USER"], os.environ.get("SMTP_PASSWORD", ""))
        smtp.send_message(msg)


def process_test_email(uid):
    def claim(s):
        test = s.get("test_email", {})
        if test.get("status") == "queued" and s.get("email"):
            test.update(status="sending", started=time.time())
            return test["id"], s["email"]
    pending = modify(uid, claim)
    if not pending:
        return
    request_id, address = pending

    def finish(s, status):
        if s.get("test_email", {}).get("id") == request_id:
            s["test_email"]["status"] = status
        if status == "sent":
            s.update(last_email_at=datetime.now(IST).isoformat(), last_email_kind="Test")
    try:
        send_email(address, "Your InstaClip reminder sender is working. Your daily schedule is unchanged.",
                   request_id, uid, subject="InstaClip reminder test")
    except Exception:
        modify(uid, lambda s: finish(s, "failed"))
        raise
    modify(uid, lambda s: finish(s, "sent"))


@router.post("/test-email")
def request_test_email(user=Depends(get_current_user)):
    uid = user["id"]
    if not smtp_ready():
        raise HTTPException(422, "Configure the reminder email sender first.")
    def enqueue(s):
        if not s.get("email"):
            raise HTTPException(422, "Save your reminder email address first.")
        if reminder_status(s)["test_state"] in {"queued", "sending"}:
            return False
        if s.get("test_requested_time", 0) + 300 > time.time():
            raise HTTPException(429, "Wait five minutes between test emails.")
        s.update(test_requested_time=time.time(), test_email={"id": uuid4().hex, "status": "queued",
                 "requested_at": datetime.now(IST).isoformat()})
        return True
    if modify(uid, enqueue):
        if os.getenv("JOB_SCHEDULER") != "external":
            try:
                process_test_email(uid)
            except Exception:
                raise HTTPException(502, "Test email failed. Check the sender settings and try again.")
        else:
            repo = os.getenv("JOB_WORKFLOW_REPO", "")
            token = os.getenv("JOB_WORKFLOW_TOKEN")
            if token and re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
                try:
                    res = requests.post(f"https://api.github.com/repos/{repo}/actions/workflows/job-reminders.yml/dispatches",
                                        headers={"Authorization": f"Bearer {token}"},
                                        json={"ref": os.getenv("JOB_WORKFLOW_REF", "main"), "inputs": {"task": "test-email"}},
                                        timeout=10, allow_redirects=False)
                    res.raise_for_status()
                except requests.RequestException:
                    LOG.warning("Test email dispatch unavailable; next reminder run will handle the request.")
    return reminder_status(read(uid)[1])


def digest_content(state, day):
    due = due_leads(state, day)
    auto_applied = [v for v in state.get("leads", {}).values() if v.get("status") == "Filed" and v.get("applied") == day]
    overview = f"{len(due)} job application(s) to review."
    if auto_applied:
        overview += f" {len(auto_applied)} auto-applied today."
    lines = [overview, state.get("sync_note", "")]
    rich = [f"<h2>{escape(overview)}</h2>", f"<p>{escape(lines[1])}</p>"]
    base = os.getenv("APP_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "http://localhost:" + os.getenv("PORT", "8000")
    queue_url = base.rstrip("/") + "/#applications"
    checks = [v for v in state.get("leads", {}).values() if v["status"] == "Check confirmation"]

    if auto_applied:
        heading = f"Auto-applied today ({len(auto_applied)}):"
        lines.append(heading)
        rich.append(f"<h3>{escape(heading)}</h3>")
        for v in auto_applied:
            j = v["job"]
            title = " · ".join(filter(None, [j.get("company") or "Company unspecified",
                                             j.get("role") or "Role unspecified", v.get("forum") or ""]))
            url = queue_url + "/" + quote(v["id"], safe="")
            conf = v.get("confirmation") or "Filed"
            lines.append(f"{title} — {conf}: {v.get('posting') or url}")
            rich.append(f'<p><strong>{escape(title)}</strong><br>{escape(conf)} · <a href="{escape(v.get("posting") or url)}">Posting</a></p>')

    for v in due + checks:
        if checks and v is checks[0]:
            heading = f"Check submission confirmation for {len(checks)} application(s)."
            lines.append(heading)
            rich.append(f"<h3>{escape(heading)}</h3>")
        j = v["job"]
        forum_tag = f"via {v['forum']}" if v.get("forum") else ""
        title = " · ".join(filter(None, [j.get("company") or "Company unspecified",
                             j.get("role") or "Role unspecified", j.get("location") or "", forum_tag, j.get("deadline")]))
        action = next_action(v, state.get("profile", {}))
        url = queue_url + "/" + quote(v["id"], safe="")
        posting = v.get("posting") or ""
        if posting:
            lines.append(f"{title}\nApply: {posting}\n{action}: {url}")
            rich.append(f'<p><strong>{escape(title)}</strong><br><a href="{escape(posting)}">Employer posting</a> · <a href="{escape(url)}">{escape(action)}</a></p>')
        else:
            lines.append(f"{title}\n{action}: {url}")
            rich.append(f'<p><strong>{escape(title)}</strong><br><a href="{escape(url)}">{escape(action)}</a></p>')
    lines.append(queue_url)
    rich.append(f'<p><a href="{escape(queue_url)}">Open job applications</a></p>')
    return "\n".join(filter(None, lines)), "".join(rich)


def digest_text(state, day):
    return digest_content(state, day)[0]


def run_slot(uid, kind, day, callback):
    token = uuid4().hex
    def claim(s):
        slot = s.get(kind, {})
        if not s.get("enabled") or slot.get("done", "") >= day or slot.get("until", 0) > time.time():
            return False
        s[kind] = {**slot, "token": token, "until": time.time() + 7200}
        return True
    if not modify(uid, claim):
        return
    success = False
    try:
        callback()
        success = True
    finally:
        def finish(s):
            if s[kind].get("token") == token:
                s[kind] = {"done": day} if success else {"until": time.time() + 900}
        modify(uid, finish)


def tick(user, now, sync, task=None):
    uid = user["id"]
    day = now.date()
    night = day if now.hour >= 23 else day - timedelta(days=1)
    def nightly():
        if (os.getenv("TELEGRAM_BOT_TOKEN")
                or os.getenv("COLLECTOR_ONLY") == "true" or not read(uid)[1].get("inbox_enabled")):
            prepare(uid, career_search=True)
            return
        try:
            result = sync(user=user)
            note = f"Nightly sync on {night}: {result['new_indexed']} new reels."
            if result["unavailable_chats"]:
                note += " Some chats were unavailable."
        except Exception as exc:
            if isinstance(exc, HTTPException) and exc.status_code == 423:
                prepare(uid, career_search=True)
                if task == "nightly":
                    raise
                return
            note = f"Nightly sync on {night} could not finish. Check the inbox connection in Settings."
            if task == "nightly":
                modify(uid, lambda s: s.update(sync_note=note))
                prepare(uid, career_search=True)
                raise
        modify(uid, lambda s: s.update(sync_note=note))
        prepare(uid, career_search=True)

    def morning():
        state = read(uid)[1]
        body, html = digest_content(state, day.isoformat())
        modify(uid, lambda s: s.update(digest=body, digest_day=day.isoformat()))
        if state.get("email"):
            try:
                send_email(state["email"], body, day.isoformat(), uid, html=html)
            except Exception as exc:
                if isinstance(exc, ValueError) and str(exc).startswith("Missing reminder runner settings:"):
                    detail = str(exc)
                elif isinstance(exc, smtplib.SMTPAuthenticationError):
                    detail = "The mail server rejected the sender login."
                elif isinstance(exc, smtplib.SMTPRecipientsRefused):
                    detail = "The mail server rejected the saved recipient."
                else:
                    detail = f"The mail transport reported {type(exc).__name__}."
                LOG.error("Morning email for account %s failed. %s", uid, detail)
                modify(uid, lambda s: s.update(delivery=f"Email delivery failed. {detail} A retry is pending."))
                raise
            modify(uid, lambda s: s.update(last_email_at=datetime.now(IST).isoformat(), last_email_kind="Digest",
                                           delivery=f"Email sent on {day}."))
        else:
            modify(uid, lambda s: s.update(delivery=f"Morning digest ready in InstaClip for {day}."))

    if task in (None, "nightly"):
        run_slot(uid, "night_run", night.isoformat(), nightly)
    if task == "morning" or (task is None and now.hour >= 9):
        run_slot(uid, "morning_run", day.isoformat(), morning)
        if sheet_id(user):
            def spreadsheet():
                try:
                    sync_sheet(user)
                except Exception:
                    modify(uid, lambda s: s.update(sheet_note="Sheet sync failed; retry pending."))
                    raise
                modify(uid, lambda s: s.update(sheet_note=f"Sheet updated on {day}."))
            run_slot(uid, "sheet_run", day.isoformat(), spreadsheet)


def start_worker(sync):
    stop = threading.Event()
    def loop():
        while not stop.is_set():
            try:
                for uid in account_ids():
                    if stop.is_set():
                        break
                    try:
                        if read(uid)[1].get("enabled"):
                            tick(db_get_user_by_id(uid), datetime.now(IST), sync)
                    except Exception:
                        LOG.warning("Scheduled jobs could not finish for account %s", uid)
            except Exception:
                LOG.warning("Scheduler could not read job accounts")
            stop.wait(60)
    thread = threading.Thread(target=loop, name="job-reminders", daemon=True)
    thread.start()
    return stop
