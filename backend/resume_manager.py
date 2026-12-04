"""Resume file parsing, durable storage, and automated job application emailing."""
import hashlib
import base64
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
import io
import json
import logging
import os
import re
import smtplib
import socket
import ssl
import zipfile
from defusedxml import ElementTree as SafeET

from job_review import ready, review_version
from application_store import modify, read
from job_crawler import location_matches, role_matches

LOG = logging.getLogger(__name__)
IST = timezone(timedelta(hours=5, minutes=30))
MAX_RESUME_BYTES = 4 * 1024 * 1024  # 4 MiB raw file limit

KNOWN_SKILLS = (
    "Python", "JavaScript", "TypeScript", "React", "Next.js", "Vue", "Angular", "Node.js",
    "FastAPI", "Django", "Flask", "Express", "Java", "Spring Boot", "Go", "Golang", "Rust",
    "C++", "C#", ".NET", "SQL", "PostgreSQL", "MySQL", "MongoDB", "Redis", "Prisma",
    "GraphQL", "REST API", "Docker", "Kubernetes", "AWS", "GCP", "Azure", "Terraform",
    "Linux", "Git", "CI/CD", "GitHub Actions", "PyTorch", "TensorFlow", "Scikit-learn",
    "Machine Learning", "Deep Learning", "NLP", "LLM", "LangChain", "RAG", "OpenAI", "Gemini",
    "Data Science", "Pandas", "NumPy", "Spark", "Airflow", "dbt", "Snowflake", "Kafka",
    "Figma", "UI/UX", "Tailwind CSS", "HTML", "CSS", "Playwright", "Selenium",
)

ROLE_KEYWORDS = (
    "Software Engineer", "Backend Engineer", "Frontend Engineer", "Full Stack Engineer",
    "Full-Stack Developer", "Python Developer", "AI Engineer", "Machine Learning Engineer",
    "Data Scientist", "Data Engineer", "Data Analyst", "DevOps Engineer", "SRE",
    "Product Manager", "Product Designer", "UI/UX Designer", "Mobile Developer",
)

EMAIL_FIND_RE = re.compile(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b")
PHONE_FIND_RE = re.compile(r"(?:\+?\d{1,3}[\s.-]?)?(?:\(?\d{3,5}\)?[\s.-]?)\d{3,5}[\s.-]?\d{3,5}")
LINKEDIN_RE = re.compile(r"(?:https?://)?(?:www\.)?linkedin\.com/in/[A-Za-z0-9_.-]+/?", re.I)
GITHUB_RE = re.compile(r"(?:https?://)?(?:www\.)?github\.com/[A-Za-z0-9_.-]+/?", re.I)
URL_RE = re.compile(r"https?://[^\s<>\"'\)\]]+", re.I)


def extract_text_from_file(filename: str, raw_bytes: bytes) -> str:
    """Extract readable plain text from PDF, DOCX, TXT, or MD resume bytes."""
    ext = os.path.splitext((filename or "").lower())[1]
    if ext == ".pdf" or raw_bytes[:4] == b"%PDF":
        try:
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(raw_bytes))
            pages = [page.extract_text() or "" for page in reader.pages]
            return "\n".join(p.strip() for p in pages if p.strip()).strip()
        except Exception as exc:
            LOG.warning("PDF extraction warning: %s", exc)
            return ""
    if ext == ".docx" or raw_bytes[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
                if "word/document.xml" in zf.namelist():
                    xml_bytes = zf.read("word/document.xml")
                    root = SafeET.fromstring(xml_bytes)
                    paragraphs = []
                    for p in root.iter():
                        if p.tag.endswith("}p"):
                            texts = [t.text for t in p.iter() if t.tag.endswith("}t") and t.text]
                            if texts:
                                paragraphs.append("".join(texts))
                    return "\n".join(paragraphs).strip()
        except Exception as exc:
            LOG.warning("DOCX extraction warning: %s", exc)
            return ""
    for encoding in ("utf-8", "utf-16", "latin-1"):
        try:
            return raw_bytes.decode(encoding).strip()
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace").strip()


def _heuristic_parse_resume(text: str) -> dict:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    email_m = EMAIL_FIND_RE.search(text or "")
    email = email_m.group(0) if email_m else ""

    phone = ""
    for line in lines[:10]:
        pm = PHONE_FIND_RE.search(line)
        if pm and sum(ch.isdigit() for ch in pm.group(0)) >= 8:
            phone = pm.group(0).strip()
            break

    li_m = LINKEDIN_RE.search(text or "")
    linkedin = li_m.group(0) if li_m else ""
    if linkedin and not linkedin.startswith("http"):
        linkedin = "https://" + linkedin

    gh_m = GITHUB_RE.search(text or "")
    github = gh_m.group(0) if gh_m else ""
    if github and not github.startswith("http"):
        github = "https://" + github

    website = github
    for u in URL_RE.findall(text or ""):
        low = u.lower()
        if "linkedin.com" not in low:
            website = u.rstrip(".,;)")
            break

    # Name heuristic: first clean short line without email/url/numbers/headings
    first_name, last_name = "", ""
    skip_words = {"resume", "curriculum", "vitae", "cv", "profile", "summary", "contact"}
    for line in lines[:6]:
        clean = re.sub(r"[|•·].*", "", line).strip()
        if "@" in clean or "http" in clean or any(ch.isdigit() for ch in clean):
            continue
        words = [w for w in re.findall(r"[A-Za-z][A-Za-z'.-]+", clean)]
        if 1 < len(words) <= 4 and not any(w.lower() in skip_words for w in words):
            first_name = words[0]
            last_name = " ".join(words[1:])
            break

    # Skills detection
    found_skills = []
    text_cf = (text or "").casefold()
    for skill in KNOWN_SKILLS:
        pat = rf"(?<![a-z0-9]){re.escape(skill.casefold())}(?![a-z0-9])"
        if re.search(pat, text_cf):
            found_skills.append(skill)

    # Target role detection
    found_roles = []
    for role in ROLE_KEYWORDS:
        if role.casefold() in text_cf:
            found_roles.append(role)

    # Location heuristic
    location = ""
    loc_m = re.search(
        r"\b(Bengaluru|Bangalore|Hyderabad|Pune|Mumbai|Delhi|Noida|Gurgaon|Chennai|India|Remote|San Francisco|New York|London|Berlin|Toronto|Singapore)\b",
        "\n".join(lines[:12]),
        re.I,
    )
    if loc_m:
        location = loc_m.group(1)

    exp_m = re.search(r"\b(\d+\+?\s*years?(?:\s+of)?\s+experience)\b", text or "", re.I)
    summary_lines = [ln for ln in lines[1:12] if len(ln) > 35 and "@" not in ln][:2]

    labeled = {}
    for field in ("Degree", "Graduation year", "Employment dates", "Full-time years", "Internships", "Projects", "Availability"):
        match = re.search(rf"^{re.escape(field)}\s*:\s*([^\r\n]+)", text or "", re.I | re.M)
        if match:
            labeled[field.lower().replace(" ", "_").replace("-", "_")] = match[1].strip()[:500]
    return {
        **labeled,
        "first_name": first_name,
        "last_name": last_name,
        "name": f"{first_name} {last_name}".strip(),
        "email": email,
        "phone": phone,
        "linkedin": linkedin,
        "github": github,
        "website": website,
        "location": location,
        "skills": found_skills[:20],
        "target_roles": found_roles[:4],
        "experience": exp_m.group(1) if exp_m else "",
        "summary": " ".join(summary_lines)[:320],
        "raw_text": (text or "")[:30000],
    }


def parse_resume(
    filename: str,
    raw_bytes: bytes | None = None,
    raw_text: str = "",
    gemini_api_key: str | None = None,
) -> dict:
    """Extract and structure resume fields from PDF/DOCX/TXT bytes or pasted text."""
    text = (raw_text or "").strip()
    if raw_bytes and not text:
        text = extract_text_from_file(filename, raw_bytes)

    parsed = _heuristic_parse_resume(text)
    api_key = (gemini_api_key or os.environ.get("GEMINI_API_KEY") or "").strip()

    if api_key and (text or (raw_bytes and filename.lower().endswith(".pdf"))):
        try:
            from google import genai
            from google.genai import types
            client = genai.Client(api_key=api_key)
            prompt = """Extract structured candidate data from this resume.
Return ONLY valid JSON with these exact keys:
{
  "first_name": "",
  "last_name": "",
  "email": "",
  "phone": "",
  "linkedin": "",
  "website": "",
  "location": "",
  "target_roles": ["Role 1", "Role 2"],
  "skills": ["Skill1", "Skill2"],
  "experience": "e.g. 2+ years or Fresher",
  "summary": "Crisp 2-sentence professional summary highlighting strongest achievements.",
  "extracted_text": "Clean plain-text transcription if input was a PDF without text"
}"""
            contents = [prompt]
            if text:
                contents.append(text[:16000])
            elif raw_bytes and filename.lower().endswith(".pdf"):
                contents.insert(0, types.Part.from_bytes(data=raw_bytes, mime_type="application/pdf"))

            res = client.models.generate_content(model="gemini-2.5-flash", contents=contents)
            raw = (res.text or "").strip()
            if raw.startswith("```"):
                raw = re.sub(r"^```(?:json)?\s*", "", raw)
                raw = re.sub(r"\s*```$", "", raw)
            ai = json.loads(raw)
            for k in ("first_name", "last_name", "email", "phone", "linkedin", "website", "location", "experience", "summary"):
                val = (ai.get(k) or "").strip() if isinstance(ai.get(k), str) else ""
                if val:
                    parsed[k] = val
            parsed["name"] = f"{parsed['first_name']} {parsed['last_name']}".strip() or parsed["name"]
            if isinstance(ai.get("skills"), list) and ai["skills"]:
                merged_skills = list(dict.fromkeys([str(s).strip() for s in ai["skills"] if str(s).strip()] + parsed["skills"]))
                parsed["skills"] = merged_skills[:24]
            if isinstance(ai.get("target_roles"), list) and ai["target_roles"]:
                parsed["target_roles"] = [str(r).strip() for r in ai["target_roles"] if str(r).strip()][:5]
            if not text and isinstance(ai.get("extracted_text"), str) and ai["extracted_text"].strip():
                parsed["raw_text"] = ai["extracted_text"].strip()[:30000]
        except Exception as exc:
            LOG.info("Gemini resume parse fallback used: %s", exc)

    return parsed


def remember_resume(state):
    text = state.get("profile", {}).get("Resume", "")
    file = state.get("resume_file") or {}
    if not text and not file:
        return
    version = hashlib.sha256(json.dumps([text, file.get("filename"), file.get("content_b64")]).encode()).hexdigest()
    state.setdefault("resume_versions", {}).setdefault(version, dict(
        filename=file.get("filename") or "Pasted resume", text=text, file=file,
        parsed=state.get("parsed_resume") or {}))
    state["resume_version"] = version


def save_resume_to_workspace(uid: int, filename: str, mime_type: str, raw_bytes: bytes | None, parsed: dict) -> dict:
    """Persist parsed resume data + optional original file bytes into JobWorkspace."""
    now_iso = datetime.now(IST).isoformat()
    encoded_file = None
    if raw_bytes is not None:
        encoded_file = {
            "filename": (filename or "resume.pdf")[:160],
            "mime_type": mime_type or "application/pdf",
            "size": len(raw_bytes),
            "content_b64": base64.b64encode(raw_bytes).decode("ascii"),
            "uploaded_at": now_iso,
        }

    def update(state: dict):
        remember_resume(state)
        profile = state.setdefault("profile", {})
        field_map = {
            "First Name": parsed.get("first_name"),
            "Last Name": parsed.get("last_name"),
            "Email": parsed.get("email"),
            "Phone": parsed.get("phone"),
            "LinkedIn Profile": parsed.get("linkedin"),
            "Website": parsed.get("website") or parsed.get("github"),
            "Location": parsed.get("location"),
            "Resume": parsed.get("raw_text"),
        }
        for key, val in field_map.items():
            if val and isinstance(val, str) and val.strip():
                profile[key] = val.strip()[:30000]

        state["parsed_resume"] = {k: v for k, v in parsed.items() if k != "raw_text"}
        state["parsed_resume"]["updated_at"] = now_iso
        if encoded_file is not None:
            state["resume_file"] = encoded_file
        else:
            state.pop("resume_file", None)
        remember_resume(state)

        prefs = state.setdefault("automation", {})
        if not prefs.get("role") and parsed.get("target_roles"):
            prefs["role"] = ", ".join(parsed["target_roles"][:3])
        if not prefs.get("skills") and parsed.get("skills"):
            prefs["skills"] = ", ".join(parsed["skills"][:10])
        if not prefs.get("location") and parsed.get("location"):
            prefs["location"] = parsed["location"]
        return state

    state = modify(uid, update)
    return {
        "parsed_resume": state.get("parsed_resume", {}),
        "resume_file": {k: v for k, v in state.get("resume_file", {}).items() if k != "content_b64"} if state.get("resume_file") else None,
        "profile": state.get("profile", {}),
        "automation": state.get("automation", {}),
    }


def smtp_sender_ready(state: dict) -> bool:
    smtp = state.get("smtp") or {}
    if smtp.get("host") and smtp.get("user") and smtp.get("password"):
        return True
    return bool(os.getenv("SMTP_HOST") and os.getenv("SMTP_FROM"))


def draft_application_email(
    job: dict,
    profile: dict,
    parsed_resume: dict | None = None,
    posting: str = "",
    excerpt: str = "",
    gemini_api_key: str | None = None,
) -> dict[str, str]:
    """Generate a tailored job application email subject & body using resume & job details."""
    company = (job.get("company") or "Hiring Team").strip()
    role = (job.get("role") or "Open Role").strip()
    first = (profile.get("First Name") or "").strip()
    last = (profile.get("Last Name") or "").strip()
    full_name = f"{first} {last}".strip() or (parsed_resume or {}).get("name") or "Applicant"
    skills = ", ".join((parsed_resume or {}).get("skills", [])[:6])
    summary = (parsed_resume or {}).get("summary") or ""
    linkedin = (profile.get("LinkedIn Profile") or (parsed_resume or {}).get("linkedin") or "").strip()
    website = (profile.get("Website") or (parsed_resume or {}).get("website") or "").strip()
    phone = (profile.get("Phone") or "").strip()
    resume_text = (profile.get("Resume") or "").strip()
    cover_note = (profile.get("Cover Letter") or "").strip()

    subject = f"Application for {role} — {full_name}"
    if cover_note:
        intro = cover_note[:900]
    else:
        skill_clause = f", with listed skills in {skills}" if skills else ""
        highlight_clause = f"\n\n{summary}" if summary else ""
        intro = (
            f"Hi {company} Hiring Team,\n\n"
            f"I'm writing to express my interest in the {role} role at {company}{skill_clause}. "
            f"I've attached my resume for your review.{highlight_clause}"
        )

    contact_lines = [line for line in (
        f"LinkedIn: {linkedin}" if linkedin else "",
        f"Portfolio / GitHub: {website}" if website else "",
        f"Phone: {phone}" if phone else "",
    ) if line]
    signoff = f"\n\nBest regards,\n{full_name}" + ("\n" + "\n".join(contact_lines) if contact_lines else "")
    body = intro + signoff if "regards" not in intro.lower() else intro
    return {"subject": subject[:180], "body": body}


class _IPv4SMTP(smtplib.SMTP):
    """Connect preferring IPv4 to avoid Errno 101 on hosts without IPv6 routing."""
    def _get_socket(self, host, port, timeout):
        last_err = None
        for family in (socket.AF_INET, socket.AF_UNSPEC):
            try:
                infos = socket.getaddrinfo(host, port, family, socket.SOCK_STREAM)
            except socket.gaierror as exc:
                last_err = exc
                continue
            for af, socktype, proto, _canon, sa in infos:
                sock = None
                try:
                    sock = socket.socket(af, socktype, proto)
                    if timeout is not None:
                        sock.settimeout(timeout)
                    sock.connect(sa)
                    return sock
                except OSError as exc:
                    last_err = exc
                    if sock is not None:
                        sock.close()
        raise last_err or OSError(f"Could not connect to {host}:{port}")


class _IPv4SMTP_SSL(smtplib.SMTP_SSL):
    """SSL SMTP preferring IPv4 while preserving original hostname for TLS SNI."""
    def _get_socket(self, host, port, timeout):
        last_err = None
        for family in (socket.AF_INET, socket.AF_UNSPEC):
            try:
                infos = socket.getaddrinfo(host, port, family, socket.SOCK_STREAM)
            except socket.gaierror as exc:
                last_err = exc
                continue
            for af, socktype, proto, _canon, sa in infos:
                sock = None
                try:
                    sock = socket.socket(af, socktype, proto)
                    if timeout is not None:
                        sock.settimeout(timeout)
                    sock.connect(sa)
                    return self.context.wrap_socket(sock, server_hostname=self._host)
                except OSError as exc:
                    last_err = exc
                    if sock is not None:
                        sock.close()
        raise last_err or OSError(f"Could not connect to {host}:{port}")


def send_application_email(
    to_email: str,
    subject: str,
    body: str,
    profile: dict,
    resume_file: dict | None = None,
    smtp_config: dict | None = None,
) -> None:
    """Send a job application email with the stored resume attached."""
    smtp_cfg = smtp_config or {}
    host = (smtp_cfg.get("host") or os.getenv("SMTP_HOST") or "").strip()
    port = int(smtp_cfg.get("port") or os.getenv("SMTP_PORT") or 587)
    user = (smtp_cfg.get("user") or os.getenv("SMTP_USER") or "").strip()
    password = smtp_cfg.get("password") or os.getenv("SMTP_PASSWORD") or ""
    from_addr = (smtp_cfg.get("from_email") or user or os.getenv("SMTP_FROM") or "").strip()

    if not host or not from_addr:
        raise ValueError("Configure your sender SMTP settings (e.g. Gmail App Password) or server SMTP first.")
    if user and not password:
        raise ValueError("Missing SMTP password for sender account.")

    msg = EmailMessage()
    msg["From"] = from_addr
    msg["To"] = to_email.strip()
    reply_to = (profile.get("Email") or "").strip()
    if reply_to:
        msg["Reply-To"] = reply_to
    msg["Subject"] = subject.strip()
    msg.set_content(body.strip())

    # Attach stored resume file or Resume.txt fallback
    if resume_file and resume_file.get("content_b64"):
        raw = base64.b64decode(resume_file["content_b64"])
        mime = resume_file.get("mime_type") or "application/octet-stream"
        maintype, _, subtype = mime.partition("/")
        msg.add_attachment(
            raw,
            maintype=maintype or "application",
            subtype=subtype or "octet-stream",
            filename=resume_file.get("filename") or "resume.pdf",
        )
    elif (profile.get("Resume") or "").strip():
        first = (profile.get("First Name") or "Candidate").strip()
        msg.add_attachment(
            profile["Resume"].strip().encode("utf-8"),
            maintype="text",
            subtype="plain",
            filename=f"{first}_Resume.txt",
        )

    context = ssl.create_default_context()
    ports_to_try = [port] + ([465] if port == 587 else [587] if port == 465 else [])
    last_net_err = None
    for idx, try_port in enumerate(ports_to_try):
        conn_cls = _IPv4SMTP_SSL if try_port == 465 else _IPv4SMTP
        tls_kwargs = {"context": context} if try_port == 465 else {}
        try:
            with conn_cls(host, try_port, timeout=15, **tls_kwargs) as smtp:
                if try_port != 465:
                    smtp.starttls(context=context)
                if user:
                    smtp.login(user, password)
                smtp.send_message(msg)
                return
        except OSError as exc:
            last_net_err = exc
            if idx + 1 < len(ports_to_try):
                continue
            raise
    if last_net_err:
        raise last_net_err


def process_queued_application_emails(uid: int) -> int:
    """Send any application emails queued while running on a host with blocked SMTP ports."""
    state = read(uid)[1]
    if not smtp_sender_ready(state):
        return 0
    profile = state.get("profile", {})
    resume_file = state.get("resume_file")
    smtp_cfg = state.get("smtp")
    sent = 0
    for key, lead in list(state.get("leads", {}).items()):
        queued = lead.get("queued_email")
        if not queued or queued.get("status") not in ("queued", None):
            continue
        to_email = (queued.get("to_email") or "").strip().lower()
        if not to_email:
            continue
        def claim(s):
            cur = s.get("leads", {}).get(key)
            if cur != lead or cur.get("applied") or cur["status"] not in {"Open", "Check confirmation"}:
                return False
            if queued.get("resume_version") and queued["resume_version"] != review_version(s, cur):
                cur["automation_note"] = "The queued draft changed. Review before sending."
                return False
            if cur.get("referral_until", "") > datetime.now(IST).date().isoformat():
                return False
            cur["queued_email"]["status"] = "sending"
            return True
        if not modify(uid, claim):
            continue
        try:
            send_application_email(
                to_email=to_email,
                subject=queued.get("subject") or "Job Application",
                body=queued.get("body") or "",
                profile=profile,
                resume_file=resume_file,
                smtp_config=smtp_cfg,
            )
            day = datetime.now(IST).date().isoformat()
            resume_name = (resume_file or {}).get("filename") or "Resume text"
            def finish_ok(s):
                cur = s.get("leads", {}).get(key)
                if cur:
                    cur.pop("queued_email", None)
                    cur.update(
                        contact_email=to_email,
                        status="Filed",
                        applied=cur.get("applied") or day,
                        confirmation=f"Emailed {to_email}",
                        email_sent_at=datetime.now(IST).isoformat(),
                        resume=resume_name,
                        automation_note="",
                    )
            modify(uid, finish_ok)
            sent += 1
        except Exception as exc:
            LOG.warning("Queued application email failed for %s: %s", key, exc)
            def finish_err(s):
                cur = s.get("leads", {}).get(key)
                if cur and cur.get("queued_email"):
                    cur.update(status="Check confirmation")
                    cur["queued_email"]["status"] = "uncertain"
                    cur["automation_note"] = f"Email runner error ({type(exc).__name__})."
            modify(uid, finish_err)
    return sent


def auto_email_prospects(uid: int, day: str, gemini_api_key: str | None = None, max_per_run: int = 3) -> int:
    """Automatically send tailored application emails to verified hiring contacts for matching open leads."""
    state = read(uid)[1]
    prefs = state.get("automation", {})
    if not (state.get("enabled") and prefs.get("auto_email_apply") and smtp_sender_ready(state)):
        return 0
    profile = state.get("profile", {})
    resume_file = state.get("resume_file")
    if not ((resume_file and resume_file.get("content_b64")) or (profile.get("Resume") or "").strip()):
        return 0

    sent_count = 0
    for key, lead in list(state.get("leads", {}).items()):
        if sent_count >= max_per_run:
            break
        if lead.get("status") != "Open" or lead.get("snooze", "") > day or lead.get("email_sent_at"):
            continue
        job = lead.get("job") or {}
        to_email = (lead.get("contact_email") or job.get("contact_email") or "").strip().lower()
        if to_email != prefs.get("email_recipient") or not ready(state, lead) or not EMAIL_FIND_RE.fullmatch(to_email):
            continue

        # Must match preferences or come from a user-saved reel/share
        if not lead.get("sources"):
            role_ok = not (prefs.get("role") or prefs.get("skills")) or role_matches(
                prefs.get("role", ""), job.get("role", ""), lead.get("excerpt", ""), skills=prefs.get("skills", "")
            )
            loc_ok = location_matches(prefs.get("location", ""), job.get("location", ""))
            if not (role_ok and loc_ok):
                continue

        def claim(s):
            cur = s.get("leads", {}).get(key)
            if cur != lead or not ready(s, cur) or s.get("automation") != prefs or not s.get("enabled") or s.get("profile") != profile:
                return False
            cur["attempt"] = {"channel": "Email", "recipient": to_email, "started_at": datetime.now(IST).isoformat()}
            cur["email_sent_at"] = "claiming"
            return True

        if not modify(uid, claim):
            continue

        try:
            draft = draft_application_email(
                job=job,
                profile=profile,
                parsed_resume=state.get("parsed_resume"),
                posting=lead.get("posting", ""),
                excerpt=lead.get("excerpt", ""),
                gemini_api_key=gemini_api_key,
            )
            send_application_email(
                to_email=to_email,
                subject=draft["subject"],
                body=draft["body"],
                profile=profile,
                resume_file=resume_file,
                smtp_config=state.get("smtp"),
            )
            def finish_ok(s):
                cur = s.get("leads", {}).get(key)
                if cur:
                    cur.update(
                        status="Filed",
                        applied=day,
                        confirmation=f"Auto-emailed {to_email}",
                        email_sent_at=datetime.now(IST).isoformat(),
                        resume=(resume_file or {}).get("filename") or "Resume text",
                        automation_note="",
                    )
            modify(uid, finish_ok)
            sent_count += 1
        except Exception as exc:
            LOG.warning("Auto-email failed for lead %s (%s): %s", key, to_email, exc)
            def finish_err(s):
                cur = s.get("leads", {}).get(key)
                if cur and cur.get("email_sent_at") == "claiming":
                    cur.update(status="Check confirmation", email_sent_at="uncertain")
                    cur["automation_note"] = f"Email send failed ({type(exc).__name__})."
            modify(uid, finish_err)

    return sent_count
