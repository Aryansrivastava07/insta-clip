import tempfile
from contextlib import ExitStack
from starlette.concurrency import run_in_threadpool
from media_text import extract_missing
import hashlib
import os
import json
import re
import threading
from pathlib import Path
from datetime import date
from typing import Optional, List
import requests
from fastapi import FastAPI, Depends, HTTPException, Query, BackgroundTasks, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from database import (
    init_db,
    db_create_user,
    db_get_user_by_id,
    db_get_user_by_username,
    db_update_user_settings,
    db_save_reel,
    db_update_media_text,
    db_get_existing_reel_ids,
    db_get_user_reels,
    db_save_post_date,
    db_delete_reel,
    db_get_user_tags
)
from auth import (
    hash_password, verify_password, create_access_token,
    decode_user_token, get_current_user, security,
    UserRegisterReq, UserLoginReq, UserSettingsReq
)
from fastapi.security import HTTPAuthorizationCredentials
from ig_sync import extract_shortcode_from_url
from application_store import read as read_workspace
from processor import (
    extract_reel_metadata_and_video,
    analyze_reel_with_gemini,
    generate_embedding,
    post_date,
    cache_stream_video,
    cached_video,
    get_or_download_stream_video,
    MediaCertificateError,
    _enrich_with_web,
    _format_crawled_context,
)
from search import search_reels, library_jobs
from jobs import clean_job, job_for_reel
from applications import GH, router as applications_router, start_worker, discover, match_cached_openings

# Initialize database schema / connect to Prisma
init_db()

app = FastAPI(title="InstaClip - AI Reel Knowledge Base", version="1.0.0")

from collector import (
    HTTPS_URL,
    capture_lead,
    register_telegram_webhook,
    router as collector_router,
    safe_link,
    send_telegram_message,
    set_share_processor,
)

app.include_router(collector_router)
app.include_router(applications_router)


@app.on_event("startup")
def start_job_reminders():
    app.state.job_worker = None if os.getenv("JOB_SCHEDULER") == "external" else start_worker(sync_inbox)
    base_url = os.getenv("APP_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL")
    if os.getenv("TELEGRAM_BOT_TOKEN") and base_url:
        threading.Thread(target=register_telegram_webhook, args=(base_url,), daemon=True).start()


@app.on_event("shutdown")
def stop_job_reminders():
    if app.state.job_worker is not None:
        app.state.job_worker.set()


@app.get("/healthz", include_in_schema=False)
def healthz():
    return JSONResponse({"status": "ok"}, headers={"Cache-Control": "no-store"})


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"

# --- AUTH ROUTES ---

@app.post("/api/auth/register")
def register(req: UserRegisterReq):
    username = req.username.strip().lower()
    existing = db_get_user_by_username(username)
    if existing:
        raise HTTPException(status_code=400, detail="Username already exists")

    pw_hash = hash_password(req.password)
    try:
        user_id = db_create_user(username, pw_hash)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to create user: {str(e)}")

    token = create_access_token(user_id, username)
    return {"token": token, "username": username, "user_id": user_id}

@app.post("/api/auth/login")
def login(req: UserLoginReq):
    username = req.username.strip().lower()
    user = db_get_user_by_username(username)

    if not user or not verify_password(req.password, user["password_hash"]):
        raise HTTPException(status_code=401, detail="Invalid username or password")

    token = create_access_token(user["id"], user["username"])
    return {"token": token, "username": user["username"], "user_id": user["id"]}

@app.get("/api/auth/me")
def get_me(user: dict = Depends(get_current_user)):
    return {
        "id": user["id"],
        "username": user["username"],
        "telegram_collector": bool(os.getenv("TELEGRAM_BOT_TOKEN")),
        "has_gemini_key": bool(user.get("gemini_api_key")),
        "gemini_api_key_preview": user["gemini_api_key"][:8] + "..." if user.get("gemini_api_key") else "",
    }

@app.put("/api/auth/settings")
def update_settings(req: UserSettingsReq, user: dict = Depends(get_current_user)):
    ig_session = req.ig_session_id.strip() if req.ig_session_id else None
    gemini_key = req.gemini_api_key.strip() if req.gemini_api_key else None

    db_update_user_settings(user["id"], ig_session_id=ig_session, gemini_api_key=gemini_key)
    return {"status": "success", "message": "Settings updated"}

# --- REEL INDEXING & SYNC ROUTES ---

class ManualIndexReq(BaseModel):
    reel_url: str


class SharedIndexReq(BaseModel):
    url: str = ""
    text: str = ""
    title: str = ""


def resolve_instagram_share_url(url: str) -> str:
    if not url or not re.match(r"https?://(?:www\.)?instagram\.com/share/", url, re.I):
        return url
    try:
        res = requests.get(
            url,
            allow_redirects=True,
            timeout=10,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
        )
        return res.url or url
    except requests.RequestException:
        return url


def fetch_greenhouse_job_info(url: str) -> dict:
    match = GH.fullmatch((url or "").split("?")[0].split("#")[0].rstrip("/"))
    if not match:
        return {}
    board, number = match.groups()
    try:
        res = requests.get(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{number}", timeout=8)
        if not res.ok:
            return {}
        data = res.json()
        loc = (data.get("location") or {}).get("name") or ""
        return {
            "company": data.get("company_name") or board,
            "role": data.get("title") or "",
            "location": loc,
            "how_to_apply": data.get("absolute_url") or url,
        }
    except requests.RequestException:
        return {}


def index_shared_content(
    user_id: int,
    url: str = "",
    text: str = "",
    title: str = "",
    notify_chat_id: Optional[str] = None,
) -> dict:
    user = db_get_user_by_id(user_id)
    if not user:
        raise ValueError("User not found")

    raw_url = (url or "").strip()
    raw_text = (text or "").strip()
    raw_title = (title or "").strip()

    if not raw_url and raw_text:
        m = HTTPS_URL.search(raw_text)
        if m:
            raw_url = m.group(0).rstrip(".,;)")

    resolved_url = resolve_instagram_share_url(raw_url)
    shortcode = extract_shortcode_from_url(resolved_url) or extract_shortcode_from_url(raw_text)

    if shortcode:
        clean_note = re.sub(r"https?://(?:www\.)?instagram\.com/\S+", "", raw_text, flags=re.I).strip()
        reel_info = {
            "reel_id": shortcode,
            "reel_url": f"https://www.instagram.com/reel/{shortcode}/",
            "creator_username": None,
            "caption": "\n".join(filter(None, [raw_title, clean_note])).strip(),
            "thumbnail_url": None,
        }
        success = process_and_save_reel(
            user_id=user_id,
            reel_info=reel_info,
            gemini_key=user.get("gemini_api_key"),
            session_id=user.get("ig_session_id"),
        )
        reel_id = shortcode
        kind = "reel"
    else:
        clean_url = safe_link(resolved_url)
        combined = "\n".join(filter(None, [raw_title, raw_text, clean_url])).strip()
        if not clean_url and not combined:
            raise ValueError("Provide a valid Instagram Reel URL, job URL, or job text.")
        reel_id = "share-" + hashlib.sha256((clean_url or combined).encode()).hexdigest()[:12]
        gh_job = fetch_greenhouse_job_info(clean_url)
        gemini_key = user.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY")
        if gemini_key:
            ai_data = analyze_reel_with_gemini(
                gemini_api_key=gemini_key,
                reel_url=clean_url or "https://instaclip.local/share",
                caption=combined,
                creator="shared",
                video_path=None,
            )
            if clean_url and isinstance(ai_data.get("job"), dict) and not ai_data["job"].get("how_to_apply"):
                ai_data["job"]["how_to_apply"] = clean_url
            elif gh_job and not ai_data.get("job"):
                ai_data["job"] = gh_job
        else:
            urls, pages = _enrich_with_web(combined, "shared", [], need_web_search=not clean_url and len(combined) < 120)
            web_notes = _format_crawled_context(pages, urls)
            job_guess = gh_job or job_for_reel({"caption": combined, "on_screen_text": web_notes}) or (
                {"how_to_apply": clean_url, "role": (pages[0].get("title") if pages else raw_title) or "Shared job link"}
                if clean_url else None
            )
            summary_text = (
                f"{gh_job.get('role', '')} at {gh_job.get('company', '')}".strip(" at")
                if gh_job
                else ((pages[0].get("description") or pages[0].get("snippet") or pages[0].get("title") or combined)[:250] if pages else combined[:250])
            )
            ai_data = {
                "summary": summary_text,
                "transcript": "",
                "on_screen_text": web_notes or combined[:1000],
                "tags": ["shared", "job"] if job_guess else ["shared"],
            }
            if job_guess:
                ai_data["job"] = job_guess

        full_text = f"shared {combined} {ai_data['summary']} {ai_data['on_screen_text']} {' '.join(ai_data['tags'])}"
        emb = generate_embedding(json.dumps(ai_data.get("job") or {}, ensure_ascii=False) + " " + full_text, user.get("gemini_api_key"))
        success = db_save_reel(
            user_id=user_id,
            reel_id=reel_id,
            reel_url=clean_url or f"https://instaclip.local/share/{reel_id}",
            creator_username="shared",
            caption=combined,
            summary=ai_data["summary"],
            transcript=ai_data.get("transcript", ""),
            on_screen_text=ai_data.get("on_screen_text", ""),
            tags=json.dumps(ai_data["tags"]),
            thumbnail_url=None,
            embedding=json.dumps(emb),
            posted_on=post_date(),
            job_data=json.dumps(clean_job(ai_data["job"])) if ai_data.get("job") else None,
        )
        kind = "job_share"

    lead = None
    if success:
        try:
            discover(user_id)
        except Exception:
            pass
        leads = read_workspace(user_id)[1].get("leads", {})
        lead = next((v for v in leads.values() if reel_id in (v.get("sources") or {})), None)

    capture_only = False
    if not notify_chat_id and (lead or not success or kind == "job_share"):
        key = capture_lead(user_id, "manual", reel_id, safe_link(raw_url), raw_text or raw_title or raw_url)
        lead = read_workspace(user_id)[1]["leads"][key]
        capture_only = not success
        success = True
    if notify_chat_id:
        if not success:
            send_telegram_message(notify_chat_id, "Could not index that link. Please check the URL or try sharing again.")
        elif lead:
            job = lead.get("job") or {}
            role = job.get("role") or "Job opening"
            company = job.get("company") or "Company unspecified"
            status_note = "posting linked" if lead.get("posting") else "open Job applications to set posting"
            send_telegram_message(notify_chat_id, f"Indexed! Job lead queued: {role} at {company} ({status_note}).")
        else:
            send_telegram_message(notify_chat_id, f"Saved & indexed into your InstaClip library ({reel_id}).")

    return {"status": "success" if success else "error", "reel_id": reel_id, "kind": kind, "job_discovered": bool(lead), "capture_only": capture_only}


set_share_processor(index_shared_content)

def usable_text(value):
    return bool(value and value.strip() and not value.lstrip().casefold().startswith(
        ("transcript unavailable", "on-screen text unavailable", "connect your gemini", "add your gemini",
         "links:", "related web context:")))


def process_and_save_reel(user_id: int, reel_info: dict, gemini_key: Optional[str], session_id: Optional[str], retry_transcript: bool = False) -> bool:
    """Helper to analyze media and insert reel into the database."""
    reel_id = reel_info["reel_id"]
    reel_url = reel_info["reel_url"]
    creator = reel_info.get("creator_username") or "unknown"
    caption = reel_info.get("caption") or ""
    if re.fullmatch(r"https?://(?:www\.)?instagram\.com/\S+", caption.strip(), re.I):
        caption = ""
    thumbnail = reel_info.get("thumbnail_url")

    # Step 1: Download media & metadata via yt-dlp (+ embed/oEmbed fallback)
    cached = cached_video(reel_id)
    need_meta = not cached or not retry_transcript
    meta = extract_reel_metadata_and_video(reel_url, session_id=session_id) if need_meta else {}
    fresh_video = meta.get("video_path")
    video = fresh_video or cached
    if meta.get("description"):
        caption = meta["description"]
    if meta.get("uploader") and (creator == "unknown" or " " in creator):
        creator = meta["uploader"]
    if meta.get("thumbnail") and not thumbnail:
        thumbnail = meta["thumbnail"]
    if meta.get("video_path"):
        cache_stream_video(reel_id, meta.get("video_path"))

    with ExitStack() as cleanup:
        if fresh_video:
            cleanup.callback(Path(fresh_video).unlink, missing_ok=True)
        # Step 2: AI Deep Analysis + Link/Web Crawl Enrichment
        if gemini_key or os.environ.get("GEMINI_API_KEY"):
            ai_data = analyze_reel_with_gemini(
                gemini_api_key=gemini_key,
                reel_url=reel_url,
                caption=caption,
                creator=creator,
                video_path=video,
                source_links=meta.get("links"),
            )
        else:
            local = extract_missing(video) if video else {}
            seeds = list(meta.get("links") or []) + [v for v in local.values() if not v.startswith(
                ("No audio track", "No audible", "No readable", "No speech detected"))]
            urls, pages = _enrich_with_web(caption, creator, seeds, need_web_search=len(caption.strip()) < 140)
            web_notes = _format_crawled_context(pages, urls)
            summary_parts = [caption[:240]] if caption else [f"Instagram Reel from @{creator}"]
            if pages and pages[0].get("description"):
                summary_parts.append(pages[0]["description"][:220])
            elif pages and pages[0].get("title"):
                summary_parts.append(pages[0]["title"][:160])
            ai_data = {
                "summary": " — ".join(p for p in summary_parts if p),
                "transcript": local.get("transcript", ""),
                "on_screen_text": local.get("on_screen_text", ""),
                "tags": ["reel", "instagram", creator.lower()],
            }
            job_guess = job_for_reel({"caption": caption, "on_screen_text": web_notes})
            if job_guess:
                ai_data["job"] = job_guess

        notes = ai_data.pop("web_notes", "") or ""
        video_analyzed = bool(ai_data.pop("video_analyzed", False))
        ai_fallback = bool(ai_data.pop("_fallback", False))
        if not (gemini_key or os.environ.get("GEMINI_API_KEY")):
            notes = web_notes
        elif not video:
            ai_data["on_screen_text"] = ""
        speech_missing = not usable_text(ai_data["transcript"])
        screen_missing = not usable_text(ai_data["on_screen_text"])
        recovered = extract_missing(video, speech=speech_missing, screen=screen_missing) if video and (gemini_key or os.environ.get("GEMINI_API_KEY")) and (speech_missing or screen_missing) else {}
        ai_data.update(recovered)
        if video_analyzed and not ai_fallback:
            if not usable_text(ai_data["transcript"]):
                ai_data["transcript"] = "No spoken dialogue detected."
            if not usable_text(ai_data["on_screen_text"]):
                ai_data["on_screen_text"] = "No readable on-screen text detected."
        metadata_recovered = bool(
            (meta.get("description") and meta["description"] != (reel_info.get("caption") or ""))
            or (meta.get("uploader") and meta["uploader"] != (reel_info.get("creator_username") or ""))
        )
        if retry_transcript and not any(usable_text(ai_data[k]) for k in ("transcript", "on_screen_text")) and not (metadata_recovered or notes):
            raise HTTPException(422, "Could not read the saved video. Attach the original MP4 to extract speech and screen text." if not video else
                                "Speech and screen extraction failed. Check the server media tools or attach another copy.")
        for field in ("transcript", "on_screen_text"):
            old = reel_info.get(field)
            if usable_text(old) and (not usable_text(ai_data[field]) or ai_data[field].startswith(("No audible", "No audio track", "No readable", "No speech detected", "No spoken dialogue"))):
                ai_data[field] = old
            elif not usable_text(ai_data[field]):
                name = "Transcript" if field == "transcript" else "On-screen text"
                ai_data[field] = name + (" unavailable (video download failed)." if not video else " unavailable (media extraction failed).")
        old_screen, separator, old_notes = (reel_info.get("on_screen_text") or "").partition("\n\nRelated web context:\n")
        if separator:
            if ai_data["on_screen_text"] == reel_info.get("on_screen_text"):
                ai_data["on_screen_text"] = old_screen
            notes = notes or old_notes
        if notes and notes not in ai_data["on_screen_text"]:
            ai_data["on_screen_text"] += "\n\nRelated web context:\n" + notes

    if retry_transcript:
        if ((gemini_key or os.environ.get("GEMINI_API_KEY")) and not ai_fallback) or metadata_recovered:
            full_text = f"{creator} {caption} {ai_data['summary']} {ai_data['transcript']} {ai_data['on_screen_text']} {' '.join(ai_data['tags'])}"
            emb = generate_embedding(json.dumps(ai_data.get("job") or {}, ensure_ascii=False) + " " + full_text, gemini_key)
            saved = db_save_reel(
                user_id=user_id,
                reel_id=reel_id,
                reel_url=reel_url,
                creator_username=creator,
                caption=caption,
                summary=ai_data["summary"],
                transcript=ai_data["transcript"],
                on_screen_text=ai_data["on_screen_text"],
                tags=json.dumps(ai_data["tags"]),
                thumbnail_url=thumbnail,
                embedding=json.dumps(emb),
                posted_on=meta.get("posted_on") or post_date(reel_info.get("taken_at")),
                job_data=json.dumps(clean_job(ai_data["job"])) if "job" in ai_data else None,
            )
            if saved:
                try:
                    discover(user_id)
                except Exception:
                    pass
            return saved
        return db_update_media_text(user_id, reel_id, {k: ai_data[k] for k in ("transcript", "on_screen_text")
                                                     if usable_text(ai_data[k]) or (k == "on_screen_text" and notes)})

    # Step 3: Embeddings
    full_text = f"{creator} {caption} {ai_data['summary']} {ai_data['transcript']} {ai_data['on_screen_text']} {' '.join(ai_data['tags'])}"
    emb = generate_embedding(json.dumps(ai_data.get("job") or {}, ensure_ascii=False) + " " + full_text, gemini_key)

    # Step 4: Persist in Prisma / SQLite
    return db_save_reel(
        user_id=user_id,
        reel_id=reel_id,
        reel_url=reel_url,
        creator_username=creator,
        caption=caption,
        summary=ai_data["summary"],
        transcript=ai_data["transcript"],
        on_screen_text=ai_data["on_screen_text"],
        tags=json.dumps(ai_data["tags"]),
        thumbnail_url=thumbnail,
        embedding=json.dumps(emb),
        posted_on=meta.get("posted_on") or post_date(reel_info.get("taken_at")),
        job_data=json.dumps(clean_job(ai_data["job"])) if "job" in ai_data else None
    )

@app.post("/api/reels/sync")
def sync_inbox(user: dict = Depends(get_current_user)):
    raise HTTPException(410, "Instagram inbox bot sync has been removed. Share Reels via Telegram or the PWA Share Sheet.")

@app.post("/api/reels/index-manual")
def index_manual(req: ManualIndexReq, user: dict = Depends(get_current_user)):
    resolved = resolve_instagram_share_url(req.reel_url)
    shortcode = extract_shortcode_from_url(resolved)
    if not shortcode:
        raise HTTPException(status_code=400, detail="Invalid Instagram Reel URL. Expected format: https://www.instagram.com/reel/CODE/")

    reel_info = {
        "reel_id": shortcode,
        "reel_url": f"https://www.instagram.com/reel/{shortcode}/",
        "creator_username": None,
        "caption": "",
        "thumbnail_url": None
    }

    success = process_and_save_reel(
        user_id=user["id"],
        reel_info=reel_info,
        gemini_key=user.get("gemini_api_key"),
        session_id=user.get("ig_session_id")
    )

    if not success:
        key = capture_lead(user["id"], "manual", shortcode, safe_link(req.reel_url), "Reel details unavailable")
        return {"status": "success", "lead_id": key, "message": "Saved the link for review in Job applications."}
    try:
        discover(user["id"])
    except Exception:
        pass

    return {"status": "success", "message": f"Reel {shortcode} indexed successfully."}


@app.post("/api/reels/index-shared")
def index_shared(req: SharedIndexReq, user: dict = Depends(get_current_user)):
    try:
        result = index_shared_content(user["id"], url=req.url, text=req.text, title=req.title)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if result.get("status") != "success":
        raise HTTPException(status_code=500, detail="Failed to process and index shared content.")
    return {
        **result,
        "message": (
            "Saved the link for review in Job applications." if result.get("capture_only") else
            f"Indexed {result['reel_id']} and queued job lead."
            if result.get("job_discovered")
            else f"Indexed {result['reel_id']} successfully."
        ),
    }

@app.get("/api/reels/{reel_id}/video")
def stream_reel_video(
    reel_id: str,
    token: Optional[str] = Query(None),
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
):
    raw_token = credentials.credentials if credentials else token
    if not raw_token:
        raise HTTPException(status_code=401, detail="Authentication required")
    user = decode_user_token(raw_token)
    reel = next((r for r in db_get_user_reels(user["id"]) if r["reel_id"] == reel_id), None)
    if reel is None:
        raise HTTPException(status_code=404, detail="Reel not found")
    try:
        video_file = get_or_download_stream_video(reel_id, reel["reel_url"], session_id=user.get("ig_session_id"))
    except MediaCertificateError as exc:
        raise HTTPException(502, str(exc)) from None
    if not video_file or not video_file.exists():
        raise HTTPException(status_code=404, detail="Instagram did not return this video. Use Read original MP4 to add a copy.")
    return FileResponse(video_file, media_type="video/mp4")


@app.post("/api/reels/{reel_id}/retry-transcript")
def retry_transcript(reel_id: str, user: dict = Depends(get_current_user)):
    reel = next((r for r in db_get_user_reels(user["id"]) if r["reel_id"] == reel_id), None)
    if reel is None:
        raise HTTPException(status_code=404, detail="Reel not found")
    if not extract_shortcode_from_url(reel["reel_url"]):
        raise HTTPException(422, "This saved link has no Instagram reel to transcribe.")
    if not process_and_save_reel(user["id"], reel, user.get("gemini_api_key"), user.get("ig_session_id"),
                                 retry_transcript=True):
        raise HTTPException(status_code=500, detail="Could not save the transcript.")
    saved = next((r for r in db_get_user_reels(user["id"]) if r["reel_id"] == reel_id), None)
    if saved is None:
        raise HTTPException(404, "Reel no longer in your collection.")
    missing = [field for field in ("transcript", "on_screen_text") if not usable_text(saved.get(field))]
    return {"status": "partial" if missing else "success", "missing": missing}


@app.post("/api/reels/{reel_id}/media-text")
async def recover_from_mp4(reel_id: str, request: Request, user: dict = Depends(get_current_user)):
    reels = await run_in_threadpool(db_get_user_reels, user["id"])
    reel = next((r for r in reels if r["reel_id"] == reel_id), None)
    if not reel:
        raise HTTPException(404, "Reel not found")
    if not extract_shortcode_from_url(reel["reel_url"]):
        raise HTTPException(422, "Choose a saved Instagram reel.")
    with tempfile.TemporaryDirectory(prefix="instaclip-upload-") as folder:
        path = Path(folder) / "source.mp4"
        size = 0
        with path.open("wb") as out:
            async for chunk in request.stream():
                size += len(chunk)
                if size > 64 * 1024 * 1024:
                    raise HTTPException(413, "Choose an MP4 smaller than 64 MiB.")
                out.write(chunk)
        with path.open("rb") as src:
            if src.read(12)[4:8] != b"ftyp":
                raise HTTPException(422, "Choose an MP4 video.")
        # Uploaded media is cached for in-platform playback and processed immediately.
        cache_stream_video(reel_id, str(path))
        gemini_key = user.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY")
        fields = {}
        if gemini_key:
            def run_ai():
                ai_data = analyze_reel_with_gemini(
                    gemini_api_key=gemini_key,
                    reel_url=reel["reel_url"],
                    caption=reel.get("caption") or "",
                    creator=reel.get("creator_username") or "unknown",
                    video_path=str(path),
                )
                notes = ai_data.pop("web_notes", "") or ""
                video_analyzed = bool(ai_data.pop("video_analyzed", False))
                ai_fallback = bool(ai_data.pop("_fallback", False))
                speech_missing = not usable_text(ai_data["transcript"])
                screen_missing = not usable_text(ai_data["on_screen_text"])
                if speech_missing or screen_missing:
                    ai_data.update(extract_missing(path, speech=speech_missing, screen=screen_missing))
                if video_analyzed and not ai_fallback:
                    if not usable_text(ai_data["transcript"]):
                        ai_data["transcript"] = "No spoken dialogue detected."
                    if not usable_text(ai_data["on_screen_text"]):
                        ai_data["on_screen_text"] = "No readable on-screen text detected."
                for field in ("transcript", "on_screen_text"):
                    if usable_text(reel.get(field)) and (not usable_text(ai_data.get(field)) or ai_data[field].startswith(
                            ("No audio track", "No audible", "No readable", "No speech detected", "No spoken dialogue"))):
                        ai_data[field] = reel[field]
                if notes and notes not in ai_data.get("on_screen_text", ""):
                    ai_data["on_screen_text"] = (ai_data.get("on_screen_text", "") + "\n\nRelated web context:\n" + notes).strip()
                if not ai_fallback:
                    full_text = f"{reel.get('creator_username', '')} {reel.get('caption', '')} {ai_data['summary']} {ai_data['transcript']} {ai_data['on_screen_text']} {' '.join(ai_data['tags'])}"
                    emb = generate_embedding(json.dumps(ai_data.get("job") or {}, ensure_ascii=False) + " " + full_text, user.get("gemini_api_key"))
                    db_save_reel(
                        user_id=user["id"],
                        reel_id=reel_id,
                        reel_url=reel["reel_url"],
                        creator_username=reel.get("creator_username") or "unknown",
                        caption=reel.get("caption") or "",
                        summary=ai_data["summary"],
                        transcript=ai_data["transcript"],
                        on_screen_text=ai_data["on_screen_text"],
                        tags=json.dumps(ai_data["tags"]),
                        thumbnail_url=reel.get("thumbnail_url"),
                        embedding=json.dumps(emb),
                        posted_on=reel.get("posted_on"),
                        job_data=json.dumps(clean_job(ai_data["job"])) if "job" in ai_data else None,
                    )
                    return {k: ai_data[k] for k in ("transcript", "on_screen_text") if usable_text(ai_data.get(k))}
                fallback_fields = {k: ai_data[k] for k in ("transcript", "on_screen_text") if usable_text(ai_data.get(k))}
                for field in list(fallback_fields):
                    if usable_text(reel.get(field)) and fallback_fields[field].startswith(("No audio track", "No audible", "No readable", "No speech detected")):
                        del fallback_fields[field]
                if fallback_fields:
                    db_update_media_text(user["id"], reel_id, fallback_fields)
                return fallback_fields
            fields = await run_in_threadpool(run_ai)
        else:
            fields = await run_in_threadpool(extract_missing, path)
            for field in list(fields):
                if usable_text(reel.get(field)) and fields[field].startswith(("No audio track", "No audible", "No readable", "No speech detected")):
                    del fields[field]
            if fields and not await run_in_threadpool(db_update_media_text, user["id"], reel_id, fields):
                raise HTTPException(404, "Reel no longer available.")
        if not fields:
            raise HTTPException(422, "Could not extract speech or text from this MP4.")
        try:
            await run_in_threadpool(prepare, user["id"])
        except Exception:
            pass
        return {"updated": list(fields)}


@app.post("/api/reels/refresh-dates")
def refresh_dates(user: dict = Depends(get_current_user)):
    missing = [r for r in db_get_user_reels(user["id"]) if not r.get("posted_on")]
    updated = 0
    for reel in missing:
        meta = extract_reel_metadata_and_video(reel["reel_url"], session_id=user.get("ig_session_id"), download=False)
        if meta.get("posted_on"):
            db_save_post_date(user["id"], reel["reel_id"], meta["posted_on"])
            updated += 1
    return {"updated": updated, "unavailable": len(missing) - updated}


@app.get("/api/reels")
def list_reels(
    q: str = Query("", description="Natural language search query"),
    tag: Optional[str] = Query(None, description="Filter by tag"),
    limit: int = Query(20, ge=1, le=100),
    jobs_only: bool = False,
    company: str = "",
    role: str = "",
    location: str = "",
    work_mode: str = "",
    skills: str = "",
    experience: str = "",
    employment_type: str = "",
    posted_from: Optional[date] = None,
    posted_to: Optional[date] = None,
    user: dict = Depends(get_current_user)
):
    if posted_from and posted_to and posted_from > posted_to:
        raise HTTPException(status_code=422, detail="Start date must be on or before end date.")
    match_cached_openings(user["id"])
    results = search_reels(
        user_id=user["id"],
        query=q,
        tag_filter=tag,
        gemini_api_key=user.get("gemini_api_key"),
        limit=limit,
        jobs_only=jobs_only,
        posted_from=posted_from.isoformat() if posted_from else None,
        posted_to=posted_to.isoformat() if posted_to else None,
        job_filters={"company": company, "role": role, "location": location, "work_mode": work_mode,
                     "skills": skills, "experience": experience, "employment_type": employment_type}
    )
    return {"results": results, "total": len(results)}

@app.delete("/api/reels/{reel_id}")
def delete_reel(reel_id: str, user: dict = Depends(get_current_user)):
    deleted = db_delete_reel(user["id"], reel_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Reel not found")
    return {"status": "success", "message": "Reel deleted"}

@app.get("/api/tags")
def get_user_tags(user: dict = Depends(get_current_user)):
    raw_tags = db_get_user_tags(user["id"])
    tag_counts = {}
    for job in library_jobs(user["id"]):
        raw_tags.extend(job["tags"])
    for t in raw_tags:
        clean = t.lower().strip()
        if clean:
            tag_counts[clean] = tag_counts.get(clean, 0) + 1

    sorted_tags = sorted(tag_counts.items(), key=lambda x: x[1], reverse=True)
    return {"tags": [{"tag": t, "count": c} for t, c in sorted_tags[:30]]}

# --- STATIC FRONTEND SERVING ---
if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")

@app.get("/manifest.webmanifest", include_in_schema=False)
def serve_manifest():
    manifest = FRONTEND_DIR / "manifest.webmanifest"
    if manifest.exists():
        return FileResponse(manifest, media_type="application/manifest+json")
    raise HTTPException(status_code=404, detail="Manifest not found")

@app.get("/sw.js", include_in_schema=False)
def serve_sw():
    sw = FRONTEND_DIR / "sw.js"
    if sw.exists():
        return FileResponse(
            sw,
            media_type="application/javascript",
            headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
        )
    raise HTTPException(status_code=404, detail="Service worker not found")

@app.get("/")
def serve_home():
    index_file = FRONTEND_DIR / "index.html"
    if index_file.exists():
        return FileResponse(index_file)
    return JSONResponse({"message": "InstaClip API running. Frontend index.html not found."})
