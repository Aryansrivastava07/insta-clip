"""Signed inbound Instagram messages and verified, per-user reel collections."""
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from contextlib import closing
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

import database
from auth import get_current_user

router = APIRouter()
CODE = re.compile(r"CLIP-[A-F0-9]{10}")
PERMALINK = re.compile(r"https://(?:www\.)?instagram\.com/(?:reels?|p|share(?:/reel)?)/[A-Za-z0-9_-]+/?", re.I)


def sql(statement, *args, rows=False):
    if database.USE_PRISMA:
        client = database.get_prisma()
        return (client.query_raw if rows else client.execute_raw)(statement, *args)
    with closing(database.get_sqlite_conn()) as conn, conn:
        cursor = conn.execute(re.sub(r"\$(\d+)", r"?\1", statement), args)
        return [dict(r) for r in cursor.fetchall()] if rows else cursor.rowcount


def collector_id():
    return os.environ.get("META_IG_ACCOUNT_ID", "").strip()


def configured():
    return all((collector_id(), os.getenv("META_APP_SECRET"), os.getenv("META_VERIFY_TOKEN"),
                os.getenv("META_IG_HANDLE")))


def fingerprint(value):
    return hashlib.sha256(value.encode()).hexdigest()


@router.get("/api/collector")
def collection(user=Depends(get_current_user)):
    uid = user["id"]
    links = sql("SELECT candidate, expires, sender FROM collector_links WHERE user_id=$1", uid, rows=True)
    link = links[0] if links else {}
    prefix = collector_id() + ":"
    active = (link.get("sender") or "").removeprefix(prefix)
    candidate = (link.get("candidate") or "").removeprefix(prefix) if link.get("expires", 0) > time.time() else ""
    shares = sql("SELECT title,url,media_id,received_ms FROM collector_shares WHERE user_id=$1 ORDER BY received_ms DESC,event_key",
                 uid, rows=True)
    return {"handle": os.getenv("META_IG_HANDLE", "").lstrip("@"), "configured": bool(configured()),
            "sender": active, "candidate": candidate, "expires": link.get("expires", 0), "shares": shares}


@router.post("/api/collector/code")
def issue_code(user=Depends(get_current_user)):
    if not configured():
        raise HTTPException(503, "The collector is awaiting Meta setup.")
    code = "CLIP-" + secrets.token_hex(5).upper()
    expires = int(time.time()) + 600
    changed = sql("""INSERT INTO collector_links(user_id,code_hash,expires) VALUES ($1,$2,$3)
        ON CONFLICT(user_id) DO UPDATE SET code_hash=excluded.code_hash,expires=excluded.expires,candidate=NULL
        WHERE collector_links.sender IS NULL""", user["id"], fingerprint(code), expires)
    if not changed:
        raise HTTPException(409, "Unlink the existing account first.")
    return {"code": code, "expires": expires}


class Confirmation(BaseModel):
    sender: str


@router.post("/api/collector/confirm")
def confirm(body: Confirmation, user=Depends(get_current_user)):
    key = collector_id() + ":" + body.sender
    try:
        changed = sql("""UPDATE collector_links SET sender=candidate, candidate=NULL, code_hash=NULL, expires=0,
            linked_ms=$1 WHERE user_id=$2 AND candidate=$3 AND sender IS NULL AND expires>$4
            AND NOT EXISTS (SELECT 1 FROM collector_links WHERE sender=$3)""",
            int(time.time()*1000), user["id"], key, int(time.time()))
    except Exception:
        # Concurrent confirmations are settled by the unique sender constraint.
        if not sql("SELECT 1 FROM collector_links WHERE sender=$1", key, rows=True):
            raise
        changed = 0
    if not changed:
        raise HTTPException(409, "Code expired, changed, or sender already linked. Refresh the collection.")
    return {"linked": True}


@router.delete("/api/collector/link")
def unlink(user=Depends(get_current_user)):
    sql("DELETE FROM collector_links WHERE user_id=$1", user["id"])
    return {"unlinked": True}


@router.get("/webhooks/instagram", response_class=PlainTextResponse)
def verify(request: Request):
    params = request.query_params
    token = os.getenv("META_VERIFY_TOKEN", "")
    if not token or params.get("hub.mode") != "subscribe" or not hmac.compare_digest(
            token.encode(), params.get("hub.verify_token", "").encode()):
        raise HTTPException(403, "Verification failed.")
    return params.get("hub.challenge", "")


def safe_link(value):
    if not isinstance(value, str):
        return ""
    try:
        u = urlsplit(value)
        return value if u.scheme == "https" and u.hostname and not u.username and not u.password else ""
    except ValueError:
        return ""


def save_messages(payload):
    collector = collector_id()
    if payload.get("object") != "instagram":
        return
    for entry in payload.get("entry", []):
        if str(entry.get("id")) != collector:
            continue
        for event in entry.get("messaging", []):
            sender = str((event.get("sender") or {}).get("id", ""))
            msg = event.get("message") or {}
            mid = msg.get("mid")
            stamp = event.get("timestamp")
            if (str((event.get("recipient") or {}).get("id")) != collector or not sender.isdecimal()
                    or sender == collector or msg.get("is_echo") or not mid or not isinstance(stamp, int)):
                continue
            owner = collector + ":" + sender
            text = (msg.get("text") or "").strip()
            if CODE.fullmatch(text.upper()):
                sql("""UPDATE collector_links SET candidate=$1,code_hash=NULL WHERE code_hash=$2
                    AND expires>$3 AND sender IS NULL AND candidate IS NULL""",
                    owner, fingerprint(text.upper()), int(time.time()))
                continue
            attachments = [(i, a.get("payload") or {}) for i, a in enumerate(msg.get("attachments") or [])
                           if a.get("type") in ("ig_reel", "reel", "ig_post", "share")]
            if not attachments:
                attachments = [(i, {"url": m[0]}) for i, m in enumerate(PERMALINK.finditer(text))]
            if not attachments and msg.get("is_unsupported"):
                attachments = [(0, {})]
            for index, item in attachments:
                event_key = fingerprint(json.dumps([collector, mid, index]))
                sql("""INSERT INTO collector_shares(event_key,title,url,media_id,received_ms,user_id)
                    SELECT $1,$2,$3,$4,$5,user_id FROM collector_links WHERE sender=$6 AND linked_ms <= $5
                    ON CONFLICT(event_key) DO NOTHING""", event_key, str(item.get("title") or "")[:2000],
                    safe_link(item.get("url")), str(item.get("reel_video_id") or item.get("ig_post_media_id") or
                    item.get("video_id") or item.get("id") or ""), stamp, owner)


@router.post("/webhooks/instagram")
async def receive(request: Request):
    secret = os.getenv("META_APP_SECRET")
    if not secret or not collector_id():
        raise HTTPException(503, "Collector is not configured.")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 2_000_000:
            raise HTTPException(413, "Webhook payload too large.")
        raw.extend(chunk)
    signature = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature.encode(), request.headers.get("x-hub-signature-256", "").encode()):
        raise HTTPException(403, "Invalid signature.")
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeError):
        raise HTTPException(400, "Invalid payload.")
    if not isinstance(payload, dict):
        raise HTTPException(400, "Invalid payload.")
    await run_in_threadpool(save_messages, payload)
    return {"received": True}
