const collectorPanel = document.getElementById("collector");
const ctl = name => document.getElementById("collector" + name);
let candidate = "";
let collectorVersion = 0;

function resetCollector() {
  collectorVersion++;
  collectorPanel.open = false;
  candidate = "";
  ctl("Code").textContent = "";
  ctl("State").textContent = "";
  ctl("Shares").replaceChildren();
}

async function collectorApi(path, options = {}) {
  const response = await fetch("/api/collector" + path, {
    ...options, headers: {Authorization: "Bearer " + authToken, "Content-Type": "application/json"}
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.detail || "Could not load collection.");
  return result;
}

async function refreshCollector() {
  if (!authToken || !collectorPanel.open) return;
  const version = ++collectorVersion;
  const data = await collectorApi("");
  if (version !== collectorVersion) return;
  candidate = data.candidate;
  ctl("Link").classList.toggle("hidden", !!data.sender || !!candidate);
  ctl("Link").disabled = !data.configured;
  ctl("Confirm").classList.toggle("hidden", !candidate);
  ctl("Unlink").classList.toggle("hidden", !data.sender && !candidate);
  if (data.sender || candidate || data.expires < Date.now()/1000) ctl("Code").textContent = "";
  ctl("State").textContent = data.sender ? "Linked. Share reels in a direct message to @" + data.handle + "." :
    candidate ? "Code received from Instagram sender ID " + candidate + ". Confirm if you just sent it." :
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
ctl("Refresh").onclick = collectorRefresh;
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
setInterval(() => { if (collectorPanel.open && !document.hidden) collectorRefresh(); }, 15000);
