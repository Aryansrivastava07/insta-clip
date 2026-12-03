"""Find company HRs & senior employees across Gemini Search Grounding, GitHub, company pages, and LinkedIn search."""
from concurrent.futures import ThreadPoolExecutor
from html import unescape
from html.parser import HTMLParser
import json
import logging
import os
import re
from urllib.parse import parse_qs, quote_plus, unquote, urlsplit

import requests

LOG = logging.getLogger(__name__)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)
LINKEDIN_PROFILE_RE = re.compile(r"https?://(?:[a-z]{2,3}\.)?linkedin\.com/in/([A-Za-z0-9_.-]+)", re.I)
HR_KEYWORDS_RE = re.compile(r"\b(?:hr|human resources|recruit(?:er|ing|ment)|talent|people|staffing|sourcer)\b", re.I)
COMPANY_NOISE_RE = re.compile(r"\b(?:inc|llc|ltd|corp|co|pvt|private|limited|technologies|tech)\b", re.I)


class _DDGResultParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.results: list[dict] = []
        self._in_link = False
        self._in_snippet = False
        self._curr_href = ""
        self._curr_title: list[str] = []
        self._curr_snippet: list[str] = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        classes = attr_map.get("class", "").split()
        if tag == "a" and "result__a" in classes:
            self._in_link = True
            self._curr_href = attr_map.get("href", "")
            self._curr_title = []
        elif "result__snippet" in classes:
            self._in_snippet = True
            self._curr_snippet = []

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "a" and self._in_link:
            self._in_link = False
            title = " ".join(" ".join(self._curr_title).split())
            if self._curr_href and title:
                self.results.append({"href": self._curr_href, "title": title, "snippet": ""})
        elif self._in_snippet and tag in ("a", "div", "span", "td"):
            self._in_snippet = False
            if self.results and not self.results[-1]["snippet"]:
                self.results[-1]["snippet"] = " ".join(" ".join(self._curr_snippet).split())

    def handle_data(self, data):
        if self._in_link:
            self._curr_title.append(data)
        elif self._in_snippet:
            self._curr_snippet.append(data)


def _decode_ddg_href(raw: str) -> str:
    href = unescape(raw or "").strip()
    if "uddg=" in href:
        qs = parse_qs(urlsplit(href).query).get("uddg", [])
        if qs:
            href = unquote(qs[0])
    if href.startswith("//"):
        href = "https:" + href
    return href


def _parse_linkedin_title(raw_title: str, company: str) -> tuple[str, str]:
    cleaned = re.sub(r"\s*\|\s*LinkedIn\s*$", "", raw_title or "", flags=re.I).strip()
    parts = [p.strip() for p in re.split(r"\s+-\s+|\s+–\s+|\s+\|\s+", cleaned) if p.strip()]
    name = parts[0] if parts else "Team Member"
    if len(parts) >= 2:
        role_parts = [p for p in parts[1:] if company.casefold() not in p.casefold() or len(p) > len(company) + 6]
        title = " · ".join(role_parts[:2]) if role_parts else parts[1]
    else:
        title = ""
    return name[:80], title[:120]


def _linkedin_person_search_url(name: str, company: str) -> str:
    return f"https://www.linkedin.com/search/results/people/?keywords={quote_plus(f'{name} {company}'.strip())}"


def _resolve_grounding_uri(uri: str) -> str:
    if not uri:
        return ""
    if LINKEDIN_PROFILE_RE.match(uri):
        return uri
    if "vertexaisearch.cloud.google.com" in uri:
        try:
            r = requests.head(uri, allow_redirects=False, timeout=4)
            loc = r.headers.get("Location") or ""
            if LINKEDIN_PROFILE_RE.match(loc):
                return loc
        except requests.RequestException:
            pass
    return ""


def _search_linkedin_via_gemini_grounding(company: str, role: str, gemini_api_key: str | None) -> list[dict]:
    """Use Gemini live Google Search Grounding to retrieve real LinkedIn HR & senior profiles."""
    api_key = (gemini_api_key or os.environ.get("GEMINI_API_KEY") or "").strip()
    if not api_key:
        return []
    try:
        from google import genai
        from google.genai import types
        client = genai.Client(api_key=api_key)
        prompt = (
            f'Search Google (site:linkedin.com/in/) for real people currently working at "{company}": '
            f'up to 3 Recruiters/HR/Talent Acquisition specialists and up to 4 Senior Engineers, Tech Leads, '
            f'or Engineering Managers (related to {role or "engineering"}). '
            f'Return ONLY a JSON array of objects with keys: "name", "title", "category" ("HR / Recruiter" or "Senior / Team"), "linkedin_url". '
            f'Only include real people found in search results.'
        )
        res = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
            config=types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())]),
        )
    except Exception as exc:
        LOG.info("Gemini Grounding people search unavailable: %s", exc)
        return []

    contacts: list[dict] = []
    seen_keys: set[str] = set()

    # 1. Inspect verified Google Search grounding chunks first
    try:
        cand = res.candidates[0] if getattr(res, "candidates", None) else None
        gm = getattr(cand, "grounding_metadata", None)
        chunks = getattr(gm, "grounding_chunks", []) if gm else []
        for ch in chunks or []:
            web = getattr(ch, "web", None)
            if not web:
                continue
            title_raw = (getattr(web, "title", "") or "").strip()
            uri = (getattr(web, "uri", "") or "").strip()
            resolved = _resolve_grounding_uri(uri)
            if "linkedin" not in title_raw.lower() and not resolved:
                continue
            name, role_title = _parse_linkedin_title(title_raw, company)
            if not name or name.lower() in ("linkedin", "team member", company.lower()):
                continue
            category = "HR / Recruiter" if HR_KEYWORDS_RE.search(f"{role_title} {title_raw}") else "Senior / Team"
            match = LINKEDIN_PROFILE_RE.match(resolved)
            li_url = f"https://www.linkedin.com/in/{match.group(1)}/" if match else _linkedin_person_search_url(name, company)
            key = name.casefold()
            if key not in seen_keys:
                seen_keys.add(key)
                contacts.append({
                    "name": name,
                    "title": role_title or category,
                    "category": category,
                    "linkedin_url": li_url,
                    "snippet": f"Found via Google Search at {company}",
                })
    except Exception:
        pass

    # 2. Parse grounded JSON response for structured names/titles/URLs
    try:
        raw = (res.text or "").strip()
        if raw.startswith("```"):
            raw = re.sub(r"^```(?:json)?\s*", "", raw)
            raw = re.sub(r"\s*```$", "", raw)
        items = json.loads(raw)
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                name = (item.get("name") or "").strip()[:80]
                if not name:
                    continue
                key = name.casefold()
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                role_title = (item.get("title") or "").strip()[:120]
                raw_url = (item.get("linkedin_url") or "").strip()
                match = LINKEDIN_PROFILE_RE.match(raw_url)
                li_url = f"https://www.linkedin.com/in/{match.group(1)}/" if match else _linkedin_person_search_url(name, company)
                cat_raw = (item.get("category") or "").strip()
                category = "HR / Recruiter" if ("hr" in cat_raw.lower() or HR_KEYWORDS_RE.search(role_title)) else "Senior / Team"
                contacts.append({
                    "name": name,
                    "title": role_title or category,
                    "category": category,
                    "linkedin_url": li_url,
                    "snippet": f"Google Search result for {company}",
                })
    except Exception:
        pass

    return contacts[:8]


def _search_linkedin_people(query: str, default_category: str, company: str, limit: int = 5) -> list[dict]:
    try:
        res = requests.get(
            "https://html.duckduckgo.com/html/",
            params={"q": query},
            headers={"User-Agent": USER_AGENT},
            timeout=7,
        )
        if not res.ok or res.status_code == 202 or not isinstance(res.text, str):
            return []
    except requests.RequestException:
        return []

    parser = _DDGResultParser()
    parser.feed(res.text)
    contacts: list[dict] = []
    seen_slugs: set[str] = set()

    for row in parser.results:
        url = _decode_ddg_href(row["href"])
        match = LINKEDIN_PROFILE_RE.match(url)
        if not match:
            continue
        slug = match.group(1).lower()
        if slug in seen_slugs:
            continue
        seen_slugs.add(slug)

        name, title = _parse_linkedin_title(row["title"], company)
        combined = f"{title} {row['snippet']}"
        category = "HR / Recruiter" if HR_KEYWORDS_RE.search(combined) else default_category
        contacts.append({
            "name": name,
            "title": title or category,
            "category": category,
            "linkedin_url": f"https://www.linkedin.com/in/{match.group(1)}/",
            "snippet": (row["snippet"] or "")[:200],
        })
        if len(contacts) >= limit:
            break
    return contacts


def _search_github_company_people(company: str, role: str = "", limit: int = 5) -> list[dict]:
    """Query GitHub public profiles for real engineers/leads who work at the target company."""
    clean_comp = COMPANY_NOISE_RE.sub("", company or "").strip()
    if len(clean_comp) < 2:
        return []
    comp_cf = clean_comp.casefold()
    headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"}
    candidates: list[dict] = []

    try:
        res = requests.get(
            "https://api.github.com/search/users",
            params={"q": f'"{clean_comp}" in:company,bio type:user', "per_page": 8},
            headers=headers,
            timeout=7,
        )
        if res.ok:
            payload = res.json()
            items = payload.get("items") if isinstance(payload, dict) else None
            if not isinstance(items, list):
                return []
            def fetch_profile(item):
                if not isinstance(item, dict) or not item.get("url"):
                    return None
                try:
                    u = requests.get(item["url"], headers=headers, timeout=5)
                    data = u.json() if u.ok else None
                    return data if isinstance(data, dict) else None
                except Exception:
                    return None
            with ThreadPoolExecutor(max_workers=4) as pool:
                profiles = [p for p in pool.map(fetch_profile, items[:6]) if isinstance(p, dict)]

            for prof in profiles:
                if prof.get("type") and prof.get("type") != "User":
                    continue
                name = (prof.get("name") or "").strip()
                if not name:
                    continue
                prof_company = (prof.get("company") or "").strip()
                bio = (prof.get("bio") or "").strip()
                if comp_cf not in f"{prof_company} {bio}".casefold():
                    continue
                blog = (prof.get("blog") or "").strip()
                li_match = LINKEDIN_PROFILE_RE.search(f"{blog} {bio}")
                li_url = f"https://www.linkedin.com/in/{li_match.group(1)}/" if li_match else _linkedin_person_search_url(name, clean_comp)
                title = (bio.splitlines()[0][:100] if bio else f"Engineer @ {prof_company or clean_comp}")
                category = "HR / Recruiter" if HR_KEYWORDS_RE.search(title) else "Senior / Team"
                candidates.append({
                    "name": name[:80],
                    "title": title,
                    "category": category,
                    "linkedin_url": li_url,
                    "snippet": f"GitHub: @{prof.get('login', '')}" + (f" · {prof.get('email')}" if prof.get("email") else ""),
                })
                if len(candidates) >= limit:
                    break
    except Exception:
        pass
    return candidates


def build_linkedin_search_links(company: str, role: str = "") -> dict[str, str]:
    clean_company = re.sub(r"[^\w .&+-]", "", (company or "").strip())
    role_hint = re.sub(r"[^\w +/#-]", "", (role or "").strip()).split(",")[0].strip()[:40]
    hr_q = quote_plus(f"{clean_company} recruiter OR talent acquisition OR HR".strip())
    senior_q = quote_plus(f"{clean_company} senior {role_hint or 'engineer'} OR manager".strip())
    return {
        "hr_search_url": f"https://www.linkedin.com/search/results/people/?keywords={hr_q}",
        "seniors_search_url": f"https://www.linkedin.com/search/results/people/?keywords={senior_q}",
    }


def _candidate_summary(profile: dict, parsed_resume: dict | None = None) -> dict:
    parsed = parsed_resume or {}
    first = (profile.get("First Name") or "").strip()
    last = (profile.get("Last Name") or "").strip()
    full_name = f"{first} {last}".strip() or (parsed.get("name") or "").strip() or "Candidate"
    skills = parsed.get("skills") or []
    if isinstance(skills, list):
        skills_text = ", ".join(skills[:5])
    else:
        skills_text = str(skills)
    resume_text = (profile.get("Resume") or "").strip()
    linkedin = (profile.get("LinkedIn Profile") or parsed.get("linkedin") or "").strip()
    website = (profile.get("Website") or parsed.get("portfolio") or "").strip()
    highlight = (parsed.get("summary") or "").strip()
    if not highlight and resume_text:
        lines = [ln.strip() for ln in resume_text.splitlines() if len(ln.strip()) > 25]
        highlight = lines[0][:180] if lines else ""
    return {
        "name": full_name,
        "first_name": first or full_name.split()[0],
        "skills": skills_text,
        "highlight": highlight,
        "linkedin": linkedin,
        "website": website,
        "resume_excerpt": resume_text[:1200],
    }


def draft_referral_messages(
    job: dict,
    profile: dict,
    posting: str = "",
    contact: dict | None = None,
    parsed_resume: dict | None = None,
    gemini_api_key: str | None = None,
) -> dict[str, str]:
    """Draft a copy-ready referral DM and a <300-char LinkedIn connection note."""
    company = (job.get("company") or "your team").strip()
    role = (job.get("role") or "the open role").strip()
    cand = _candidate_summary(profile or {}, parsed_resume)

    recipient_first = ""
    recipient_role = ""
    is_hr = False
    if contact:
        recipient_first = (contact.get("name") or "").split()[0]
        recipient_role = contact.get("title") or ""
        is_hr = "hr" in (contact.get("category") or "").lower() or bool(HR_KEYWORDS_RE.search(recipient_role))

    greeting = f"Hi {recipient_first}," if recipient_first and recipient_first.lower() not in ("team", "linkedin") else "Hi there,"
    api_key = (gemini_api_key or os.environ.get("GEMINI_API_KEY") or "").strip()

    if api_key and (cand["resume_excerpt"] or cand["skills"]):
        try:
            from google import genai
            client = genai.Client(api_key=api_key)
            prompt = f"""Write two concise, natural, high-response LinkedIn outreach messages asking for a referral or quick chat.
Target Job: {role} at {company}
Posting URL: {posting or 'Not provided'}
Recipient: {contact.get('name', 'Team member') if contact else 'HR / Senior Engineer'} ({recipient_role or ('Recruiter' if is_hr else 'Senior Engineer/Manager')})
Candidate Name: {cand['name']}
Candidate Top Skills: {cand['skills'] or 'See resume'}
Candidate Highlight: {cand['highlight'] or cand['resume_excerpt'][:400]}
Candidate Portfolio/LinkedIn: {cand['linkedin'] or cand['website']}

Return strict JSON:
{{
  "dm_message": "Clean 70-110 word message. Friendly, direct, mentions relevant experience, includes posting link if provided, asks if they'd be open to referring or pointing to the right person. No fluff.",
  "connection_note": "Strictly under 285 characters for a LinkedIn connection invite."
}}"""
            response = client.models.generate_content(model="gemini-2.5-flash", contents=[prompt])
            raw = (response.text or "").strip()
            if raw.startswith("```"):
                raw = re.sub(r"^```(?:json)?\s*", "", raw)
                raw = re.sub(r"\s*```$", "", raw)
            parsed_json = json.loads(raw)
            dm = (parsed_json.get("dm_message") or "").strip()
            note = (parsed_json.get("connection_note") or "").strip()
            if dm and note:
                return {"dm_message": dm, "connection_note": note[:295]}
        except Exception:
            pass

    skill_line = f" with hands-on experience in {cand['skills']}" if cand["skills"] else ""
    link_line = f"\nRole link: {posting}" if posting else ""
    portfolio_line = f"\nProfile: {cand['linkedin'] or cand['website']}" if (cand["linkedin"] or cand["website"]) else ""
    if is_hr:
        ask = f"I recently came across the {role} opening at {company} and believe my background{skill_line} aligns well. Could you share if the role is still actively interviewing, or point me toward the right hiring contact?"
    else:
        ask = f"I saw the {role} opening at {company} and my background{skill_line} is a strong match. If you're open to it, I'd really appreciate a quick referral or any advice on the team."

    dm_message = (
        f"{greeting}\n\n"
        f"Hope you're doing well! {ask}"
        f"{link_line}{portfolio_line}\n\n"
        f"Happy to send over my resume. Thanks for your time!\n"
        f"— {cand['name']}"
    )

    short_skill = f" ({cand['skills'].split(',')[0].strip()})" if cand["skills"] else ""
    connection_note = (
        f"{greeting} I'm applying for {role} at {company}{short_skill} and would love to connect—would greatly appreciate any insight or a referral if my profile fits. Thanks! - {cand['first_name']}"
    )[:295]

    return {"dm_message": dm_message, "connection_note": connection_note}


def find_company_referrals(
    job: dict,
    profile: dict,
    posting: str = "",
    parsed_resume: dict | None = None,
    gemini_api_key: str | None = None,
) -> dict:
    """Find HRs & seniors at the target company and generate ready-to-copy referral messages."""
    company = (job.get("company") or "").strip()
    role = (job.get("role") or "").strip()
    if not company or company.casefold() in ("unknown", "unspecified", "company unspecified"):
        drafts = draft_referral_messages(job, profile, posting, None, parsed_resume, gemini_api_key)
        return {
            "company": company,
            "contacts": [],
            **build_linkedin_search_links(role or "tech", role),
            **drafts,
        }

    role_hint = re.sub(r"[^\w ]", " ", role).split()
    role_kw = next((w for w in role_hint if len(w) > 2 and w.lower() not in {"senior", "junior", "intern", "lead"}), "")

    hr_query = f'site:linkedin.com/in/ "{company}" (HR OR Recruiter OR "Talent Acquisition" OR "People")'
    senior_query = f'site:linkedin.com/in/ "{company}" ("Engineering Manager" OR "Senior" OR "Tech Lead" OR "Staff" OR "Principal" {role_kw})'.strip()

    # Run DDG HTML, Gemini Google Search Grounding, and GitHub Company Lookup in parallel
    with ThreadPoolExecutor(max_workers=4) as pool:
        f_hr = pool.submit(_search_linkedin_people, hr_query, "HR / Recruiter", company, 4)
        f_sr = pool.submit(_search_linkedin_people, senior_query, "Senior / Team", company, 5)
        f_gem = pool.submit(_search_linkedin_via_gemini_grounding, company, role, gemini_api_key)
        f_gh = pool.submit(_search_github_company_people, company, role, 5)
        hr_contacts = f_hr.result()
        sr_contacts = f_sr.result()
        gem_contacts = f_gem.result()
        gh_contacts = f_gh.result()

    merged: list[dict] = []
    seen_keys: set[str] = set()
    for person in hr_contacts + sr_contacts + gem_contacts + gh_contacts:
        url_key = person["linkedin_url"].lower()
        name_key = person["name"].casefold()
        if url_key in seen_keys or name_key in seen_keys:
            continue
        seen_keys.add(url_key)
        seen_keys.add(name_key)
        merged.append(person)

    top_contact = merged[0] if merged else None
    drafts = draft_referral_messages(job, profile, posting, top_contact, parsed_resume, gemini_api_key)
    return {
        "company": company,
        "contacts": merged[:8],
        **build_linkedin_search_links(company, role),
        **drafts,
    }
