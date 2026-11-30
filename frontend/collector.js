const collectorPanel = document.getElementById("collector");
const ctl = name => document.getElementById("collector" + name);
let candidate = "";
let collectorVersion = 0;

function resetCollector() {
  collectorVersion++;
  collectorPanel.open = false;
  candidate = "";
  ctl("Loader").classList.add("hidden");
  ctl("Code").textContent = "";
  ctl("State").textContent = "";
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
  const waiting = !data.sender && !candidate && data.expires > Date.now() / 1000;
  ctl("Loader").classList.toggle("hidden", !waiting);
  ctl("Refresh").disabled = false;
  ctl("Refresh").textContent = waiting ? "I sent the code · Check now" : "Refresh collection";
  ctl("Refresh").classList.toggle("btn-primary", waiting);
  ctl("Refresh").classList.toggle("btn-secondary", !waiting);
  ctl("Link").textContent = waiting ? "Get a replacement code" : "Get linking code";
  ctl("Link").classList.toggle("btn-primary", !waiting);
  ctl("Link").classList.toggle("btn-secondary", waiting);
  ctl("Link").classList.toggle("hidden", !!data.sender || !!candidate);
  ctl("Link").disabled = !data.configured;
  ctl("Confirm").classList.toggle("hidden", !candidate);
  ctl("Unlink").classList.toggle("hidden", !data.sender && !candidate);
  if (data.sender || candidate || data.expires < Date.now()/1000) ctl("Code").textContent = "";
  ctl("State").textContent = data.sender ? "Linked. Share reels in a direct message to @" + data.handle + "." :
    candidate ? "Code received from Instagram sender ID " + candidate + ". Confirm if you just sent it." :
    waiting ? "Waiting for your DM to @" + data.handle + ". Checking automatically every 15 seconds." :
    data.expires ? "Your code expired. Get a new linking code and send it again." :
    data.configured ? "DM your linking code to @" + data.handle + ", then confirm here before sharing reels." :
    "The collector is awaiting Meta setup.";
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
    if (button === "Unlink" && !confirm("Unlink Instagram? Previously saved shares stay in your collection.")) return;
    ctl(button).disabled = true;
    try {
      const data = await collectorApi(path, {method, body:button === "Confirm" ? JSON.stringify({sender:candidate}) : undefined});
      if (token !== authToken) return;
      ctl("Code").textContent = data.code ? "Send this message within 10 minutes: " + data.code : "";
      await refreshCollector();
    } catch (err) { if (token === authToken) showToast(err.message); }
    finally { ctl(button).disabled = false; }
  };
}
setInterval(() => {
  if (collectorPanel.open && !document.hidden && !ctl("Refresh").disabled) collectorRefresh();
}, 15000);
