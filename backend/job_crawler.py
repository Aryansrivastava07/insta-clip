"""Employer application link crawler and daily public job-forum aggregator."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from html import unescape
import ipaddress
import logging
import math
import re
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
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
    ("smartrecruiters", re.compile(r"https://jobs\.smartrecruiters\.com/[\w.-]+/[a-z0-9-]+", re.I)),
    ("recruitee", re.compile(r"https://[\w-]+\.recruitee\.com/o/[\w-]+", re.I)),
    ("workday", re.compile(r"https://[\w.-]+\.myworkdayjobs\.com/.+", re.I)),
    ("bamboohr", re.compile(r"https://[\w-]+\.bamboohr\.com/careers/\d+", re.I)),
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
ROLE_ALIASES = {
    "sde": ("software engineer", "software developer", "backend engineer", "full stack"),
    "swe": ("software engineer", "software developer"),
    "ml": ("machine learning", "ai engineer", "applied scientist"),
    "ai": ("artificial intelligence", "machine learning", "llm", "genai"),
    "frontend": ("front end", "front-end", "react", "ui engineer"),
    "backend": ("back end", "back-end", "api engineer", "server"),
    "fullstack": ("full stack", "full-stack"),
    "devops": ("site reliability", "sre", "platform engineer", "infrastructure"),
}
SKIP_DOMAINS = {"instagram.com", "www.instagram.com", "facebook.com", "x.com", "twitter.com", "t.me", "youtube.com"}
EMAIL_RE = re.compile(r"\b([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})\b")
BAD_EMAIL_DOMAINS = {
    "example.com", "example.org", "sentry.io", "wixpress.com", "remotive.com",
    "arbeitnow.com", "remoteok.com", "weworkremotely.com", "jobicy.com",
    "greenhouse.io", "lever.co", "ashbyhq.com", "himalayas.app", "themuse.com",
    "workingnomads.com", "ycombinator.com", "schema.org", "w3.org",
}
BAD_EMAIL_PREFIXES = ("noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon", "privacy", "abuse", "legal", "dmca")
GOOD_EMAIL_PREFIXES = ("jobs", "careers", "career", "hiring", "talent", "recruit", "hr", "people", "team", "hello", "founder", "cto", "ceo", "apply")


@dataclass(frozen=True)
class JobForum:
    name: str
    url: str
    kind: str  # json_remotive | json_arbeitnow | json_remoteok | json_jobicy | rss_wwr | json_hn | json_muse | json_himalayas | json_wn


JOB_FORUMS = (
    JobForum("Remotive", "https://remotive.com/api/remote-jobs?limit=100", "json_remotive"),
    JobForum("Arbeitnow", "https://www.arbeitnow.com/api/job-board-api", "json_arbeitnow"),
    JobForum("RemoteOK", "https://remoteok.com/api", "json_remoteok"),
    JobForum("Jobicy", "https://jobicy.com/api/v2/remote-jobs?count=50", "json_jobicy"),
    JobForum("Himalayas", "https://himalayas.app/jobs/api/search", "json_himalayas"),
    JobForum("Working Nomads", "https://www.workingnomads.com/api/exposed_jobs/", "json_wn"),
    JobForum("We Work Remotely", "https://weworkremotely.com/remote-jobs.rss", "rss_wwr"),
    JobForum("Hacker News Jobs", "https://hacker-news.firebaseio.com/v0/jobstories.json", "json_hn"),
    JobForum("The Muse", "https://www.themuse.com/api/public/jobs?page=1", "json_muse"),
)


def valid_https_url(url: str) -> bool:
    try:
        u = urlsplit(url)
        host = (u.hostname or "").strip().lower()
        if u.scheme != "https" or not host or host in SKIP_DOMAINS or u.username or u.password:
            return False
        if host in ("localhost", "localhost.localdomain") or host.endswith((".local", ".internal")):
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


def extract_hiring_email(*texts: str) -> str:
    """Extract the most plausible direct hiring/recruiter email from job text."""
    candidates: list[tuple[int, str]] = []
    seen: set[str] = set()
    for text in texts:
        if not text:
            continue
        for raw in EMAIL_RE.findall(text):
            email = raw.strip().lower()
            if email in seen or len(email) > 120:
                continue
            seen.add(email)
            local, _, domain = email.partition("@")
            if not local or not domain or domain in BAD_EMAIL_DOMAINS:
                continue
            if domain.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".js", ".css")):
                continue
            if any(local.startswith(p) for p in BAD_EMAIL_PREFIXES):
                continue
            score = 1
            if any(local.startswith(p) or p in local for p in GOOD_EMAIL_PREFIXES):
                score = 10
            candidates.append((score, email))
    if not candidates:
        return ""
    candidates.sort(key=lambda item: (-item[0], item[1]))
    return candidates[0][1]


def normalize_gh_url(url: str) -> str:
    match = GH_URL_RE.match(url.strip())
    if not match:
        return url.strip()
    board, job_id = match.groups()
    return f"https://job-boards.greenhouse.io/{board}/jobs/{job_id}"


def canonical_job_url(url: str) -> str:
    """Normalize tracking-only URL differences without collapsing distinct jobs."""
    try:
        url = normalize_gh_url(url.strip())
        parsed = urlsplit(url.strip())
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            return ""
        tracking = {"ref", "source", "gh_src"}
        query = [
            (key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if not key.casefold().startswith("utm_") and key.casefold() not in tracking
        ]
        path = parsed.path.rstrip("/") or "/"
        host = parsed.hostname.lower()
        if parsed.username or parsed.password:
            return ""
        if parsed.port not in (443, None):
            host += f":{parsed.port}"
        if not query and path.casefold() in {"/", "/jobs", "/careers", "/apply", "/openings"}:
            return ""
        return urlunsplit(("https", host, path, urlencode(sorted(query)), ""))
    except ValueError:
        return ""


def parse_gh_parts(url: str) -> tuple[str, str] | None:
    match = GH_URL_RE.match(url.strip())
    return (match.group(1), match.group(2)) if match else None


def _tokenize(text: str) -> list[str]:
    raw = re.findall(r"[a-z0-9][a-z0-9+#.-]*", text.casefold())
    return [t.strip(".-") for t in raw if t.strip(".-") and t.strip(".-") not in STOP_WORDS]


def _split_clauses(value: str) -> list[str]:
    return [part.strip() for part in re.split(r"[,;|]+", value or "") if part.strip()]


def _expand_clause_variants(clause: str) -> list[str]:
    variants = [clause]
    tokens = _tokenize(clause)
    for tok in tokens:
        for alias in ROLE_ALIASES.get(tok, ()):
            if alias not in variants:
                variants.append(alias)
    return variants


def role_matches(target_role: str, title: str, extra_text: str = "", skills: str = "") -> bool:
    """Match job title/tags against comma-separated roles or target skills."""
    title_cf = (title or "").casefold()
    haystack = f"{title or ''} {extra_text or ''}".casefold()
    hay_tokens = set(_tokenize(haystack))
    title_tokens = set(_tokenize(title_cf))

    clauses = _split_clauses(target_role)
    if clauses:
        for raw_clause in clauses:
            for clause in _expand_clause_variants(raw_clause):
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
        if skills:
            skill_tokens = [t for t in _tokenize(skills) if t not in GENERIC_TITLES]
            title_skill_hits = sum(1 for t in skill_tokens if t in title_tokens)
            body_skill_hits = sum(1 for t in skill_tokens if t in hay_tokens or (len(t) >= 4 and t in haystack))
            if title_skill_hits >= 1 and body_skill_hits >= min(2, len(skill_tokens)):
                return True
        return False

    skill_tokens = [t for t in _tokenize(skills) if t not in GENERIC_TITLES]
    if not skill_tokens:
        return False
    hits = sum(1 for t in skill_tokens if t in hay_tokens or (len(t) >= 4 and t in haystack))
    return hits >= min(2, len(skill_tokens))


INDIAN_LOCATION = re.compile(r"\b(?:india|bengaluru|bangalore|pune|hyderabad|chennai|mumbai|gurugram|gurgaon|noida|delhi)\b", re.I)
CITY_ALIASES = (("bengaluru", "bangalore"), ("gurugram", "gurgaon"))


def location_matches(target_location: str, job_location: str) -> bool:
    clauses = _split_clauses(target_location)
    if not clauses:
        return True
    loc_cf = (job_location or "").casefold()
    for part in clauses:
        p = part.casefold()
        if p == "india" and INDIAN_LOCATION.search(loc_cf):
            return True
        if any(p in aliases and any(alias in loc_cf for alias in aliases) for aliases in CITY_ALIASES):
            return True
        if p in loc_cf:
            return True
        if p == "remote" and any(word in loc_cf for word in ("remote", "anywhere", "worldwide", "global", "distributed")):
            return True
    return False


def _company_slugs(company: str) -> list[str]:
    clean = re.sub(
        r"\b(?:inc|llc|ltd|corp|co|pvt|private|limited|technologies|tech|labs|hq|software|systems)\b",
        "",
        company.casefold(),
    ).strip()
    candidates = []
    for text in (company, clean):
        joined = re.sub(r"[^a-z0-9]", "", text.casefold())
        hyphen = re.sub(r"[^a-z0-9]+", "-", text.casefold()).strip("-")
        # Also split camelCase like AcmeLabs -> acme-labs
        camel_hyphen = re.sub(r"([a-z0-9])([A-Z])", r"\1-\2", text).casefold()
        camel_hyphen = re.sub(r"[^a-z0-9-]+", "-", camel_hyphen).strip("-")
        for slug in (joined, hyphen, camel_hyphen):
            if slug and slug not in ("unknown", "unspecified") and slug not in candidates:
                candidates.append(slug)
    return candidates[:6]


def _score_candidate_url(url: str) -> int:
    for idx, (_name, pattern) in enumerate(ATS_HOST_PRIORITY):
        if pattern.match(url):
            return 100 - idx * 8
    low = url.lower()
    if any(k in low for k in ("greenhouse.io", "lever.co", "ashbyhq.com", "workable.com", "smartrecruiters.com", "recruitee.com", "myworkdayjobs.com", "bamboohr.com")):
        return 48
    if any(k in low for k in ("/apply", "/careers/", "/jobs/", "/job/", "/openings/", "/positions/", "wellfound.com", "ycombinator.com/companies")):
        return 35
    if any(k in low for k in ("/careers", "/jobs")):
        return 25
    return 10


def _clean_html(text: str, limit=1200) -> str:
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


def _probe_workable(slug: str, role: str, location: str = "") -> list[dict]:
    res = requests.get(f"https://apply.workable.com/api/v1/widget/accounts/{slug}", timeout=8)
    if not res.ok:
        return []
    out = []
    for job in res.json().get("jobs", []):
        title = job.get("title") or ""
        loc = ", ".join(filter(None, [job.get("city"), job.get("country")])) or ("Remote" if job.get("telecommuting") else "")
        shortcode = job.get("shortcode") or ""
        url = job.get("url") or (f"https://apply.workable.com/{slug}/j/{shortcode}/" if shortcode else "")
        if valid_https_url(url) and role_matches(role, title) and location_matches(location, loc):
            out.append({"title": title, "url": url.split("?")[0], "company": slug, "location": loc})
    return out


def _probe_smartrecruiters(slug: str, role: str, location: str = "") -> list[dict]:
    res = requests.get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=50", timeout=8)
    if not res.ok:
        return []
    out = []
    for job in res.json().get("content", []):
        title = job.get("name") or ""
        loc_obj = job.get("location") or {}
        loc = ", ".join(filter(None, [loc_obj.get("city"), loc_obj.get("country")]))
        if loc_obj.get("remote"):
            loc = ("Remote " + loc).strip()
        jid = job.get("id") or ""
        url = f"https://jobs.smartrecruiters.com/{slug}/{jid}" if jid else ""
        if valid_https_url(url) and role_matches(role, title) and location_matches(location, loc):
            out.append({"title": title, "url": url, "company": (job.get("company") or {}).get("name") or slug, "location": loc})
    return out


def _probe_recruitee(slug: str, role: str, location: str = "") -> list[dict]:
    res = requests.get(f"https://{slug}.recruitee.com/api/offers/", timeout=8)
    if not res.ok:
        return []
    out = []
    for job in res.json().get("offers", []):
        title = job.get("title") or ""
        loc = job.get("location") or ("Remote" if job.get("remote") else "")
        url = (job.get("careers_url") or "").split("?")[0]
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
    for raw_url in extract_urls(caption, include_instagram=False)[:5]:
        if not valid_https_url(raw_url):
            continue
        direct = resolve_direct_posting(raw_url)
        add_candidate(role or company or "Application link", direct)
        if GH_URL_RE.match(direct):
            return direct, found[:6]

    # 2. Probe major public ATS job boards by company slug.
    if role.strip():
        probers = (
            _probe_greenhouse,
            _probe_lever,
            _probe_ashby,
            _probe_workable,
            _probe_smartrecruiters,
            _probe_recruitee,
        )
        for slug in _company_slugs(company):
            for prober in probers:
                try:
                    for item in prober(slug, role, location)[:4]:
                        add_candidate(item["title"], item["url"])
                except (requests.RequestException, ValueError):
                    continue
            if any(GH_URL_RE.match(c["url"]) for c in found):
                break

    # 3. Fallback to DuckDuckGo web search + page crawl for direct ATS/career links.
    if not any(_score_candidate_url(c["url"]) >= 40 for c in found) and (
        role.strip() or (company.strip() and company.casefold() != "unknown")
    ):
        comp_term = "" if company.strip().casefold() in ("", "unknown", "unspecified") else company.strip()
        query = " ".join(part for part in (comp_term, role.strip(), "apply careers greenhouse OR lever OR ashby OR workable") if part)
        for result in search_and_crawl_web(query, max_results=4):
            page_title = result.get("title") or role or "Career posting"
            for candidate_url in [result.get("url", ""), *result.get("links", [])]:
                if _score_candidate_url(candidate_url) >= 25:
                    add_candidate(page_title, candidate_url)

    found.sort(key=lambda item: _score_candidate_url(item["url"]), reverse=True)
    best = found[0]["url"] if found and _score_candidate_url(found[0]["url"]) >= 35 else ""
    return best, found[:6]


def _fetch_hn_story(story_id: int) -> dict | None:
    try:
        story = requests.get(f"https://hacker-news.firebaseio.com/v0/item/{story_id}.json", timeout=6).json()
    except (requests.RequestException, ValueError):
        return None
    if not story or story.get("dead") or story.get("deleted"):
        return None
    raw_title = story.get("title") or ""
    url = story.get("url") or f"https://news.ycombinator.com/item?id={story_id}"
    company = raw_title.split(" Is Hiring", 1)[0].split(" is hiring", 1)[0][:60]
    desc = _clean_html(story.get("text") or "")
    return {
        "forum": "Hacker News Jobs",
        "title": raw_title,
        "company": company or "YC Startup",
        "location": "Remote / Startup",
        "url": url,
        "tags": "yc startup hackernews",
        "description": desc,
        "contact_email": extract_hiring_email(desc, raw_title),
    }


def _parse_forum_payload(forum: JobForum, res: requests.Response) -> list[dict]:
    items: list[dict] = []
    if forum.kind == "rss_wwr":
        root = ET.fromstring(res.text)
        for elem in root.findall("./channel/item")[:50]:
            raw_title = (elem.findtext("title") or "").strip()
            company, title = (raw_title.split(":", 1) + [""])[:2] if ":" in raw_title else ("", raw_title)
            desc = _clean_html(elem.findtext("description") or "")
            items.append({
                "forum": forum.name,
                "title": title.strip(),
                "company": company.strip() or "We Work Remotely",
                "location": (elem.findtext("region") or "Remote").strip(),
                "url": (elem.findtext("link") or "").strip(),
                "tags": (elem.findtext("category") or "").strip(),
                "description": desc,
                "contact_email": extract_hiring_email(desc),
            })
        return items

    data = res.json()
    if forum.kind == "json_remotive":
        for j in data.get("jobs", []):
            desc = _clean_html(j.get("description") or "")
            items.append({
                "forum": forum.name,
                "title": j.get("title") or "",
                "company": j.get("company_name") or "",
                "location": j.get("candidate_required_location") or "Remote",
                "url": j.get("url") or "",
                "tags": " ".join(j.get("tags") or []),
                "description": desc,
                "contact_email": extract_hiring_email(desc),
            })
    elif forum.kind == "json_arbeitnow":
        for j in data.get("data", []):
            desc = _clean_html(j.get("description") or "")
            items.append({
                "forum": forum.name,
                "title": j.get("title") or "",
                "company": j.get("company_name") or "",
                "location": ("Remote " if j.get("remote") else "") + (j.get("location") or ""),
                "url": j.get("url") or "",
                "tags": " ".join(j.get("tags") or []),
                "description": desc,
                "contact_email": extract_hiring_email(desc),
            })
    elif forum.kind == "json_remoteok":
        for j in data if isinstance(data, list) else []:
            if not isinstance(j, dict) or not j.get("position"):
                continue
            desc = _clean_html(j.get("description") or "")
            items.append({
                "forum": forum.name,
                "title": j.get("position") or "",
                "company": j.get("company") or "",
                "location": j.get("location") or "Remote",
                "url": j.get("apply_url") or j.get("url") or "",
                "tags": " ".join(j.get("tags") or []),
                "description": desc,
                "contact_email": extract_hiring_email(desc),
            })
    elif forum.kind == "json_jobicy":
        for j in data.get("jobs", []):
            industry = j.get("jobIndustry") or []
            desc = _clean_html(j.get("jobDescription") or "")
            items.append({
                "forum": forum.name,
                "title": j.get("jobTitle") or "",
                "company": j.get("companyName") or "",
                "location": j.get("jobGeo") or "Remote",
                "url": j.get("url") or "",
                "tags": " ".join(industry) if isinstance(industry, list) else str(industry),
                "description": desc,
                "contact_email": extract_hiring_email(desc),
            })
    elif forum.kind == "json_himalayas":
        for j in data.get("jobs", []):
            seniority = j.get("seniority") or []
            employment_type = (j.get("employmentType") or "").casefold()
            restrictions = j.get("locationRestrictions") or []
            india_eligible = not restrictions or any(
                str(country).strip().casefold() in {"india", "in"}
                for country in restrictions
            )
            early_career = any(str(level).strip().casefold() == "entry-level" for level in seniority)
            internship = employment_type in {"intern", "internship"}
            if not india_eligible or not (early_career or internship):
                continue
            expiry = j.get("expiryDate")
            if isinstance(expiry, (int, float)) and expiry <= time.time():
                continue
            cats = " ".join(j.get("categories") or [])
            locs = ", ".join(restrictions) or "Worldwide"
            desc = _clean_html(j.get("description") or j.get("excerpt") or "")
            items.append({
                "forum": forum.name,
                "title": j.get("title") or "",
                "company": j.get("companyName") or "",
                "location": locs,
                "url": j.get("applicationLink") or j.get("guid") or "",
                "source_job_id": j.get("guid") or "",
                "source_updated_at": j.get("pubDate"),
                "source_expiry_at": expiry,
                "tags": cats,
                "description": desc,
                "contact_email": "",
            })
    elif forum.kind == "json_wn":
        for j in data if isinstance(data, list) else []:
            if not isinstance(j, dict):
                continue
            desc = _clean_html(j.get("description") or "")
            items.append({
                "forum": forum.name,
                "title": j.get("title") or "",
                "company": j.get("company_name") or "",
                "location": j.get("location") or "Remote",
                "url": j.get("url") or "",
                "tags": j.get("category_name") or "",
                "description": desc,
                "contact_email": extract_hiring_email(desc),
            })
    elif forum.kind == "json_hn":
        ids = [i for i in (data if isinstance(data, list) else [])[:24] if isinstance(i, int)]
        with ThreadPoolExecutor(max_workers=6) as pool:
            for item in pool.map(_fetch_hn_story, ids):
                if item:
                    items.append(item)
    elif forum.kind == "json_muse":
        for j in data.get("results", []):
            locs = ", ".join(loc.get("name", "") for loc in j.get("locations") or [] if loc.get("name"))
            cats = " ".join(c.get("name", "") for c in j.get("categories") or [] if c.get("name"))
            desc = _clean_html(j.get("contents") or "")
            items.append({
                "forum": forum.name,
                "title": j.get("name") or "",
                "company": (j.get("company") or {}).get("name") or "",
                "location": locs or "Unspecified",
                "url": (j.get("refs") or {}).get("landing_page") or "",
                "tags": cats,
                "description": desc,
                "contact_email": extract_hiring_email(desc),
            })
    return items


def _score_forum_item(item: dict, target_role: str, skill_tokens: list[str], resume_tokens: set[str]) -> int:
    title = (item.get("title") or "").casefold()
    hay = f"{title} {item.get('tags', '')} {item.get('description', '')}".casefold()
    hay_tokens = set(_tokenize(hay))
    score = 0
    for clause in _split_clauses(target_role):
        if clause.casefold() in title:
            score += 20
    score += sum(6 for s in skill_tokens if s in hay_tokens)
    score += min(10, len(resume_tokens & hay_tokens))
    if item.get("contact_email"):
        score += 4
    if _score_candidate_url(item.get("url") or "") >= 40:
        score += 5
    return score


class FeedRows(list):
    snapshot_at = None


def _fetch_single_forum(
    forum: JobForum,
    target_role: str = "",
    skills: str = "",
) -> tuple[JobForum, list[dict] | None, str | None]:
    try:
        if forum.kind == "json_himalayas":
            query = target_role.split(",")[0].strip() or ", ".join(_split_clauses(skills)[:3])
            jobs = []
            seen_page_ids = set()
            for page_number in range(1, 4):
                params = {
                    "country": "IN",
                    "seniority": "Entry-level",
                    "employment_type": "Full Time,Intern",
                    "sort": "recent",
                    "page": page_number,
                }
                if query:
                    params["q"] = query
                response = None
                for attempt in range(2):
                    try:
                        response = requests.get(
                            forum.url,
                            params=params,
                            headers={"User-Agent": USER_AGENT},
                            timeout=15,
                        )
                        status_code = getattr(response, "status_code", 200)
                        if isinstance(status_code, int) and (status_code == 429 or status_code >= 500):
                            if attempt == 0:
                                try:
                                    delay = max(0.0, float(response.headers.get("Retry-After", "0.25")))
                                except (TypeError, ValueError):
                                    delay = 0.25
                                if delay > 2:
                                    return forum, None, forum.name
                                time.sleep(delay)
                                continue
                        response.raise_for_status()
                        break
                    except requests.RequestException:
                        if attempt == 1:
                            raise
                        time.sleep(0.25)
                if response is None:
                    raise requests.RequestException("Himalayas API did not return a response.")
                payload = response.json()
                if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
                    raise ValueError("Himalayas API response did not contain a jobs list.")
                page = _parse_forum_payload(forum, response)
                ids = {r.get("guid") or r.get("applicationLink") for r in payload["jobs"] if isinstance(r, dict)}
                if not ids - seen_page_ids:
                    break
                seen_page_ids.update(ids)
                jobs.extend(page)
                if not payload["jobs"]:
                    break
            return forum, jobs, None
        res = requests.get(forum.url, headers={"User-Agent": USER_AGENT}, timeout=10)
        res.raise_for_status()
        rows = FeedRows(_parse_forum_payload(forum, res))
        # Last-Modified refers to the source snapshot, unlike the HTTP Date header.
        modified = res.headers.get("Last-Modified")
        if isinstance(modified, str):
            from email.utils import parsedate_to_datetime
            try:
                rows.snapshot_at = parsedate_to_datetime(modified).isoformat()
            except (ValueError, TypeError, OverflowError):
                pass
        return forum, rows, None
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError, ET.ParseError) as exc:
        LOG.info("Job forum unavailable (%s): %s", forum.name, exc)
        return forum, None, forum.name


def fetch_daily_forum_jobs(
    prefs: dict,
    profile_skills: str = "",
    limit: int = 25,
    resolve_links: bool = True,
    resume_text: str = "",
) -> dict:
    """Fetch daily jobs concurrently from public forums, ranked by role, skills, and resume fit."""
    target_role = (prefs.get("role") or "").strip()
    target_location = (prefs.get("location") or "").strip()
    skills = (profile_skills or prefs.get("skills") or "").strip()
    if not target_role and not skills:
        return {"jobs": [], "forums_checked": 0, "unavailable": []}

    skill_tokens = [t for t in _tokenize(skills) if t not in GENERIC_TITLES]
    resume_tokens = set(_tokenize(resume_text[:4000])) if resume_text else set()

    matched: list[tuple[int, dict]] = []
    openings = {}
    unavailable: list[str] = []
    seen_keys: set[tuple[str, str]] = set()
    forums_checked = 0

    forums = [
        forum for forum in JOB_FORUMS
        if forum.name not in prefs.get("disabled_sources", []) and (not prefs.get("only_source") or forum.name == prefs["only_source"])
        and (forum.kind != "json_himalayas" or prefs.get("himalayas_enabled", True))
    ]
    with ThreadPoolExecutor(max_workers=6) as pool:
        forum_results = list(pool.map(
            lambda forum: _fetch_single_forum(forum, target_role, skills),
            forums,
        ))

    source_results = []
    for forum, parsed, err_name in forum_results:
        if err_name or parsed is None:
            unavailable.append(err_name or forum.name)
            source_results.append({
                "source": forum.name,
                "status": "error",
                "records_seen": 0,
                "error": "Source request or response parsing failed.",
            })
            continue
        forums_checked += 1
        source_results.append({
            "source": forum.name,
            "status": "success",
            "records_seen": len(parsed),
            "snapshot_at": getattr(parsed, "snapshot_at", None),
            "error": "",
        })
        for item in parsed:
            url = (item.get("url") or "").strip()
            if not valid_https_url(url):
                continue
            openings[url] = dict(forum=forum.name, posting=normalize_gh_url(url), role=item["title"], company=item["company"],
                                 location=item["location"], skills=item["tags"], source=url,
                                 excerpt=item["description"][:500], deadline="",
                                 contact_email=item.get("contact_email", ""))
            if item.get("source_updated_at"):
                openings[url]["source_updated_at"] = item["source_updated_at"]
            if not role_matches(target_role, item["title"], f"{item['tags']} {item['description']}", skills=skills):
                continue
            if not location_matches(target_location, item["location"]):
                continue
            dedup_key = (forum.name, item.get("source_job_id") or canonical_job_url(url) or (url, item["company"], item["title"]))
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            matched.append((_score_forum_item(item, target_role, skill_tokens, resume_tokens), item))

    matched.sort(key=lambda pair: (-pair[0], pair[1]["title"]))
    top_items = [pair[1] for pair in matched[:limit]]

    def resolve_item(item: dict) -> dict:
        forum_url = item["url"]
        direct_url = (
            forum_url
            if item["forum"] == "Himalayas" or not resolve_links
            else resolve_direct_posting(forum_url)
        )
        posting = direct_url if valid_https_url(direct_url) else forum_url
        openings[forum_url]["posting"] = normalize_gh_url(posting)
        gh = parse_gh_parts(posting)
        return {
            "forum": item["forum"],
            "forum_url": item.get("source_job_id") if item["forum"] == "Himalayas" and valid_https_url(item.get("source_job_id", "")) else forum_url,
            "source_job_id": item.get("source_job_id", ""),
            "source_updated_at": item.get("source_updated_at"),
            "source_expiry_at": item.get("source_expiry_at"),
            "excerpt": item["description"][:600],
            "posting": posting,
            "board": gh[0] if gh else "",
            "board_id": gh[1] if gh else "",
            "contact_email": item.get("contact_email", ""),
            "job": {
                "company": item["company"] or item["forum"],
                "role": item["title"],
                "location": item["location"],
                "skills": item.get("tags", ""),
                "how_to_apply": f"Apply via {item['forum']} / employer link",
                **({"contact_email": item["contact_email"]} if item.get("contact_email") else {}),
            },
        }

    if resolve_links and len(top_items) > 1:
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(resolve_item, top_items))
    else:
        results = [resolve_item(item) for item in top_items]

    return {
        "jobs": results,
        "openings": list({o["posting"]: o for o in openings.values()}.values()),
        "forums_checked": forums_checked,
        "unavailable": unavailable,
        "sources": source_results,
    }
