"""Job details for newly analyzed reels and previously saved captions."""
import json
import re


FIELDS = ("company", "role", "location", "work_mode", "deadline", "how_to_apply",
          "skills", "experience", "salary", "employment_type", "eligibility")
MODES = {"remote": "Remote", "hybrid": "Hybrid", "on-site": "On-site",
         "onsite": "On-site", "on site": "On-site", "work from home": "Remote"}


def clean_job(value):
    if not isinstance(value, dict):
        return None
    job = {k: value[k].strip()[:500] for k in FIELDS
           if isinstance(value.get(k), str) and value[k].strip()}
    if "work_mode" in job:
        mode = MODES.get(job.pop("work_mode").lower())
        if mode:
            job["work_mode"] = mode
    return job


def job_for_reel(row):
    stored = row.get("job_data")
    known = clean_job(json.loads(stored)) if stored else {}
    if known is None:
        return None

    # Older reels and caption-only imports can be classified without a new AI call.
    text = "\n".join(row.get(k) or "" for k in ("caption", "on_screen_text", "summary", "transcript"))
    labels = {"company": "company|employer", "role": "role|position|job title",
              "skills": "skills|tech stack", "salary": "salary|stipend|compensation",
              "experience": "experience", "employment_type": "employment type|job type",
              "eligibility": "eligibility|qualifications", "location": "location", "deadline": "deadline|last date",
              "how_to_apply": "how to apply|apply here|apply at"}
    job = {}
    for key, label in labels.items():
        match = re.search(rf"\b(?:{label})[ \t]*:[ \t]*([^\n\r|;]+)", text, re.I)
        if match:
            job[key] = re.split(r"\s+(?=(?:company|role|position|location|deadline):)|\s+#", match[1], flags=re.I)[0].strip(" ,")
    if not stored and not (job.get("role") and job.get("company")) and not re.search(
        r"\b(?:hirings?|vacanc(?:y|ies)|job openings?|internships?|recruiting|job opportunit(?:y|ies))\b",
        text, re.I
    ):
        return None
    hiring = re.search(r"(?:^|[.!?\n]\s*)([\w&.-]+(?: [\w&.-]+){0,4}?) (?:is |are )?hirings?\b", text, re.I)
    if hiring and hiring[1].lower() not in {"we", "now", "currently"}:
        job.setdefault("company", hiring[1])
    role = re.search(r"\bhiring[:\s]+(?:for\s+)?(?:an?\s+)?([\w +/#-]{2,70}?)(?=\s+(?:at|in|for)\s|[.,!|(;\r\n]|$)", text, re.I)
    if role:
        job.setdefault("role", role[1].strip())
        employer = re.match(r"\s+at\s+([\w &-]+?)(?=\s+in\s|[.!|,(;\r\n]|$)", text[role.end():], re.I)
        if employer:
            job.setdefault("company", employer[1].strip())
    trainee = re.search(r"^([^\n|:]{2,65}\b(?:engineer|analyst|developer|designer|trainee|intern))\b[ \t]*$", text, re.I | re.M)
    if trainee:
        job.setdefault("role", trainee[1].strip())
    mode = re.search(r"\b(remote|hybrid|on[- ]?site|work from home)\b", text, re.I)
    if mode:
        job["work_mode"] = mode[1]
    if "skills" not in job:
        skills = re.findall(r"(?<![\w])(?:Python|JavaScript|TypeScript|SQL|React|AWS|Kubernetes|Excel|Java|C\+\+|Figma)(?![\w])", text, re.I)
        if skills:
            job["skills"] = ", ".join(dict.fromkeys(skills))
    if "experience" not in job:
        experience = re.search(r"\b(?:freshers?|entry[- ]level|\d+(?:\s*[-\u2013]\s*\d+|\+)?\s*years? (?:of )?experience)\b", text, re.I)
        if experience:
            job["experience"] = experience[0]
    if "employment_type" not in job:
        kind = re.search(r"\b(?:internship|full[- ]time|part[- ]time|contract)\b", text, re.I)
        if kind:
            job["employment_type"] = kind[0]
    return clean_job({**job, **known})
