/* LYRA local UI - hidden Videos panel (stream C). Self-contained: window.lyraVideos.open().
   Opened by the page (5x Backspace within 3 s, wired in app.js). All server data via textContent.
   Headers: X-Lyra-Local (non-GET), X-Lyra-Pin (local API PIN, shared with app.js through
   localStorage "lyra.pin"), X-Lyra-Videos-Token (video PIN token; GET requests send it as ?t=). */
"use strict";
(function () {
  const ic = (name, label) => window.lyraIcon(name, label);
  const TOKEN_KEY = "lyra.videosToken";
  let token = null;
  try { token = sessionStorage.getItem(TOKEN_KEY); } catch (e) { /* storage blocked */ }
  let root = null, pollT = 0, listT = 0, data = null, player = null, uploading = null, musicAsked = false;
  const thumbs = new Map();

  function localPin() { try { return localStorage.getItem("lyra.pin"); } catch (e) { return null; } }
  function setToken(t) {
    token = t || null;
    try { if (token) sessionStorage.setItem(TOKEN_KEY, token); else sessionStorage.removeItem(TOKEN_KEY); } catch (e) { /* blocked */ }
  }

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
  const btn = (cls, icon, label, onclick) => el("button", { class: cls, type: "button", title: label, "aria-label": label, onclick }, ic(icon), label && cls.indexOf("lv-ic") < 0 ? el("span", { text: label }) : null);

  class ApiErr extends Error { constructor(status, code, msg) { super(msg); this.status = status; this.code = code; } }

  function headers(method) {
    const h = { "Accept": "application/json" };
    if (method !== "GET") { h["X-Lyra-Local"] = "1"; h["Content-Type"] = "application/json"; }
    const p = localPin(); if (p) h["X-Lyra-Pin"] = p;
    if (token) h["X-Lyra-Videos-Token"] = token;
    return h;
  }
  function withToken(path) { return token ? path + (path.indexOf("?") < 0 ? "?" : "&") + "t=" + encodeURIComponent(token) : path; }

  async function api(method, path, body) {
    const r = await fetch(method === "GET" ? withToken(path) : path, {
      method, headers: headers(method), cache: "no-store",
      body: method === "GET" ? undefined : JSON.stringify(body || {}),
    });
    if (r.status === 204) return null;
    const d = await r.json().catch(() => null);
    if (!r.ok) {
      const e = (d && d.error) || {};
      if (r.status === 401 && e.code === "unauthorized") {        // local API PIN (same as app.js)
        const p = window.prompt("This LYRA is protected with a PIN. Enter PIN:");
        if (p && p.trim()) { try { localStorage.setItem("lyra.pin", p.trim()); } catch (x) { /* blocked */ } return api(method, path, body); }
      }
      throw new ApiErr(r.status, e.code || "http_error", e.message || ("HTTP " + r.status));
    }
    return d;
  }

  const fmt = (ms) => { if (ms == null || ms < 0) return "--:--"; const s = Math.floor(ms / 1000), h = Math.floor(s / 3600), m = Math.floor(s / 60) % 60; return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(s % 60).padStart(2, "0"); };
  const size = (b) => b == null ? "-" : (b >= 1 << 30 ? (b / (1 << 30)).toFixed(1) + " GB" : Math.max(1, Math.round(b / (1 << 20))) + " MB");
  const $ = (sel) => root && root.querySelector(sel);

  function note(msg, bad) {
    const n = $(".lv-note"); if (!n) return;
    n.textContent = msg || ""; n.classList.toggle("bad", !!bad);
  }
  const act = (fn) => async (...a) => { try { await fn(...a); } catch (e) { handleErr(e); } };
  function handleErr(e) {
    if (e && e.code === "videos_locked") { setToken(null); showLock(); return; }
    note(e && e.message ? e.message : String(e), true);
  }

  // ---- panel -----------------------------------------------------------------------------------
  function ensureCss() {
    if (document.getElementById("lv-css")) return;
    document.head.append(el("link", { id: "lv-css", rel: "stylesheet", href: "videos.css" }));
  }

  function open() {
    if (root) { root.hidden = false; refresh(); return; }
    ensureCss();
    root = el("div", { class: "lv-panel", role: "dialog", "aria-label": "Videos" },
      el("div", { class: "lv-top" },
        btn("lv-ic", "chevron-left", "Close", close),
        el("h1", { text: "Videos" }),
        el("span", { class: "lv-free muted small" }),
        btn("lv-ic", "refresh-cw", "Refresh", act(refresh))),
      el("div", { class: "lv-body" },
        el("div", { class: "lv-lock", hidden: "" }),
        el("div", { class: "lv-main" },
          el("div", { class: "lv-player", hidden: "" }),
          el("div", { class: "lv-music", hidden: "" }),
          el("div", { class: "lv-actions" },
            el("label", { class: "primary lv-upload" }, ic("upload"), el("span", { text: "Upload video" }),
              el("input", { type: "file", accept: ".mp4,.m4v,.mov,.mkv,.webm,video/*", onchange: (ev) => { const f = ev.target.files[0]; ev.target.value = ""; if (f) upload(f); } })),
            btn("ghost", "lock", "PIN", () => pinForm())),
          el("div", { class: "lv-progress", hidden: "" }, el("span", { class: "small" }), el("progress", { max: "100", value: "0" }),
            btn("ghost", "x", "Cancel", () => { if (uploading) uploading.abort(); })),
          el("p", { class: "lv-note" }),
          el("div", { class: "lv-pinform", hidden: "" }),
          el("ul", { class: "list lv-list" }))));
    document.body.append(root);
    document.addEventListener("keydown", onKey);
    refresh();
    pollT = setInterval(pollPlayer, 1000);
  }

  function close() {
    if (!root) return;
    clearInterval(pollT); clearTimeout(listT);
    document.removeEventListener("keydown", onKey);
    for (const u of thumbs.values()) if (u) URL.revokeObjectURL(u);
    thumbs.clear();
    root.remove(); root = null; data = null; player = null;
  }
  function onKey(e) { if (e.key === "Escape") close(); }

  // ---- lock --------------------------------------------------------------------------------------
  function showLock() {
    const lock = $(".lv-lock"), main = $(".lv-main");
    if (!lock) return;
    main.hidden = true; lock.hidden = false; lock.textContent = "";
    const inp = el("input", { type: "password", inputmode: "numeric", autocomplete: "off", maxlength: "8", "aria-label": "PIN" });
    const msg = el("p", { class: "lv-note" });
    const go = async () => {
      try {
        const r = await api("POST", "/api/videos/unlock", { pin: inp.value.trim() });
        setToken(r.token); lock.hidden = true; main.hidden = false; refresh();
      } catch (e) { msg.textContent = e.code === "wrong_pin" ? "Wrong PIN" : e.message; msg.classList.add("bad"); inp.value = ""; inp.focus(); }
    };
    inp.addEventListener("keydown", (e) => { if (e.key === "Enter") go(); });
    lock.append(el("div", { class: "lv-lockic" }, ic("lock")), el("h2", { text: "Enter the PIN" }), inp,
      el("div", { class: "btnrow" }, btn("primary", "check", "Unlock", go)), msg);
    setTimeout(() => inp.focus(), 0);
  }

  function pinForm() {
    const f = $(".lv-pinform"); if (!f) return;
    if (!f.hidden) { f.hidden = true; return; }
    f.hidden = false; f.textContent = "";
    const enabled = data && data.pin_enabled;
    const cur = el("input", { type: "password", inputmode: "numeric", maxlength: "8", autocomplete: "off" });
    const nw = el("input", { type: "password", inputmode: "numeric", maxlength: "8", autocomplete: "off" });
    const save = act(async (remove) => {
      const body = { pin: remove ? null : nw.value.trim() };
      if (enabled) body.current_pin = cur.value.trim();
      const r = await api("POST", "/api/videos/pin", body);
      setToken(r.token || null); f.hidden = true;
      note(r.pin_enabled ? "PIN set" : "PIN removed"); refresh();
    });
    f.append(el("div", { class: "card" },
      el("h2", { text: enabled ? "Change or remove the PIN" : "Protect this section with a PIN" }),
      enabled ? el("label", { class: "fld" }, el("span", { class: "small muted", text: "Current PIN" }), cur) : null,
      el("label", { class: "fld" }, el("span", { class: "small muted", text: "New PIN (4-8 digits)" }), nw),
      el("div", { class: "btnrow" }, btn("primary", "check", "Save", () => save(false)),
        enabled ? btn("ghost", "trash-2", "Remove PIN", () => save(true)) : null)));
  }

  // ---- list --------------------------------------------------------------------------------------
  async function refresh() {
    clearTimeout(listT);
    try {
      data = await api("GET", "/api/videos");
    } catch (e) { handleErr(e); return; }
    const lock = $(".lv-lock"); if (lock) lock.hidden = true;
    const main = $(".lv-main"); if (main) main.hidden = false;
    $(".lv-free").textContent = size(data.free_bytes) + " free";
    renderList();
    if (data.items.some((v) => v.state === "processing" || v.state === "downloading")) listT = setTimeout(refresh, 4000);
  }

  function thumbInto(box, v) {
    box.textContent = ""; box.append(ic("film"));
    if (!v.has_thumb) return;
    const key = v.id + ":" + v.updated_at;
    const put = (u) => { if (u) { box.textContent = ""; box.append(el("img", { src: u, alt: "" })); } };
    if (thumbs.has(key)) return put(thumbs.get(key));
    fetch(withToken("/api/videos/" + encodeURIComponent(v.id) + "/thumb"), { headers: headers("GET") })
      .then((r) => r.ok ? r.blob() : null).then((b) => { const u = b ? URL.createObjectURL(b) : null; thumbs.set(key, u); put(u); }).catch(() => {});
  }

  function stateText(v) {
    if (v.state === "ready") return fmt(v.duration_ms) + " · " + size(v.size_bytes);
    if (v.state === "processing") return "Preparing" + (v.progress ? " · " + v.progress + "%" : "");
    if (v.state === "downloading") return "Waiting for download from LYRA Web";
    return "Failed: " + (v.error || "unknown error");
  }

  function renderList() {
    const ul = $(".lv-list"); ul.textContent = "";
    if (!data.items.length) { ul.append(el("li", { class: "dim" }, el("div", { class: "tx" }, el("b", { text: "No videos yet" }), el("span", { text: "Upload an mp4, mov, mkv or webm file" })))); return; }
    for (const v of data.items) {
      const th = el("div", { class: "th lv-th" }); thumbInto(th, v);
      const li = el("li", { class: v.state === "ready" ? "" : "dim-soft" }, th,
        el("div", { class: "tx" }, el("b", { text: v.title }), el("span", { class: v.state === "failed" ? "bad" : "", text: stateText(v) })));
      if (v.state === "ready") li.append(btn("lv-ic", "play", "Play on the screen", act(async () => { player = await api("POST", "/api/videos/" + encodeURIComponent(v.id) + "/play", {}); musicAsked = false; renderPlayer(); })));
      if (v.source === "local") {
        li.append(btn("lv-ic", "pencil", "Rename", act(async () => {
          const t = window.prompt("New title", v.title); if (!t || !t.trim() || t === v.title) return;
          await api("PATCH", "/api/videos/" + encodeURIComponent(v.id), { title: t.trim() }); refresh();
        })));
        li.append(btn("lv-ic", "trash-2", "Delete", act(async () => {
          if (!window.confirm("Delete “" + v.title + "” from this LYRA?")) return;
          await api("DELETE", "/api/videos/" + encodeURIComponent(v.id), {}); refresh();
        })));
      }
      ul.append(li);
    }
  }

  // ---- upload (XHR: progress events; the browser sends Content-Length for a File body) -----------
  function upload(file) {
    if (!data) return;
    const limit = data.upload_limit_bytes;
    if (file.size > data.max_upload_bytes) { note("Too large: the limit is " + size(data.max_upload_bytes), true); return; }
    if (file.size > limit) { note("Not enough free space on this LYRA (" + size(data.free_bytes) + " free)", true); return; }
    const box = $(".lv-progress"), bar = box.querySelector("progress"), lbl = box.querySelector("span");
    const x = new XMLHttpRequest();
    uploading = x;
    box.hidden = false; bar.value = 0; lbl.textContent = file.name; note("");
    x.open("POST", "/api/videos/upload?filename=" + encodeURIComponent(file.name));
    const h = headers("POST"); delete h["Content-Type"];
    for (const k in h) x.setRequestHeader(k, h[k]);
    x.setRequestHeader("Content-Type", "application/octet-stream");
    x.upload.onprogress = (e) => { if (e.lengthComputable) { bar.value = Math.round(e.loaded / e.total * 100); lbl.textContent = file.name + " · " + bar.value + "%"; } };
    const done = (msg, bad) => { uploading = null; box.hidden = true; note(msg, bad); refresh(); };
    x.onload = () => {
      let d = null; try { d = JSON.parse(x.responseText); } catch (e) { /* not json */ }
      if (x.status === 201) done("Uploaded - preparing it for the screen");
      else if (x.status === 401 && d && d.error && d.error.code === "videos_locked") { uploading = null; box.hidden = true; setToken(null); showLock(); }
      else done((d && d.error && d.error.message) || ("Upload failed (HTTP " + x.status + ")"), true);
    };
    x.onerror = () => done("Upload interrupted", true);
    x.onabort = () => done("Upload cancelled");
    x.send(file);
  }

  // ---- player ------------------------------------------------------------------------------------
  async function pollPlayer() {
    if (!root || document.hidden) return;
    try { player = await api("GET", "/api/videos/player"); } catch (e) { return; }
    renderPlayer();
  }

  function renderPlayer() {
    const box = $(".lv-player"), music = $(".lv-music"); if (!box || !player) return;
    const live = player.state === "playing" || player.state === "paused";
    box.hidden = !live;
    if (live) {
      box.textContent = "";
      const ctl = (icon, label, path, body) => btn("lv-ic", icon, label, act(async () => { player = await api("POST", "/api/videos/player/" + path, body || {}); renderPlayer(); }));
      const seek = el("input", { type: "range", min: "0", max: String(player.duration_ms || 0), value: String(player.position_ms || 0), "aria-label": "Position" });
      seek.addEventListener("change", act(async () => { player = await api("POST", "/api/videos/player/seek", { position_ms: parseInt(seek.value, 10) }); renderPlayer(); }));
      box.append(el("div", { class: "card" },
        el("div", { class: "card-h" }, el("h2", { text: player.title || "Playing on the screen" }), el("span", { class: "badge acc", text: player.output === "hdmi" ? "HDMI" : "Screen" })),
        el("div", { class: "seek" }, el("span", { class: "time", text: fmt(player.position_ms) }), seek, el("span", { class: "time", text: fmt(player.duration_ms) })),
        el("div", { class: "lv-ctl" },
          ctl("rotate-ccw", "Back 10 s", "seek", { delta_ms: -10000 }),
          ctl(player.state === "playing" ? "pause" : "play", player.state === "playing" ? "Pause" : "Play", player.state === "playing" ? "pause" : "resume"),
          ctl("rotate-cw", "Forward 10 s", "seek", { delta_ms: 10000 }),
          ctl("x", "Stop", "stop"),
          ctl("minus", "Volume down", "volume", { delta: -5 }),
          el("span", { class: "small muted", text: (player.volume != null ? player.volume : "-") + "%" }),
          ctl("plus", "Volume up", "volume", { delta: 5 })),
        player.audio_error ? el("p", { class: "lv-note bad", text: "Sound: " + player.audio_error }) : null));
    }
    const ask = !live && player.music_was_playing && (player.state === "idle" || player.state === "ended");
    music.hidden = !ask || musicAsked;
    if (ask && !musicAsked) {
      music.textContent = "";
      const answer = (resume) => act(async () => { musicAsked = true; music.hidden = true; player = await api("POST", "/api/videos/player/music", { resume }); });
      music.append(el("div", { class: "card lv-ask" }, el("span", { text: "Resume music?" }),
        el("div", { class: "btnrow" }, btn("ghost", "x", "Not now", answer(false)), btn("primary", "play", "Resume", answer(true)))));
    }
  }

  window.lyraVideos = { open, close };
})();
