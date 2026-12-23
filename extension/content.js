// Reads the Marketplace listings that are already on screen. It never scrolls, clicks or loads pages.
(() => {
  const CARD = 'a[href*="/marketplace/item/"]';
  const PRICE = /^(?:(?:€|EUR)\s?\d[\d\s.,]*|\d[\d\s.,]*\s?(?:€|EUR)|gratuit|free|gratis)$/i;
  const DESC_START = /^(détails|description|details|beschrijving|gegevens)$/i;
  const DESC_END = /^(informations sur le vendeur|détails du vendeur|seller information|seller details|verkopersinformatie|informatie over de verkoper|gegevens van de verkoper)/i;
  const results = new Map(); // id -> last answer
  const sent = new Map(); // id -> the text that was sent, to notice a changed price
  const photoDone = new Set();
  let banner = null;
  let photoQueue = Promise.resolve();
  const opened = new Set();
  const prefs = { others: true, opened: false };
  let bar = null;

  const itemId = (href) => (href.match(/\/marketplace\/item\/(\d+)/) || [])[1];
  // Visible text line by line, without our own sticker.
  function lines(el) {
    const own = el.querySelector(".dealsscrap");
    if (own) own.style.display = "none";
    const text = el.innerText;
    if (own) own.style.display = "";
    return text.split("\n").map((s) => s.replace(/\u00a0|\u202f/g, " ").trim()).filter(Boolean);
  }

  // Card text: optional badge, price, optional old price, title, place and distance.
  function readCard(a) {
    const id = itemId(a.getAttribute("href") || "");
    if (!id) return null;
    const all = lines(a);
    const first = all.findIndex((t) => PRICE.test(t));
    if (first < 0) return null;
    const rest = all.slice(first + 1).filter((t) => !PRICE.test(t));
    if (!rest.length) return null;
    return { id, price: all[first], title: rest[0], location: rest[1] || "" };
  }

  // The listing's own page: adds the description, and stops before anything about the seller.
  function readItemPage() {
    const id = itemId(location.pathname);
    const h1 = [...document.querySelectorAll("h1")].find((h) => h.innerText.trim() && h.closest('[role="main"], [role="dialog"]'));
    if (!id || !h1) return null;
    const all = lines(h1.closest('[role="dialog"]') || h1.closest('[role="main"]'));
    const title = h1.innerText.trim();
    const at = all.indexOf(title);
    const price = all.slice(at + 1, at + 6).find((t) => PRICE.test(t.split("·")[0].trim()));
    const start = all.findIndex((t, i) => i > at && DESC_START.test(t));
    const end = all.findIndex((t, i) => i > start && DESC_END.test(t));
    if (!price) return null;
    const description = start >= 0 && end > start ? all.slice(start + 1, end).join("\n").slice(0, 4000) : "";
    return { id, price: price.split("·")[0].trim(), title, location: "", description, h1 };
  }

  const ask = (msg) =>
    new Promise((ok) => {
      try {
        chrome.runtime.sendMessage(msg, (r) => ok(chrome.runtime.lastError ? { error: "offline" } : r || { error: "offline" }));
      } catch {
        ok({ error: "reload" }); // the add-on was updated while the page stayed open
      }
    });

  const ERRORS = {
    setup: "DealsScrap : colle le jeton du serveur dans les options de l'addon.",
    token: "DealsScrap : jeton refusé, vérifie les options de l'addon.",
    offline: "DealsScrap : serveur local injoignable.",
    reload: "DealsScrap : recharge la page.",
  };

  function showError(code) {
    if (!code) return banner?.remove(), (banner = null);
    if (!banner) {
      banner = document.createElement("div");
      banner.className = "dealsscrap-banner";
      document.body.append(banner);
    }
    banner.textContent = ERRORS[code] || `DealsScrap : erreur (${code}).`;
  }

  function sticker(r) {
    const el = document.createElement("div");
    el.className = `dealsscrap dealsscrap-${r.rating}`;
    el.dataset.key = JSON.stringify([r.rating, r.year, r.label, r.details, r.new]);
    el.title = [r.label, ...r.details].join("\n");
    const year = document.createElement("strong");
    year.textContent = r.year || r.label;
    el.append(year);
    if (r.year) {
      const label = document.createElement("span");
      label.textContent = r.label;
      el.append(label);
    }
    if (r.new && r.rating !== "excluded") {
      const fresh = document.createElement("em");
      fresh.textContent = "Nouveau";
      el.append(fresh);
    }
    if (r.question) {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = "Copier un message";
      b.title = r.question;
      b.addEventListener("click", async (e) => {
        e.preventDefault();
        e.stopPropagation();
        await navigator.clipboard.writeText(r.question);
        b.textContent = "Copié";
      });
      el.append(b);
    }
    return el;
  }

  function draw(host, r) {
    const old = host.querySelector(":scope > .dealsscrap");
    if (!r || !r.show) return old?.remove();
    const el = sticker(r);
    if (old?.dataset.key === el.dataset.key) return;
    old?.remove();
    if (getComputedStyle(host).position === "static") host.style.position = "relative";
    host.append(el);
  }

  // Fades cards instead of removing them: an emptied page would make Facebook load more by itself.
  function fade(a, id) {
    const r = results.get(id);
    if (!r) return;
    const other = !r.show || r.rating === "excluded";
    a.classList.toggle("dealsscrap-faded", (prefs.others && other && !r.needs_photo) || (prefs.opened && opened.has(id)));
  }

  function toggle(key, text) {
    const label = document.createElement("label");
    const box = document.createElement("input");
    box.type = "checkbox";
    box.checked = prefs[key];
    box.addEventListener("change", () => {
      prefs[key] = box.checked;
      chrome.storage.local.set({ prefs });
      schedule();
    });
    label.append(box, text);
    return label;
  }

  function drawBar() {
    if (!bar) {
      bar = document.createElement("div");
      bar.className = "dealsscrap-bar";
      bar.append(document.createElement("strong"), toggle("others", "Estomper le reste"), toggle("opened", "Estomper les annonces ouvertes"));
      document.body.append(bar);
    }
    const ids = new Set([...document.querySelectorAll(CARD)].map((a) => itemId(a.getAttribute("href"))));
    const good = [...ids].filter((id) => /^good/.test(results.get(id)?.rating)).length;
    const text = `${good} bon${good > 1 ? "s" : ""} deal${good > 1 ? "s" : ""} sur cette page`;
    if (bar.firstChild.textContent !== text) bar.firstChild.textContent = text;
  }

  function lookAtPhoto(listing, src) {
    if (!src || photoDone.has(listing.id)) return;
    photoDone.add(listing.id);
    photoQueue = photoQueue.then(async () => {
      const r = await ask({ type: "photo", listing, src });
      if (!r.error) {
        results.set(listing.id, r);
        schedule();
      }
    });
  }

  let busy = false;
  async function scan() {
    if (busy || !location.pathname.startsWith("/marketplace")) return;
    busy = true;
    try {
      const todo = [];
      const photos = new Map();
      const page = readItemPage();
      for (const a of document.querySelectorAll(CARD)) {
        const c = readCard(a);
        if (!c || c.id === page?.id) continue;
        photos.set(c.id, a.querySelector("img")?.currentSrc);
        if (results.has(c.id)) draw(a, results.get(c.id)), fade(a, c.id);
        const key = `${c.price}|${c.title}`;
        if (sent.get(c.id) !== key && !todo.some((t) => t.id === c.id)) todo.push(c), sent.set(c.id, key);
      }
      drawBar();
      if (page) {
        if (!opened.has(page.id)) {
          opened.add(page.id);
          chrome.storage.local.set({ opened: [...opened].slice(-3000) });
        }
        const { h1, ...c } = page;
        photos.set(c.id, document.querySelector('[role="main"] img[src*="fbcdn"], [role="dialog"] img[src*="fbcdn"]')?.currentSrc);
        if (results.has(c.id)) draw(h1.parentElement, results.get(c.id));
        const key = `${c.price}|${c.title}|${c.description}`;
        if (sent.get(c.id) !== key) todo.push(c), sent.set(c.id, key);
      }
      for (let i = 0; i < todo.length; i += 100) {
        const batch = todo.slice(i, i + 100);
        const r = await ask({ type: "evaluate", listings: batch });
        showError(r.error);
        if (r.error) {
          batch.forEach((c) => sent.delete(c.id));
          setTimeout(schedule, 30_000);
          return;
        }
        for (const x of r.results) {
          results.set(x.id, x);
          if (x.needs_photo) lookAtPhoto(batch.find((c) => c.id === x.id), photos.get(x.id));
        }
      }
      if (todo.length) schedule();
    } finally {
      busy = false;
    }
  }

  let timer = 0;
  function schedule() {
    if (!timer) timer = setTimeout(() => ((timer = 0), scan()), 400);
  }

  new MutationObserver((changes) => {
    if (changes.some((m) => [...m.addedNodes].some((n) => n.nodeType === 1 && !/^dealsscrap/.test(n.className)))) schedule();
  }).observe(document.body, { childList: true, subtree: true });
  chrome.storage.local.get(["prefs", "opened"]).then((s) => {
    Object.assign(prefs, s.prefs);
    (s.opened || []).forEach((id) => opened.add(id));
    schedule();
  });
})();
