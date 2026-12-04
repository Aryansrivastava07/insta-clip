// InstaClip Frontend Client
let authToken = localStorage.getItem("instaclip_token");
let currentUser = null;
let activeTag = null;
let searchTimeout = null;
let reelRequest = 0;
let currentAuthMode = "login";
let deferredInstallPrompt = null;
let activeWorkspaceTab = "jobs";

// --- INITIALIZATION ---
document.addEventListener("DOMContentLoaded", () => {
  captureIncomingShareParams();
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  }
  window.addEventListener("beforeinstallprompt", event => {
    event.preventDefault();
    deferredInstallPrompt = event;
  });

  if (authToken) {
    verifySession();
  } else {
    showAuthOverlay();
  }
});

function switchWorkspaceTab(tab) {
  if (!["jobs", "library", "automation"].includes(tab)) tab = "jobs";
  activeWorkspaceTab = tab;
  for (const el of document.querySelectorAll(".workspace-view")) {
    el.classList.toggle("hidden", el.id !== `view-${tab}`);
  }
  for (const btn of document.querySelectorAll(".nav-tab")) {
    btn.classList.toggle("active", btn.dataset.tab === tab);
  }
  if (tab === "library" && authToken) { loadReels(); loadTags(); }
  if (tab === "automation" && typeof collectorRefresh === "function") {
    collectorRefresh();
  }
}

function captureIncomingShareParams() {
  const params = new URLSearchParams(window.location.search);
  const url = (params.get("share_url") || "").trim();
  const text = (params.get("share_text") || "").trim();
  const title = (params.get("share_title") || "").trim();
  if (url || text || title) {
    sessionStorage.setItem("instaclip_pending_share", JSON.stringify({ url, text, title }));
    const cleanUrl = window.location.pathname + window.location.hash;
    window.history.replaceState({}, document.title, cleanUrl);
  }
}

async function handlePendingShare() {
  const raw = sessionStorage.getItem("instaclip_pending_share");
  if (!raw || !authToken) return;
  sessionStorage.removeItem("instaclip_pending_share");
  let payload;
  try {
    payload = JSON.parse(raw);
  } catch {
    return;
  }
  showToast("Indexing shared content…");
  try {
    const res = await fetch("/api/reels/index-shared", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "Authorization": `Bearer ${authToken}`
      },
      body: JSON.stringify(payload)
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Could not index shared content");
    showToast(data.message || "Shared content indexed!");
    loadTags();
    loadReels();
    loadApplications();
  } catch (err) {
    showToast("Share failed: " + err.message);
  }
}

async function installPwa() {
  if (deferredInstallPrompt) {
    deferredInstallPrompt.prompt();
    await deferredInstallPrompt.userChoice.catch(() => null);
    deferredInstallPrompt = null;
    return;
  }
  showToast("Open your browser menu (⋮ or Share) and choose 'Add to Home screen' / 'Install app' to enable Instagram Share Sheet.");
}

// --- AUTH HANDLING ---
function showAuthOverlay() {
  document.getElementById("authOverlay").classList.remove("hidden");
  document.getElementById("appContainer").classList.add("hidden");
}

function hideAuthOverlay() {
  document.getElementById("authOverlay").classList.add("hidden");
  document.getElementById("appContainer").classList.remove("hidden");
}

function switchAuthTab(mode) {
  currentAuthMode = mode;
  const tabLogin = document.getElementById("tabLogin");
  const tabRegister = document.getElementById("tabRegister");
  const submitBtn = document.getElementById("authSubmitBtn");
  const errorBox = document.getElementById("authError");

  errorBox.classList.add("hidden");

  if (mode === "login") {
    tabLogin.classList.add("active");
    tabRegister.classList.remove("active");
    submitBtn.querySelector(".btn-text").textContent = "Sign In";
  } else {
    tabRegister.classList.add("active");
    tabLogin.classList.remove("active");
    submitBtn.querySelector(".btn-text").textContent = "Create Account";
  }
}

async function handleAuthSubmit(event) {
  event.preventDefault();
  const username = document.getElementById("authUsername").value.trim();
  const password = document.getElementById("authPassword").value;
  const submitBtn = document.getElementById("authSubmitBtn");
  const errorBox = document.getElementById("authError");

  submitBtn.querySelector(".btn-text").classList.add("hidden");
  submitBtn.querySelector(".spinner").classList.remove("hidden");
  submitBtn.disabled = true;
  errorBox.classList.add("hidden");

  const endpoint = currentAuthMode === "login" ? "/api/auth/login" : "/api/auth/register";

  try {
    const res = await fetch(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, password })
    });

    const data = await res.json();
    if (!res.ok) {
      throw new Error(data.detail || "Authentication failed");
    }

    authToken = data.token;
    localStorage.setItem("instaclip_token", authToken);
    await verifySession();
  } catch (err) {
    errorBox.textContent = err.message;
    errorBox.classList.remove("hidden");
  } finally {
    submitBtn.querySelector(".btn-text").classList.remove("hidden");
    submitBtn.querySelector(".spinner").classList.add("hidden");
    submitBtn.disabled = false;
  }
}

async function verifySession() {
  try {
    const res = await fetch("/api/auth/me", {
      headers: { "Authorization": `Bearer ${authToken}` }
    });
    if (!res.ok) throw new Error("Invalid token");

    currentUser = await res.json();
    hideAuthOverlay();
    updateUserStatusUI();
    if (/^#applications(?:\/|$)/.test(location.hash)) {
      switchWorkspaceTab("jobs");
    } else {
      switchWorkspaceTab(activeWorkspaceTab);
    }
    loadApplications();
    loadTags();
    loadReels();
    handlePendingShare();
  } catch (err) {
    logout();
  }
}

function logout() {
  localStorage.removeItem("instaclip_token");
  if (typeof resetCollector === "function") resetCollector();
  if (typeof resetApplications === "function") resetApplications();
  authToken = null;
  currentUser = null;
  showAuthOverlay();
}

function updateUserStatusUI() {
  const badge = document.getElementById("igStatusBadge");
  if (!badge || !currentUser) return;

  const telegram = Boolean(currentUser.telegram_collector);
  badge.className = "status-pill status-connected";
  badge.querySelector(".status-text").textContent = telegram ? "Telegram + PWA" : "PWA Ready";
}

function toggleFiltersDrawer() {
  const form = document.getElementById("jobFilters");
  const btn = document.getElementById("toggleFiltersBtn");
  const isHidden = form.classList.toggle("hidden");
  btn.textContent = isHidden ? "Filters ▾" : "Filters ▴";
}

// --- DATA FETCHING & RENDERING ---

async function loadReels(query = document.getElementById("searchInput").value.trim()) {
  if (!document.getElementById("jobFilters").reportValidity()) return;
  const request = ++reelRequest;
  const grid = document.getElementById("reelsGrid");
  const emptyState = document.getElementById("emptyState");
  const reelsCount = document.getElementById("reelsCount");

  const params = new URLSearchParams({q: query});
  if (activeTag) params.set("tag", activeTag);
  if (document.getElementById("jobsOnly").checked) params.set("jobs_only", "true");
  for (const [key, value] of new FormData(document.getElementById("jobFilters"))) {
    if (value.trim()) params.set(key, value.trim());
  }

  try {
    const res = await fetch(`/api/reels?${params}`, {
      headers: { "Authorization": `Bearer ${authToken}` }
    });
    const data = await res.json();
    if (request !== reelRequest) return;
    if (!res.ok) throw new Error(data.detail || "Request failed");
    const reels = data.results || [];

    reelsCount.textContent = data.total || reels.length;

    if (reels.length === 0) {
      grid.innerHTML = "";
      const company = params.get("company");
      let hint = company ? `No library jobs match “${company}” with these filters.` : "Try Find matching jobs, clear your filters, or share a link.";
      if (params.has("posted_from") || params.has("posted_to")) hint += " Only reels with known post dates appear in a date range.";
      document.getElementById("emptyHint").textContent = hint;
      emptyState.classList.remove("hidden");
      return;
    }

    emptyState.classList.add("hidden");
    grid.innerHTML = reels.map(renderReelCard).join("");
  } catch (err) {
    if (request !== reelRequest) return;
    grid.replaceChildren();
    reelsCount.textContent = "0";
    emptyState.classList.remove("hidden");
    document.getElementById("emptyHint").textContent = "The reels could not be loaded. Apply your filters again to retry.";
    showToast("Error loading reels: " + err.message);
  }
}

function resetFilters() {
  clearTimeout(searchTimeout);
  document.getElementById("jobFilters").reset();
  validateDateRange();
  document.getElementById("searchInput").value = "";
  document.getElementById("clearSearchBtn").classList.add("hidden");
  clearTagFilter();
}

function validateDateRange() {
  const fields = document.getElementById("jobFilters").elements;
  fields.posted_to.min = fields.posted_from.value;
}

async function refreshDates(button) {
  button.disabled = true;
  button.textContent = "Fetching dates…";
  try {
    const res = await fetch("/api/reels/refresh-dates", {method: "POST", headers: {Authorization: `Bearer ${authToken}`}});
    if (!res.ok) throw new Error("Could not fetch post dates. Please try again.");
    const data = await res.json();
    showToast(`${data.updated} post dates added. ${data.unavailable} unavailable.`);
    await loadReels();
  } catch (err) {
    showToast(err.message);
  } finally {
    button.disabled = false;
    button.textContent = "Fetch missing post dates";
  }
}

let activePreviewCode = "";
let activePreviewMode = "video";

function stopReelPreview() {
  const video = document.getElementById("previewVideo");
  const frame = document.getElementById("previewFrame");
  const loader = document.getElementById("previewLoader");
  video.pause();
  video.removeAttribute("src");
  video.load();
  video.classList.add("hidden");
  frame.removeAttribute("src");
  frame.classList.add("hidden");
  loader.classList.add("hidden");
  activePreviewCode = "";
}

function showEmbedPreview(code) {
  activePreviewMode = "embed";
  const video = document.getElementById("previewVideo");
  const frame = document.getElementById("previewFrame");
  const loader = document.getElementById("previewLoader");
  const modeBtn = document.getElementById("previewModeBtn");
  video.pause();
  video.classList.add("hidden");
  loader.classList.add("hidden");
  frame.src = `https://www.instagram.com/reel/${encodeURIComponent(code)}/embed/captioned/`;
  frame.classList.remove("hidden");
  modeBtn.textContent = "Use video player";
}

function showVideoPreview(code) {
  activePreviewMode = "video";
  const video = document.getElementById("previewVideo");
  const frame = document.getElementById("previewFrame");
  const loader = document.getElementById("previewLoader");
  const modeBtn = document.getElementById("previewModeBtn");
  frame.removeAttribute("src");
  frame.classList.add("hidden");
  video.classList.add("hidden");
  loader.classList.remove("hidden");
  modeBtn.textContent = "Use IG embed";

  video.oncanplay = () => {
    if (activePreviewCode !== code || activePreviewMode !== "video") return;
    loader.classList.add("hidden");
    video.classList.remove("hidden");
    video.play().catch(() => {});
  };
  video.onerror = () => {
    if (activePreviewCode !== code || activePreviewMode !== "video") return;
    showEmbedPreview(code);
  };
  video.src = `/api/reels/${encodeURIComponent(code)}/video?token=${encodeURIComponent(authToken || "")}`;
}

function switchPreviewMode() {
  if (!activePreviewCode) return;
  if (activePreviewMode === "video") {
    showEmbedPreview(activePreviewCode);
  } else {
    showVideoPreview(activePreviewCode);
  }
}

function openReelPreview(code) {
  if (!/^[A-Za-z0-9_-]+$/.test(code)) return;
  activePreviewCode = code;
  const url = `https://www.instagram.com/reel/${code}/`;
  document.getElementById("previewLink").href = url;
  document.getElementById("reelPreview").showModal();
  showVideoPreview(code);
}

function renderJob(job, reelId) {
  if (!job) return "";
  const meta = [job.location, job.work_mode, job.skills, job.deadline].filter(Boolean).join(" · ");
  return `<section class="job-details">
    <strong>${escapeHtml(job.role || "Job Opening")}${job.company ? " · " + escapeHtml(job.company) : ""}</strong>
    ${meta ? `<div>${escapeHtml(meta)}</div>` : ""}
    <div style="margin-top:6px;">
      <button type="button" class="btn btn-secondary btn-sm" data-id="${escapeHtml(reelId)}" onclick="openJobForReel(this.dataset.id)">Open in Jobs →</button>
    </div>
  </section>`;
}

function openJobForReel(reelId) {
  switchWorkspaceTab("jobs");
  if (typeof selectLeadBySource === "function") {
    selectLeadBySource(reelId);
  }
}

async function retryTranscript(button) {
  const prev = button.textContent;
  button.disabled = true;
  button.textContent = "Re-indexing…";
  try {
    const res = await fetch(`/api/reels/${encodeURIComponent(button.dataset.code)}/retry-transcript`, {
      method: "POST", headers: {Authorization: `Bearer ${authToken}`}
    });
    const result = await res.json();
    if (!res.ok) throw new Error(result.detail || "Could not re-index reel.");
    await loadReels();
    loadTags();
    loadApplications();
    if (result.missing?.length) {
      const fields = result.missing.map(field => field === "transcript" ? "speech" : "on-screen text");
      showToast(`Still missing ${fields.join(" and ")}. Choose Upload MP4 to retry.`);
    } else {
      showToast("Reel analysis updated.");
    }
  } catch (err) {
    showToast(err.message);
  } finally {
    button.disabled = false;
    button.textContent = prev;
  }
}

async function downloadReel(button) {
  const code = button.dataset.code;
  button.disabled = true;
  try {
    const res = await fetch(`/api/reels/${encodeURIComponent(code)}/video`, {
      headers: {Authorization: `Bearer ${authToken}`}
    });
    if (!res.ok) throw new Error((await res.json()).detail || "Download failed.");
    downloadBlob(await res.blob(), code + ".mp4");
  } catch (error) {
    showToast(error.message);
  } finally {
    button.disabled = false;
  }
}

function formatLinkLabel(url) {
  try {
    const parsed = new URL(url);
    return parsed.hostname.replace(/^www\./, "") + (parsed.pathname && parsed.pathname !== "/" ? parsed.pathname.slice(0, 22) : "");
  } catch {
    return url.slice(0, 32);
  }
}

async function readReelFile(input) {
  const file = input.files[0];
  if (!file) return;
  if (file.size > 64 * 1024 * 1024) {
    input.value = "";
    return showToast("Choose an MP4 smaller than 64 MiB.");
  }
  const button = input.previousElementSibling;
  button.disabled = true;
  button.textContent = "Reading…";
  try {
    const res = await fetch("/api/reels/" + encodeURIComponent(input.dataset.code) + "/media-text", {
      method: "POST", headers: {Authorization: "Bearer " + authToken, "Content-Type": "video/mp4"}, body: file
    });
    const result = await res.json();
    if (!res.ok) throw new Error(result.detail || "Video extraction failed.");
    await loadReels();
    loadApplications();
    showToast(result.updated.length ? "Updated " + result.updated.map(k => k.replaceAll("_", " ")).join(" and ") : "Kept the existing text.");
  } catch (err) { showToast(err.message); }
  finally {
    input.value = "";
    button.disabled = false;
    button.textContent = "Upload MP4";
  }
}

function renderReelCard(reel) {
  if (reel.kind === "crawler_job") {
    return `<article class="reel-card">
      <div class="reel-header"><a class="creator-badge" href="${safeHref(reel.source_url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(reel.source)}</a>
        <span class="post-date">${escapeHtml(reel.posted_on || "")}</span></div>
      ${renderJob(reel.job, reel.reel_id)}
      ${reel.summary ? `<p class="reel-summary-box">${escapeHtml(reel.summary)}</p>` : ""}
      <div class="reel-footer"><a class="reel-link-btn" href="${safeHref(reel.reel_url)}" target="_blank" rel="noopener noreferrer">Open job posting</a></div>
    </article>`;
  }
  const [screenText, ...webSections] = (reel.on_screen_text || "").split(/(?:^|\n)Related web context:\s*/i);
  const legacyLinks = /^Links:/i.test(screenText);
  const webContext = (legacyLinks ? [screenText, ...webSections] : webSections).join("\n").trim();
  const transcript = (reel.transcript || "").startsWith("Transcript unavailable (AI processing error")
    ? "Transcript unavailable for this reel yet." : reel.transcript;
  const scorePercent = reel.score && reel.score > 0 ? Math.round(reel.score * 100) : null;
  const tagsHtml = (reel.tags || []).slice(0, 5)
    .map(t => `<span class="card-tag" data-tag="${escapeHtml(t)}" onclick="selectTag(this.dataset.tag)">#${escapeHtml(t)}</span>`)
    .join("");
  const linksHtml = (reel.links || []).slice(0, 3)
    .map(u => `<a class="link-chip" href="${escapeHtml(u)}" target="_blank" rel="noopener noreferrer">${escapeHtml(formatLinkLabel(u))}</a>`)
    .join("");
  const isIgReel = !String(reel.reel_id || "").startsWith("share-") && /^[A-Za-z0-9_-]+$/.test(reel.reel_id || "");
  const rawCreator = (reel.creator_username || "creator").trim();
  const handleValid = /^[A-Za-z0-9_.]+$/.test(rawCreator) && rawCreator !== "shared" && rawCreator !== "unknown";
  const creatorHref = handleValid ? `https://instagram.com/${encodeURIComponent(rawCreator)}` : (reel.reel_url || "#");

  const combinedNotes = [
    transcript ? `Transcript:\n${transcript}` : "",
    (!legacyLinks && screenText.trim()) ? `On-screen text:\n${screenText.trim()}` : "",
    webContext ? `Web context:\n${webContext}` : ""
  ].filter(Boolean).join("\n\n");

  return `
    <div class="reel-card" id="card-${escapeHtml(reel.reel_id)}">
      <div class="reel-header">
        <a href="${escapeHtml(creatorHref)}" target="_blank" rel="noopener noreferrer" class="creator-badge">
          <span>${handleValid ? "@" + escapeHtml(rawCreator) : escapeHtml(rawCreator)}</span>
        </a>
        <span class="post-date">${reel.posted_on ? escapeHtml(reel.posted_on) : ""}${scorePercent ? ` · ${scorePercent}%` : ""}</span>
      </div>

      ${renderJob(reel.job, reel.reel_id)}
      <div class="reel-summary-box">${escapeHtml(reel.summary || "No summary available")}</div>

      ${linksHtml ? `<div class="reel-links">${linksHtml}</div>` : ""}

      ${combinedNotes ? `
        <details class="subtle-details">
          <summary>Transcript &amp; Notes</summary>
          <div class="details-content">${escapeHtml(combinedNotes)}</div>
        </details>
      ` : ""}

      ${tagsHtml ? `<div class="reel-tags">${tagsHtml}</div>` : ""}

      <div class="reel-footer">
        ${isIgReel ? `<button type="button" class="btn btn-secondary btn-sm" data-code="${escapeHtml(reel.reel_id)}" onclick="openReelPreview(this.dataset.code)">Watch</button>` : ""}
        ${isIgReel ? `<button type="button" class="btn btn-ghost btn-sm" data-code="${escapeHtml(reel.reel_id)}" onclick="retryTranscript(this)">Re-index</button>` : ""}
        ${isIgReel ? `<button type="button" class="btn btn-ghost btn-sm" onclick="this.nextElementSibling.click()">Upload MP4</button><input type="file" accept="video/mp4" class="hidden" data-code="${escapeHtml(reel.reel_id)}" onchange="readReelFile(this)">` : ""}
        <a href="${escapeHtml(reel.reel_url)}" target="_blank" rel="noopener noreferrer" class="reel-link-btn">Open ↗</a>
        <button class="delete-btn" onclick="deleteReel('${escapeHtml(reel.reel_id)}')" title="Delete">✕</button>
      </div>
    </div>
  `;
}

async function loadTags() {
  const container = document.getElementById("tagsContainer");
  try {
    const res = await fetch("/api/tags", {
      headers: { "Authorization": `Bearer ${authToken}` }
    });
    const data = await res.json();
    const tags = data.tags || [];

    if (tags.length === 0) {
      container.innerHTML = "";
      return;
    }

    container.innerHTML = tags.map(t => `
      <button class="tag-pill ${activeTag === t.tag ? 'active' : ''}" data-tag="${escapeHtml(t.tag)}" onclick="selectTag(this.dataset.tag)">
        #${escapeHtml(t.tag)} (${t.count})
      </button>
    `).join("");
  } catch (err) {
    console.error("Failed to load tags", err);
  }
}

function selectTag(tag) {
  if (activeTag === tag) {
    clearTagFilter();
    return;
  }
  activeTag = tag;
  const filterBadge = document.getElementById("activeFilterBadge");
  const filterName = document.getElementById("filterName");

  filterName.textContent = tag;
  filterBadge.classList.remove("hidden");

  loadTags();
  loadReels(document.getElementById("searchInput").value.trim());
}

function clearTagFilter() {
  activeTag = null;
  document.getElementById("activeFilterBadge").classList.add("hidden");
  loadTags();
  loadReels(document.getElementById("searchInput").value.trim());
}

// --- SEARCH HANDLING ---
function debounceSearch() {
  clearTimeout(searchTimeout);
  const input = document.getElementById("searchInput");
  const clearBtn = document.getElementById("clearSearchBtn");

  if (input.value.trim().length > 0) {
    clearBtn.classList.remove("hidden");
  } else {
    clearBtn.classList.add("hidden");
  }

  searchTimeout = setTimeout(() => {
    loadReels(input.value.trim());
  }, 250);
}

function clearSearch() {
  const input = document.getElementById("searchInput");
  input.value = "";
  document.getElementById("clearSearchBtn").classList.add("hidden");
  loadReels("");
}

// --- ACTIONS ---

async function submitManualReel() {
  const input = document.getElementById("manualReelUrl");
  const notesInput = document.getElementById("manualJobNotes");
  const url = input.value.trim();
  const text = notesInput ? notesInput.value.trim() : "";
  const btn = document.getElementById("addReelBtn");
  const msgBox = document.getElementById("addMsg");

  if (!url && !text) return;

  btn.querySelector(".btn-text").classList.add("hidden");
  btn.querySelector(".spinner").classList.remove("hidden");
  btn.disabled = true;
  msgBox.classList.add("hidden");

  try {
    const res = await fetch("/api/reels/index-shared", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "Authorization": `Bearer ${authToken}`
      },
      body: JSON.stringify({ url, text })
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Indexing failed");

    loadApplications();
    msgBox.textContent = data.message || "Content indexed successfully!";
    msgBox.className = "settings-msg success";
    msgBox.classList.remove("hidden");
    input.value = "";
    if (notesInput) notesInput.value = "";

    setTimeout(() => {
      closeModal("addModal");
      loadTags();
      loadReels();
    }, 900);
  } catch (err) {
    msgBox.textContent = err.message;
    msgBox.className = "settings-msg error";
    msgBox.classList.remove("hidden");
  } finally {
    btn.querySelector(".btn-text").classList.remove("hidden");
    btn.querySelector(".spinner").classList.add("hidden");
    btn.disabled = false;
  }
}

async function deleteReel(reelId) {
  if (!confirm("Remove this saved item from your library?")) return;

  try {
    const res = await fetch(`/api/reels/${reelId}`, {
      method: "DELETE",
      headers: { "Authorization": `Bearer ${authToken}` }
    });
    if (!res.ok) throw new Error("Failed to delete reel");

    const card = document.getElementById(`card-${reelId}`);
    if (card) card.remove();
    showToast("Removed from library");
    loadReels();
    loadTags();
  } catch (err) {
    showToast(err.message);
  }
}

// --- SETTINGS MODAL ---
function openSettingsModal() {
  document.getElementById("settingsModal").classList.remove("hidden");
  document.getElementById("settingsMsg").classList.add("hidden");
}

function openAddModal() {
  document.getElementById("addModal").classList.remove("hidden");
  document.getElementById("addMsg").classList.add("hidden");
}

function closeModal(modalId) {
  document.getElementById(modalId).classList.add("hidden");
}

function closeModalOnBackdrop(event, modalId) {
  if (event.target.id === modalId) {
    closeModal(modalId);
  }
}

async function saveSettings() {
  const geminiKey = document.getElementById("geminiKeyInput").value.trim();
  const msgBox = document.getElementById("settingsMsg");
  const payload = {};
  if (geminiKey) payload.gemini_api_key = geminiKey;

  try {
    const res = await fetch("/api/auth/settings", {
      method: "PUT",
      headers: {
        "Content-Type": "application/json",
        "Authorization": `Bearer ${authToken}`
      },
      body: JSON.stringify(payload)
    });
    if (!res.ok) throw new Error("Failed to update settings");

    msgBox.textContent = "Settings saved!";
    msgBox.className = "settings-msg success";
    msgBox.classList.remove("hidden");

    await verifySession();
    setTimeout(() => closeModal("settingsModal"), 900);
  } catch (err) {
    msgBox.textContent = err.message;
    msgBox.className = "settings-msg error";
    msgBox.classList.remove("hidden");
  }
}

// --- HELPERS ---
function downloadBlob(blob, filename) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function showToast(message) {
  const toast = document.getElementById("toast");
  toast.textContent = message;
  toast.classList.remove("hidden");
  clearTimeout(window.__toastTimer);
  window.__toastTimer = setTimeout(() => toast.classList.add("hidden"), 3500);
}

function escapeHtml(str) {
  if (!str) return "";
  return str.toString()
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#039;");
}
