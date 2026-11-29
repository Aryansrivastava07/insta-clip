"""Job discovery, held application drafts and the morning reminder."""
import csv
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
from urllib.parse import urlsplit
from uuid import uuid4

import requests
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from typing import Literal

from auth import get_current_user
from application_store import account_ids, modify, read
from database import db_get_user_by_id, db_get_user_reels
from jobs import job_for_reel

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
        candidates.append((reel, job, posting))

    def merge(state):
        leads = state.setdefault("leads", {})
        for reel, job, posting in candidates:
            key = reel["reel_id"]
            existing = next((v for v in leads.values() if key in v["sources"] or
                             (posting and v["posting"] == posting)), None)
            if existing:
                existing["sources"][key] = reel["reel_url"]
                existing["job"].update(job)
                if not existing["posting"]:
                    existing["posting"] = posting
                continue
            leads[key] = {"id": key, "sources": {key: reel["reel_url"]}, "job": job, "posting": posting,
                          "status": "Open", "answers": {}, "questions": [], "snooze": "", "applied": "",
                          "confirmation": "", "resume": ""}
    modify(uid, merge)


def missing(lead, profile):
    return [q for q in lead["questions"] if q["required"] and not
            (lead["answers"].get(q["label"]) or profile.get(q["label"]))]


def next_action(lead, profile):
    if lead["status"] != "Open":
        return lead["status"]
    if not lead["posting"]:
        return "Choose posting"
    pending = missing(lead, profile)
    if pending:
        return "Answer " + pending[0]["label"]
    return "Review draft" if lead["questions"] else "Review posting"


def due_leads(state, day):
    due = [v for v in state.get("leads", {}).values() if v["status"] == "Open" and v["snooze"] <= day]
    def priority(lead):
        raw = lead["job"].get("deadline", "").strip()
        for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d %B %Y", "%d %b %Y", "%B %d, %Y"):
            try:
                return (0, datetime.strptime(raw, fmt).date().isoformat())
            except ValueError:
                continue
        return (1 if raw else 2, raw.casefold())
    return sorted(due, key=priority)


def load_questions(url):
    match = GH.fullmatch(url)
    if not match:
        return []
    board, number = match.groups()
    res = requests.get(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{number}",
                       params={"questions": "true"}, timeout=12)
    res.raise_for_status()
    questions = []
    for q in res.json().get("questions", []):
        label = q.get("label")
        if not label:
            continue
        fields = q.get("fields", [])
        field = next((f for f in fields if f.get("type") in ("input_text", "textarea")), fields[0] if fields else {})
        questions.append({"label": label, "name": field.get("name", ""), "type": field.get("type", ""),
                          "required": bool(q.get("required")), "options": [str(v["label"]) for v in field.get("values", [])]})
    return questions


def save_questions(uid, key, posting, questions):
    def update(s):
        item = s["leads"][key]
        if item["posting"] == posting:
            item["questions"] = questions
    modify(uid, update)


def prepare(uid):
    discover(uid)
    for item in read(uid)[1].get("leads", {}).values():
        if item["status"] == "Open" and not item["posting"] and not item.get("candidates"):
            company = item["job"].get("company", "")
            role = item["job"].get("role", "")
            board = re.sub(r"[^a-z0-9]", "", company.lower())
            if board and role:
                try:
                    res = requests.get(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs", timeout=10)
                    if res.ok:
                        matches = [{"title": j["title"], "url": j["absolute_url"]} for j in res.json().get("jobs", [])
                                   if role.casefold() in j["title"].casefold() and valid_url(j.get("absolute_url", ""))]
                        modify(uid, lambda s: s["leads"][item["id"]].update(candidates=matches[:6]))
                except requests.RequestException:
                    LOG.info("Could not look up employer board for account %s", uid)
        if item["status"] == "Open" and GH.fullmatch(item["posting"]) and not item["questions"]:
            try:
                save_questions(uid, item["id"], item["posting"], load_questions(item["posting"]))
            except requests.RequestException:
                LOG.info("Posting questions unavailable for account %s", uid)


def smtp_ready():
    if os.getenv("JOB_SCHEDULER") == "external":
        return os.getenv("EXTERNAL_EMAIL_ENABLED", "").lower() == "true"
    return bool(os.getenv("SMTP_HOST") and os.getenv("SMTP_FROM"))


def sheet_id(user):
    return json.loads(os.getenv("JOB_SHEETS", "{}")).get(user["username"], "")


def snapshot(uid, user):
    state = read(uid)[1]
    profile = state.get("profile", {})
    return {"enabled": state.get("enabled", False), "email": state.get("email", ""), "smtp_ready": smtp_ready(),
            "sync": state.get("sync_note", ""), "digest": state.get("digest", ""),
            "delivery": state.get("delivery", ""), "sheet": sheet_id(user), "sheet_note": state.get("sheet_note", ""),
            "profile": profile, "due": len(due_leads(state, today())),
            "leads": [dict(v, action=next_action(v, profile)) for v in state.get("leads", {}).values()]}


@router.get("")
def queue(user=Depends(get_current_user)):
    discover(user["id"])
    return snapshot(user["id"], user)


@router.get("/morning")
def morning_update(user=Depends(get_current_user)):
    state = read(user["id"])[1]
    return {"day": state.get("digest_day", ""), "digest": state.get("digest", ""),
            "enabled": state.get("enabled", False), "delivery": state.get("delivery", "")}


@router.get("/autofill.zip")
def extension_download(user=Depends(get_current_user)):
    folder = Path(__file__).resolve().parent.parent / "autofill-extension"
    data = io.BytesIO()
    with ZipFile(data, "w", ZIP_DEFLATED) as archive:
        for name in ("manifest.json", "background.js", "fill.html", "fill.js"):
            archive.write(folder / name, name)
    return Response(data.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": "attachment; filename=instaclip-autofill.zip"})


class Preferences(BaseModel):
    enabled: bool
    email: str = Field(default="", max_length=254)


@router.put("/settings")
def preferences(req: Preferences, user=Depends(get_current_user)):
    email = req.email.strip()
    if email and not re.fullmatch(r"[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+", email):
        raise HTTPException(422, "Enter one valid email address.")
    if email and not smtp_ready():
        raise HTTPException(422, "Configure email on the reminder runner before saving a recipient.")
    modify(user["id"], lambda s: s.update(enabled=req.enabled, email=email))
    return {"saved": True}


class Edit(BaseModel):
    action: Literal["posting", "answer", "snooze", "resume", "filed", "skip", "check"]
    value: str = Field(default="", max_length=12000)
    label: str = Field(default="", max_length=300)
    remember: bool = False
    resume_version: str = Field(default="", max_length=200)


@router.post("/{key}/edit")
def edit(key: str, req: Edit, user=Depends(get_current_user)):
    uid = user["id"]
    value = req.value.strip()
    if req.action == "posting" and not valid_url(value):
        raise HTTPException(422, "Enter an HTTPS link to the employer posting.")
    def change(s):
        lead = s.get("leads", {}).get(key)
        if not lead:
            raise HTTPException(404, "Application not found.")
        if req.action == "posting":
            duplicate = next((v for v in s["leads"].values()
                              if v["id"] != key and v["posting"] == value), None)
            if duplicate:
                duplicate["sources"].update(lead["sources"])
                duplicate["answers"] = {**lead["answers"], **duplicate["answers"]}
                del s["leads"][key]
                return True
            if lead["posting"] != value:
                lead.update(posting=value, questions=[], answers={})
        elif req.action == "answer":
            if not req.label.strip() or not value:
                raise HTTPException(422, "Enter a question and its answer.")
            lead["answers"][req.label] = value
            if req.remember:
                s.setdefault("profile", {})[req.label] = value
        elif req.action == "snooze":
            lead["snooze"] = (datetime.now(IST).date() + timedelta(days=1)).isoformat()
        elif req.action == "resume":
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
        except requests.RequestException:
            return {"message": "Posting saved. Questions could not be loaded yet."}
    return {"saved": True}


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


def send_email(address, body, date_key, uid):
    msg = EmailMessage()
    msg["From"] = os.environ["SMTP_FROM"]
    msg["To"] = address
    msg["Subject"] = "Your InstaClip job reminders"
    msg["Message-ID"] = f"<instaclip-{uid}-{date_key}@{msg['From'].split('@')[-1].strip('>')}>"
    msg.set_content(body)
    context = ssl.create_default_context()
    port = int(os.getenv("SMTP_PORT", "587"))
    connection = smtplib.SMTP_SSL if port == 465 else smtplib.SMTP
    with connection(os.environ["SMTP_HOST"], port, timeout=20) as smtp:
        if port != 465:
            smtp.starttls(context=context)
        if os.getenv("SMTP_USER"):
            smtp.login(os.environ["SMTP_USER"], os.environ.get("SMTP_PASSWORD", ""))
        smtp.send_message(msg)


def digest_text(state, day):
    due = due_leads(state, day)
    lines = [f"{len(due)} job application(s) to review.", state.get("sync_note", "")]
    for v in due:
        j = v["job"]
        lines.append(" · ".join(filter(None, [j.get("company") or "Company unspecified",
                    j.get("role") or "Role unspecified", j.get("deadline"), next_action(v, state.get("profile", {}))])))
    checks = sum(v["status"] == "Check confirmation" for v in state.get("leads", {}).values())
    if checks:
        lines.append(f"Check submission confirmation for {checks} application(s).")
    if os.getenv("APP_BASE_URL"):
        lines.append(os.environ["APP_BASE_URL"].rstrip("/") + "/#applications")
    return "\n".join(filter(None, lines))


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
        try:
            result = sync(user=user)
            note = f"Nightly sync on {night}: {result['new_indexed']} new reels."
            if result["unavailable_chats"]:
                note += " Some chats were unavailable."
        except Exception:
            note = f"Nightly sync on {night} could not finish. Check Instagram in Settings and retry Sync Inbox."
            if task == "nightly":
                modify(uid, lambda s: s.update(sync_note=note))
                prepare(uid)
                raise
        modify(uid, lambda s: s.update(sync_note=note))
        prepare(uid)

    def morning():
        state = read(uid)[1]
        body = digest_text(state, day.isoformat())
        modify(uid, lambda s: s.update(digest=body, digest_day=day.isoformat()))
        if state.get("email"):
            try:
                send_email(state["email"], body, day.isoformat(), uid)
            except Exception:
                modify(uid, lambda s: s.update(delivery="Email delivery failed. A retry is pending."))
                raise
            delivery = f"Email sent on {day}."
        else:
            delivery = f"Morning digest ready in InstaClip for {day}."
        modify(uid, lambda s: s.update(delivery=delivery))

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
