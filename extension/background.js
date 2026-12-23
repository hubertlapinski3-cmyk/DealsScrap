// Talks to the local server. The page itself never sees the token.
const MAX_IMAGE = 8_000_000;

async function settings() {
  const { server = "http://127.0.0.1:8787", token = "" } = await chrome.storage.local.get(["server", "token"]);
  return { server: server.replace(/\/+$/, ""), token };
}

async function call(path, body) {
  const { server, token } = await settings();
  if (!token) return { error: "setup" };
  try {
    const r = await fetch(server + path, {
      method: body ? "POST" : "GET",
      headers: { "X-Token": token, "Content-Type": "application/json" },
      body: body ? JSON.stringify(body) : undefined,
      signal: AbortSignal.timeout(60_000),
    });
    if (r.status === 401) return { error: "token" };
    if (!r.ok) return { error: `HTTP ${r.status}` };
    return await r.json();
  } catch {
    return { error: "offline" };
  }
}

function toBase64(buffer) {
  const bytes = new Uint8Array(buffer);
  let s = "";
  for (let i = 0; i < bytes.length; i += 0x8000) s += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(s);
}

// The photo already shown on the page, normally served from the browser cache.
async function photo({ listing, src }) {
  const url = new URL(src);
  if (url.protocol !== "https:" || !url.hostname.endsWith(".fbcdn.net")) return { error: "image" };
  try {
    const r = await fetch(url, { cache: "force-cache", credentials: "omit" });
    const buffer = await r.arrayBuffer();
    if (!r.ok || buffer.byteLength > MAX_IMAGE) return { error: "image" };
    return await call("/api/photo", { listing, image: toBase64(buffer) });
  } catch {
    return { error: "image" };
  }
}

chrome.runtime.onMessage.addListener((msg, sender, reply) => {
  if (sender.id !== chrome.runtime.id) return;
  const run = {
    evaluate: () => call("/api/evaluate", { listings: msg.listings }),
    photo: () => photo(msg),
    health: () => call("/api/health"),
  }[msg.type];
  if (!run) return;
  run().then(reply);
  return true; // asynchronous reply
});

chrome.action.onClicked.addListener(async () => {
  const { server, token } = await settings();
  if (!token) return chrome.runtime.openOptionsPage();
  chrome.tabs.create({ url: `${server}/?token=${encodeURIComponent(token)}` });
});

chrome.runtime.onInstalled.addListener(({ reason }) => {
  if (reason === "install") chrome.runtime.openOptionsPage();
});
