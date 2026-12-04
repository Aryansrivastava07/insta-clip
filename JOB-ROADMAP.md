# InstaClip Job Workspace Roadmap

## Status

This repository already has a FastAPI application, per-account job workspace, SQLite/Prisma persistence, a Telegram collector, résumé vault, referral and email drafts, Greenhouse autofill extension, job crawler, external scheduled runner, and CSV/Sheets exports. This roadmap upgrades those pieces incrementally instead of replacing them.

The job workspace now includes per-source controls in Integrations, direct employer-board imports, editable captured leads, candidate facts, versioned resumes, and per-posting eligibility review. Review the mandatory requirements and record supporting evidence before approving the current resume. Editing the posting, questions, candidate evidence, or resume invalidates that review.

Greenhouse submission and automatic email have independent opt-ins. Automatic email also requires the configured recipient to match the lead. Both paths check referral holds and prior attempts. The worker claims an attempt in the account workspace before submission. Check confirmation requires manual investigation. Use the employer link for providers with manual forms.

Storage uses additive fields in the existing account workspace JSON. Existing saved reels, application records, and exports keep their identifiers. Cache retention defaults to keeping records. A source can be cleared independently, and clearing a cache preserves tracked application history. Resume uploads retain selectable versions until the user deletes the vault.

## Source review and enablement

| Source | Verified location and data | Reuse decision |
| --- | --- | --- |
| FresherFlow | README and contribution guide identify `data/jobs.json` as the source of truth and describe its opportunity fields. | No repository license or reuse grant was found in the checked materials. Keep disabled until its reuse terms are clarified. |
| YellowFoxH4XOR/job-board | `day.json` is the published snapshot. At review time it reported `date: 2026-12-02`, `collected_at: 2026-12-02T13:06:23Z`, `complete: false`, 14,870 jobs, and 4 failed / 44 partial sources. | No repository license or reuse grant was found in the checked materials. Keep disabled. If enabled later, validate snapshot age and completeness and never infer closures from missing rows. |
| Himalayas | Documented `/jobs/api/search`; supports country, seniority, employment type, and page filters. The API README permits commercial use under its API terms. | Enabled as an in-app source with visible attribution and its `applicationLink` preserved. Do not forward the data into third-party job boards or structured job feeds. It is not employer verification and does not authorize auto-submission. |
| Greenhouse | Existing public board API and hosted forms are already integrated. | Configurable board ingestion and form autofill remain supported. Public API results/questions are verification evidence; a failed check is Unverified. |
| Lever / Ashby | Existing employer-link discovery probes exist. | Each employer board can be configured and synced independently. Applications use the employer form manually. |

## Delivery phases

### 1. Unified inbox and source identity

- Keep Telegram, manual Add, reel capture, employer boards, and permitted directories on one user-owned queue.
- Add durable typed source identities and merge order: employer + requisition ID, then canonical job-specific URL; keep ambiguous matches separate.
- Complete handling for inaccessible social links, forwarded text, captions, and screenshot-only leads. Preserve the submitted URL and mark missing fields Unverified/review-needed.
- Add idempotency and account-isolation tests for each ingestion path.

**Acceptance:** one requisition shared by Telegram and a feed has one application record and multiple source records; inaccessible/screenshot-only leads remain editable and unverified.

### 2. Feed adapters and operations

- Add per-source enablement and Sync now controls for permitted feeds.
- Keep FresherFlow and YellowFox disabled until reuse terms are confirmed. If enabled, parse their published schemas, preserve attribution, validate feed generation dates, and reject stale/incomplete snapshots for closure decisions.
- Expand the current Himalayas adapter with bounded pagination, rate-limit-aware retries, and single-job status checks before retaining cached listings; remove expired entries from the active inbox without deleting application history.
- Add direct Greenhouse, Lever, and Ashby board feeds; keep each employer board independently configurable.
- Record per-source sync health, snapshot age where the source exposes a generation timestamp, counts, and errors. A failed/empty/partial feed never closes jobs.

**Acceptance:** sync failures do not update posting dates or close existing jobs; feeds succeed or fail independently; all feed links and required attributions remain visible.

### 3. Official verification, candidate facts, and fit

- Resolve leads to official employer postings; store requisition ID, official URL, check time, and evidence with Open / Closed / Unverified state.
- Build a candidate profile with résumé/user provenance for degree, graduation year, dates, internships, skills, projects, location, and availability.
- Evaluate mandatory eligibility before fit ranking. Keep internships separate from full-time experience and report missing/contradictory criteria as Unknown.
- Add explainable fit evidence to each card and filters for new, verified-open, fit, location, experience, source, and application status.
- Send Telegram match alerts only for newly verified open jobs that meet saved preferences.

**Acceptance:** closed, ineligible, and unknown-requirement jobs cannot enter auto-submit; every score includes matched requirements, gaps, and supporting candidate evidence.

### 4. Referral and outreach workflow

- Prefer verified hiring-team contacts, then same-office engineers, then function-relevant recruiters. Show public profile URL, role evidence, relevance, and confidence; otherwise provide a LinkedIn search link.
- Produce editable connection-note, referral, and application-email drafts from supported profile facts only.
- Add Referral first with an explicit wait period/release action. If already applied, offer a referral follow-up draft and block duplicate submission.
- Keep DMs/connection requests as drafts; sending remains a user action.

**Acceptance:** unsupported claims and unknown recipient details never appear in drafts; referral-first holds the application; applied jobs only offer follow-up.

### 5. Safe application automation

- Keep Autofill & review as the default. Greenhouse is the current autofill/review provider; surface unsupported provider capabilities and offer direct links/copyable answers.
- Add provider adapters only when their form behavior is fixture-tested. Auto-submit remains opt-in and limited to verified-open supported routes, resolved eligibility, approved résumé, and complete known required answers.
- Persist an attempt before submission, serialize attempts per user/job, and record employer confirmation before marking Applied.
- Pause on changed listings, login/CAPTCHA, unexpected questions, validation changes, and uncertain outcomes. Needs verification blocks retries.
- Keep automatic résumé email separately opt-in for a configured recipient/rule; referral messages remain drafts.

**Acceptance:** a confirmed response is Applied; ambiguous outcomes are Needs verification and cannot submit again automatically; manual review remains available.

### 6. Integration settings, privacy, and responsive UX

- Expand the current automation tab into integration settings for Telegram linking, feed controls/health, source configuration, and automation mode.
- Preserve the current visual language and make inbox, source details, drafts, résumé selection, and status usable on mobile and desktop.
- Keep résumé/contact information account-scoped, secrets server-side, imported content untrusted, and model requests limited to fields needed for that task.
- Add retention/deletion controls for imported content and source-specific cached data.

**Acceptance:** account-isolation tests cover jobs, contacts, résumé versions, and feed records; imported URLs/content are validated and rendered safely.

### 7. Release verification

- Run SQLite migration tests against copies/test databases and confirm saved jobs/reels, résumé vault, exports, and application history survive.
- Test Telegram/feed dedup, unverified screenshot-only leads, stale/failed feed behavior, eligibility gates, referral-first, autofill review, confirmed/ambiguous submission, and existing reel/export flows.
- Run the repository unittest suite, static checks, production build where available, and a local health/readiness check with isolated test data.
- Document unavailable credentials or provider approvals instead of simulating live external success.

## Current provider capabilities

| Provider/source | Discover/import | Official verification | Autofill/review | Auto-submit |
| --- | --- | --- | --- | --- |
| Telegram | Signed webhook, account linking, text, URLs and screenshot capture | No; source only | N/A | No |
| Himalayas | Documented API search, India/early-career filter | No; remains Unverified pending employer check | N/A | No |
| Greenhouse | Existing board API | Yes, when its public API responds successfully | Yes, via existing extension/form flow | Verified Open, approved requirements and resume, complete answers, opt-in |
| Lever | Configured employer boards and discovery probes | Employer board API | Manual form | No |
| Ashby | Configured employer boards and discovery probes | Employer board API | Manual form | No |
| FresherFlow / YellowFoxH4XOR | Disabled | No | No | No |

## Run and test

```powershell
python run.py
python -m unittest discover -s tests -v
```

The automated checks use isolated SQLite databases and provider fixtures. The migration regression copies a populated SQLite database and repeats initialization before checking reels, application history, CSV rows, and resume versions.

The repository's tests use `unittest`; `pytest` is not a declared dependency in the current environment.
