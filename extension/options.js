const $ = (id) => document.getElementById(id);
const TEXT = {
  token: "Le serveur répond, mais il refuse ce jeton.",
  offline: "Serveur injoignable. Vérifie l'adresse et que le serveur tourne.",
  permission: "Sans cette autorisation, l'addon ne peut pas joindre le serveur.",
};

chrome.storage.local.get(["server", "token"]).then((s) => {
  $("server").value = s.server || "http://127.0.0.1:8787";
  $("token").value = s.token || "";
});

document.querySelector("form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const url = new URL($("server").value.trim());
  // Asked for this one address only, not for every site.
  // Firefox leaves the Facebook access off after installation, so it is asked for here too.
  const facebook = ["https://www.facebook.com/*", "https://web.facebook.com/*", "https://*.fbcdn.net/*"];
  const granted = await chrome.permissions.request({ origins: [`${url.protocol}//${url.hostname}/*`, ...facebook] });
  if (!granted) return ($("status").textContent = TEXT.permission);
  await chrome.storage.local.set({ server: url.origin, token: $("token").value.trim() });
  $("status").textContent = "Test en cours…";
  const r = await chrome.runtime.sendMessage({ type: "health" });
  $("status").textContent = r.error
    ? TEXT[r.error] || `Erreur : ${r.error}`
    : `Connecté. Lecture des photos : ${r.photos ? "active" : "inactive"}.`;
});
