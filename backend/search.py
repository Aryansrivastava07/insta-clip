import json
import math
import re
from datetime import date, datetime, timedelta, timezone
from typing import List, Dict, Any, Optional
from database import db_get_user_reels, USE_PRISMA, get_sqlite_conn
from enricher import extract_urls
from processor import generate_embedding, fallback_embedding
from jobs import job_for_reel
from application_store import read
from job_review import expired
from job_crawler import valid_https_url


def _attach_links(item: Dict[str, Any]) -> Dict[str, Any]:
    item["links"] = extract_urls(
        item.get("reel_url") or "",
        item.get("caption") or "",
        item.get("summary") or "",
        item.get("transcript") or "",
        item.get("on_screen_text") or "",
    )
    return item

def cosine_similarity(v1: List[float], v2: List[float]) -> float:
    if not v1 or not v2 or len(v1) != len(v2):
        return 0.0
    dot = sum(a * b for a, b in zip(v1, v2))
    norm1 = math.sqrt(sum(a * a for a in v1))
    norm2 = math.sqrt(sum(b * b for b in v2))
    if norm1 == 0.0 or norm2 == 0.0:
        return 0.0
    return dot / (norm1 * norm2)

def compute_keyword_match_score(text: str, query_terms: List[str]) -> float:
    """Computes a normalized keyword overlap score."""
    if not text or not query_terms:
        return 0.0
    text_lower = text.lower()
    matches = sum(1 for term in query_terms if term in text_lower)
    return min(1.0, matches / len(query_terms))

def library_jobs(user_id, tag=None):
    """Search the account's durable crawler records without copying them into the reel vault."""
    result = []
    for lead in read(user_id)[1].get("leads", {}).values():
        records = lead.get("source_records") or []
        if not (lead.get("forum") or lead.get("discovered_by") == "career site" or
                any(r.get("kind") in {"directory", "employer_board"} for r in records) or lead.get("board_job")):
            continue
        if lead.get("public_board") and (not lead.get("match_rank") or
                lead.get("catalog_checked_on", "") < (date.today() - timedelta(days=2)).isoformat()):
            continue
        if expired(lead) or lead.get("verification", {}).get("status") == "Closed":
            continue
        if lead.get("sources"):  # Already represented by a saved reel or shared link.
            continue
        himalayas = next((r for r in records if r.get("source") == "Himalayas" and not r.get("withdrawn")), {})
        url = himalayas.get("application_url") or lead.get("posting") or ""
        if not valid_https_url(url):
            continue
        job = {**(lead.get("board_job") or {}), **(lead.get("job") or {})}
        source = himalayas or next((r for r in records if r.get("kind") in {"directory", "employer_board"}), {})
        name = source.get("source") or lead.get("forum") or job.get("company") or "Employer"
        tags = ["job", "crawler", name.lower()]
        if tag and tag.casefold() not in tags:
            continue
        if not job.get("work_mode") and re.search(r"\bremote\b", job.get("location", ""), re.I):
            job["work_mode"] = "Remote"
        if not job.get("employment_type") and re.search(r"\bintern(?:ship)?\b", job.get("role", ""), re.I):
            job["employment_type"] = "internship"
        source_url = source.get("source_url") or lead.get("forum_url") or url
        result.append(dict(id="job:" + lead["id"], reel_id=lead["id"], kind="crawler_job",
            reel_url=url, job=job, summary=lead.get("excerpt") or job.get("requirements", "")[:500],
            tags=tags, source=name, source_url=source_url if valid_https_url(source_url) else url,
            posted_on=lead.get("posted_on"), created_at=lead.get("first_seen_at") or source.get("first_seen_at") or ""))
    return result


def search_reels(
    user_id: int,
    query: str,
    tag_filter: Optional[str] = None,
    gemini_api_key: Optional[str] = None,
    limit: int = 20,
    jobs_only: bool = False,
    job_filters: Optional[Dict[str, str]] = None,
    posted_from: Optional[str] = None,
    posted_to: Optional[str] = None
) -> List[Dict[str, Any]]:
    """
    Hybrid search combining:
    1. Vector Cosine Similarity (Natural language / semantic meaning)
    2. Keyword relevance (BM25 for SQLite, term matching for Prisma)
    """
    filters = {k: v.strip().casefold() for k, v in (job_filters or {}).items() if v.strip()}
    context = query.casefold()
    job_intent = bool(re.search(r"\b(jobs?|roles?|vacancies|internships?|openings?)\b", context))
    period = re.search(r"\b(?:posted\s+)?(?:in (?:the )?)?(last (\d{1,3}) days?|this week|today)\b", context)
    if period:
        day = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
        offset = max(0, int(period[2]) - 1) if period[2] else day.weekday() if period[1] == "this week" else 0
        posted_from = max(posted_from or "", (day - timedelta(days=offset)).isoformat())
        posted_to = min(posted_to or day.isoformat(), day.isoformat())
        context = context[:period.start()] + " " + context[period.end():]
    if re.search(r"\bintern(?:ship)?s?\b", context):
        jobs_only = True
        filters.setdefault("employment_type", "intern")
        context = re.sub(r"\bintern(?:ship)?s?\b", " ", context)
    if job_intent:
        jobs_only = True
        for phrase, mode in (("work from home", "remote"), ("remote", "remote"), ("hybrid", "hybrid"), ("on-site", "on-site")):
            if re.search(r"\b" + phrase + r"\b", query, re.I):
                filters.setdefault("work_mode", mode)
                context = re.sub(r"\b" + phrase + r"\b", " ", context)
                break
        # These qualifiers apply to structured job fields. Leave topic words for semantic ranking.
        location = re.search(r"\bin ([\w -]+?)(?=\s+(?:at|with|from|posted|requiring|last|this)\b|[?.!,]|$)", context)
        if location and location[1].strip():
            filters.setdefault("location", location[1].strip())
            context = context[:location.start()] + " " + context[location.end():]
        employer = re.search(r"\bat ([\w &.-]+?)(?=\s+(?:with|from|posted|requiring|last|this)\b|[?!,]|$)", context)
        if employer and employer[1].strip():
            filters.setdefault("company", employer[1].strip(" ."))
            context = context[:employer.start()] + " " + context[employer.end():]
    words = re.findall(r"[\w+#.-]+", context)
    rows = []
    entries = db_get_user_reels(user_id, tag_filter) + library_jobs(user_id, tag_filter)
    entries.sort(key=lambda r: str(r.get("created_at") or "").replace(" ", "T"), reverse=True)
    for row in entries:
        posted = row.get("posted_on")
        if posted_from and (not posted or posted < posted_from):
            continue
        if posted_to and (not posted or posted > posted_to):
            continue
        job = row.get("job") or job_for_reel(row)
        if (jobs_only or filters) and job is None:
            continue
        if any(value not in job.get(key, "").casefold() for key, value in filters.items()):
            continue
        row.pop("job_data", None)
        row["job"] = job
        rows.append(row)
    if not rows:
        return []

    # If query is empty, return latest reels
    if not query.strip():
        results = []
        for r in rows[:limit]:
            item = dict(r)
            if item.get("tags") and isinstance(item["tags"], str):
                try:
                    item["tags"] = json.loads(item["tags"])
                except Exception:
                    pass
            item.pop("embedding", None)
            item["score"] = 1.0
            results.append(_attach_links(item))
        return results

    filler = set("show me find the for in that which reels reel about with my saved of and are a an jobs job roles openings please".split())
    query_terms = [w.rstrip(".") for w in words if w not in filler]
    if not query_terms:
        return search_reels(user_id, "", tag_filter, gemini_api_key, limit, jobs_only, filters, posted_from, posted_to)
    fts_scores = {}

    # SQLite FTS5 optimization if available
    if not USE_PRISMA and query_terms:
        try:
            conn = get_sqlite_conn()
            cursor = conn.cursor()
            fts_query = " ".join([f'"{w}"*' for w in query_terms])
            cursor.execute(
                """
                SELECT rowid, rank FROM reels_fts 
                WHERE user_id = ? AND reels_fts MATCH ? 
                ORDER BY rank LIMIT 50
                """,
                (user_id, fts_query)
            )
            for row in cursor.fetchall():
                rank = row["rank"]
                norm_score = max(0.0, min(1.0, 1.0 / (1.0 + abs(rank))))
                fts_scores[row["rowid"]] = norm_score
            conn.close()
        except Exception:
            pass

    # Compute Query Vector for Semantic Similarity
    query_vector = generate_embedding(query, gemini_api_key)

    scored_results = []
    for r in rows:
        row_id = r["id"]
        sem_score = 0.0
        
        # Parse stored vector
        raw_emb = r.get("embedding")
        if raw_emb:
            try:
                emb = json.loads(raw_emb) if isinstance(raw_emb, str) else raw_emb
                if len(query_vector) == len(emb) == 128:
                    # Older fallback vectors used a process-specific hash seed.
                    emb = fallback_embedding(" ".join(str(r.get(k) or "") for k in ("summary", "caption", "job", "transcript", "on_screen_text", "tags")))
                sem_score = cosine_similarity(query_vector, emb)
            except Exception:
                sem_score = 0.0

        if row_id in fts_scores and not r.get("job"):
            kw_score = fts_scores[row_id]
        else:
            combined_text = f"{r.get('creator_username', '')} {r.get('caption', '')} {r.get('summary', '')} {r.get('transcript', '')} {r.get('on_screen_text', '')} {r.get('tags', '')} {json.dumps(r.get('job') or {}, ensure_ascii=False)}"
            kw_score = compute_keyword_match_score(combined_text, query_terms)

        # Hybrid weighting: 65% Semantic, 35% Exact Keyword
        combined_score = (sem_score * 0.65) + (kw_score * 0.35)

        item = dict(r)
        if item.get("tags") and isinstance(item["tags"], str):
            try:
                item["tags"] = json.loads(item["tags"])
            except Exception:
                pass
        item.pop("embedding", None)
        if kw_score == 0 and (len(query_vector or []) == 128 or sem_score < 0.4):
            continue
        item["score"] = round(combined_score, 4)
        item["semantic_score"] = round(sem_score, 4)
        item["keyword_score"] = round(kw_score, 4)

        scored_results.append(_attach_links(item))

    # Sort descending by hybrid score
    scored_results.sort(key=lambda x: x["score"], reverse=True)
    return scored_results[:limit]
