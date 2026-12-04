"""Discover public career pages, index openings, and rank them against saved profiles."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
import re
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import requests
from enricher import crawl_url, search_and_crawl_web
from job_crawler import INDIAN_LOCATION, _clean_html, _tokenize, extract_hiring_email, location_matches, normalize_gh_url, role_matches, valid_https_url


def posting_url(base, href):
    if not isinstance(href, str) or len(href) > 2048:
        return ""
    try:
        url = urlsplit(urljoin(base, href))
        query = [(k, v) for k, v in parse_qsl(url.query, keep_blank_values=True)
                 if not k.lower().startswith("utm_") and k.lower() not in {"gh_src", "referrer"}]
        result = urlunsplit((url.scheme, url.netloc.lower(), url.path or "/", urlencode(query), ""))
        return normalize_gh_url(result) if valid_https_url(result) else ""
    except ValueError:
        return ""


def names(value):
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        return ", ".join(filter(None, (names(v) for v in value)))
    if isinstance(value, dict):
        if value.get("address"):
            return names(value["address"])
        return names(value.get("name") or [value.get(k) for k in ("addressLocality", "addressRegion", "addressCountry")])
    return ""


def page_jobs(page, link_title=""):
    base = page["url"]
    pending = list(page.get("structured", []))
    postings = []
    while pending:
        obj = pending.pop()
        if isinstance(obj, list):
            pending.extend(obj)
        elif isinstance(obj, dict):
            types = obj.get("@type", [])
            if "JobPosting" not in (types if isinstance(types, list) else [types]):
                pending.extend(v for v in obj.values() if isinstance(v, (dict, list)))
                continue
            postings.append(obj)
    for item in postings:
        role = names(item.get("title"))
        if len(postings) > 1 and not item.get("url"):
            continue
        url = posting_url(base, item.get("url") or base)
        if not role or not url:
            continue
        location = names(item.get("jobLocation")) or names(item.get("applicantLocationRequirements"))
        if "telecommute" in names(item.get("jobLocationType")).lower():
            location = ("Remote " + location).strip()
        deadline = names(item.get("validThrough"))[:10]
        try:
            deadline = date.fromisoformat(deadline).isoformat()
        except ValueError:
            deadline = ""
        description = _clean_html(names(item.get("description")), limit=10000)
        contact_email = extract_hiring_email(names(item.get("applicationContact")), description)
        yield dict(posting=url, role=role[:200], company=names(item.get("hiringOrganization"))[:200],
                   location=location[:300], deadline=deadline, source=base,
                   excerpt=description[:500], description=description, skills=names(item.get("skills"))[:500],
                   **({"contact_email": contact_email} if contact_email else {}))
    if postings:
        return
    body = page.get("snippet", "")
    heading = page.get("heading", "")
    title = page.get("title", "").split(" | ")[0].strip()
    if link_title and title.casefold().startswith(link_title.casefold()):
        heading = link_title
    anchors = page.get("anchors", [])
    applies = (any(re.search(r"\bapply\b", label, re.I) for _, label in anchors)
               or re.search(r"\b(?:apply\s*:|how to apply|application instructions|contact info)", body, re.I))
    if (heading and applies and re.search(r"responsibilities|qualifications|job description|requirements", body, re.I)
            and not re.fullmatch(r"(?:open )?(?:jobs|careers|positions|openings|vacancies)(?: at .*)?", heading, re.I)):
        loc = re.search(r"\blocation\s*:\s*([^|;\n(]{2,65})", body, re.I)
        location = next((label for href, label in anchors if "/location/" in href), "")
        company = title[len(heading)+2:] if title.startswith(heading + ", ") else ""
        yield dict(posting=posting_url(base, base), role=heading[:200], company=company,
                   location=location or (loc[1].strip() if loc else ("Remote" if re.search(r"\bremote\b", body, re.I) else "")),
                   source=base, deadline="", excerpt=body[:500], description=body, skills="")


def hosted_board(url, *, report_errors=False):
    """Use the public listing feed when an ATS renders its board in JavaScript."""
    host, path = urlsplit(url).hostname, urlsplit(url).path.strip("/")
    slug = path.split("/")[0]
    if not re.fullmatch(r"[\w.-]{1,100}", slug):
        return []
    if host == "jobs.ashbyhq.com":
        feed = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
    elif host in ("jobs.lever.co", "jobs.eu.lever.co"):
        api = "api.eu.lever.co" if host == "jobs.eu.lever.co" else "api.lever.co"
        feed = f"https://{api}/v0/postings/{slug}?mode=json"
    elif host in ("boards.greenhouse.io", "job-boards.greenhouse.io"):
        feed = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
    elif host == "apply.workable.com":
        feed = f"https://apply.workable.com/api/v1/widget/accounts/{slug}"
    elif host == "jobs.smartrecruiters.com":
        feed = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=50"
    else:
        return []
    try:
        response = requests.get(feed, timeout=8, allow_redirects=False)
        response.raise_for_status()
        payload = response.json()
    except (ValueError, requests.RequestException):
        if report_errors:
            raise
        return []
    rows = payload.get("jobs", payload.get("content", [])) if isinstance(payload, dict) else payload
    if report_errors and not isinstance(rows, list):
        raise ValueError("Expected a public jobs list")
    items = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or row.get("isListed") is False:
            continue
        link = row.get("jobUrl") or row.get("hostedUrl") or row.get("absolute_url") or row.get("url")
        if not link and host == "apply.workable.com" and row.get("shortcode"):
            link = f"https://apply.workable.com/{slug}/j/{row['shortcode']}/"
        elif not link and host == "jobs.smartrecruiters.com" and row.get("id"):
            link = f"https://jobs.smartrecruiters.com/{slug}/{row['id']}"
        posting = posting_url(url, link) if link else ""
        role = names(row.get("title") or row.get("text") or row.get("name"))
        if role and posting:
            loc_val = row.get("location") or (row.get("categories") or {}).get("location")
            if isinstance(loc_val, dict):
                loc_val = loc_val.get("name") or ", ".join(filter(None, [loc_val.get("city"), loc_val.get("country")]))
            elif not loc_val and (row.get("city") or row.get("country")):
                loc_val = ", ".join(filter(None, [row.get("city"), row.get("country")]))
            location = names(loc_val)
            if row.get("isRemote") or row.get("telecommuting") or row.get("workplaceType") == "remote":
                location = "Remote " + location
            body = row.get("descriptionPlain") or row.get("descriptionHtml") or row.get("content") or ""
            description = _clean_html(body, limit=10000)
            company_name = row.get("company_name") or (row.get("company") or {}).get("name") if isinstance(row.get("company"), dict) else (row.get("company_name") or slug)
            contact_email = extract_hiring_email(description)
            items.append(dict(posting=posting, role=role, company=company_name or slug,
                              location=location.strip(), excerpt=description[:500], description=description,
                              skills="", deadline="", source=url,
                              posted_on=str(row.get("first_published") or row.get("publishedAt") or "")[:10],
                              **({"contact_email": contact_email} if contact_email else {})))
    return items


PUBLIC_BOARDS = ("rubrik", "stripe", "okta", "mongodb", "twilio", "gitlab")
ENTRY_LEVEL = re.compile(r"\b(?:intern(?:ship)?|graduate|new grad|junior|entry.level|apprentice|associate|engineer i|analyst i)\b", re.I)


def starter_match(item):
    title = item["role"]
    return bool(INDIAN_LOCATION.search(item["location"]) and ENTRY_LEVEL.search(title)
                and not re.search(r"\b(?:senior|sr|staff|principal|director|head|lead)\b", title, re.I))


def crawl_public_boards(prefs, profile):
    """Fetch official listings concurrently. Only matching public job data enters the catalog."""
    def fetch(slug):
        url = f"https://job-boards.greenhouse.io/{slug}"
        try:
            items = hosted_board(url, report_errors=True)
        except (requests.RequestException, ValueError, TypeError, AttributeError):
            return [], url
        for item in items:
            item["public_board"] = slug
            item["catalog_checked_on"] = date.today().isoformat()
        return [item for _, item, _ in rank_matches(items, prefs, profile)[:50]], None

    jobs, unavailable = [], []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for items, failed in pool.map(fetch, PUBLIC_BOARDS):
            jobs.extend(items)
            if failed:
                unavailable.append(failed)
    return jobs, len(PUBLIC_BOARDS) - len(unavailable), unavailable


def crawl_career_sites(prefs):
    role, skills = prefs.get("role", ""), prefs.get("skills", "")
    seeds = prefs.get("career_sites", [])
    queue = deque((url, 0, "") for url in seeds)
    visited, jobs, failed = set(), {}, []
    pages = 0
    # Only discovery preferences are sent to search providers.
    query = " ".join(filter(None, [role or skills, prefs.get("location"), "careers job openings"]))
    results = search_and_crawl_web(query, max_results=3, career=True) if role or skills else []
    fetched = {p["url"]: p for p in results}
    queue.extend((url, 0, "") for url in fetched)
    while queue and len(visited) < 24:
        raw, depth, label = queue.popleft()
        url = posting_url(raw, raw)
        if not url or url in visited:
            continue
        visited.add(url)
        board_jobs = hosted_board(url)
        if board_jobs:
            pages += 1
            jobs.update((item["posting"], item) for item in board_jobs)
            continue
        page = fetched.get(raw) or crawl_url(url, max_chars=8000, career=True)
        if not page:
            failed.append(urlsplit(url).hostname)
            continue
        pages += 1
        items = list(page_jobs(page, label))
        jobs.update((item["posting"], item) for item in items if item["posting"])
        if depth >= 3 or items:
            continue
        candidates = {}
        for href, label in page.get("anchors", []):
            if href.startswith(("#", "mailto:", "tel:")):
                continue
            child = posting_url(page["url"], href)
            if not child or child in visited or re.search(r"/(?:category|type|location|accounts|feed)/", urlsplit(child).path):
                continue
            relevant = role_matches(role, label, skills=skills)
            if relevant or re.search(r"career|jobs?|vacanc|opening|position|opportunit|requisition|next page", child + " " + label, re.I):
                priority = int(relevant) * 2 + int(bool(re.search(r"\d{3,}", child)))
                if child not in candidates or priority > candidates[child][0]:
                    candidates[child] = (priority, label)
        queue.extend((child, depth + 1, candidates[child][1]) for child in
                     sorted(candidates, key=lambda u: candidates[u][0], reverse=True)[:10])
    return list(jobs.values()), pages, sorted(set(failed))


def rank_matches(items, prefs, profile, eligibility=None):
    role, skills = prefs.get("role", ""), prefs.get("skills", "")
    location = prefs.get("location", "") or profile.get("Location", "")
    resume_words = set(_tokenize(profile.get("Resume", "")))
    resume = profile.get("Resume", "").casefold()
    skill_words = set(_tokenize(skills))
    ranked = []
    for item in items:
        if item.get("public_board") and item.get("catalog_checked_on", "") < (date.today() - timedelta(days=2)).isoformat():
            continue
        evidence = (item.get("description") or item["excerpt"]) + " " + item["skills"]
        title = item["role"].strip().casefold()
        resume_title = bool(title and title in resume)
        profile_match = role_matches(role, item["role"], evidence, skills) if role or skills else resume_title
        starter = not (role or skills or resume) and item.get("public_board") and starter_match(item)
        if not (profile_match or starter) or not location_matches(location, item["location"]):
            continue
        terms = set(_tokenize(item["role"] + " " + evidence))
        hits = sorted(skill_words & terms)
        reasons = ([item["role"]] if role or resume_title else []) + ([item["location"]] if location else []) + hits
        if starter:
            reasons = ["Early-career title", "India location"]
        score = len(hits) * 5 + min(8, len(resume_words & terms))
        if role and any(r.strip().casefold() == item["role"].casefold() for r in role.split(",")):
            score += 10
        ranked.append((score, item, reasons))
    return sorted(ranked, key=lambda row: ((eligibility(row[1]) if eligibility else 0), -row[0], row[1]["role"], row[1]["posting"]))
