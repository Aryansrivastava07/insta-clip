"""Candidate evidence and application review, scoped to a single workspace."""
import hashlib
import json
import re
import time
from datetime import datetime, timezone

FACT_FIELDS = ("Degree", "Graduation year", "Employment dates", "Full-time years", "Internships",
               "Skills", "Projects", "Availability", "Location")


def candidate_facts(state):
    profile = state.get("profile", {})
    parsed = state.get("parsed_resume", {})
    facts = {}
    for field in FACT_FIELDS:
        value = profile.get(field)
        source = "Profile"
        resume_value = parsed.get(field.lower().replace(" ", "_").replace("-", "_"))
        if not value:
            value = resume_value
            source = "Resume"
        if value:
            facts[field] = {"value": value, "source": source}
            if source == "Profile" and resume_value and field in {"Graduation year", "Full-time years", "Degree"} and str(value).strip().casefold() != str(resume_value).strip().casefold():
                facts[field]["conflict"] = resume_value
    return facts


def review_version(state, lead):
    content = [lead.get(k) for k in ("posting", "job", "board_job", "excerpt", "questions", "listing_version", "employer_version")]
    content.extend([candidate_facts(state), state.get("profile", {}).get("Resume"),
                    state.get("resume_version") or (state.get("resume_file") or {}).get("content_b64")])
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()


def assessment(state, lead):
    facts = candidate_facts(state)
    text = " ".join(str(x or "") for x in [lead.get("excerpt"), lead.get("job", {}).get("experience"),
                                            lead.get("job", {}).get("requirements"), lead.get("job", {}).get("eligibility"), lead.get("employer_requirements"), lead.get("board_job", {}).get("requirements")])
    requirements = re.findall(r"(?:at least |minimum(?: of)? |requires? )?(\d+(?:\.\d+)?)\+?\s+years? (?:of )?(?:full.time|professional|industry) experience", text, re.I)
    matched, gaps = [], []
    status = "Unknown"
    if requirements:
        years = str(facts.get("Full-time years", {}).get("value", ""))
        required = max(map(float, requirements))
        if not re.fullmatch(r"\d+(?:\.\d+)?", years):
            gaps.append(f"Confirm full-time experience against {required:g} years required.")
        elif float(years) < required:
            gaps.append(f"{required:g} full-time years required. Profile records {years}.")
            status = "Ineligible"
        else:
            matched.append(f"Profile records {years} full-time years for a {required:g}-year requirement.")
    for field, fact in facts.items():
        if "conflict" in fact:
            gaps.append(f"{field}: reconcile profile '{fact['value']}' with resume '{fact['conflict']}'.")
            status = "Unknown"
    graduation = re.search(r"(?:graduation year|graduating class|class of|batch of)[: ]+(20[0-9]{2})", text, re.I)
    if graduation:
        year = str(facts.get("Graduation year", {}).get("value", ""))
        if not year:
            gaps.append("Confirm graduation year against " + graduation[1] + ".")
        elif year == graduation[1]:
            matched.append("Graduation year matches " + year + ".")
        elif "conflict" not in facts["Graduation year"]:
            gaps.append("Requires graduation in " + graduation[1] + "; candidate records " + year + ".")
            status = "Ineligible"
    review = lead.get("eligibility_review", {})
    if review and review.get("version") == review_version(state, lead) and status != "Ineligible" and not gaps:
        status = review["status"]
        (matched if status == "Eligible" else gaps).append(review["evidence"])
    if status == "Unknown" and not gaps:
        gaps.append("Review all mandatory requirements against the candidate profile.")
    return {"status": status, "matched": matched, "gaps": gaps}


def expired(lead):
    records = lead.get("source_records") or []
    return bool(records and all(r.get("source") == "Himalayas" and
                (r.get("withdrawn") or isinstance(r.get("source_expiry_at"), (float, int))
                 and r["source_expiry_at"] <= time.time()) for r in records))


def ready(state, lead):
    return (lead.get("status") == "Open" and not lead.get("applied") and not lead.get("attempt")
            and not lead.get("queued_email") and not lead.get("email_sent_at")
            and not expired(lead) and not lead.get("referral_until", "") > datetime.now(timezone.utc).date().isoformat()
            and lead.get("verification", {}).get("status") == "Open"
            and bool(lead.get("verification", {}).get("official_application_url"))
            and bool(state.get("profile", {}).get("Resume", "").strip())
            and assessment(state, lead)["status"] == "Eligible")
