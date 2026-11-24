/* LYRA local UI — vanilla JS, no build step. All server data is inserted with textContent. */
"use strict";
(function () {
  const $ = (id) => document.getElementById(id);
  let pin = null;
  try { pin = localStorage.getItem("lyra.pin"); } catch (e) { /* storage blocked */ }
  let status = null, seeking = false, volDrag = false, lastStatusAt = 0;

  function el(tag, props, ...kids) {
    const n = document.createElement(tag);
    if (props) for (const k in props) {
      if (k === "class") n.className = props[k];
      else if (k === "text") n.textContent = props[k];
      else if (k.startsWith("on")) n.addEventListener(k.slice(2), props[k]);
      else n.setAttribute(k, props[k]);
    }
    for (const c of kids) if (c != null) n.append(c);
    return n;
  }

  // PIN (local_api_pin): asked for once when the API answers 401, remembered in localStorage.
  // Only one prompt is shown at a time (polling and clicks may hit 401 together); a rejected
  // stored PIN is forgotten; after 3 wrong entries we stop asking until the next action.
  let pinAsk = null;
  function askPin(wrong) {
    if (!pinAsk) {
      pinAsk = Promise.resolve().then(() => {
        const p = window.prompt(wrong ? "Wrong PIN. Enter the PIN of this LYRA:" : "This LYRA is protected with a PIN. Enter PIN:");
        const v = p ? p.trim() : "";
        if (v) { pin = v; try { localStorage.setItem("lyra.pin", pin); } catch (e) { /* storage blocked */ } }
        return !!v;
      }).finally(() => { pinAsk = null; });
    }
    return pinAsk;
  }

  async function api(method, path, body, tries) {
    tries = tries || 0;
    const h = { "Accept": "application/json" };
    if (method !== "GET") { h["X-Lyra-Local"] = "1"; h["Content-Type"] = "application/json"; }
    const sent = pin;
    if (sent) h["X-Lyra-Pin"] = sent;
    const r = await fetch(path, { method, headers: h, body: method === "GET" ? undefined : JSON.stringify(body || {}), cache: "no-store" });
    if (r.status === 401 && tries < 3) {
      if (sent && pin === sent) { pin = null; try { localStorage.removeItem("lyra.pin"); } catch (e) { /* storage blocked */ } }
      if (pin || await askPin(!!sent)) return api(method, path, body, tries + 1);
    }
    if (r.status === 204) return null;
    const data = await r.json().catch(() => null);
    if (!r.ok) throw new Error((data && data.error && data.error.message) || ("HTTP " + r.status));
    return data;
  }

  let toastT = 0;
  function toast(msg) {
    const t = $("toast"); t.textContent = msg; t.hidden = false;
    clearTimeout(toastT); toastT = setTimeout(() => { t.hidden = true; }, 3500);
  }
  const act = (fn) => async (...a) => { try { await fn(...a); } catch (e) { toast(e.message); } };

  const fmt = (ms) => { if (ms == null || ms < 0) return "0:00"; const s = Math.floor(ms / 1000); return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0"); };
  const mb = (b) => b == null ? "–" : (b >= 1 << 30 ? (b / (1 << 30)).toFixed(1) + " GB" : Math.round(b / (1 << 20)) + " MB");

  // ---- artwork (fetched with headers so it also works with a PIN) -------------------------
  const artCache = new Map();
  function artInto(box, url) {
    box.textContent = "";
    box.append(el("div", { class: "art-ph", text: "♪" }));
    if (!url) return;
    const put = (src) => { if (!src) return; box.textContent = ""; box.append(el("img", { src, alt: "" })); };
    if (artCache.has(url)) return put(artCache.get(url));
    const h = pin ? { "X-Lyra-Pin": pin } : {};
    fetch(url, { headers: h }).then((r) => r.ok ? r.blob() : null).then((b) => {
      const src = b ? URL.createObjectURL(b) : null;
      if (artCache.size > 200) { const k = artCache.keys().next().value; const v = artCache.get(k); if (v) URL.revokeObjectURL(v); artCache.delete(k); }
      artCache.set(url, src); put(src);
    }).catch(() => {});
  }
  const trackArt = (t) => t && t.has_artwork ? "/api/artwork/" + encodeURIComponent(t.id) : null;

  // ---- routing ---------------------------------------------------------------------------
  const views = ["now", "library", "playlists", "bt", "device"];
  function route() {
    const v = (location.hash || "#now").slice(1).split("/")[0];
    const cur = views.includes(v) ? v : "now";
    for (const x of views) $("v-" + x).hidden = x !== cur;
    document.querySelectorAll(".tabs a").forEach((a) => a.classList.toggle("on", a.dataset.v === cur));
    $("mini").hidden = cur === "now" || !(status && status.player.track);
    if (cur === "library" && !libLoaded) loadLib(true);
    if (cur === "playlists") loadPlaylists();
    if (cur === "bt") loadBt();
    if (cur === "device") renderDevice();
  }
  window.addEventListener("hashchange", route);

  // ---- status polling --------------------------------------------------------------------
  async function poll() {
    try {
      status = await api("GET", "/api/status");
      lastStatusAt = Date.now();
      $("conn").classList.remove("off");
      renderNow(); if (!$("v-device").hidden) renderDevice();
      if (!$("v-bt").hidden) renderOutput();
    } catch (e) { $("conn").classList.add("off"); }
  }
  setInterval(poll, 2000);
  setInterval(() => { // smooth progress between polls
    if (!status || status.player.state !== "playing" || seeking) return;
    const p = status.player, pos = Math.min(p.position_ms + (Date.now() - lastStatusAt), p.duration_ms || 0);
    $("np-pos").textContent = fmt(pos);
    if (p.duration_ms) $("np-seek").value = Math.round(pos / p.duration_ms * 1000);
  }, 500);

  let lastArt = null;
  function renderNow() {
    const p = status.player, t = p.track;
    $("np-title").textContent = t ? t.title : "Nothing playing";
    $("np-sub").textContent = t ? (t.artist + " — " + t.album) : "Pick something from your library";
    $("mini-title").textContent = t ? t.title : ""; $("mini-sub").textContent = t ? t.artist : "";
    const art = trackArt(t);
    if (art !== lastArt) { lastArt = art; artInto($("np-art"), art); }
    const playing = p.state === "playing";
    $("b-play").textContent = playing ? "❚❚" : "▶"; $("mini-play").textContent = playing ? "❚❚" : "▶";
    $("b-shuffle").classList.toggle("on", p.shuffle);
    $("b-repeat").classList.toggle("on", p.repeat !== "off"); $("b-repeat").classList.toggle("one", p.repeat === "one");
    if (!seeking) {
      $("np-pos").textContent = fmt(p.position_ms); $("np-dur").textContent = fmt(p.duration_ms);
      $("np-seek").value = p.duration_ms ? Math.round(p.position_ms / p.duration_ms * 1000) : 0;
    }
    if (!volDrag) { $("np-vol").value = p.volume; $("np-volv").textContent = p.volume; }
    $("np-output").value = status.audio.output;
    $("np-xfade").value = String(p.crossfade_s);
    if (!p.sleep_timer_ends_at) $("np-sleep").value = "0";
    const notes = [];
    if (p.sleep_timer_ends_at) notes.push("Sleep at " + new Date(p.sleep_timer_ends_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }));
    if (status.audio.output === "bluetooth" && status.audio.bluetooth) notes.push("🔊 " + status.audio.bluetooth.name);
    if (!p.mpd_connected) notes.push("Player service is starting…");
    if (p.queue_length) notes.push((p.queue_index + 1) + " of " + p.queue_length);
    $("np-note").textContent = notes.join(" · ");
    $("mini").hidden = !$("v-now").hidden ? true : !t;
  }

  const player = (a, body) => act(async () => { status && (status.player = await api("POST", "/api/player/" + a, body)); status && renderNow(); });
  $("b-play").onclick = player("toggle"); $("mini-play").onclick = player("toggle");
  $("b-next").onclick = player("next"); $("b-prev").onclick = player("previous");
  $("b-shuffle").onclick = () => player("shuffle", { shuffle: !(status && status.player.shuffle) })();
  $("b-repeat").onclick = () => { const r = status ? status.player.repeat : "off"; player("repeat", { repeat: r === "off" ? "all" : r === "all" ? "one" : "off" })(); };
  $("mini").querySelector(".mini-t").onclick = () => { location.hash = "#now"; };
  const sk = $("np-seek");
  sk.addEventListener("input", () => { seeking = true; if (status && status.player.duration_ms) $("np-pos").textContent = fmt(sk.value / 1000 * status.player.duration_ms); });
  sk.addEventListener("change", () => { seeking = false; if (status && status.player.duration_ms) player("seek", { position_ms: Math.round(sk.value / 1000 * status.player.duration_ms) })(); });
  const vol = $("np-vol");
  vol.addEventListener("input", () => { volDrag = true; $("np-volv").textContent = vol.value; });
  vol.addEventListener("change", () => { volDrag = false; player("volume", { volume: +vol.value })(); });
  $("np-sleep").onchange = (e) => player("sleep", { minutes: +e.target.value })();
  $("np-xfade").onchange = (e) => player("crossfade", { seconds: +e.target.value })();
  $("np-output").onchange = (e) => setOutput(e.target.value);

  const setOutput = act(async (o) => {
    const a = await api("POST", "/api/audio/output", { output: o });
    if (status) { status.audio = a; renderNow(); renderOutput(); }
    toast(o === "bluetooth" ? "Playing through Bluetooth" : "Playing through the 3.5 mm jack");
  });

  // ---- library ---------------------------------------------------------------------------
  let libKind = "tracks", libLoaded = false, libOffset = 0, libFilter = null;
  const playCtx = (body) => act(async () => { await api("POST", "/api/player/play", body); await poll(); location.hash = "#now"; });

  function trackRow(t, ctx, idx) {
    const fav = el("button", { class: "fav" + (t.favorite ? " on" : ""), "aria-label": "Favorite", text: t.favorite ? "♥" : "♡" });
    fav.onclick = act(async (ev) => {
      ev.stopPropagation();
      await api(t.favorite ? "DELETE" : "POST", "/api/favorites/" + encodeURIComponent(t.id));
      t.favorite = !t.favorite; fav.textContent = t.favorite ? "♥" : "♡"; fav.classList.toggle("on", t.favorite);
    });
    const th = el("div", { class: "th" });
    artInto(th, trackArt(t));
    const cur = status && status.player.track && status.player.track.id === t.id;
    const li = el("li", { class: (t.available === false ? "dim" : "") + (cur ? " cur" : "") }, th,
      el("div", { class: "tx" }, el("b", { text: t.title }), el("span", { text: (t.artist || "") + (t.album ? " · " + t.album : "") + (t.available === false ? " · unavailable" : "") })),
      el("span", { class: "time", text: fmt(t.duration_ms) }), t.available === false ? null : fav);
    if (t.available !== false) li.onclick = playCtx(ctx.track ? { context: ctx.context, track_id: t.id } : { context: ctx.context, start_index: idx });
    return li;
  }

  function crumb(text, back) {
    const c = $("lib-crumb"); c.textContent = "";
    if (!text) { c.hidden = true; return; }
    c.hidden = false;
    c.append(el("button", { class: "ghost", text: "‹ Back", onclick: back }), el("b", { text }),
      el("button", { class: "primary", text: "Play", onclick: playCtx({ context: libFilter.context }) }));
  }

  async function loadLib(reset) {
    libLoaded = true;
    const list = $("lib-list"), q = $("lib-q").value.trim();
    if (reset) { list.textContent = ""; libOffset = 0; }
    $("lib-more").hidden = true;
    try {
      if (libFilter) {
        const prm = new URLSearchParams({ limit: "500" });
        prm.set(libFilter.kind, libFilter.value);
        const r = await api("GET", "/api/tracks?" + prm);
        r.items.forEach((t, i) => list.append(trackRow(t, { context: libFilter.context, track: true }, i)));
        return;
      }
      if (libKind === "tracks") {
        const prm = new URLSearchParams({ limit: "100", offset: String(libOffset) });
        if (q) prm.set("q", q);
        const r = await api("GET", "/api/tracks?" + prm);
        r.items.forEach((t) => list.append(trackRow(t, { context: "library", track: true })));
        libOffset += r.items.length;
        $("lib-more").hidden = libOffset >= r.total;
        if (!r.total) list.append(el("li", { class: "dim", text: q ? "No matches" : "Your library is empty. Upload music in LYRA Web or copy files to music/local." }));
      } else if (libKind === "artists") {
        const r = await api("GET", "/api/artists");
        r.items.filter((a) => !q || a.artist.toLowerCase().includes(q.toLowerCase())).forEach((a) => list.append(
          el("li", { onclick: () => openFilter("artist", a.artist) }, el("div", { class: "th", text: "♫" }),
            el("div", { class: "tx" }, el("b", { text: a.artist }), el("span", { text: a.track_count + " songs" })))));
      } else if (libKind === "albums") {
        const r = await api("GET", "/api/albums");
        r.items.filter((a) => !q || (a.album + " " + a.artist).toLowerCase().includes(q.toLowerCase())).forEach((a) => {
          const th = el("div", { class: "th" });
          artInto(th, a.artwork_track_id ? "/api/artwork/" + encodeURIComponent(a.artwork_track_id) : null);
          list.append(el("li", { onclick: () => openFilter("album", a.album) }, th,
            el("div", { class: "tx" }, el("b", { text: a.album }), el("span", { text: a.artist + " · " + a.track_count + " songs" }))));
        });
      } else {
        const r = await api("GET", "/api/favorites");
        r.items.forEach((t, i) => list.append(trackRow(t, { context: "favorites", track: true }, i)));
        if (!r.items.length) list.append(el("li", { class: "dim", text: "No favorites yet — tap ♡ on a song." }));
      }
    } catch (e) { toast(e.message); }
  }
  function openFilter(kind, value) {
    libFilter = { kind, value, context: kind + ":" + value };
    crumb(value, () => { libFilter = null; crumb(null); loadLib(true); });
    loadLib(true);
  }
  $("lib-seg").addEventListener("click", (e) => {
    const b = e.target.closest("button"); if (!b) return;
    libKind = b.dataset.k; libFilter = null; crumb(null);
    $("lib-seg").querySelectorAll("button").forEach((x) => x.classList.toggle("on", x === b));
    loadLib(true);
  });
  let qT = 0;
  $("lib-q").addEventListener("input", () => { clearTimeout(qT); qT = setTimeout(() => { libFilter = null; crumb(null); loadLib(true); }, 250); });
  $("lib-more").onclick = () => loadLib(false);

  // ---- playlists -------------------------------------------------------------------------
  async function loadPlaylists() {
    const list = $("pl-list"), head = $("pl-head");
    head.hidden = true; list.textContent = "";
    try {
      const r = await api("GET", "/api/playlists");
      if (!r.items.length) list.append(el("li", { class: "dim", text: "No playlists yet. Create them in LYRA Web — they sync here automatically." }));
      r.items.forEach((p) => list.append(el("li", { onclick: () => openPlaylist(p.id) }, el("div", { class: "th", text: "≡" }),
        el("div", { class: "tx" }, el("b", { text: p.name }), el("span", { text: p.available_count + " of " + p.track_count + " songs available" + (p.source === "local" ? " · on this device" : "") })))));
    } catch (e) { toast(e.message); }
  }
  async function openPlaylist(id) {
    const list = $("pl-list"), head = $("pl-head");
    try {
      const p = await api("GET", "/api/playlists/" + encodeURIComponent(id));
      list.textContent = ""; head.textContent = ""; head.hidden = false;
      head.append(el("button", { class: "ghost", text: "‹ Back", onclick: loadPlaylists }), el("b", { text: p.name }),
        el("button", { class: "primary", text: "Play", onclick: playCtx({ context: "playlist:" + p.id }) }),
        el("button", { class: "ghost", text: "Shuffle", onclick: playCtx({ context: "playlist:" + p.id, shuffle: true }) }));
      p.tracks.forEach((t, i) => list.append(trackRow(t, { context: "playlist:" + p.id }, i)));
    } catch (e) { toast(e.message); }
  }

  // ---- bluetooth & output ----------------------------------------------------------------
  function renderOutput() {
    if (!status) return;
    const a = status.audio;
    $("out-seg").querySelectorAll("button").forEach((b) => b.classList.toggle("on", b.dataset.o === a.output));
    $("out-note").textContent = a.bluetooth ? (a.bluetooth.name + (a.bluetooth.connected ? " · connected" : " · not connected")) +
      (a.preferred_output && a.preferred_output !== a.output ? " · will switch back when the speaker reconnects" : "") : "No Bluetooth speaker paired yet.";
  }
  $("out-seg").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) setOutput(b.dataset.o); });
  let btTimer = 0;
  async function loadBt() {
    renderOutput();
    try {
      const r = await api("GET", "/api/bluetooth/devices");
      const ad = r.adapter || {};
      $("bt-adapter").textContent = ad.powered ? (ad.discovering ? "Scanning for speakers…" : "Bluetooth on") : "Bluetooth adapter off or unavailable";
      const list = $("bt-list"); list.textContent = "";
      if (!r.items.length) list.append(el("li", { class: "dim", text: "No speakers found. Put your speaker in pairing mode and tap Scan." }));
      r.items.forEach((d) => {
        const btns = el("div", {});
        const b = (label, path, cls) => el("button", { class: cls || "ghost", text: label, onclick: act(async (ev) => {
          ev.stopPropagation(); ev.target.disabled = true; ev.target.textContent = "…";
          try { await api("POST", "/api/bluetooth/" + path, { address: d.address }); } finally { await poll(); loadBt(); }
        }) });
        if (d.connected) btns.append(b("Disconnect", "disconnect"));
        else btns.append(d.paired ? b("Connect", "connect", "primary") : b("Pair", "pair", "primary"));
        if (d.paired) btns.append(" ", b("Forget", "forget"));
        list.append(el("li", {}, el("div", { class: "th", text: "🔊" }),
          el("div", { class: "tx" }, el("b", { text: d.name }), el("span", { text: [d.connected ? "connected" : d.paired ? "paired" : "available", d.preferred ? "preferred" : null, d.rssi != null ? d.rssi + " dBm" : null].filter(Boolean).join(" · ") })), btns));
      });
      clearTimeout(btTimer);
      if (ad.discovering && !$("v-bt").hidden) btTimer = setTimeout(loadBt, 2500);
    } catch (e) { $("bt-adapter").textContent = e.message; }
  }
  $("bt-scan").onclick = act(async () => { await api("POST", "/api/bluetooth/scan", { seconds: 15 }); toast("Scanning for 15 s…"); setTimeout(loadBt, 1200); });

  // ---- device ----------------------------------------------------------------------------
  const HOT_TEMP_C = 75;
  let lastClaim = null;
  function renderDevice() {
    if (!status) return;
    const d = status.device, s = status.storage, y = status.system;
    $("dv-id").textContent = d.id || "–";
    const box = $("dv-claim");
    const key = d.claimed + "|" + d.claim_code + "|" + d.owner_name;
    if (key !== lastClaim) {
      lastClaim = key; box.textContent = "";
      if (d.claimed) box.append(el("p", {}, el("span", { class: "badge ok", text: "Linked" }), " to " + (d.owner_name || "your LYRA account")));
      else if (d.claim_code) {
        const qr = el("div", { class: "qr" }); artInto(qr, "/api/device/qr.svg?c=" + encodeURIComponent(d.claim_code));
        box.append(el("p", {}, el("span", { class: "badge acc", text: "Awaiting registration" })),
          el("div", { class: "claim" }, qr, el("div", {}, el("p", { class: "muted small", text: "Claim code" }), el("div", { class: "code", text: d.claim_code }),
            el("p", { class: "muted small", text: "Scan the QR code or enter the code in LYRA Web → Devices." }))));
      } else box.append(el("p", {}, el("span", { class: "badge", text: "Awaiting registration" }), " " + (d.cloud_online ? "Requesting a claim code…" : "Connect LYRA to the internet to link it to your account. Playback works offline.")));
    }
    const stats = $("dv-stats"); stats.textContent = "";
    const row = (k, v) => stats.append(el("dt", { text: k }), el("dd", { text: v }));
    row("Name", d.name); row("Version", d.version);
    row("Cloud", d.cloud_online ? "online" : "offline"); row("Last sync", d.last_sync_at ? new Date(d.last_sync_at).toLocaleString() : "never");
    row("Storage", mb(s.free_bytes) + " free of " + mb(s.total_bytes)); row("Music", mb(s.music_bytes));
    // Pi 4 soft-throttles at 80 °C: warn from 75 °C; "throttled" = firmware reports it right now.
    const temp = el("dd", { text: y.cpu_temp_c != null ? y.cpu_temp_c.toFixed(1) + " °C" : "–" });
    if (y.cpu_temp_c != null && y.cpu_temp_c >= HOT_TEMP_C) temp.append(" ", el("span", { class: "badge warn", text: "Running hot", title: "Improve airflow or add a heatsink." }));
    if (y.throttled === true) temp.append(" ", el("span", { class: "badge bad", text: "Throttled", title: "Under-voltage or CPU throttling: check the power supply (5 V / 3 A)." }));
    stats.append(el("dt", { text: "Temperature" }), temp);
    row("Memory", y.mem_total_bytes ? mb(y.mem_used_bytes) + " / " + mb(y.mem_total_bytes) : "–");
    row("Uptime", y.uptime_s != null ? Math.floor(y.uptime_s / 3600) + " h " + Math.floor(y.uptime_s % 3600 / 60) + " min" : "–");
  }
  $("dv-diag").onclick = act(async () => {
    const r = await api("GET", "/api/diagnostics"), list = $("dv-checks"); list.textContent = "";
    r.checks.forEach((c) => list.append(el("li", {}, el("span", { class: c.ok ? "ok" : "bad", text: c.ok ? "✓" : "✕" }),
      el("div", { class: "tx" }, el("b", { text: c.name }), el("span", { text: c.detail })))));
  });
  $("dv-rescan").onclick = act(async () => { const r = await api("POST", "/api/library/rescan"); $("dv-lib").textContent = "Added " + r.added + ", removed " + r.removed + "."; libLoaded = false; });

  poll().then(route);
})();
