// InstaClip Frontend Client
let authToken = localStorage.getItem("instaclip_token");
let currentUser = null;
let activeTag = null;
let searchTimeout = null;
let reelRequest = 0;
let currentAuthMode = "login";
let deferredInstallPrompt = null;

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
  resetCollector();
  resetApplications();
  authToken = null;
  currentUser = null;
  showAuthOverlay();
}

function updateUserStatusUI() {
  const badge = document.getElementById("igStatusBadge");
  if (!badge || !currentUser) return;

  const telegram = Boolean(currentUser.telegram_collector);
  badge.className = "status-pill status-connected";
  badge.querySelector(".status-text").textContent = telegram ? "Telegram & Web Share" : "Share Ready (PWA)";
  badge.onclick = () => {
    const panel = document.getElementById("collector");
    panel.open = !panel.open;
    if (panel.open) panel.scrollIntoView({ behavior: "smooth", block: "nearest" });
  };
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
      let hint = company ? `No saved job reels match “${company}” with these filters.` : "Try clearing your filters or syncing your inbox.";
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
  button.textContent = "Fetching post dates…";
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

function renderJob(job) {
  if (!job) return "";
  const details = [["Location", job.location], ["Work mode", job.work_mode],
    ["Skills", job.skills], ["Experience", job.experience], ["Pay", job.salary],
    ["Type", job.employment_type], ["Eligibility", job.eligibility], ["Deadline", job.deadline], ["How to apply", job.how_to_apply]]
    .filter(([, value]) => value)
    .map(([label, value]) => `<dt>${label}</dt><dd>${escapeHtml(value)}</dd>`).join("");
  return `<section class="job-details"><small>Job opportunity</small>
    ${job.role ? `<h3>${escapeHtml(job.role)}</h3>` : ""}
    ${job.company ? `<strong>${escapeHtml(job.company)}</strong>` : ""}
    ${details ? `<dl>${details}</dl>` : ""}</section>`;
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
      showToast(`Still missing ${fields.join(" and ")}. Choose Read original MP4 to retry with the video file.`);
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
  button.textContent = "Reading video…";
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
    button.textContent = "Read original MP4";
  }
}

function renderReelCard(reel) {
  const [screenText, ...webSections] = (reel.on_screen_text || "").split(/(?:^|\n)Related web context:\s*/i);
  const legacyLinks = /^Links:/i.test(screenText);
  const webContext = (legacyLinks ? [screenText, ...webSections] : webSections).join("\n").trim();
  const transcript = (reel.transcript || "").startsWith("Transcript unavailable (AI processing error")
    ? "Transcript unavailable for this reel yet." : reel.transcript;
  const scorePercent = reel.score && reel.score > 0 ? Math.round(reel.score * 100) : null;
  const tagsHtml = (reel.tags || [])
    .map(t => `<span class="card-tag" data-tag="${escapeHtml(t)}" onclick="selectTag(this.dataset.tag)">#${escapeHtml(t)}</span>`)
    .join("");
  const linksHtml = (reel.links || []).slice(0, 4)
    .map(u => `<a class="link-chip" href="${escapeHtml(u)}" target="_blank" rel="noopener noreferrer">🔗 ${escapeHtml(formatLinkLabel(u))}</a>`)
    .join("");
  const isIgReel = !String(reel.reel_id || "").startsWith("share-") && /^[A-Za-z0-9_-]+$/.test(reel.reel_id || "");
  const rawCreator = (reel.creator_username || "creator").trim();
  const handleValid = /^[A-Za-z0-9_.]+$/.test(rawCreator) && rawCreator !== "shared" && rawCreator !== "unknown";
  const creatorHref = handleValid ? `https://instagram.com/${encodeURIComponent(rawCreator)}` : (reel.reel_url || "#");

  return `
    <div class="reel-card" id="card-${escapeHtml(reel.reel_id)}">
      <div class="reel-header">
        <a href="${escapeHtml(creatorHref)}" target="_blank" rel="noopener noreferrer" class="creator-badge">
          <div class="creator-avatar">${isIgReel ? "📷" : "🔗"}</div>
          <span>${handleValid ? "@" + escapeHtml(rawCreator) : escapeHtml(rawCreator)}</span>
        </a>
        ${scorePercent ? `<span class="match-score-badge">${scorePercent}% Match</span>` : ''}
      </div>

      <small class="post-date">${reel.posted_on ? "Posted " + escapeHtml(reel.posted_on) : "Post date unavailable"}</small>
      ${renderJob(reel.job)}
      <div class="reel-summary-box">
        <strong>💡 Summary & Context</strong>
        ${escapeHtml(reel.summary || "No summary available")}
      </div>

      ${linksHtml ? `<div class="reel-links">${linksHtml}</div>` : ""}
      ${isIgReel || webContext ? `<details><summary>Web sources and findings</summary><div class="details-content">${escapeHtml(webContext || "No web sources saved for this reel.")}</div></details>` : ""}

      <!-- COLLAPSIBLE AUDIO TRANSCRIPT -->
      <div class="details-collapsible">
        <button class="details-toggle" onclick="toggleDetails('transcript-${escapeHtml(reel.reel_id)}')">
          <span>📝</span>
          <span>Spoken Dialogue / Transcript</span>
          <span>▾</span>
        </button>
        <div id="transcript-${escapeHtml(reel.reel_id)}" class="details-content hidden">
          ${escapeHtml(transcript || "No dialogue detected or transcribed.")}
        </div>
      </div>

      <!-- COLLAPSIBLE ON-SCREEN TEXT & WEB CONTEXT -->
      <div class="details-collapsible">
        <button class="details-toggle" onclick="toggleDetails('visual-${escapeHtml(reel.reel_id)}')">
          <span>🌐</span>
          <span>On-Screen Text</span>
          <span>▾</span>
        </button>
        <div id="visual-${escapeHtml(reel.reel_id)}" class="details-content hidden">
          ${escapeHtml((!legacyLinks && screenText.trim()) || "No on-screen text recorded.")}
        </div>
      </div>

      ${tagsHtml ? `<div class="reel-tags">${tagsHtml}</div>` : ''}

      <div class="reel-footer">
        ${isIgReel ? `<button type="button" class="btn btn-secondary btn-sm" data-code="${escapeHtml(reel.reel_id)}" onclick="downloadReel(this)">Download MP4</button>` : ""}
        ${isIgReel ? `<button type="button" class="btn btn-primary btn-sm" data-code="${escapeHtml(reel.reel_id)}" onclick="openReelPreview(this.dataset.code)">▶ Watch Reel</button>` : ""}
        ${isIgReel ? `<button type="button" class="btn btn-secondary btn-sm" data-code="${escapeHtml(reel.reel_id)}" onclick="retryTranscript(this)" title="Re-index video, links, and web context">↻ Re-index</button>` : ""}
        ${isIgReel ? `<button type="button" class="btn btn-secondary btn-sm" onclick="this.nextElementSibling.click()" title="Upload the MP4 for playback and transcription">Read original MP4</button><input type="file" accept="video/mp4" class="hidden" data-code="${escapeHtml(reel.reel_id)}" onchange="readReelFile(this)">` : ""}
        <a href="${escapeHtml(reel.reel_url)}" target="_blank" rel="noopener noreferrer" class="reel-link-btn">
          <span>${isIgReel ? "Instagram" : "Open Link"}</span>
          <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"></path><polyline points="15 3 21 3 21 9"></polyline><line x1="10" y1="14" x2="21" y2="3"></line></svg>
        </a>
        <button class="delete-btn" onclick="deleteReel('${escapeHtml(reel.reel_id)}')" title="Delete">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="3 6 5 6 21 6"></polyline><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path></svg>
        </button>
      </div>
    </div>
  `;
}

function toggleDetails(elementId) {
  const el = document.getElementById(elementId);
  if (el) {
    el.classList.toggle("hidden");
  }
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

  filterName.textContent = `#${tag}`;
  filterBadge.classList.remove("hidden");

  loadTags();
  const query = document.getElementById("searchInput").value.trim();
  loadReels(query);
}

function clearTagFilter() {
  activeTag = null;
  document.getElementById("activeFilterBadge").classList.add("hidden");
  loadTags();
  const query = document.getElementById("searchInput").value.trim();
  loadReels(query);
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
    }, 1200);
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
  if (!confirm("Are you sure you want to remove this reel from your index?")) return;

  try {
    const res = await fetch(`/api/reels/${reelId}`, {
      method: "DELETE",
      headers: { "Authorization": `Bearer ${authToken}` }
    });
    if (!res.ok) throw new Error("Failed to delete reel");

    const card = document.getElementById(`card-${reelId}`);
    if (card) card.remove();
    showToast("Reel removed");
    loadReels();
    loadTags();
  } catch (err) {
    showToast(err.message);
  }
}

// --- SETTINGS MODAL ---

function openSettingsModal() {
  const modal = document.getElementById("settingsModal");
  modal.classList.remove("hidden");
  document.getElementById("settingsMsg").classList.add("hidden");
}

function openAddModal() {
  const modal = document.getElementById("addModal");
  modal.classList.remove("hidden");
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

    msgBox.textContent = "Settings saved successfully!";
    msgBox.className = "settings-msg success";
    msgBox.classList.remove("hidden");

    await verifySession();
    setTimeout(() => closeModal("settingsModal"), 1200);
  } catch (err) {
    msgBox.textContent = err.message;
    msgBox.className = "settings-msg error";
    msgBox.classList.remove("hidden");
  }
}

// --- HELPERS ---
function showToast(message) {
  const toast = document.getElementById("toast");
  toast.textContent = message;
  toast.classList.remove("hidden");
  setTimeout(() => toast.classList.add("hidden"), 3500);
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
