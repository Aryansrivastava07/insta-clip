const collectorPanel = document.getElementById("collector");
const ctl = name => document.getElementById("collector" + name);
let candidate = "";
let collectorVersion = 0;
let activeLinkCode = "";

function resetCollector() {
  collectorVersion++;
  collectorPanel.open = false;
  candidate = "";
  activeLinkCode = "";
  ctl("Loader").classList.add("hidden");
  ctl("Code").textContent = "";
  ctl("State").textContent = "";
  const openTg = ctl("OpenTg");
  if (openTg) {
    openTg.classList.add("hidden");
    openTg.removeAttribute("href");
  }
  ctl("Shares").replaceChildren();
}

async function collectorApi(path, options = {}) {
  const response = await fetch("/api/collector" + path, {
    ...options, headers: {Authorization: "Bearer " + authToken, "Content-Type": "application/json"}
  });
  const result = await response.json().catch(() => null);
  if (!response.ok || !result) throw new Error(result?.detail || "Could not reach the collection. Try checking again.");
  return result;
}

async function refreshCollector(manual = false) {
  if (!authToken || !collectorPanel.open) return;
  const version = ++collectorVersion;
  if (manual) {
    ctl("Refresh").disabled = true;
    ctl("Refresh").textContent = "Checking…";
    ctl("Loader").classList.remove("hidden");
  }
  let data;
  try {
    data = await collectorApi("");
  } catch (err) {
    if (version !== collectorVersion) return;
    ctl("Loader").classList.add("hidden");
    ctl("State").textContent = err.message;
    ctl("Refresh").disabled = false;
    ctl("Refresh").textContent = "Try again";
    return;
  }
  if (version !== collectorVersion) return;
  candidate = data.candidate;
  const isTelegram = data.channel === "telegram" || candidate.startsWith("tg:") || (data.sender || "").startsWith("tg:");
  const waiting = !data.sender && !candidate && data.expires > Date.now() / 1000;
  ctl("Loader").classList.toggle("hidden", !waiting);
  ctl("Refresh").disabled = false;
  ctl("Refresh").textContent = waiting ? "I sent the code · Check now" : "Refresh collection";
  ctl("Refresh").classList.toggle("btn-primary", waiting);
  ctl("Refresh").classList.toggle("btn-secondary", !waiting);
  ctl("Link").textContent = waiting ? "Get a replacement code" : "Get linking code";
  ctl("Link").classList.toggle("btn-primary", !waiting);
  ctl("Link").classList.toggle("btn-secondary", waiting);
  ctl("Link").classList.toggle("hidden", !!data.sender || !!candidate || !data.configured);
  ctl("Confirm").textContent = isTelegram ? "Confirm Telegram account" : "Confirm Instagram account";
  ctl("Confirm").classList.toggle("hidden", !candidate);
  ctl("Unlink").classList.toggle("hidden", !data.sender && !candidate);

  const openTg = ctl("OpenTg");
  if (openTg) {
    const showTgLink = Boolean(waiting && activeLinkCode && data.telegram_handle);
    openTg.classList.toggle("hidden", !showTgLink);
    if (showTgLink) {
      openTg.href = "https://t.me/" + encodeURIComponent(data.telegram_handle) + "?start=" + encodeURIComponent(activeLinkCode);
    } else {
      openTg.removeAttribute("href");
    }
  }

  if (data.sender || candidate || data.expires < Date.now()/1000) {
    ctl("Code").textContent = "";
    activeLinkCode = "";
  }

  if (data.sender) {
    ctl("State").textContent = isTelegram
      ? "Linked to Telegram (@" + (data.telegram_handle || data.handle) + "). Share Instagram Reels or job links directly to the bot."
      : "Linked. Share reels in a direct message to @" + data.handle + ".";
  } else if (candidate) {
    ctl("State").textContent = isTelegram
      ? "Code received from Telegram chat " + candidate.replace(/^tg:/, "") + ". Confirm if you just sent it."
      : "Code received from Instagram sender ID " + candidate + ". Confirm if you just sent it.";
  } else if (waiting) {
    ctl("State").textContent = isTelegram
      ? "Send your linking code to @" + (data.telegram_handle || data.handle || "your Telegram bot") + " (or tap Open in Telegram). Checking automatically every 15 seconds."
      : "Waiting for your DM to @" + data.handle + ". Checking automatically every 15 seconds.";
  } else if (data.expires) {
    ctl("State").textContent = "Your code expired. Get a new linking code and send it again.";
  } else if (data.configured) {
    ctl("State").textContent = isTelegram
      ? "Click Get linking code and send it to @" + (data.telegram_handle || data.handle || "your Telegram bot") + " to connect."
      : "DM your linking code to @" + data.handle + ", then confirm here before sharing reels.";
  } else {
    ctl("State").textContent = "Telegram bot token not set yet. You can still share Reels directly via the installed PWA app or Add Reel / Job Link.";
  }

  const items = data.shares.map(share => {
    const item = document.createElement("p");
    item.textContent = "Saved · " + new Date(Number(share.received_ms)).toLocaleString() + " · " +
      (share.title || "Details unavailable") + " ";
    if (share.url) item.append(externalLink("Open shared media", share.url));
    return item;
  });
  ctl("Shares").replaceChildren(...items);
  if (!items.length) ctl("Shares").textContent = "No shared reels saved yet.";
}

function collectorRefresh() {
  refreshCollector().catch(err => showToast(err.message));
}

collectorPanel.ontoggle = collectorRefresh;
ctl("Refresh").onclick = () => refreshCollector(true).catch(err => showToast(err.message));

for (const [button, path, method] of [["Link","/code","POST"],["Confirm","/confirm","POST"],["Unlink","/link","DELETE"]]) {
  ctl(button).onclick = async () => {
    const token = authToken;
    if (button === "Unlink" && !confirm("Unlink collector? Previously saved shares stay in your collection.")) return;
    ctl(button).disabled = true;
    try {
      const data = await collectorApi(path, {method, body:button === "Confirm" ? JSON.stringify({sender:candidate}) : undefined});
      if (token !== authToken) return;
      if (data.code) {
        activeLinkCode = data.code;
        ctl("Code").textContent = "Send this message within 10 minutes: " + data.code;
      } else {
        ctl("Code").textContent = "";
      }
      await refreshCollector();
      if (button === "Confirm" && typeof loadReels === "function") {
        loadReels();
        loadApplications();
      }
    } catch (err) { if (token === authToken) showToast(err.message); }
    finally { ctl(button).disabled = false; }
  };
}

setInterval(() => {
  if (collectorPanel.open && !document.hidden && !ctl("Refresh").disabled) collectorRefresh();
}, 15000);
