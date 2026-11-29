const panel = document.getElementById("applications");
const reminders = document.getElementById("reminderForm");
const appList = document.getElementById("applicationList");
let queueState = null;
let jobRequest = 0;

async function jobApi(path = "", options = {}) {
  const response = await fetch("/api/applications" + path, {
    ...options, headers: {Authorization: "Bearer " + authToken, "Content-Type": "application/json"}
  });
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(typeof error.detail === "string" ? error.detail : "Application queue request failed.");
  }
  return response;
}

function resetApplications() {
  jobRequest++;
  queueState = null;
  appList.replaceChildren();
  reminders.reset();
  panel.open = false;
  for (const id of ["dailyDigest", "dueCount", "deliveryState"]) document.getElementById(id).textContent = "";
}

async function loadApplications() {
  const request = ++jobRequest;
  try {
    const state = await (await jobApi()).json();
    if (request !== jobRequest) return;
    queueState = state;
    reminders.elements.enabled.checked = state.enabled;
    reminders.elements.email.value = state.email;
    document.getElementById("dueCount").textContent = state.due + " to review";
    document.getElementById("scheduleHelp").textContent = "11 PM inbox sync · 9 AM digest · India time. " +
      (state.smtp_ready ? "Enter your email for a reminder outside the app." : "Email needs server setup. Your digest is available here.");
    document.getElementById("dailyDigest").textContent = state.digest || "Your first digest appears after the morning run.";
    document.getElementById("deliveryState").textContent = [state.delivery, state.sync, state.sheet_note].filter(Boolean).join(" ");
    document.getElementById("publishSheet").classList.toggle("hidden", !state.sheet);
    appList.replaceChildren(...state.leads.map(applicationCard));
    if (!state.leads.length) appList.textContent = "Sync your inbox or add a job reel to start your queue.";
    if (location.hash === "#applications") panel.open = true;
  } catch (error) {
    if (request === jobRequest) document.getElementById("deliveryState").textContent = error.message;
  }
}

function node(tag, text) {
  const el = document.createElement(tag);
  el.textContent = text;
  return el;
}

function actionButton(text, fn) {
  const el = node("button", text);
  el.type = "button";
  el.className = "btn btn-secondary btn-sm";
  el.onclick = async () => {
    el.disabled = true;
    try { await fn(); } catch (err) { showToast(err.message); } finally { el.disabled = false; }
  };
  return el;
}

function externalLink(text, url) {
  const a = node("a", text);
  a.href = url;
  a.target = "_blank";
  a.rel = "noopener noreferrer";
  a.className = "reel-link-btn";
  return a;
}

async function changeLead(lead, action, data = {}) {
  const response = await jobApi("/" + encodeURIComponent(lead.id) + "/edit", {
    method: "POST", body: JSON.stringify({action, ...data})
  });
  const result = await response.json();
  await loadApplications();
  if (result.message) showToast(result.message);
}

function downloadBlob(blob, filename) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function saveDraft(lead) {
  const fields = lead.questions.map(q => ({name: q.name, label: q.label,
    value: lead.answers[q.label] || queueState.profile[q.label] || ""}));
  for (const [label, value] of Object.entries(lead.answers)) {
    if (!fields.some(f => f.label === label)) fields.push({label, value});
  }
  downloadBlob(new Blob([JSON.stringify({posting: lead.posting, fields}, null, 2)],
    {type: "application/json"}), "application-" + lead.id + ".json");
}

document.getElementById("extensionDownload").onclick = async () => {
  try {
    const response = await jobApi("/autofill.zip");
    downloadBlob(await response.blob(), "instaclip-autofill.zip");
  } catch (err) { showToast(err.message); }
};

function applicationCard(lead) {
  const card = document.createElement("details");
  const job = lead.job;
  const title = [job.company, job.role].filter(Boolean).join(" · ") || "Job opportunity";
  const summary = node("summary", title + " — " + lead.action);
  card.append(summary);
  if (lead.snooze && lead.status === "Open") card.append(node("p", "Reminder from " + lead.snooze));
  card.append(node("p", [job.location, job.deadline && "Deadline " + job.deadline, job.how_to_apply].filter(Boolean).join(" · ")));
  const links = node("div", "");
  links.className = "filter-actions";
  links.append(externalLink("Source reel", Object.values(lead.sources)[0]));
  if (lead.posting) links.append(externalLink("Open employer posting", lead.posting));
  else links.append(externalLink("Find employer posting", "https://www.google.com/search?q=" + encodeURIComponent(title + " careers apply")));
  for (const c of lead.candidates || []) links.append(actionButton("Use " + c.title, () => changeLead(lead, "posting", {value: c.url})));
  card.append(links);
  if (lead.status !== "Open" && lead.status !== "Check confirmation") {
    card.append(node("p", [lead.applied, lead.confirmation].filter(Boolean).join(" · ")),
      actionButton("Reopen", () => changeLead(lead, "resume")));
    return card;
  }
  const controls = node("div", "");
  controls.className = "filter-actions";
  controls.append(actionButton("Set posting link", async () => {
    const value = prompt("Employer application URL", lead.posting);
    if (value) await changeLead(lead, "posting", {value});
  }));
  const answer = async (label) => {
    if (!label) return;
    const value = prompt(label, lead.answers[label] || queueState.profile[label] || "");
    if (!value) return;
    const remember = confirm("Remember this answer for future applications? Cancel saves it only for this job.");
    await changeLead(lead, "answer", {label, value, remember});
  };
  for (const q of lead.questions) {
    const val = lead.answers[q.label] || queueState.profile[q.label];
    const line = node("p", q.label + (q.required ? " (required)" : "") + (val ? " · Answer saved " : " "));
    if (q.options.length) line.append(node("small", q.options.join(" / ") + " "));
    line.append(actionButton(val ? "Edit answer" : "Answer", () => answer(q.label)));
    card.append(line);
  }
  for (const label of Object.keys(lead.answers)) {
    if (!lead.questions.some(q => q.label === label)) card.append(actionButton("Edit " + label, () => answer(label)));
  }
  controls.append(actionButton("Add an answer", () => answer(prompt("Question or field label"))));
  if (lead.posting) controls.append(actionButton("Download autofill draft", () => saveDraft(lead)));
  controls.append(actionButton("Remind tomorrow", () => changeLead(lead, "snooze")),
    actionButton("Mark as filed", async () => {
      const value = prompt("After the employer confirms submission, enter the reference or leave blank. Cancel to go back.");
      if (value === null) return;
      const resume = prompt("Résumé version used (optional)", lead.resume);
      if (resume !== null) await changeLead(lead, "filed", {value, resume_version: resume});
    }), actionButton("Check confirmation", () => changeLead(lead, "check")),
    actionButton("Skip", () => changeLead(lead, "skip")));
  card.append(controls);
  return card;
}

reminders.onsubmit = async e => {
  e.preventDefault();
  try {
    await jobApi("/settings", {method: "PUT", body: JSON.stringify({
      enabled: reminders.elements.enabled.checked, email: reminders.elements.email.value.trim()
    })});
    await loadApplications();
    showToast("Reminder settings saved.");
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

const browserPrompt = document.getElementById("browserPrompt");
browserPrompt.onclick = async () => {
  if (!currentUser || !("Notification" in window)) return showToast("Browser notifications are unavailable here. You can use email.");
  if (!queueState?.enabled) return showToast("Enable daily reminders and save them first.");
  const permission = await Notification.requestPermission();
  if (permission === "granted") {
    localStorage.setItem("jobPrompt:" + currentUser.id, "on");
    showToast("Browser reminders enabled while InstaClip is open.");
    pollMorning();
  } else showToast("Enable notifications in your browser settings or use email.");
};

async function pollMorning() {
  const token = authToken;
  if (!token || !currentUser) return;
  try {
    const data = await (await jobApi("/morning")).json();
    if (token !== authToken || !data.enabled || !data.day) return;
    document.getElementById("dailyDigest").textContent = data.digest;
    document.getElementById("deliveryState").textContent = [data.delivery, queueState?.sync].filter(Boolean).join(" ");
    const key = "jobPrompt:" + currentUser.id;
    const day = new Intl.DateTimeFormat("sv-SE", {timeZone:"Asia/Kolkata"}).format(new Date());
    if (day === data.day && localStorage.getItem(key) === "on" && localStorage.getItem(key + ":last") !== day &&
        "Notification" in window && Notification.permission === "granted") {
      const notification = new Notification("Your InstaClip job reminders", {body:data.digest.split("\n")[0], tag:"instaclip-jobs"});
      notification.onclick = () => { window.focus(); panel.open = true; panel.scrollIntoView(); };
      localStorage.setItem(key + ":last", day);
    }
  } catch { /* The next poll retries when the server is available. */ }
}
setInterval(pollMorning, 60000);
