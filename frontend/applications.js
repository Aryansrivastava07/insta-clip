const reminders = document.getElementById("reminderForm");
const appList = document.getElementById("applicationList");
const detailPane = document.getElementById("jobDetailPane");
const applicantForm = document.getElementById("applicantForm");
const leadQuery = document.getElementById("leadQuery");
const leadStatus = document.getElementById("leadStatus");
const testEmail = document.getElementById("testEmail");

let queueState = null;
let jobRequest = 0;
let selectedLeadId = null;
let referralMode = "dm"; // "dm" | "note"
let discoveryTimer;
const istTime = new Intl.DateTimeFormat("en-IN", {timeZone: "Asia/Kolkata", dateStyle: "medium", timeStyle: "short"});

function externalLink(text, url) {
  const a = document.createElement("a");
  a.textContent = text;
  a.href = url;
  a.target = "_blank";
  a.rel = "noopener noreferrer";
  a.className = "reel-link-btn";
  return a;
}

async function jobApi(path = "", options = {}) {
  const response = await fetch("/api/applications" + path, {
    ...options,
    headers: {Authorization: "Bearer " + authToken, "Content-Type": "application/json", ...(options.headers || {})}
  });
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    const detail = Array.isArray(error.detail)
      ? error.detail.map(e => e.loc.slice(1).join(" ") + ": " + e.msg).join(". ")
      : error.detail;
    throw new Error(detail || "Application request failed.");
  }
  return response;
}

function updateReminderStatus(state) {
  const stamp = value => value ? istTime.format(new Date(value)) + " IST" : "—";
  document.getElementById("lastSync").textContent = stamp(state.last_sync_at);
  document.getElementById("lastEmail").textContent = stamp(state.last_email_at) +
    (state.last_email_kind ? " · " + state.last_email_kind : "");
  document.getElementById("deliveryState").textContent = [state.delivery, state.sync, queueState?.sheet_note].filter(Boolean).join(" ");
  const messages = {
    queued: "Queued for the email runner.",
    sending: "Sending test email…",
    sent: "Test email sent. Check your inbox.",
    failed: "Test email failed. Check sender settings.",
    unconfirmed: "Could not confirm send. Check your inbox."
  };
  document.getElementById("testEmailStatus").textContent = messages[state.test_state] ||
    (!queueState?.email ? "Save a digest email above to send a test." : "");
  testEmail.disabled = !queueState?.email || !queueState.smtp_ready || ["queued", "sending"].includes(state.test_state);
}

testEmail.onclick = async () => {
  const token = authToken;
  testEmail.disabled = true;
  try {
    if (reminders.elements.email.value.trim() !== queueState.email) throw new Error("Save your new email address first.");
    const state = await (await jobApi("/test-email", {method: "POST"})).json();
    if (token === authToken) updateReminderStatus(state);
  } catch (err) {
    if (token !== authToken) return;
    document.getElementById("testEmailStatus").textContent = err.message;
    testEmail.disabled = false;
  }
};

function openLinkedApplication() {
  if (!queueState || !/^#applications(?:\/|$)/.test(location.hash)) return;
  if (typeof switchWorkspaceTab === "function") switchWorkspaceTab("jobs");
  if (location.hash === "#applications") return;
  let key;
  try { key = decodeURIComponent(location.hash.slice("#applications/".length)); } catch { return; }
  const lead = queueState.leads.find(item => item.id === key || Object.hasOwn(item.sources || {}, key));
  if (!lead) return showToast("This job is unavailable in the signed-in account.");
  selectLead(lead.id);
}
window.addEventListener("hashchange", openLinkedApplication);

function selectLeadBySource(reelId) {
  if (!queueState) return;
  const lead = queueState.leads.find(item => item.id === reelId || Object.hasOwn(item.sources || {}, reelId));
  if (lead) {
    selectLead(lead.id);
  } else {
    showToast("This reel is not queued as a job lead yet.");
  }
}

function resetApplications() {
  jobRequest++;
  queueState = null;
  selectedLeadId = null;
  clearTimeout(discoveryTimer);
  const banner = document.getElementById("discoveryStatus");
  banner.textContent = "";
  banner.classList.add("hidden");
  appList.replaceChildren();
  renderDetailEmpty();
  applicantForm.reset();
  reminders.reset();
  leadQuery.value = "";
  leadStatus.value = "";
  testEmail.disabled = true;
  for (const id of ["dailyDigest", "deliveryState", "testEmailStatus", "profileMessage"]) {
    document.getElementById(id).textContent = "";
  }
  document.getElementById("dueCount").textContent = "0";
  document.getElementById("lastSync").textContent = "—";
  document.getElementById("lastEmail").textContent = "—";
}

function setLeadStatusFilter(status, btn) {
  leadStatus.value = status;
  for (const el of document.querySelectorAll(".status-segmented .seg-btn")) {
    el.classList.toggle("active", el === btn);
  }
  renderApplicationList();
}

async function loadApplications() {
  const request = ++jobRequest;
  try {
    const state = await (await jobApi()).json();
    if (request !== jobRequest) return;
    queueState = state;
    displayDiscovery(state.discovery || {});
    reminders.elements.enabled.checked = state.enabled;
    reminders.elements.email.value = state.email || "";

    const openCount = (state.leads || []).filter(l => l.status === "Open").length;
    const filedCount = (state.leads || []).filter(l => l.status === "Filed").length;
    document.getElementById("dueCount").textContent = state.due;
    document.getElementById("metricOpen").textContent = openCount;
    document.getElementById("metricFiled").textContent = filedCount;
    document.getElementById("metricResume").textContent = state.resume_file?.filename
      ? `Resume: ${state.resume_file.filename}`
      : (state.profile?.Resume ? "Resume text saved" : "No resume yet");

    document.getElementById("scheduleHelp").textContent = "9 AM digest · India time. Nightly automation runs at 11 PM IST. " +
      (state.smtp_ready ? "" : "Configure SMTP to send emails outside the app.");
    document.getElementById("dailyDigest").textContent = state.digest || "Your first digest appears after the morning run.";
    updateReminderStatus(state);
    document.getElementById("publishSheet").classList.toggle("hidden", !state.sheet);

    populateAutomationForm(state);
    renderFeedHealth(state.feed_health);
    renderResumeVault(state);
    renderApplicationList();
    openLinkedApplication();
  } catch (error) {
    if (request === jobRequest) document.getElementById("deliveryState").textContent = error.message;
  }
}

function populateAutomationForm(state) {
  const fields = document.getElementById("profileFields");
  fields.replaceChildren();
  for (const name of state.profile_fields || []) {
    const label = document.createElement("label");
    label.textContent = name === "Resume" ? "Resume text" : name;
    const input = document.createElement(["Resume", "Cover Letter"].includes(name) ? "textarea" : "input");
    input.name = "profile_" + name;
    input.maxLength = 30000;
    if (["Resume", "Cover Letter"].includes(name)) input.rows = 3;
    if (name === "Email") input.type = "email";
    input.value = state.profile?.[name] || "";
    label.append(input);
    fields.append(label);
  }
  const prefs = state.automation || {};
  applicantForm.elements.career_sites.value = (prefs.career_sites || []).join("\n");
  applicantForm.elements.boards.value = (prefs.boards || []).join(", ");
  for (const field of ["lever_boards", "ashby_boards"]) applicantForm.elements[field].value = (prefs[field] || []).join(", ");
  applicantForm.elements.telegram_matches.checked = !!prefs.telegram_matches;
  applicantForm.elements.retention_days.value = prefs.retention_days || 0;
  applicantForm.elements.email_recipient.value = prefs.email_recipient || "";
  const sources = document.getElementById("sourceSettings");
  sources.replaceChildren();
  const boards = [["Greenhouse", "boards"], ["Lever", "lever_boards"], ["Ashby", "ashby_boards"]]
    .flatMap(([provider, field]) => (prefs[field] || []).map(board => provider + "/" + board));
  for (const name of [...new Set([...state.feed_names, ...boards, ...Object.keys(state.feed_health || {})])]) {
    const row = document.createElement("div");
    const label = document.createElement("label");
    if (state.feed_names.includes(name)) {
      const toggle = document.createElement("input");
      toggle.type = "checkbox";
      toggle.name = "feed";
      toggle.value = name;
      toggle.checked = !(prefs.disabled_sources || []).includes(name);
      label.append(toggle);
    }
    label.append(name);
    row.append(label);
    for (const [action, title] of [["sync", "Sync now"], ["clear", "Clear cached jobs"]]) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "btn btn-secondary btn-sm";
      button.textContent = title;
      button.onclick = async () => {
        if (action === "clear" && !confirm("Clear cached jobs from " + name + "? Application history is retained.")) return;
        button.disabled = true;
        try {
          const response = await jobApi("/sources/" + action, {method: "POST", body: JSON.stringify({source: name})});
          const result = await response.json();
          showToast(result.unavailable?.length ? "Source unavailable. See feed health." : title + " completed.");
          await loadApplications();
        } catch (err) { showToast(err.message); } finally { button.disabled = false; }
      };
      row.append(button);
    }
    sources.append(row);
  }
  applicantForm.elements.role.value = prefs.role || "";
  applicantForm.elements.skills.value = prefs.skills || "";
  applicantForm.elements.location.value = prefs.location || "";
  applicantForm.elements.forums_enabled.checked = prefs.forums_enabled !== false;
  applicantForm.elements.himalayas_enabled.checked = prefs.himalayas_enabled !== false;
  applicantForm.elements.auto_submit.checked = !!prefs.submit;
  applicantForm.elements.auto_email_apply.checked = !!prefs.auto_email_apply;

  const smtp = state.smtp_sender || {};
  applicantForm.elements.smtp_host.value = smtp.host || "";
  applicantForm.elements.smtp_port.value = smtp.port || 587;
  applicantForm.elements.smtp_user.value = smtp.user || "";
  applicantForm.elements.smtp_password.value = "";
  applicantForm.elements.smtp_password.placeholder = smtp.has_password ? "Saved (enter to replace)" : "Gmail App Password";
}

function renderFeedHealth(sources) {
  const container = document.getElementById("feedHealth");
  container.replaceChildren();
  const entries = Object.entries(sources || {}).sort(([a], [b]) => a.localeCompare(b));
  if (!entries.length) {
    container.textContent = "Feed health appears here after the first job sync.";
    return;
  }
  for (const [name, source] of entries) {
    const row = document.createElement("div");
    row.className = "feed-health-row";
    const title = document.createElement("strong");
    title.textContent = name;
    const detail = document.createElement("span");
    const successfulAt = source.last_success_at
      ? istTime.format(new Date(source.last_success_at)) + " IST"
      : "Never successful";
    const snapshotAge = source.snapshot_at ? Math.max(0, Math.floor((Date.now() - Date.parse(source.snapshot_at)) / 3600000)) : null;
    detail.textContent = `${source.status}${snapshotAge === null ? "" : " (snapshot " + snapshotAge + "h old)"} · last success ${successfulAt} · ${source.new_records || 0} new · ${source.duplicates || 0} duplicates`;
    row.append(title, detail);
    if (source.error) {
      const error = document.createElement("span");
      error.className = "help-text";
      error.textContent = source.error;
      row.append(error);
    }
    container.append(row);
  }
}

function renderResumeVault(state) {
  const badge = document.getElementById("resumeFileBadge");
  const dlBtn = document.getElementById("resumeDownloadBtn");
  const delBtn = document.getElementById("resumeDeleteBtn");
  const summaryBox = document.getElementById("parsedResumeSummary");

  const versions = document.getElementById("resumeVersions");
  versions.replaceChildren();
  if (Object.keys(state.resume_versions || {}).length > 1) {
    const label = document.createElement("label");
    label.textContent = "Active résumé version";
    const select = document.createElement("select");
    for (const [key, name] of Object.entries(state.resume_versions)) select.add(new Option(name + " · " + key.slice(0, 8), key));
    select.value = state.resume_version;
    select.onchange = async () => {
      try {
        await jobApi("/resume/versions/" + select.value, {method: "POST"});
        await loadApplications();
      } catch (err) { showToast(err.message); }
    };
    label.append(select);
    versions.append(label);
  }
  const rf = state.resume_file;
  const parsed = state.parsed_resume || {};

  if (rf && rf.filename) {
    const kb = Math.max(1, Math.round((rf.size || 0) / 1024));
    badge.className = "status-pill status-connected";
    badge.textContent = `${rf.filename} (${kb} KB)`;
    dlBtn.classList.remove("hidden");
    delBtn.classList.remove("hidden");
  } else {
    badge.className = "status-pill status-disconnected";
    badge.textContent = state.profile?.Resume ? "Text saved" : "No file";
    dlBtn.classList.add("hidden");
    delBtn.classList.toggle("hidden", !state.profile?.Resume && !Object.keys(state.resume_versions || {}).length);
  }

  if (parsed && (parsed.name || parsed.skills?.length || parsed.summary)) {
    const skillsHtml = (parsed.skills || []).slice(0, 14)
      .map(s => `<span class="pill">${escapeHtml(s)}</span>`).join("");
    summaryBox.innerHTML = `
      <div><strong>${escapeHtml(parsed.name || state.profile?.["First Name"] || "Candidate")}</strong> ${parsed.experience ? `· ${escapeHtml(parsed.experience)}` : ""}</div>
      ${parsed.email || parsed.phone || parsed.location ? `<div class="help-text">${escapeHtml([parsed.email, parsed.phone, parsed.location].filter(Boolean).join(" · "))}</div>` : ""}
      ${parsed.target_roles?.length ? `<div class="help-text">Suggested roles: <strong>${escapeHtml(parsed.target_roles.join(", "))}</strong></div>` : ""}
      ${parsed.summary ? `<div class="help-text">${escapeHtml(parsed.summary)}</div>` : ""}
      ${skillsHtml ? `<div class="parsed-skills">${skillsHtml}</div>` : ""}
    `;
    summaryBox.classList.remove("hidden");
  } else {
    summaryBox.classList.add("hidden");
  }
}

function togglePasteResume() {
  document.getElementById("pasteResumeWrap").classList.toggle("hidden");
}

function readFileAsBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const result = String(reader.result || "");
      const idx = result.indexOf(",");
      resolve(idx >= 0 ? result.slice(idx + 1) : result);
    };
    reader.onerror = () => reject(new Error("Could not read resume file."));
    reader.readAsDataURL(file);
  });
}

async function handleResumeFileUpload(input) {
  const file = input.files?.[0];
  if (!file) return;
  if (file.size > 4 * 1024 * 1024) {
    input.value = "";
    return showToast("Resume must be 4 MB or smaller.");
  }
  showToast("Parsing and storing resume…");
  try {
    const content_b64 = await readFileAsBase64(file);
    const res = await jobApi("/resume/upload", {
      method: "POST",
      body: JSON.stringify({
        filename: file.name,
        mime_type: file.type || "application/pdf",
        content_b64,
      })
    });
    await res.json();
    await loadApplications();
    showToast("Resume parsed & stored! Profile and target skills updated.");
  } catch (err) {
    showToast(err.message);
  } finally {
    input.value = "";
  }
}

async function parsePastedResume() {
  const raw_text = document.getElementById("pasteResumeText").value.trim();
  if (!raw_text) return showToast("Paste your resume text first.");
  showToast("Parsing resume text…");
  try {
    await jobApi("/resume/upload", {
      method: "POST",
      body: JSON.stringify({filename: "resume.txt", mime_type: "text/plain", raw_text})
    });
    document.getElementById("pasteResumeText").value = "";
    document.getElementById("pasteResumeWrap").classList.add("hidden");
    await loadApplications();
    showToast("Resume text parsed & saved!");
  } catch (err) {
    showToast(err.message);
  }
}

async function downloadStoredResume() {
  try {
    const res = await jobApi("/resume/download");
    const filename = queueState?.resume_file?.filename || "resume.pdf";
    downloadBlob(await res.blob(), filename);
  } catch (err) {
    showToast(err.message);
  }
}

async function deleteStoredResume() {
  if (!confirm("Delete all stored résumé versions, files and résumé text from this workspace?")) return;
  try {
    await jobApi("/resume", {method: "DELETE"});
    await loadApplications();
    showToast("Saved résumés deleted.");
  } catch (err) {
    showToast(err.message);
  }
}

function applyGmailPreset() {
  applicantForm.elements.smtp_host.value = "smtp.gmail.com";
  applicantForm.elements.smtp_port.value = "587";
  if (!applicantForm.elements.smtp_user.value && queueState?.profile?.Email) {
    applicantForm.elements.smtp_user.value = queueState.profile.Email;
  }
  showToast("Gmail SMTP filled. Add a Google App Password to send emails.");
}

// --- JOBS LIST & DETAIL WORKBENCH ---

function renderApplicationList() {
  if (!queueState) return;
  const terms = leadQuery.value.toLowerCase().trim().split(/\s+/).filter(Boolean);
  const filter = document.getElementById("jobFilter").value;
  const facetValues = {
    jobSource: lead => (lead.source_records || []).map(r => r.source),
    jobLocation: lead => [lead.job?.location],
    jobExperience: lead => [lead.job?.experience || lead.job?.employment_type]
  };
  for (const [id, values] of Object.entries(facetValues)) {
    const select = document.getElementById(id);
    const previous = select.value;
    const options = [...new Set(queueState.leads.flatMap(values).filter(Boolean))].sort();
    select.replaceChildren(new Option("All", ""), ...options.map(v => new Option(v, v)));
    select.value = options.includes(previous) ? previous : "";
    select.onchange = renderApplicationList;
  }
  const matches = (queueState.leads || []).filter(lead => {
    const text = [...Object.values(lead.job || {}), lead.excerpt || "", lead.contact_email || "", ...(lead.source_records || []).map(r => r.source)].join(" ").toLowerCase();
    if (Object.entries(facetValues).some(([id, values]) => {
      const selected = document.getElementById(id).value;
      return selected && !values(lead).includes(selected);
    })) return false;
    if (filter === "Verified open" && lead.verification?.status !== "Open") return false;
    if (filter === "New this week" && !(Date.parse(lead.first_seen_at) >= Date.now() - 7 * 86400000)) return false;
    if (["Eligible", "Ineligible", "Unknown"].includes(filter) && lead.eligibility?.status !== filter) return false;
    return (!leadStatus.value || lead.status === leadStatus.value) && terms.every(term => text.includes(term));
  });
  const eligibilityOrder = {Eligible: 0, Unknown: 1, Ineligible: 2};
  matches.sort((a, b) => (eligibilityOrder[a.eligibility?.status] ?? 1) - (eligibilityOrder[b.eligibility?.status] ?? 1) || (a.match_rank || Infinity) - (b.match_rank || Infinity));

  if (!matches.length) {
    appList.innerHTML = `<div class="empty-state" style="margin:0;padding:28px 16px;">
      <p style="margin-bottom:10px;">No jobs match this filter yet.</p>
      <button type="button" class="btn btn-primary btn-sm" onclick="document.getElementById('discoverJobs').click()">Find Matching Jobs</button>
    </div>`;
    renderDetailEmpty();
    return;
  }

  appList.replaceChildren(...matches.map(renderJobRow));
  const active = matches.find(m => m.id === selectedLeadId) || matches[0];
  if (active) selectLead(active.id);
}

function renderJobRow(lead) {
  const job = lead.job || {};
  const row = document.createElement("button");
  row.type = "button";
  row.className = "job-row" + (lead.id === selectedLeadId ? " active" : "");
  row.id = "application-" + lead.id;
  row.onclick = () => selectLead(lead.id);

  const statusPillClass = lead.status === "Filed"
    ? "pill-green"
    : lead.status === "Check confirmation"
      ? "pill-amber"
      : "pill-blue";
  const sourceLabel = lead.forum || (Object.keys(lead.sources || {}).length ? "Saved Reel" : (lead.discovered_by || "Board"));
  const hasEmail = Boolean(lead.contact_email || job.contact_email);
  const hasRefs = Boolean(lead.referrals?.contacts?.length);

  row.innerHTML = `
    <div class="job-row-top">
      <div>
        <div class="job-row-role">${escapeHtml(job.role || "Open Role")}</div>
        <div class="job-row-company">${escapeHtml(job.company || "Company unspecified")}${job.location ? " · " + escapeHtml(job.location) : ""}</div>
      </div>
      <span class="pill ${statusPillClass}">${escapeHtml(lead.status === "Filed" ? "Applied" : lead.status)}</span>
    </div>
    <div class="job-row-meta">
      <span class="pill">${escapeHtml(sourceLabel)}</span>
      <span class="pill">${escapeHtml(lead.eligibility?.status || "Unknown")}</span>
      ${lead.match_rank ? `<span class="pill">#${lead.match_rank}</span>` : ""}
      ${hasEmail ? `<span class="pill pill-green">Email Ready</span>` : ""}
      ${hasRefs ? `<span class="pill">${lead.referrals.contacts.length} LinkedIn</span>` : ""}
    </div>
  `;
  return row;
}

function renderDetailEmpty() {
  detailPane.innerHTML = `
    <div class="detail-empty">
      <div class="empty-icon">💼</div>
      <h3>Select a job to work on</h3>
      <p>Pick any role from the list to find HRs &amp; seniors on LinkedIn, copy a tailored referral message, or email your resume.</p>
    </div>
  `;
}

function selectLead(leadId) {
  selectedLeadId = leadId;
  for (const el of appList.querySelectorAll(".job-row")) {
    el.classList.toggle("active", el.id === "application-" + leadId);
  }
  const lead = (queueState?.leads || []).find(l => l.id === leadId);
  if (!lead) return renderDetailEmpty();
  renderJobDetail(lead);
}

function safeHref(value) {
  try {
    const url = new URL(value);
    return url.protocol === "https:" && !url.username && !url.password ? escapeHtml(url.href) : "#";
  } catch { return "#"; }
}

function renderJobDetail(lead) {
  const job = lead.job || {};
  const title = job.role || "Job Opportunity";
  const company = job.company || "Company unspecified";
  const contactEmail = lead.contact_email || job.contact_email || "";
  const sourceUrl = Object.values(lead.sources || {})[0] || "";
  const refs = lead.applied || lead.status === "Filed" ? {
    contacts: [], dm_message: "Hi, I applied for " + (lead.job?.role || "the opening") + " at " + (lead.job?.company || "your company") + ". Who would be the right person to follow up with?",
    connection_note: "Hi, I recently applied and would appreciate connecting to follow up."
  } : lead.referrals;
  const verification = lead.verification || {};
  const himalayas = lead.source_records?.find(r => r.source === "Himalayas" && !r.withdrawn);
  const listingUrl = himalayas?.application_url || (verification.status === "Open" && verification.official_application_url
    ? verification.official_application_url
    : lead.posting);
  const listingLabel = himalayas ? "Apply via Himalayas" : verification.status === "Open" && verification.official_application_url
    ? "Open Official Posting"
    : "Open Listing";
  const sourceRecords = lead.source_records || [];
  const sourceRows = sourceRecords.length
    ? sourceRecords.map(source => `
        <li>${safeHref(source.source_url) === "#" ? escapeHtml(source.media_id ? "Telegram screenshot" : source.source) : `<a href="${safeHref(source.source_url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(source.source || "Source")} ↗</a>`}
          ${source.attribution && source.attribution !== source.source ? `<span class="help-text"> · ${escapeHtml(source.attribution)}</span>` : ""}
        </li>`).join("")
    : (lead.forum_url
      ? `<li><a href="${safeHref(lead.forum_url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(lead.forum || "Job directory")} ↗</a></li>`
      : "");

  const missingQuestions = (lead.questions || []).map((q, qIdx) => {
    const val = lead.answers?.[q.label] || lead.filled_answers?.[q.label] || queueState?.profile?.[q.label] || "";
    return `
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:4px 0;font-size:12.5px;">
        <span>${escapeHtml(q.label)}${q.required ? " *" : ""} <span class="help-text">${val ? "· Saved" : "· Missing"}</span></span>
        <button type="button" class="btn btn-secondary btn-sm" onclick="promptQuestionAnswerByIndex(${qIdx})">${val ? "Edit" : "Answer"}</button>
      </div>
    `;
  }).join("");

  detailPane.innerHTML = `
    <div class="detail-header">
      <div>
        <div class="detail-title">${escapeHtml(title)}</div>
        <div class="detail-sub">
          <strong>${escapeHtml(company)}</strong>
          ${job.location ? ` · ${escapeHtml(job.location)}` : ""}
          ${job.deadline ? ` · Deadline: ${escapeHtml(job.deadline)}` : ""}
        </div>
        ${lead.match_reasons?.length ? `<div class="help-text" style="margin-top:4px;">Match: ${escapeHtml((lead.fit_evidence || lead.match_reasons).join(", "))}</div>` : ""}
      </div>
      <div class="detail-actions">
        <button type="button" class="btn btn-ghost btn-sm" id="editJobRole">Edit role</button>
        <button type="button" class="btn btn-ghost btn-sm" id="editJobLocation">Edit location</button>
        ${listingUrl ? `<a class="btn btn-primary btn-sm" href="${safeHref(listingUrl)}" target="_blank" rel="noopener noreferrer">${listingLabel} ↗</a>` : `<button type="button" class="btn btn-secondary btn-sm" onclick="promptSetPosting(${escapeHtml(JSON.stringify(lead.id))})">Set Posting URL</button>`}
        ${lead.status === "Open" || lead.status === "Check confirmation"
          ? `<button type="button" class="btn btn-success btn-sm" onclick="markLeadFiled(${escapeHtml(JSON.stringify(lead.id))})">Mark Applied</button>
             <button type="button" class="btn btn-secondary btn-sm" onclick="quickEditLead(${escapeHtml(JSON.stringify(lead.id))}, 'snooze')">Snooze 1d</button>
             <button type="button" class="btn btn-ghost btn-sm" onclick="quickEditLead(${escapeHtml(JSON.stringify(lead.id))}, 'skip')">Skip</button>`
          : lead.applied || lead.attempt ? "" : `<button type="button" class="btn btn-secondary btn-sm" onclick="quickEditLead(${escapeHtml(JSON.stringify(lead.id))}, 'resume')">Reopen</button>`}
      </div>
    </div>

    ${lead.confirmation || lead.automation_note ? `
      <div class="status-banner" style="margin-bottom:12px;">
        ${escapeHtml([lead.applied ? `Applied ${lead.applied}` : "", lead.confirmation, lead.automation_note].filter(Boolean).join(" · "))}
      </div>
    ` : ""}

    ${lead.excerpt ? `<div class="detail-excerpt">${escapeHtml(lead.excerpt)}</div>` : ""}

    <section class="workbench-section">
      <div class="workbench-head"><h4>Listing verification</h4>
        <span class="pill ${verification.status === "Open" ? "pill-green" : "pill-amber"}">${escapeHtml(verification.status || "Unverified")}</span>
      </div>
      <p class="help-text">${escapeHtml(verification.evidence || "This link has not been checked against the employer's official listing.")}</p>
      ${!himalayas && verification.official_application_url ? `<a class="btn btn-primary btn-sm" href="${safeHref(verification.official_application_url)}" target="_blank" rel="noopener noreferrer">Official application ↗</a>` : ""}
      ${sourceRows ? `<ul class="help-text" style="margin:8px 0 0;padding-left:18px;">${sourceRows}</ul>` : ""}
      ${lead.first_seen_at ? `<p class="help-text">First seen: ${escapeHtml(lead.first_seen_at)}${verification.last_verified_at ? ` · Last verified: ${escapeHtml(verification.last_verified_at)}` : ""}</p>` : ""}
    </section>

    <section class="workbench-section">
      <h4>Mandatory requirements &amp; résumé review</h4>
      <p>${escapeHtml(lead.eligibility?.status || "Unknown")} · ${escapeHtml([...(lead.eligibility?.matched || []), ...(lead.eligibility?.gaps || [])].join(" "))}</p>
      <p class="help-text">${escapeHtml(Object.entries(queueState.candidate_facts || {}).map(([k, v]) => k + ": " + v.value + " (" + v.source + ")").join(" · "))}</p>
      ${lead.status === "Open" ? `<label>Decision <select id="eligibilityDecision"><option>Unknown</option><option>Eligible</option><option>Ineligible</option></select></label>
        <label>Evidence from the posting and current résumé<textarea id="reviewEvidence"></textarea></label>
        <button type="button" class="btn btn-secondary btn-sm" id="reviewLead">Save decision and approve current résumé for this posting</button>
        <label>Referral wait (days)<input type="number" min="1" max="90" value="3" id="waitDays"></label>
        <button type="button" class="btn btn-secondary btn-sm" id="holdReferral">Referral first</button>
        ${lead.referral_until ? `<button type="button" class="btn btn-secondary btn-sm" id="releaseReferral">Release wait ending ${escapeHtml(lead.referral_until)}</button>` : ""}` : ""}
    </section>
    <!-- REFERRAL OUTREACH WORKBENCH -->
    <section class="workbench-section">
      <div class="workbench-head">
        <h4>LinkedIn Referrals · HRs &amp; Seniors at ${escapeHtml(company)}</h4>
        <div style="display:flex;gap:6px;">
          <button type="button" class="btn btn-primary btn-sm" id="fetchRefsBtn" onclick="fetchReferrals(${escapeHtml(JSON.stringify(lead.id))}, ${Boolean(refs)})">
            ${refs ? "Refresh People" : "Find HR &amp; Seniors"}
          </button>
        </div>
      </div>

      <div id="referralsContainer">
        ${renderReferralsInner(lead)}
      </div>
    </section>

    ${lead.status === "Open" ? `
    <section class="workbench-section">
      <div class="workbench-head">
        <h4>Direct Email Application (Attaches Stored Resume)</h4>
        ${lead.email_sent_at ? `<span class="pill pill-green">Email Sent</span>` : ""}
      </div>

      <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px;">
        <input id="leadContactEmail" type="email" value="${escapeHtml(contactEmail)}" placeholder="Hiring email (e.g. careers@company.com)"
               style="flex:1 1 210px;background:var(--bg-surface);border:1px solid var(--border);border-radius:7px;padding:7px 10px;color:var(--text-main);font:inherit;font-size:13px;">
        <button type="button" class="btn btn-secondary btn-sm" onclick="saveLeadEmail(${escapeHtml(JSON.stringify(lead.id))})">Save Email</button>
        <button type="button" class="btn btn-primary btn-sm" onclick="loadEmailDraft(${escapeHtml(JSON.stringify(lead.id))})">Draft &amp; Preview Email</button>
      </div>

      <div id="emailComposerBox" class="hidden" style="display:grid;gap:8px;">
        <input id="emailSubjectInput" placeholder="Subject" style="width:100%;background:var(--bg-surface);border:1px solid var(--border);border-radius:7px;padding:7px 10px;color:var(--text-main);font:inherit;font-size:13px;">
        <textarea id="emailBodyInput" rows="6" class="draft-textarea"></textarea>
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
          <span id="emailAttachInfo" class="help-text"></span>
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            <a id="openInGmailBtn" class="btn btn-secondary btn-sm" href="#" target="_blank" rel="noopener noreferrer" onclick="updateGmailLink()">Open in Gmail ↗</a>
            <button type="button" class="btn btn-primary btn-sm" id="sendAppEmailBtn" onclick="sendApplicationEmailNow(${escapeHtml(JSON.stringify(lead.id))})">Send Email with Resume</button>
          </div>
        </div>
      </div>
    </section>

    ` : ""}
    <!-- LINKS & FORM ANSWERS -->
    <section class="workbench-section">
      <div class="workbench-head">
        <h4>Posting &amp; Autofill</h4>
        <div style="display:flex;gap:6px;flex-wrap:wrap;">
          ${sourceUrl ? `<a class="btn btn-ghost btn-sm" href="${safeHref(sourceUrl)}" target="_blank" rel="noopener noreferrer">Source Reel ↗</a>` : ""}
          ${lead.forum_url && lead.forum_url !== lead.posting ? `<a class="btn btn-ghost btn-sm" href="${safeHref(lead.forum_url)}" target="_blank" rel="noopener noreferrer">Forum Post ↗</a>` : ""}
          <button type="button" class="btn btn-secondary btn-sm" onclick="promptSetPosting(${escapeHtml(JSON.stringify(lead.id))})">Edit Posting URL</button>
          ${lead.status === "Open" && /^https:\/\/(?:job-boards|boards)\.greenhouse\.io\//i.test(lead.posting) ? `<button type="button" class="btn btn-secondary btn-sm" onclick="saveDraftById(${escapeHtml(JSON.stringify(lead.id))})">Autofill Draft</button>` : ""}
        </div>
      </div>
      ${(lead.candidates || []).length && !lead.posting ? `
        <div class="filter-actions" style="margin-bottom:8px;">
          ${(lead.candidates || []).map((c, cIdx) => `<button type="button" class="btn btn-secondary btn-sm" onclick="useCandidatePostingByIndex(${cIdx})">Use ${escapeHtml(c.title)}</button>`).join("")}
        </div>
      ` : ""}
      ${lead.posting && !/https:\/\/(?:job-boards|boards)\.greenhouse\.io\//i.test(lead.posting) ? '<p class="help-text">Apply on the employer site. This provider supports manual applications.</p>' : ""}
      ${missingQuestions || `<p class="help-text">No Greenhouse form questions pending. Use the buttons above to open or track this posting.</p>`}
    </section>
  `;
  const edit = (action, data) => changeLeadById(lead.id, action, data).catch(err => showToast(err.message));
  for (const [id, field] of [["editJobRole", "role"], ["editJobLocation", "location"]]) {
    document.getElementById(id).onclick = () => {
      const value = prompt("Job " + field, job[field] || "");
      if (value?.trim()) edit(field, {value});
    };
  }
  const review = document.getElementById("reviewLead");
  if (review) review.onclick = () => edit("review", {review_version: lead.review_version, label: document.getElementById("eligibilityDecision").value, value: document.getElementById("reviewEvidence").value});
  const hold = document.getElementById("holdReferral");
  if (hold) hold.onclick = () => edit("referral_first", {value: document.getElementById("waitDays").value});
  const release = document.getElementById("releaseReferral");
  if (release) release.onclick = () => edit("release", {});

}

function renderReferralsInner(lead) {
  const refs = lead.applied || lead.status === "Filed" ? {
    contacts: [], dm_message: "Hi, I applied for " + (lead.job?.role || "the opening") + " at " + (lead.job?.company || "your company") + ". Who would be the right person to follow up with?",
    connection_note: "Hi, I recently applied and would appreciate connecting to follow up."
  } : lead.referrals;
  const rawCompany = (lead.job?.company || "").trim();
  const missingCompany = !rawCompany || /^(?:unknown|unspecified|company unspecified)$/i.test(rawCompany);
  const company = missingCompany ? "" : rawCompany;
  const role = lead.job?.role || "";
  const companyMissingBox = missingCompany ? `
    <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px;">
      <input id="leadCompanyInput" placeholder="Set company name for LinkedIn search (e.g. Stripe)" style="flex:1 1 200px;background:var(--bg-surface);border:1px solid var(--border);border-radius:7px;padding:6px 10px;color:var(--text-main);font:inherit;font-size:12.5px;">
      <button type="button" class="btn btn-secondary btn-sm" onclick="saveLeadCompany(${escapeHtml(JSON.stringify(lead.id))})">Save Company</button>
    </div>
  ` : "";
  const fallbackHrUrl = `https://www.linkedin.com/search/results/people/?keywords=${encodeURIComponent((company ? company + " " : "") + "recruiter OR HR OR talent acquisition")}`;
  const fallbackSrUrl = `https://www.linkedin.com/search/results/people/?keywords=${encodeURIComponent((company ? company + " " : "") + "senior " + role)}`;

  if (!refs) {
    return `
      ${companyMissingBox}
      <p class="help-text" style="margin-bottom:8px;">Click <strong>Find HR &amp; Seniors</strong> to pull LinkedIn contacts${company ? ` at ${escapeHtml(company)}` : ""} and generate a personalized referral message you can copy in one click.</p>
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        <a class="btn btn-secondary btn-sm" href="${fallbackHrUrl}" target="_blank" rel="noopener noreferrer">Search HRs on LinkedIn ↗</a>
        <a class="btn btn-secondary btn-sm" href="${fallbackSrUrl}" target="_blank" rel="noopener noreferrer">Search Seniors on LinkedIn ↗</a>
      </div>
    `;
  }

  const contacts = refs.contacts || [];
  const selectedIdx = typeof refs.selected_index === "number" ? refs.selected_index : 0;
  const contactsHtml = contacts.length
    ? `<div class="contacts-grid">${contacts.map((c, idx) => `
        <div class="contact-card ${idx === selectedIdx ? "active" : ""}" onclick="selectReferralContact(${escapeHtml(JSON.stringify(lead.id))}, ${idx})">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;">
            <span class="contact-name">${escapeHtml(c.name)}</span>
            <span class="pill ${c.category.includes("HR") ? "pill-green" : "pill-blue"}">${escapeHtml(c.category.includes("HR") ? "HR" : "Senior")}</span>
          </div>
          <div class="contact-role">${escapeHtml(c.title || "")}</div>
          <p class="help-text">${escapeHtml([c.relevance, c.confidence && c.confidence + " confidence", c.evidence].filter(Boolean).join(" · "))}</p>
          <div class="contact-links">
            <span class="help-text">${idx === selectedIdx ? "Selected for draft" : "Click to personalize"}</span>
            <a href="${safeHref(c.public_profile || c.linkedin_url)}" target="_blank" rel="noopener noreferrer" onclick="event.stopPropagation()">LinkedIn ↗</a>
          </div>
        </div>
      `).join("")}</div>`
    : `<p class="help-text" style="margin-bottom:8px;">No public indexed profiles returned right now—use the direct LinkedIn search links below and copy the tailored message.</p>`;

  const messageValue = referralMode === "note" ? (refs.connection_note || "") : (refs.dm_message || "");

  return `
    ${companyMissingBox}
    ${contactsHtml}
    <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px;">
      <a class="btn btn-secondary btn-sm" href="${safeHref(refs.hr_search_url || fallbackHrUrl)}" target="_blank" rel="noopener noreferrer">Browse HRs on LinkedIn ↗</a>
      <a class="btn btn-secondary btn-sm" href="${safeHref(refs.seniors_search_url || fallbackSrUrl)}" target="_blank" rel="noopener noreferrer">Browse Seniors on LinkedIn ↗</a>
    </div>
    <div class="draft-box">
      <div class="draft-tabs">
        <div class="status-segmented">
          <button type="button" class="seg-btn ${referralMode === "dm" ? "active" : ""}" onclick="switchReferralMode(${escapeHtml(JSON.stringify(lead.id))}, 'dm')">DM / InMail</button>
          <button type="button" class="seg-btn ${referralMode === "note" ? "active" : ""}" onclick="switchReferralMode(${escapeHtml(JSON.stringify(lead.id))}, 'note')">Connection Note (&lt;300 chars)</button>
        </div>
        <button type="button" class="btn btn-primary btn-sm" onclick="copyReferralDraft()">Copy Message</button>
      </div>
      <textarea id="referralDraftBox" rows="${referralMode === "note" ? 3 : 6}" class="draft-textarea">${escapeHtml(messageValue)}</textarea>
    </div>
  `;
}

async function fetchReferrals(leadId, refresh = false) {
  const btn = document.getElementById("fetchRefsBtn");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Searching LinkedIn…";
  }
  try {
    const res = await jobApi(`/${encodeURIComponent(leadId)}/referrals`, {
      method: "POST",
      body: JSON.stringify({refresh})
    });
    const data = await res.json();
    const lead = queueState?.leads?.find(l => l.id === leadId);
    if (lead) {
      lead.referrals = data;
      renderJobDetail(lead);
    }
  } catch (err) {
    showToast(err.message);
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function selectReferralContact(leadId, index) {
  try {
    const res = await jobApi(`/${encodeURIComponent(leadId)}/referrals`, {
      method: "POST",
      body: JSON.stringify({contact_index: index, refresh: false})
    });
    const data = await res.json();
    const lead = queueState?.leads?.find(l => l.id === leadId);
    if (lead) {
      lead.referrals = data;
      renderJobDetail(lead);
    }
  } catch (err) {
    showToast(err.message);
  }
}

function switchReferralMode(leadId, mode) {
  referralMode = mode;
  const lead = queueState?.leads?.find(l => l.id === leadId);
  if (lead) renderJobDetail(lead);
}

async function copyReferralDraft() {
  const box = document.getElementById("referralDraftBox");
  if (!box) return;
  const text = box.value;
  try {
    await navigator.clipboard.writeText(text);
    showToast("Copied referral message to clipboard!");
  } catch {
    box.select();
    document.execCommand("copy");
    showToast("Copied referral message!");
  }
}

async function saveLeadCompany(leadId) {
  const val = (document.getElementById("leadCompanyInput")?.value || "").trim();
  if (!val) return showToast("Enter a company name first.");
  try {
    await changeLeadById(leadId, "company", {value: val});
    await fetchReferrals(leadId, true);
  } catch (err) {
    showToast(err.message);
  }
}

async function saveLeadEmail(leadId) {
  const value = document.getElementById("leadContactEmail").value.trim();
  try {
    await changeLeadById(leadId, "contact_email", {value});
    showToast("Hiring email saved.");
  } catch (err) {
    showToast(err.message);
  }
}

async function loadEmailDraft(leadId) {
  const composer = document.getElementById("emailComposerBox");
  const emailInput = document.getElementById("leadContactEmail");
  try {
    if (emailInput.value.trim()) {
      await jobApi(`/${encodeURIComponent(leadId)}/edit`, {
        method: "POST",
        body: JSON.stringify({action: "contact_email", value: emailInput.value.trim()})
      });
    }
    const res = await jobApi(`/${encodeURIComponent(leadId)}/email-draft`, {method: "POST"});
    const data = await res.json();
    document.getElementById("emailSubjectInput").value = data.subject || "";
    document.getElementById("emailBodyInput").value = data.body || "";
    document.getElementById("emailAttachInfo").textContent = data.resume_filename
      ? `Attaching: ${data.resume_filename}`
      : "No resume uploaded yet — upload in Resume & Auto tab.";
    composer.classList.remove("hidden");
    updateGmailLink();
  } catch (err) {
    showToast(err.message);
  }
}

function updateGmailLink() {
  const link = document.getElementById("openInGmailBtn");
  if (!link) return;
  const to = (document.getElementById("leadContactEmail")?.value || "").trim();
  const su = (document.getElementById("emailSubjectInput")?.value || "").trim();
  const body = (document.getElementById("emailBodyInput")?.value || "").trim();
  link.href = `https://mail.google.com/mail/?view=cm&fs=1&to=${encodeURIComponent(to)}&su=${encodeURIComponent(su)}&body=${encodeURIComponent(body)}`;
}

async function sendApplicationEmailNow(leadId) {
  const to_email = document.getElementById("leadContactEmail").value.trim();
  const subject = document.getElementById("emailSubjectInput").value.trim();
  const body = document.getElementById("emailBodyInput").value.trim();
  const btn = document.getElementById("sendAppEmailBtn");
  if (!to_email) return showToast("Enter a recipient hiring email first.");
  btn.disabled = true;
  btn.textContent = "Sending…";
  try {
    const res = await jobApi(`/${encodeURIComponent(leadId)}/send-email`, {
      method: "POST",
      body: JSON.stringify({to_email, subject, body})
    });
    const data = await res.json();
    if (data.status === "queued") {
      showToast(data.message || `Queued for GitHub Actions mail runner (${data.to_email}).`);
    } else {
      showToast(`Application emailed to ${data.to_email}!`);
    }
    await loadApplications();
  } catch (err) {
    showToast(err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "Send Email with Resume";
  }
}

async function changeLeadById(leadId, action, data = {}) {
  const response = await jobApi("/" + encodeURIComponent(leadId) + "/edit", {
    method: "POST",
    body: JSON.stringify({action, ...data})
  });
  const result = await response.json();
  await loadApplications();
  if (result.message) showToast(result.message);
}

function quickEditLead(leadId, action) {
  changeLeadById(leadId, action).catch(err => showToast(err.message));
}

function useCandidatePostingByIndex(idx) {
  const lead = queueState?.leads?.find(l => l.id === selectedLeadId);
  const cand = lead?.candidates?.[idx];
  if (lead && cand?.url) {
    changeLeadById(lead.id, "posting", {value: cand.url}).catch(err => showToast(err.message));
  }
}

async function promptQuestionAnswerByIndex(idx) {
  const lead = queueState?.leads?.find(l => l.id === selectedLeadId);
  const q = lead?.questions?.[idx];
  if (!lead || !q) return;
  const current = lead.answers?.[q.label] || queueState?.profile?.[q.label] || "";
  const value = prompt(q.label, current);
  if (!value) return;
  const remember = confirm("Remember this answer for future applications?");
  try { await changeLeadById(lead.id, "answer", {label: q.label, value, remember}); }
  catch (err) { showToast(err.message); }
}

async function promptSetPosting(leadId) {
  const lead = queueState?.leads?.find(l => l.id === leadId);
  const value = prompt("Employer application URL (HTTPS)", lead?.posting || "");
  if (value) {
    try { await changeLeadById(leadId, "posting", {value}); }
    catch (err) { showToast(err.message); }
  }
}

async function markLeadFiled(leadId) {
  const lead = queueState?.leads?.find(l => l.id === leadId);
  const value = prompt("Confirmation reference or note (optional):", lead?.confirmation || "");
  if (value === null) return;
  const resume = lead?.resume || queueState?.resume_file?.filename || "";
  try { await changeLeadById(leadId, "filed", {value, resume_version: resume}); }
  catch (err) { showToast(err.message); }
}

async function promptQuestionAnswer(leadId, label) {
  const lead = queueState?.leads?.find(l => l.id === leadId);
  const current = lead?.answers?.[label] || queueState?.profile?.[label] || "";
  const value = prompt(label, current);
  if (!value) return;
  const remember = confirm("Remember this answer for future applications?");
  try { await changeLeadById(leadId, "answer", {label, value, remember}); }
  catch (err) { showToast(err.message); }
}

function saveDraftById(leadId) {
  const lead = queueState?.leads?.find(l => l.id === leadId);
  if (!lead) return;
  const fields = (lead.questions || []).map(q => ({
    name: q.name,
    label: q.label,
    value: lead.answers?.[q.label] || lead.filled_answers?.[q.label] || queueState?.profile?.[q.label] || ""
  }));
  for (const [label, value] of Object.entries(lead.answers || {})) {
    if (!fields.some(f => f.label === label)) fields.push({label, value});
  }
  downloadBlob(
    new Blob([JSON.stringify({posting: lead.posting, fields}, null, 2)], {type: "application/json"}),
    "application-" + lead.id + ".json"
  );
}

// --- GLOBAL EVENT HANDLERS ---

document.getElementById("extensionDownload").onclick = async () => {
  try {
    const response = await jobApi("/autofill.zip");
    downloadBlob(await response.blob(), "instaclip-autofill.zip");
  } catch (err) { showToast(err.message); }
};

reminders.onsubmit = async e => {
  e.preventDefault();
  try {
    await jobApi("/settings", {
      method: "PUT",
      body: JSON.stringify({
        enabled: reminders.elements.enabled.checked,
        email: reminders.elements.email.value.trim()
      })
    });
    await loadApplications();
    showToast("Schedule & reminder settings saved.");
  } catch (err) { showToast(err.message); }
};

for (const [id, filed] of [["pipelineCsv", false], ["filedCsv", true]]) {
  document.getElementById(id).onclick = async () => {
    try {
      const res = await jobApi("/export.csv?filed=" + filed);
      downloadBlob(await res.blob(), (filed ? "Filed applications" : "Pipeline") + ".csv");
    } catch (err) { showToast(err.message); }
  };
}

document.getElementById("publishSheet").onclick = async () => {
  try { await jobApi("/sheet", {method: "POST"}); showToast("Google Sheet updated."); }
  catch (err) { showToast(err.message); }
};

document.getElementById("browserPrompt").onclick = async () => {
  if (!currentUser || !("Notification" in window)) return showToast("Browser notifications unavailable here.");
  if (!queueState?.enabled) return showToast("Enable daily reminders first.");
  const permission = await Notification.requestPermission();
  if (permission === "granted") {
    localStorage.setItem("jobPrompt:" + currentUser.id, "on");
    showToast("Browser reminders enabled.");
    pollMorning();
  } else showToast("Allow notifications in browser settings.");
};

async function pollMorning() {
  const token = authToken;
  if (!token || !currentUser) return;
  try {
    const data = await (await jobApi("/morning")).json();
    if (token !== authToken || !queueState) return;
    updateReminderStatus(data);
    if (!data.enabled || !data.day) return;
    document.getElementById("dailyDigest").textContent = data.digest;
    const key = "jobPrompt:" + currentUser.id;
    const day = new Intl.DateTimeFormat("sv-SE", {timeZone: "Asia/Kolkata"}).format(new Date());
    if (day === data.day && localStorage.getItem(key) === "on" && localStorage.getItem(key + ":last") !== day &&
        "Notification" in window && Notification.permission === "granted") {
      const notification = new Notification("Your InstaClip job reminders", {body: data.digest.split("\n")[0], tag: "instaclip-jobs"});
      notification.onclick = () => { window.focus(); switchWorkspaceTab("jobs"); };
      localStorage.setItem(key + ":last", day);
    }
  } catch { /* retry next interval */ }
}
setInterval(pollMorning, 60000);

document.getElementById("jobFilter").onchange = renderApplicationList;
leadQuery.oninput = renderApplicationList;
leadStatus.onchange = renderApplicationList;

applicantForm.addEventListener("submit", async event => {
  event.preventDefault();
  const saveButton = document.getElementById("profileSave");
  const status = document.getElementById("profileMessage");
  saveButton.disabled = true;
  status.textContent = "Saving…";
  try {
    const fields = new FormData(applicantForm);
    const profile = Object.fromEntries((queueState?.profile_fields || []).map(key => [key, fields.get("profile_" + key) || ""]));
    await jobApi("/profile", {
      method: "PUT",
      body: JSON.stringify({
        profile,
        lever_boards: String(fields.get("lever_boards")).split(",").map(s => s.trim()).filter(Boolean),
        ashby_boards: String(fields.get("ashby_boards")).split(",").map(s => s.trim()).filter(Boolean),
        disabled_sources: queueState.feed_names.filter(name => !fields.getAll("feed").includes(name)),
        retention_days: Number(fields.get("retention_days")),
        telegram_matches: fields.has("telegram_matches"),
        email_recipient: fields.get("email_recipient") || "",
        boards: String(fields.get("boards") || "").split(",").map(s => s.trim()).filter(Boolean),
        career_sites: String(fields.get("career_sites") || "").split(/[\n,]+/).map(s => s.trim()).filter(Boolean),
        role: fields.get("role") || "",
        skills: fields.get("skills") || "",
        location: fields.get("location") || "",
        forums_enabled: fields.has("forums_enabled"),
        himalayas_enabled: fields.has("himalayas_enabled"),
        submit: fields.has("auto_submit"),
        auto_email_apply: fields.has("auto_email_apply"),
        smtp_host: fields.get("smtp_host") || "",
        smtp_port: Number(fields.get("smtp_port") || 587),
        smtp_user: fields.get("smtp_user") || "",
        smtp_password: fields.get("smtp_password") || "",
        smtp_from: fields.get("smtp_user") || "",
      })
    });
    status.textContent = "Saved!";
    await loadApplications();
    showToast("Profile & automation rules saved.");
  } catch (err) {
    status.textContent = err.message;
  } finally {
    saveButton.disabled = false;
  }
});

function displayDiscovery(run) {
  clearTimeout(discoveryTimer);
  const button = document.getElementById("discoverJobs");
  const status = document.getElementById("discoveryStatus");
  button.disabled = run.status === "running";
  if (run.status === "running") {
    status.textContent = "Crawling job forums, ATS boards, and career pages…";
    status.classList.remove("hidden");
    const token = authToken;
    discoveryTimer = setTimeout(async () => {
      try {
        const latest = await (await jobApi("/discovery")).json();
        if (token !== authToken) return;
        displayDiscovery(latest);
        if (latest.status === "done") await loadApplications();
      } catch (err) {
        if (token === authToken) {
          status.textContent = err.message;
          status.classList.remove("hidden");
          button.disabled = false;
        }
      }
    }, 3000);
  } else if (run.status === "done") {
    status.textContent = `${run.added} new matches found · Indexed ${run.career_indexed} openings across ${run.forums_checked} job forums` +
      (run.unavailable?.length ? ` · Unavailable: ${run.unavailable.join(", ")}` : "");
    status.classList.remove("hidden");
  } else if (run.message) {
    status.textContent = run.message;
    status.classList.remove("hidden");
  } else {
    status.textContent = "";
    status.classList.add("hidden");
  }
}

document.getElementById("discoverJobs").onclick = async event => {
  const button = event.currentTarget;
  const prefs = queueState?.automation || {};
  const hasMissingReel = (queueState?.leads || []).some(l => l.status === "Open" && !l.posting);
  if (!prefs.boards?.length && !prefs.career_sites?.length && !prefs.role && !prefs.skills && !queueState?.profile?.Resume && !hasMissingReel) {
    switchWorkspaceTab("automation");
    return showToast("Upload your resume or enter a target role/skills first.");
  }
  button.disabled = true;
  try {
    displayDiscovery(await (await jobApi("/discovery", {method: "POST"})).json());
  } catch (err) {
    button.disabled = false;
    showToast(err.message);
  }
};
