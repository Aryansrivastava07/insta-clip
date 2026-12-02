import hashlib
import json
import math
import os
import re
import shutil
import time
from urllib.parse import urlsplit
from uuid import uuid4
from http.cookiejar import Cookie
from http.cookies import SimpleCookie
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import yt_dlp
import requests
from google import genai
from google.genai import types

from enricher import (
    crawl_url,
    extract_urls,
    fetch_instagram_embed_context,
    is_safe_public_url,
    search_and_crawl_web,
)

TEMP_DIR = Path(__file__).resolve().parent.parent / "data" / "temp_media"
TEMP_DIR.mkdir(parents=True, exist_ok=True)
HANDLE_RE = re.compile(r"^[A-Za-z0-9_.]{1,64}$")


class MediaCertificateError(Exception):
    pass


def post_date(timestamp=None, upload_date=None):
    if timestamp:
        try:
            return datetime.fromtimestamp(int(timestamp), timezone.utc).date().isoformat()
        except (ValueError, TypeError, OverflowError, OSError):
            pass
    if upload_date:
        try:
            return datetime.strptime(upload_date, "%Y%m%d").date().isoformat()
        except (ValueError, TypeError):
            pass
    return None


def _clean_creator(info: dict) -> str:
    for key in ("channel", "uploader_id", "uploader"):
        val = (info.get(key) or "").strip().lstrip("@")
        if val and HANDLE_RE.fullmatch(val) and not val.isdigit():
            return val
    return (info.get("uploader") or info.get("channel") or "").strip().lstrip("@")


def _prune_stream_cache(max_files: int = 20):
    files = sorted(TEMP_DIR.glob("stream_*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
    for stale in files[max_files:]:
        try:
            stale.unlink()
        except OSError:
            pass


def cache_stream_video(reel_id: str, video_path: Optional[str]) -> Optional[Path]:
    if not reel_id or not video_path or not os.path.exists(video_path):
        return None
    if not re.fullmatch(r"[A-Za-z0-9_-]+", reel_id):
        return None
    target = TEMP_DIR / f"stream_{reel_id}.mp4"
    staging = TEMP_DIR / f"{uuid4().hex}.tmp"
    try:
        shutil.copyfile(video_path, staging)
        staging.replace(target)
        _prune_stream_cache()
        return target
    except OSError:
        return None
    finally:
        staging.unlink(missing_ok=True)


def cached_video(reel_id):
    if re.fullmatch(r"[A-Za-z0-9_-]+", reel_id):
        path = TEMP_DIR / f"stream_{reel_id}.mp4"
        if path.is_file() and path.stat().st_size:
            return path
    return None


def get_or_download_stream_video(reel_id: str, reel_url: str, session_id: Optional[str] = None) -> Optional[Path]:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", reel_id):
        return None
    cached = TEMP_DIR / f"stream_{reel_id}.mp4"
    if cached.exists() and cached.stat().st_size > 0:
        return cached
    meta = extract_reel_metadata_and_video(reel_url, session_id=session_id, download=True)
    vp = meta.get("video_path")
    if not vp and meta.get("certificate_error"):
        raise MediaCertificateError("The server could not verify Instagram's TLS certificate. Check the server's trusted certificates or use Read original MP4.")
    if vp and os.path.exists(vp):
        saved = cache_stream_video(reel_id, vp)
        try:
            os.remove(vp)
        except OSError:
            pass
        return saved
    return None


def _download_embed_video(url, target):
    host = urlsplit(url).hostname or ""
    if not (url.startswith("https://") and host.endswith((".cdninstagram.com", ".fbcdn.net"))
            and is_safe_public_url(url)):
        return False
    limit = 64 * 1024 * 1024
    try:
        with requests.get(url, stream=True, allow_redirects=False, timeout=20) as response:
            if response.status_code != 200:
                return False
            with target.open("wb") as out:
                for chunk in response.iter_content(65536):
                    if out.tell() + len(chunk) > limit:
                        raise ValueError("Media exceeds size limit")
                    out.write(chunk)
            with target.open("rb") as src:
                if src.read(12)[4:8] != b"ftyp":
                    raise ValueError("Expected MP4 video")
        return True
    except (OSError, ValueError, requests.RequestException):
        target.unlink(missing_ok=True)
        return False


def extract_reel_metadata_and_video(reel_url: str, session_id: Optional[str] = None, download: bool = True) -> Dict[str, Any]:
    """
    Attempts to download reel media and metadata via yt-dlp, falling back to
    Instagram embed HTML if yt-dlp cannot fetch caption or creator details.
    """
    timestamp = uuid4().hex
    out_template = str(TEMP_DIR / f"reel_{timestamp}.%(ext)s")

    ydl_opts = {
        "format": "best[ext=mp4]/bestvideo[ext=mp4]+bestaudio[ext=m4a]" if shutil.which("ffmpeg") else "best[ext=mp4]",
        "merge_output_format": "mp4",
        "outtmpl": out_template,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 15,
        "noplaylist": True,
    }

    result = {
        "success": False,
        "video_path": None,
        "title": "",
        "description": "",
        "uploader": "",
        "thumbnail": "",
        "posted_on": None,
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            if session_id:
                cookies = SimpleCookie()
                cookies.load(session_id if "sessionid=" in session_id else "sessionid=" + session_id.strip())
                if "sessionid" in cookies:
                    ydl.cookiejar.set_cookie(Cookie(0, "sessionid", cookies["sessionid"].value, None, False,
                                                    ".instagram.com", True, True, "/", True, True,
                                                    None, True, None, None, {}))
            info = ydl.extract_info(reel_url, download=download)
            posted_on = post_date(info.get("timestamp"), info.get("upload_date"))
            if not download:
                return {"posted_on": posted_on}
            video_file = ydl.prepare_filename(info)
            if not os.path.exists(video_file):
                merged = TEMP_DIR / f"reel_{timestamp}.mp4"
                video_file = str(merged) if merged.is_file() else None

            result.update({
                "success": True,
                "posted_on": posted_on,
                "video_path": video_file if video_file and os.path.exists(video_file) else None,
                "title": info.get("title", ""),
                "description": info.get("description", "") or info.get("caption", ""),
                "uploader": _clean_creator(info),
                "thumbnail": info.get("thumbnail", ""),
            })
    except Exception as e:
        result["error"] = str(e)
        result["certificate_error"] = any(message in str(e).lower() for message in (
            "certificate_verify_failed", "certificate verify failed", "not trusted by the trust provider"))

    if download and (not result["video_path"] or not result["description"] or not result["uploader"] or not result["thumbnail"]):
        embed_ctx = fetch_instagram_embed_context(reel_url)
        if embed_ctx:
            if not result["description"] and embed_ctx.get("caption"):
                result["description"] = embed_ctx["caption"]
            if not result["uploader"] and embed_ctx.get("creator"):
                result["uploader"] = embed_ctx["creator"]
            if not result["thumbnail"] and embed_ctx.get("thumbnail"):
                result["thumbnail"] = embed_ctx["thumbnail"]
            if embed_ctx.get("links"):
                result["links"] = embed_ctx["links"]
            if not result["video_path"] and embed_ctx.get("video_url"):
                target = TEMP_DIR / f"reel_{timestamp}.mp4"
                if _download_embed_video(str(embed_ctx["video_url"]), target):
                    result["video_path"] = str(target)
                    result["success"] = True

    return result


def _parse_json_response(text: str) -> dict:
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return json.loads(cleaned)


def _generate_with_model_fallback(client: genai.Client, contents: list) -> str:
    primary = os.environ.get("GEMINI_ANALYSIS_MODEL") or "gemini-3.8-flash"
    models = [primary] + [m for m in ("gemini-2.5-flash",) if m != primary]
    last_err = None
    for model_name in models:
        try:
            response = client.models.generate_content(model=model_name, contents=contents)
            return response.text
        except Exception as exc:
            last_err = exc
            msg = str(exc).lower()
            if "not_found" in msg or "404" in msg or "not found" in msg:
                continue
            raise
    # Deployments and keys may have access to different Flash model generations.
    try:
        available = [m.name for m in client.models.list()
                     if re.fullmatch(r"models/gemini-[\d.]+-flash(?:-latest)?", m.name or "")
                     and "generateContent" in (m.supported_actions or [])
                     and m.name.removeprefix("models/") not in models]
        if available:
            return client.models.generate_content(model=sorted(available, reverse=True)[0], contents=contents).text
    except Exception:
        pass
    raise last_err


def _format_crawled_context(pages: List[dict], all_links: List[str]) -> str:
    lines: List[str] = []
    if all_links:
        lines.append("Links: " + " | ".join(all_links[:6]))
    for page in pages[:3]:
        header = page.get("title") or page.get("url") or "Web source"
        details = " ".join(dict.fromkeys(filter(None, [str(page.get("description") or "")[:180],
                                                       str(page.get("snippet") or "")[:420]])))
        if details:
            lines.append(f"[{header}] ({page.get('url', '')}): {details}")
        for nested in page.get("links") or []:
            if nested not in all_links:
                lines.append(f"Apply/resource link found: {nested}")
    return "\n".join(lines)


def _enrich_with_web(
    caption: str,
    creator: str,
    seed_texts: List[str],
    search_query: Optional[str] = None,
    need_web_search: bool = False,
) -> tuple[List[str], List[dict]]:
    urls = extract_urls(caption, *seed_texts)
    crawled: List[dict] = []
    for url in urls[:3]:
        page = crawl_url(url)
        if page:
            crawled.append(page)
            for nested in page.get("links") or []:
                if nested not in urls:
                    urls.append(nested)

    if need_web_search or (not crawled and len((caption or "").strip()) < 140 and search_query):
        q = (search_query or "").strip()
        if not q:
            words = " ".join(re.findall(r"[\w@.-]+", " ".join(filter(None, [caption, *seed_texts])))[:16])
            q = words.strip()
        if q:
            for page in search_and_crawl_web(q, max_results=2):
                crawled.append(page)
                if page.get("url") and page["url"] not in urls:
                    urls.append(page["url"])
                for nested in page.get("links") or []:
                    if nested not in urls:
                        urls.append(nested)

    return urls, crawled


def analyze_reel_with_gemini(
    gemini_api_key: Optional[str],
    reel_url: str,
    caption: str,
    creator: str,
    video_path: Optional[str] = None,
    source_links: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Analyzes a reel (video + caption), extracts links, crawls referenced pages or
    searches the web if context is sparse, and produces structured summary, transcript,
    on-screen text, tags, and job metadata.
    """
    api_key = gemini_api_key or os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("No Gemini API key provided")
    client = genai.Client(api_key=api_key)
    uploaded_file = None

    pre_links, pre_pages = _enrich_with_web(caption, creator, source_links or [])
    pre_context = _format_crawled_context(pre_pages, pre_links)

    prompt = f"""
You are an expert AI video archivist and research assistant.
Analyze this Instagram Reel (URL: {reel_url}, Creator: @{creator or 'unknown'}).
Original caption/notes: "{caption or 'None provided'}".
{f'Crawled link context:{chr(10)}{pre_context}' if pre_context else ''}

Return a valid JSON object strictly matching this schema:
{{
  "summary": "2 to 4 concise, informative sentences explaining what this reel is about, its full context, key links/resources, and takeaways.",
  "transcript": "Accurate transcription of the spoken dialogue, voiceover, or lyrics in the video.",
  "on_screen_text": "Key bullet points, instructions, URLs, handles, ingredients, code, or text displayed on screen.",
  "links": ["https://example.com"],
  "search_query": null,
  "tags": ["topic1", "topic2", "topic3", "topic4"],
  "job": null
}}
Rules:
- Put any URLs, domains, Linktree/GitHub/application links seen in caption, speech, or video inside "links" (only include text actually visible in frames in "on_screen_text").
- If the video and caption lack enough detail to explain the main topic, tool, or job opening, set "search_query" to a concise web search query (e.g. company + role or topic name); otherwise null.
- For a specific job or internship opening, replace "job" with an object containing any explicitly stated company, role, location, work_mode (Remote, Hybrid or On-site), deadline, skills (comma-separated), experience, salary or stipend with currency and period, employment_type, eligibility, and how_to_apply (preferring the direct application URL if found). Omit unknown fields. Use null for non-job content.
- Return transcript and on_screen_text as strings. Use an empty string when no speech or readable text is present. Never infer either field from a caption or a web page.
- Only return raw JSON.
"""

    try:
        video_ready = False
        media_part = None
        if video_path and os.path.isfile(video_path) and 0 < os.path.getsize(video_path) <= 12 * 1024 * 1024:
            media_part = types.Part.from_bytes(data=Path(video_path).read_bytes(), mime_type="video/mp4")
            video_ready = True
        elif video_path and os.path.exists(video_path):
            try:
                uploaded_file = client.files.upload(file=video_path)
                for _ in range(60):
                    state = client.files.get(name=uploaded_file.name).state
                    state_str = str(getattr(state, "name", state)).upper()
                    if state_str.endswith("ACTIVE"):
                        video_ready = True
                        break
                    if state_str.endswith("FAILED"):
                        break
                    time.sleep(1)
            except Exception:
                pass

        if video_ready:
            contents = [media_part or uploaded_file, prompt]
        else:
            contents = [prompt + "\nNote: Video media was unavailable; use caption and crawled link context. Leave transcript empty if unknown."]

        raw_text = _generate_with_model_fallback(client, contents)
        data = _parse_json_response(raw_text)

        def media_string(value):
            if isinstance(value, list):
                return "\n".join(line.strip() for line in value if isinstance(line, str) and line.strip())
            return value.strip() if isinstance(value, str) else ""
        summary = media_string(data.get("summary"))
        transcript = media_string(data.get("transcript")) if video_ready else "Transcript unavailable (video unavailable)."
        on_screen_text = media_string(data.get("on_screen_text")) if video_ready else ""
        model_links = [u for u in (data.get("links") or []) if isinstance(u, str)]
        tags = [str(t).strip("#").lower() for t in (data.get("tags") or []) if str(t).strip()]
        job = data.get("job") if isinstance(data.get("job"), dict) else None

        # Post-analysis link & web-crawl enrichment if new links surfaced or context is still thin.
        sparse = (not video_ready and len((caption or "").strip()) < 140 and not pre_pages) or bool(data.get("search_query"))
        needs_job_url = bool(job and not job.get("how_to_apply"))
        extra_links, extra_pages = _enrich_with_web(
            caption,
            creator,
            [transcript, on_screen_text, summary, *model_links],
            search_query=data.get("search_query") or (f"{job.get('company', '')} {job.get('role', '')} apply" if needs_job_url else None),
            need_web_search=(sparse or needs_job_url) and not pre_pages,
        )
        all_links = list(dict.fromkeys(pre_links + extra_links))
        new_pages = [p for p in extra_pages if p.get("url") not in {pp.get("url") for pp in pre_pages}]

        if new_pages:
            crawled_blob = _format_crawled_context(new_pages, all_links)
            try:
                synth_prompt = f"""
Refine this Instagram Reel summary and job details using the newly crawled web context.
Existing summary: {summary}
Existing job: {json.dumps(job)}
Newly crawled web context:
{crawled_blob}

Return raw JSON:
{{
  "summary": "Updated 2 to 4 sentence summary incorporating the verified web/link context.",
  "job": null
}}
Keep existing job fields. Add skills, experience, salary, eligibility and application instructions only when the source describes the same employer and opening. Return these as strings. Omit unknowns. Use null if not a job opening.
"""
                synth = _parse_json_response(_generate_with_model_fallback(client, [synth_prompt]))
                if synth.get("summary"):
                    summary = synth["summary"].strip()
                if isinstance(synth.get("job"), dict):
                    job = synth["job"]
            except Exception:
                pass

        web_notes = _format_crawled_context(pre_pages + new_pages, all_links)
        if web_notes and not video_path:
            on_screen_text = web_notes

        result = {
            "summary": summary or caption[:250] or f"Instagram Reel from @{creator or 'creator'}",
            "transcript": transcript,
            "web_notes": web_notes,
            "on_screen_text": on_screen_text,
            "video_analyzed": video_ready,
            "tags": tags[:6],
        }
        if job is not None:
            result["job"] = job
        return result

    except Exception:
        # Even if Gemini fails, enrich from any embedded links or web search so the reel still has useful context.
        urls, pages = (pre_links, pre_pages) if pre_pages else _enrich_with_web(
            caption, creator, source_links or [], need_web_search=len((caption or "").strip()) < 140)
        web_notes = _format_crawled_context(pages, urls)
        tags = [t.strip("#").lower() for t in re.findall(r"#\w+", caption or "")]
        summary_parts = [caption[:220]] if caption else [f"Reel from @{creator or 'creator'}"]
        if pages and pages[0].get("description"):
            summary_parts.append(pages[0]["description"][:220])
        elif pages and pages[0].get("title"):
            summary_parts.append(pages[0]["title"][:160])
        return {
            "summary": " — ".join(p for p in summary_parts if p),
            "transcript": "Transcript unavailable (AI processing error).",
            "web_notes": web_notes,
            "on_screen_text": "" if video_path else web_notes,
            "video_analyzed": False,
            "_fallback": True,
            "tags": tags[:5],
        }
    finally:
        if uploaded_file:
            try:
                client.files.delete(name=uploaded_file.name)
            except Exception:
                pass


def generate_embedding(text: str, gemini_api_key: Optional[str] = None) -> List[float]:
    """
    Generates semantic vector embeddings using Gemini's embedding model,
    or a normalized hashed n-gram fallback if no key is provided.
    """
    api_key = gemini_api_key or os.environ.get("GEMINI_API_KEY")
    if api_key:
        client = genai.Client(api_key=api_key)
        for model_name in ("gemini-embedding-001", "text-embedding-004"):
            try:
                result = client.models.embed_content(
                    model=model_name,
                    contents=text[:2000],
                )
                if hasattr(result, "embeddings") and result.embeddings:
                    return result.embeddings[0].values
            except Exception:
                continue

    return fallback_embedding(text)


def fallback_embedding(text: str) -> List[float]:
    dim = 128
    vec = [0.0] * dim
    words = re.findall(r"\w+", text.lower())
    for w in words:
        idx = hashlib.blake2s(w.encode(), digest_size=2).digest()[0] % dim
        vec[idx] += 1.0

    norm = math.sqrt(sum(x * x for x in vec))
    if norm > 0:
        vec = [x / norm for x in vec]
    return vec
