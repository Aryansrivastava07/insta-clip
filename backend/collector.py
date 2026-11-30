"""Signed inbound Telegram messages and verified, per-user reel collections."""
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from contextlib import closing
from urllib.parse import urlsplit

import requests
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

import database
from auth import get_current_user

router = APIRouter()
CODE = re.compile(r"CLIP-[A-F0-9]{10}")
HTTPS_URL = re.compile(r"https://[^\s<>\"']+", re.I)
_TG_HANDLE_CACHE = {}
_SHARE_PROCESSOR = None


def set_share_processor(callback):
    global _SHARE_PROCESSOR
    _SHARE_PROCESSOR = callback


def sql(statement, *args, rows=False):
    if database.USE_PRISMA:
        client = database.get_prisma()
        return (client.query_raw if rows else client.execute_raw)(statement, *args)
    with closing(database.get_sqlite_conn()) as conn, conn:
        cursor = conn.execute(re.sub(r"\$(\d+)", r"?\1", statement), args)
        return [dict(r) for r in cursor.fetchall()] if rows else cursor.rowcount


def telegram_token():
    return os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()


def telegram_configured():
    return bool(telegram_token())


def telegram_handle():
    explicit = os.environ.get("TELEGRAM_BOT_HANDLE", "").strip().lstrip("@")
    if explicit:
        return explicit
    token = telegram_token()
    if not token:
        return ""
    if token in _TG_HANDLE_CACHE:
        return _TG_HANDLE_CACHE[token]
    try:
        res = requests.get(f"https://api.telegram.org/bot{token}/getMe", timeout=5)
        if res.ok:
            username = ((res.json().get("result") or {}).get("username") or "").lstrip("@")
            if username:
                _TG_HANDLE_CACHE[token] = username
                return username
    except requests.RequestException:
        pass
    return ""


def telegram_webhook_secret():
    explicit = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "").strip()
    if explicit:
        return explicit
    token = telegram_token()
    if not token:
        return ""
    return hmac.new(token.encode(), b"instaclip-tg-webhook", hashlib.sha256).hexdigest()[:32]


def fingerprint(value):
    return hashlib.sha256(value.encode()).hexdigest()


def send_telegram_message(chat_id: str, text: str):
    token = telegram_token()
    if not token or not chat_id:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
            timeout=8,
        )
    except requests.RequestException:
        pass


def register_telegram_webhook(base_url: str) -> bool:
    token = telegram_token()
    if not token or not base_url:
        return False
    webhook_url = base_url.rstrip("/") + "/webhooks/telegram"
    try:
        res = requests.post(
            f"https://api.telegram.org/bot{token}/setWebhook",
            json={
                "url": webhook_url,
                "secret_token": telegram_webhook_secret(),
                "allowed_updates": ["message", "edited_message"],
            },
            timeout=10,
        )
        return res.ok
    except requests.RequestException:
        return False


def _tg_sender(value: str) -> str:
    value = (value or "").strip()
    return value if value.startswith("tg:") else f"tg:{value}"


@router.get("/api/collector")
def collection(user=Depends(get_current_user)):
    uid = user["id"]
    links = sql("SELECT candidate, expires, sender FROM collector_links WHERE user_id=$1", uid, rows=True)
    link = links[0] if links else {}
    raw_active = link.get("sender") or ""
    raw_candidate = link.get("candidate") or ""
    active = raw_active if raw_active.startswith("tg:") else ""
    candidate = raw_candidate if (raw_candidate.startswith("tg:") and link.get("expires", 0) > time.time()) else ""
    shares = sql(
        "SELECT title,url,media_id,received_ms FROM collector_shares WHERE user_id=$1 ORDER BY received_ms DESC,event_key",
        uid,
        rows=True,
    )
    tg_on = telegram_configured()
    tg_handle = telegram_handle() if tg_on else ""
    return {
        "handle": tg_handle,
        "telegram_handle": tg_handle,
        "channel": "telegram",
        "configured": tg_on,
        "telegram_configured": tg_on,
        "sender": active,
        "candidate": candidate,
        "expires": link.get("expires", 0),
        "shares": shares,
    }


@router.post("/api/collector/code")
def issue_code(user=Depends(get_current_user)):
    if not telegram_configured():
        raise HTTPException(503, "The Telegram bot is not configured.")
    code = "CLIP-" + secrets.token_hex(5).upper()
    expires = int(time.time()) + 600
    changed = sql(
        """INSERT INTO collector_links(user_id,code_hash,expires) VALUES ($1,$2,$3)
           ON CONFLICT(user_id) DO UPDATE SET code_hash=excluded.code_hash,expires=excluded.expires,candidate=NULL
           WHERE collector_links.sender IS NULL OR collector_links.sender NOT LIKE 'tg:%'""",
        user["id"],
        fingerprint(code),
        expires,
    )
    if not changed:
        raise HTTPException(409, "Unlink the existing Telegram account first.")
    return {"code": code, "expires": expires}


class Confirmation(BaseModel):
    sender: str


@router.post("/api/collector/confirm")
def confirm(body: Confirmation, user=Depends(get_current_user)):
    key = _tg_sender(body.sender)
    try:
        changed = sql(
            """UPDATE collector_links SET sender=candidate, candidate=NULL, code_hash=NULL, expires=0,
               linked_ms=$1 WHERE user_id=$2 AND candidate=$3
               AND (sender IS NULL OR sender NOT LIKE 'tg:%') AND expires>$4
               AND NOT EXISTS (SELECT 1 FROM collector_links WHERE sender=$3)""",
            int(time.time() * 1000),
            user["id"],
            key,
            int(time.time()),
        )
    except Exception:
        # Concurrent confirmations are settled by the unique sender constraint.
        if not sql("SELECT 1 FROM collector_links WHERE sender=$1", key, rows=True):
            raise
        changed = 0
    if not changed:
        raise HTTPException(409, "Code expired, changed, or Telegram chat already linked. Refresh the collection.")
    return {"linked": True}


@router.delete("/api/collector/link")
def unlink(user=Depends(get_current_user)):
    sql("DELETE FROM collector_links WHERE user_id=$1", user["id"])
    return {"unlinked": True}


@router.post("/api/collector/telegram/setup")
def setup_telegram_webhook(request: Request, user=Depends(get_current_user)):
    if not telegram_configured():
        raise HTTPException(503, "TELEGRAM_BOT_TOKEN is not configured.")
    base_url = (
        os.getenv("APP_BASE_URL")
        or os.getenv("RENDER_EXTERNAL_URL")
        or str(request.base_url).rstrip("/")
    )
    ok = register_telegram_webhook(base_url)
    if not ok:
        raise HTTPException(502, "Failed to register Telegram webhook.")
    return {"ok": True, "webhook": base_url.rstrip("/") + "/webhooks/telegram", "handle": telegram_handle()}


def safe_link(value):
    if not isinstance(value, str):
        return ""
    try:
        u = urlsplit(value)
        return value if u.scheme == "https" and u.hostname and not u.username and not u.password else ""
    except ValueError:
        return ""


def _extract_telegram_urls(msg: dict, text: str) -> list[str]:
    urls = [m.group(0).rstrip(".,;)") for m in HTTPS_URL.finditer(text)]
    for ent in (msg.get("entities") or []) + (msg.get("caption_entities") or []):
        if ent.get("type") == "text_link" and ent.get("url"):
            urls.append(ent["url"])
    seen = []
    for u in urls:
        clean = safe_link(u)
        if clean and clean not in seen:
            seen.append(clean)
    return seen


def process_telegram_update(payload: dict):
    msg = payload.get("message") or payload.get("edited_message")
    if not isinstance(msg, dict):
        return None
    chat = msg.get("chat") or {}
    chat_id = str(chat.get("id", ""))
    msg_id = msg.get("message_id")
    if not re.fullmatch(r"-?\d+", chat_id) or msg_id is None:
        return None
    text = (msg.get("text") or msg.get("caption") or "").strip()
    owner = "tg:" + chat_id

    code_match = re.search(r"\b(CLIP-[A-F0-9]{10})\b", text.upper())
    if code_match:
        code = code_match.group(1)
        changed = sql(
            """UPDATE collector_links SET candidate=$1,code_hash=NULL WHERE code_hash=$2
               AND expires>$3 AND (sender IS NULL OR sender NOT LIKE 'tg:%') AND candidate IS NULL""",
            owner,
            fingerprint(code),
            int(time.time()),
        )
        if changed:
            return ("reply", chat_id, "Code received! Return to InstaClip and click 'Confirm Telegram account' to finish linking.")
        return ("reply", chat_id, "That linking code is invalid, expired, or your account already has a pending/linked connection. Generate a new code in InstaClip.")

    if text.startswith(("/start", "/help")):
        return ("reply", chat_id, "Welcome to InstaClip! Sign in to InstaClip, click 'Get linking code', and send the CLIP-... code here (or tap 'Open in Telegram'). Once linked, share any Instagram Reel or job URL here to index it automatically!")

    rows = sql("SELECT user_id, linked_ms FROM collector_links WHERE sender=$1", owner, rows=True)
    if not rows:
        return ("reply", chat_id, "This Telegram chat isn't linked to InstaClip yet. Open InstaClip, click 'Get linking code', and send that CLIP-... code here.")

    uid = rows[0]["user_id"]
    linked_ms = int(rows[0]["linked_ms"] or 0)
    stamp = int((msg.get("date") or time.time()) * 1000)
    # Telegram message timestamps have 1-second resolution; allow same-second messages right after confirming.
    if stamp + 1000 < linked_ms:
        return None

    urls = _extract_telegram_urls(msg, text)
    if not urls and not text:
        return ("reply", chat_id, "Send an Instagram Reel link, a job URL, or job details to index.")

    items = [(i, u) for i, u in enumerate(urls)] if urls else [(0, "")]
    queued = []
    for index, url in items:
        event_key = fingerprint(json.dumps(["tg", chat_id, msg_id, index]))
        title = (text or url)[:2000]
        inserted = sql(
            """INSERT INTO collector_shares(event_key,title,url,media_id,received_ms,user_id)
               VALUES ($1,$2,$3,$4,$5,$6) ON CONFLICT(event_key) DO NOTHING""",
            event_key,
            title,
            safe_link(url),
            "",
            stamp,
            uid,
        )
        if inserted:
            queued.append((uid, url, text, chat_id))
    if not queued:
        return None
    return ("index", chat_id, queued)


@router.post("/webhooks/telegram")
async def receive_telegram(request: Request, background_tasks: BackgroundTasks):
    secret = telegram_webhook_secret()
    if not telegram_token() or not secret:
        raise HTTPException(503, "Telegram collector is not configured.")
    header_secret = request.headers.get("x-telegram-bot-api-secret-token", "")
    if not hmac.compare_digest(secret.encode(), header_secret.encode()):
        raise HTTPException(403, "Invalid Telegram secret token.")
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(400, "Invalid payload.")
    if not isinstance(payload, dict):
        raise HTTPException(400, "Invalid payload.")

    outcome = await run_in_threadpool(process_telegram_update, payload)
    if outcome:
        kind = outcome[0]
        if kind == "reply":
            _, chat_id, reply_text = outcome
            background_tasks.add_task(send_telegram_message, chat_id, reply_text)
        elif kind == "index":
            _, chat_id, queued = outcome
            if _SHARE_PROCESSOR:
                for uid, url, text, cid in queued:
                    background_tasks.add_task(_SHARE_PROCESSOR, uid, url=url, text=text, notify_chat_id=cid)
            else:
                background_tasks.add_task(send_telegram_message, chat_id, "Saved to your InstaClip collection.")
    return {"ok": True}
