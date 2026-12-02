"""Employer application link crawler and daily public job-forum aggregator."""
from dataclasses import dataclass
from html import unescape
import ipaddress
import logging
import math
import re
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

import requests

from enricher import crawl_url, extract_urls, search_and_crawl_web

LOG = logging.getLogger(__name__)
USER_AGENT = "InstaClipBot/1.0 (+https://instaclip-yszo.onrender.com)"
GH_URL_RE = re.compile(r"https://(?:job-boards|boards)\.greenhouse\.io/([\w-]+)/jobs/(\d+)(?:[/?#].*)?$", re.I)
ATS_HOST_PRIORITY = (
    ("greenhouse", re.compile(r"https://(?:job-boards|boards)\.greenhouse\.io/[\w-]+/jobs/\d+", re.I)),
    ("lever", re.compile(r"https://jobs\.(?:eu\.)?lever\.co/[\w-]+/[a-z0-9-]+", re.I)),
    ("ashby", re.compile(r"https://jobs\.ashbyhq\.com/[\w.-]+/[a-z0-9-]+", re.I)),
    ("workable", re.compile(r"https://apply\.workable\.com/[\w-]+/j/[A-Z0-9]+", re.I)),
    ("smartrecruiters", re.compile(r"https://jobs\.smartrecruiters\.com/[\w.-]+/\d+", re.I)),
)
STOP_WORDS = {
    "and", "or", "the", "a", "an", "for", "of", "in", "at", "to", "with",
    "role", "job", "jobs", "opening", "openings", "position", "career", "careers",
}
GENERIC_TITLES = {
    "developer", "engineer", "engineering", "architect", "manager", "lead",
    "senior", "junior", "staff", "principal", "intern", "internship",
    "specialist", "analyst", "associate", "consultant", "coordinator",
}
SKIP_DOMAINS = {"instagram.com", "www.instagram.com", "facebook.com", "x.com", "twitter.com", "t.me", "youtube.com"}


@dataclass(frozen=True)
class JobForum:
    name: str
    url: str
    kind: str  # json_remotive | json_arbeitnow | json_remoteok | json_jobicy | rss_wwr | json_hn | json_muse


JOB_FORUMS = (
    JobForum("Remotive", "https://remotive.com/api/remote-jobs?limit=50", "json_remotive"),
    JobForum("Arbeitnow", "https://www.arbeitnow.com/api/job-board-api", "json_arbeitnow"),
    JobForum("RemoteOK", "https://remoteok.com/api", "json_remoteok"),
    JobForum("Jobicy", "https://jobicy.com/api/v2/remote-jobs?count=40", "json_jobicy"),
    JobForum("We Work Remotely", "https://weworkremotely.com/remote-jobs.rss", "rss_wwr"),
    JobForum("Hacker News Jobs", "https://hacker-news.firebaseio.com/v0/jobstories.json", "json_hn"),
    JobForum("The Muse", "https://www.themuse.com/api/public/jobs?page=1", "json_muse"),
)


def valid_https_url(url: str) -> bool:
    try:
        u = urlsplit(url)
        host = (u.hostname or "").strip().lower()
        if u.scheme != "https" or not host or u.username or u.password:
            return False
        if host in ("localhost", "localhost.localdomain") or host.endswith((".local", ".internal")) or host in SKIP_DOMAINS:
            return False
        try:
            ip = ipaddress.ip_address(host.split("%")[0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
                return False
        except ValueError:
            pass
        return "." in host
    except ValueError:
        return False


def normalize_gh_url(url: str) -> str:
    match = GH_URL_RE.match(url.strip())
    if not match:
        return url.strip()
    board, job_id = match.groups()
    return f"https://job-boards.greenhouse.io/{board}/jobs/{job_id}"


def parse_gh_parts(url: str) -> tuple[str, str] | None:
    match = GH_URL_RE.match(url.strip())
    return (match.group(1), match.group(2)) if match else None


def _tokenize(text: str) -> list[str]:
    raw = re.findall(r"[a-z0-9][a-z0-9+#.-]*", text.casefold())
    return [t.strip(".-") for t in raw if t.strip(".-") and t.strip(".-") not in STOP_WORDS]


def _split_clauses(value: str) -> list[str]:
    return [part.strip() for part in re.split(r"[,;|]+", value or "") if part.strip()]


def role_matches(target_role: str, title: str, extra_text: str = "", skills: str = "") -> bool:
    """Match job title/tags against comma-separated roles or target skills."""
    title_cf = (title or "").casefold()
    haystack = f"{title or ''} {extra_text or ''}".casefold()
    hay_tokens = set(_tokenize(haystack))
    title_tokens = set(_tokenize(title_cf))

    clauses = _split_clauses(target_role)
    if clauses:
        for clause in clauses:
            if clause.casefold() in title_cf:
                return True
            tokens = _tokenize(clause)
            if not tokens:
                continue
            distinguishing = [t for t in tokens if t not in GENERIC_TITLES]
            core = distinguishing or tokens
            core_hits = sum(1 for t in core if t in hay_tokens or (len(t) >= 4 and t in haystack))
            title_hits = sum(1 for t in tokens if t in title_tokens or (len(t) >= 4 and t in title_cf))
            if core_hits >= max(1, math.ceil(len(core) * 0.5)) and title_hits >= 1:
                return True
        return False

    skill_tokens = [t for t in _tokenize(skills) if t not in GENERIC_TITLES]
    if not skill_tokens:
        return False
    hits = sum(1 for t in skill_tokens if t in hay_tokens or (len(t) >= 4 and t in haystack))
    return hits >= min(2, len(skill_tokens))


def location_matches(target_location: str, job_location: str) -> bool:
    clauses = _split_clauses(target_location)
    if not clauses:
        return True
    loc_cf = (job_location or "").casefold()
    for part in clauses:
        p = part.casefold()
        if p in loc_cf:
            return True
        if p == "remote" and any(word in loc_cf for word in ("remote", "anywhere", "worldwide", "global")):
            return True
    return False


def _company_slugs(company: str) -> list[str]:
    clean = re.sub(r"\b(?:inc|llc|ltd|corp|co|pvt|private|limited|technologies|tech)\b", "", company.casefold()).strip()
    candidates = []
    for text in (company, clean):
        joined = re.sub(r"[^a-z0-9]", "", text.casefold())
        hyphen = re.sub(r"[^a-z0-9]+", "-", text.casefold()).strip("-")
        for slug in (joined, hyphen):
            if slug and slug not in ("unknown", "unspecified") and slug not in candidates:
                candidates.append(slug)
    return candidates[:3]


def _score_candidate_url(url: str) -> int:
    for idx, (_name, pattern) in enumerate(ATS_HOST_PRIORITY):
        if pattern.match(url):
            return 100 - idx * 10
    low = url.lower()
    if any(k in low for k in ("/apply", "/careers", "/jobs/", "greenhouse.io", "lever.co", "ashbyhq.com", "workable.com")):
        return 40
    return 10


def _clean_html(text: str, limit=500) -> str:
    decoded = unescape(text or "")
    decoded = re.sub(r'<div\b[^>]*class=["\']content-(?:intro|conclusion)["\'][^>]*>.*?</div>', " ", decoded,
                     flags=re.I | re.S)
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", decoded))).strip()[:limit]


def _probe_greenhouse(slug: str, role: str, location: str = "") -> list[dict]:
    res = requests.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", timeout=8)
    if not res.ok:
        return []
    out = []
    for job in res.json().get("jobs", []):
        title = job.get("title") or ""
        loc = (job.get("location") or {}).get("name") or ""
        url = normalize_gh_url(job.get("absolute_url") or f"https://job-boards.greenhouse.io/{slug}/jobs/{job.get('id')}")
        if valid_https_url(url) and role_matches(role, title) and location_matches(location, loc):
            out.append({"title": title, "url": url, "company": job.get("company_name") or slug, "location": loc})
    return out


def _probe_lever(slug: str, role: str, location: str = "") -> list[dict]:
    res = requests.get(f"https://api.lever.co/v0/postings/{slug}?mode=json", timeout=8)
    if not res.ok:
        return []
    postings = res.json()
    if not isinstance(postings, list):
        return []
    out = []
    for job in postings:
        title = job.get("text") or ""
        loc = (job.get("categories") or {}).get("location") or ""
        url = (job.get("hostedUrl") or job.get("applyUrl") or "").split("?")[0]
        if valid_https_url(url) and role_matches(role, title) and location_matches(location, loc):
            out.append({"title": title, "url": url, "company": slug, "location": loc})
    return out


def _probe_ashby(slug: str, role: str, location: str = "") -> list[dict]:
    res = requests.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}", timeout=8)
    if not res.ok:
        return []
    out = []
    for job in res.json().get("jobs", []):
        title = job.get("title") or ""
        loc = job.get("location") or ""
        url = (job.get("jobUrl") or job.get("applyUrl") or "").split("?")[0]
        if valid_https_url(url) and role_matches(role, title) and location_matches(location, loc):
            out.append({"title": title, "url": url, "company": slug, "location": loc})
    return out


def resolve_direct_posting(url: str) -> str:
    """Follow a job/forum URL to see if it embeds a direct ATS application form."""
    if GH_URL_RE.match(url):
        return normalize_gh_url(url)
    for _name, pattern in ATS_HOST_PRIORITY[1:]:
        if pattern.match(url):
            return url
    crawled = crawl_url(url, max_chars=2000)
    candidates = [u for u in [crawled.get("url", ""), *crawled.get("links", [])] if valid_https_url(u)]
    for _name, pattern in ATS_HOST_PRIORITY:
        for link in candidates:
            if pattern.match(link):
                return normalize_gh_url(link)
    return url


def find_employer_posting(company: str, role: str, caption: str = "", location: str = "") -> tuple[str, list[dict]]:
    """Crawl ATS endpoints, embedded URLs, and web search results to locate an employer posting link."""
    found: list[dict] = []
    seen_urls: set[str] = set()

    def add_candidate(title: str, url: str) -> None:
        norm = normalize_gh_url(url.rstrip(".,;)"))
        if not valid_https_url(norm) or norm in seen_urls:
            return
        seen_urls.add(norm)
        found.append({"title": (title or "Employer posting")[:120], "url": norm})

    # 1. Inspect explicit non-Instagram URLs present in the reel caption/context.
    for raw_url in extract_urls(caption, include_instagram=False)[:4]:
        if not valid_https_url(raw_url):
            continue
        direct = resolve_direct_posting(raw_url)
        add_candidate(role or company or "Application link", direct)
        if GH_URL_RE.match(direct):
            return direct, found[:6]

    # 2. Probe major public ATS job boards by company slug.
    if role.strip():
        for slug in _company_slugs(company):
            for prober in (_probe_greenhouse, _probe_lever, _probe_ashby):
                try:
                    for item in prober(slug, role, location)[:4]:
                        add_candidate(item["title"], item["url"])
                except (requests.RequestException, ValueError):
                    continue
            if any(GH_URL_RE.match(c["url"]) for c in found):
                break

    # 3. Fallback to DuckDuckGo web search + page crawl for direct ATS/career links.
    if not found and (role.strip() or (company.strip() and company.casefold() != "unknown")):
        comp_term = "" if company.strip().casefold() in ("", "unknown", "unspecified") else company.strip()
        query = " ".join(part for part in (comp_term, role.strip(), "apply jobs greenhouse OR lever OR careers") if part)
        for result in search_and_crawl_web(query, max_results=3):
            page_title = result.get("title") or role or "Career posting"
            for candidate_url in [result.get("url", ""), *result.get("links", [])]:
                if _score_candidate_url(candidate_url) >= 40:
                    add_candidate(page_title, candidate_url)

    found.sort(key=lambda item: _score_candidate_url(item["url"]), reverse=True)
    best = found[0]["url"] if found and _score_candidate_url(found[0]["url"]) >= 40 else ""
    return best, found[:6]


def _parse_forum_payload(forum: JobForum, res: requests.Response) -> list[dict]:
    items: list[dict] = []
    if forum.kind == "rss_wwr":
        root = ET.fromstring(res.text)
        for elem in root.findall("./channel/item")[:40]:
            raw_title = (elem.findtext("title") or "").strip()
            company, title = (raw_title.split(":", 1) + [""])[:2] if ":" in raw_title else ("", raw_title)
            items.append({
                "forum": forum.name,
                "title": title.strip(),
                "company": company.strip() or "We Work Remotely",
                "location": (elem.findtext("region") or "Remote").strip(),
                "url": (elem.findtext("link") or "").strip(),
                "tags": (elem.findtext("category") or "").strip(),
                "description": _clean_html(elem.findtext("description") or ""),
            })
        return items

    data = res.json()
    if forum.kind == "json_remotive":
        for j in data.get("jobs", []):
            items.append({
                "forum": forum.name,
                "title": j.get("title") or "",
                "company": j.get("company_name") or "",
                "location": j.get("candidate_required_location") or "Remote",
                "url": j.get("url") or "",
                "tags": " ".join(j.get("tags") or []),
                "description": _clean_html(j.get("description") or ""),
            })
    elif forum.kind == "json_arbeitnow":
        for j in data.get("data", []):
            items.append({
                "forum": forum.name,
                "title": j.get("title") or "",
                "company": j.get("company_name") or "",
                "location": ("Remote " if j.get("remote") else "") + (j.get("location") or ""),
                "url": j.get("url") or "",
                "tags": " ".join(j.get("tags") or []),
                "description": _clean_html(j.get("description") or ""),
            })
    elif forum.kind == "json_remoteok":
        for j in data if isinstance(data, list) else []:
            if not isinstance(j, dict) or not j.get("position"):
                continue
            items.append({
                "forum": forum.name,
                "title": j.get("position") or "",
                "company": j.get("company") or "",
                "location": j.get("location") or "Remote",
                "url": j.get("apply_url") or j.get("url") or "",
                "tags": " ".join(j.get("tags") or []),
                "description": _clean_html(j.get("description") or ""),
            })
    elif forum.kind == "json_jobicy":
        for j in data.get("jobs", []):
            industry = j.get("jobIndustry") or []
            items.append({
                "forum": forum.name,
                "title": j.get("jobTitle") or "",
                "company": j.get("companyName") or "",
                "location": j.get("jobGeo") or "Remote",
                "url": j.get("url") or "",
                "tags": " ".join(industry) if isinstance(industry, list) else str(industry),
                "description": _clean_html(j.get("jobDescription") or ""),
            })
    elif forum.kind == "json_hn":
        ids = [i for i in (data if isinstance(data, list) else [])[:15] if isinstance(i, int)]
        for story_id in ids:
            try:
                story = requests.get(f"https://hacker-news.firebaseio.com/v0/item/{story_id}.json", timeout=6).json()
            except (requests.RequestException, ValueError):
                continue
            if not story or story.get("dead") or story.get("deleted"):
                continue
            raw_title = story.get("title") or ""
            url = story.get("url") or f"https://news.ycombinator.com/item?id={story_id}"
            company = raw_title.split(" Is Hiring", 1)[0].split(" is hiring", 1)[0][:60]
            items.append({
                "forum": forum.name,
                "title": raw_title,
                "company": company or "YC Startup",
                "location": "Remote / Startup",
                "url": url,
                "tags": "yc startup hackernews",
                "description": _clean_html(story.get("text") or ""),
            })
    elif forum.kind == "json_muse":
        for j in data.get("results", []):
            locs = ", ".join(loc.get("name", "") for loc in j.get("locations") or [] if loc.get("name"))
            cats = " ".join(c.get("name", "") for c in j.get("categories") or [] if c.get("name"))
            items.append({
                "forum": forum.name,
                "title": j.get("name") or "",
                "company": (j.get("company") or {}).get("name") or "",
                "location": locs or "Unspecified",
                "url": (j.get("refs") or {}).get("landing_page") or "",
                "tags": cats,
                "description": _clean_html(j.get("contents") or ""),
            })
    return items


def fetch_daily_forum_jobs(prefs: dict, profile_skills: str = "", limit: int = 15, resolve_links: bool = True) -> dict:
    """Fetch daily jobs from public forums matching the user's role, skills, and location."""
    target_role = (prefs.get("role") or "").strip()
    target_location = (prefs.get("location") or "").strip()
    skills = (profile_skills or prefs.get("skills") or "").strip()
    if not target_role and not skills:
        return {"jobs": [], "forums_checked": 0, "unavailable": []}

    matched: list[dict] = []
    openings = {}
    unavailable: list[str] = []
    seen_keys: set[tuple[str, str]] = set()
    forums_checked = 0

    for forum in JOB_FORUMS:
        try:
            res = requests.get(forum.url, headers={"User-Agent": USER_AGENT}, timeout=10)
            res.raise_for_status()
            forums_checked += 1
            parsed = _parse_forum_payload(forum, res)
        except (requests.RequestException, ValueError, ET.ParseError) as exc:
            LOG.info("Job forum unavailable (%s): %s", forum.name, exc)
            unavailable.append(forum.name)
            continue

        for item in parsed:
            url = (item.get("url") or "").strip()
            if not valid_https_url(url):
                continue
            openings[url] = dict(posting=normalize_gh_url(url), role=item["title"], company=item["company"],
                                 location=item["location"], skills=item["tags"], source=url,
                                 excerpt=item["description"], deadline="")
            if not role_matches(target_role, item["title"], f"{item['tags']} {item['description']}", skills=skills):
                continue
            if not location_matches(target_location, item["location"]):
                continue
            dedup_key = (item["company"].casefold().strip(), item["title"].casefold().strip())
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            matched.append(item)

    results: list[dict] = []
    for item in matched[:limit]:
        forum_url = item["url"]
        direct_url = resolve_direct_posting(forum_url) if resolve_links else forum_url
        posting = direct_url if valid_https_url(direct_url) else forum_url
        openings[forum_url]["posting"] = normalize_gh_url(posting)
        gh = parse_gh_parts(posting)
        results.append({
            "forum": item["forum"],
            "forum_url": forum_url,
            "excerpt": item["description"][:600],
            "posting": posting,
            "board": gh[0] if gh else "",
            "board_id": gh[1] if gh else "",
            "job": {
                "company": item["company"] or item["forum"],
                "role": item["title"],
                "location": item["location"],
                "how_to_apply": f"Apply via {item['forum']} / employer link",
            },
        })
    return {"jobs": results, "openings": list({o["posting"]: o for o in openings.values()}.values()),
            "forums_checked": forums_checked, "unavailable": unavailable}
