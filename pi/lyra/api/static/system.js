/* LYRA local UI: Device > Software update, Display, System (SSH, verbose boot, timezone), plus the
   keyboard gesture of the hidden section. Uses the helpers app.js exposes as window.lyraUI.
   All server data is inserted with textContent. */
"use strict";
(function () {
  const U = window.lyraUI;
  if (!U) return;
  const { api, ask, toast, el, act, mb } = U;
  const $ = (id) => document.getElementById(id);
  const ACTIVE = ["checking", "downloading", "verifying", "installing", "restarting", "health_check", "rolling_back"];
  let upd = null, disp = null, sys = null, updTimer = null;

  // ---- software update ---------------------------------------------------------------------
  async function loadUpd() {
    try { upd = await api("GET", "/api/update"); } catch (e) { upd = { error: e.message }; }
    renderUpd();
  }
  function renderUpd() {
    const dl = $("upd-stats"); dl.textContent = "";
    const row = (k, v) => dl.append(el("dt", { text: k }), el("dd", { text: v }));
    if (!upd || upd.error) { $("upd-msg").textContent = "Updates unavailable: " + ((upd && upd.error) || "…"); return; }
    const av = upd.available && typeof upd.available === "object" ? upd.available : {};
    const st = upd.status || {}, cfg = upd.config || {}, lr = upd.last_result;
    row("Installed", upd.current || upd.current_version || "?");
    row("Previous", upd.previous || upd.previous_version || "–");
    row("Available", av.version ? av.version + (av.size_bytes ? " (" + mb(av.size_bytes) + ")" : "") : "Up to date");
    if (upd.last_check_at) row("Last check", new Date(upd.last_check_at).toLocaleString());
    if (lr) row("Last update", (lr.version || "") + " - " + (lr.ok ? "installed" : "rolled back: " + (lr.reason || "failed")));
    const busy = ACTIVE.indexOf(st.phase) >= 0;
    $("upd-progress").hidden = !busy;
    $("upd-bar").style.width = Math.max(0, Math.min(100, st.progress || 0)) + "%";
    $("upd-msg").textContent = busy ? (st.message || st.phase) + " - do not unplug LYRA." : (st.phase === "failed" ? "Last attempt failed: " + (st.message || "") : "");
    const log = $("upd-log"); log.hidden = !av.changelog; log.textContent = av.changelog || "";
    $("upd-channel").querySelectorAll("button").forEach((b) => b.classList.toggle("on", b.dataset.c === (cfg.channel || "stable")));
    $("upd-auto").checked = !!cfg.auto;
    $("upd-install").disabled = busy || !av.version;
    $("upd-rollback").disabled = busy || !(upd.previous || upd.previous_version);
    $("upd-check").disabled = busy;
    clearTimeout(updTimer);
    if (busy) updTimer = setTimeout(() => loadUpd(), 2000);
  }
  const updCall = (path, body, msg) => act(async () => {
    const r = await api("POST", path, body || {});
    if (msg) toast((r && r.message) || msg);
    await loadUpd();
  });
  $("upd-check").onclick = updCall("/api/update/check", {}, "Checked for updates");
  $("upd-install").onclick = () => {
    if (!confirm("Install the update now? Music stops for about a minute while LYRA restarts.")) return;
    updCall("/api/update/install", { now: true }, "Installing…")();
  };
  $("upd-rollback").onclick = () => {
    if (!confirm("Go back to the previous version? LYRA restarts.")) return;
    updCall("/api/update/rollback", {}, "Rolling back…")();
  };
  $("upd-channel").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) updCall("/api/update/config", { channel: b.dataset.c })(); });
  $("upd-auto").onchange = (e) => updCall("/api/update/config", { auto: e.target.checked })();
  $("upd-upload").onclick = () => $("upd-file").click();
  $("upd-file").onchange = () => {
    const f = $("upd-file").files[0]; if (!f) return;
    const x = new XMLHttpRequest();
    x.open("POST", "/api/update/upload?filename=" + encodeURIComponent(f.name));
    x.setRequestHeader("X-Lyra-Local", "1");
    x.setRequestHeader("Content-Type", "application/octet-stream");
    if (U.pin()) x.setRequestHeader("X-Lyra-Pin", U.pin());
    $("upd-progress").hidden = false;
    x.upload.onprogress = (e) => { if (e.lengthComputable) { $("upd-bar").style.width = Math.round(e.loaded * 100 / e.total) + "%"; $("upd-msg").textContent = "Uploading " + f.name + "…"; } };
    x.onerror = () => { toast("Upload failed"); loadUpd(); };
    x.onload = () => {
      $("upd-file").value = "";
      let r = null; try { r = JSON.parse(x.responseText); } catch (e) { /* not JSON */ }
      if (x.status >= 300 || !r || !r.verified) { toast("Rejected: " + ((r && (r.message || (r.error && r.error.message))) || "not a valid signed LYRA update")); loadUpd(); return; }
      if (confirm("Verified LYRA " + r.version + ".\n\n" + (r.changelog || "") + "\n\nInstall now? Music stops for about a minute.")) updCall("/api/update/install", { source: "file", now: true }, "Installing " + r.version + "…")();
      else loadUpd();
    };
    x.send(f);
  };

  // ---- display + timezone -------------------------------------------------------------------
  const ZONES = ["Asia/Riyadh", "Asia/Dubai", "Asia/Kuwait", "Asia/Qatar", "Asia/Bahrain", "Africa/Cairo", "Europe/Istanbul", "Europe/London",
    "Europe/Paris", "Europe/Berlin", "America/New_York", "America/Los_Angeles", "Asia/Kolkata", "Asia/Singapore", "Asia/Tokyo", "Australia/Sydney", "UTC"];
  ZONES.forEach((z) => $("sys-tzl").append(el("option", { value: z })));
  async function loadDisp() {
    [disp, sys] = await Promise.all([api("GET", "/api/display"), api("GET", "/api/system")]);
    renderDisp(); renderSys();
  }
  function renderDisp() {
    if (!disp) return;
    $("disp-idle").value = String(disp.idle_timeout_s);
    $("disp-24").value = disp.clock_24h ? "1" : "0";
    $("disp-night").checked = !!disp.night_enabled;
    $("disp-ns").value = disp.night_start; $("disp-ne").value = disp.night_end;
    $("disp-bl-row").hidden = !disp.backlight_control;
    $("disp-bl").value = disp.brightness || 100;
    const nightNow = disp.night_now_until && new Date(disp.night_now_until) > new Date();
    $("disp-nightnow").textContent = nightNow ? "End night mode" : "Night mode now";
    $("disp-note").textContent = (disp.backlight_control ? "" : "This panel's backlight cannot be dimmed by software; night mode uses dim, warm colours instead. ") +
      (sys && !sys.ntp_synced ? "The clock is not synchronised yet (needs internet once)." : "");
    if (sys) $("sys-tz").value = sys.timezone || "";
  }
  $("disp-save").onclick = act(async () => {
    const body = { idle_timeout_s: +$("disp-idle").value, clock_24h: $("disp-24").value === "1", night_enabled: $("disp-night").checked,
      night_start: $("disp-ns").value || "22:00", night_end: $("disp-ne").value || "07:00" };
    if (disp && disp.backlight_control) body.brightness = +$("disp-bl").value;
    disp = await api("PATCH", "/api/display", body);
    const tz = $("sys-tz").value.trim();
    if (sys && tz && tz !== sys.timezone) sys = await api("POST", "/api/system/timezone", { timezone: tz });
    renderDisp(); renderSys(); toast("Display settings saved");
  });
  $("disp-nightnow").onclick = act(async () => {
    const on = disp && disp.night_now_until && new Date(disp.night_now_until) > new Date();
    let until = null;
    if (!on) {
      const [h, m] = ((disp && disp.night_end) || "07:00").split(":").map(Number);
      const d = new Date(); d.setHours(h, m, 0, 0); if (d <= new Date()) d.setDate(d.getDate() + 1);
      const p = (n) => String(n).padStart(2, "0");
      until = d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate()) + "T" + p(d.getHours()) + ":" + p(d.getMinutes());
    }
    disp = await api("PATCH", "/api/display", { night_now_until: until }); renderDisp();
  });

  // ---- system: SSH + verbose boot ---------------------------------------------------------------
  function renderSys() {
    if (!sys) return;
    const dl = $("sys-stats"); dl.textContent = "";
    const row = (k, v) => dl.append(el("dt", { text: k }), el("dd", { text: v }));
    row("Version", sys.version || "?"); if (sys.image_version) row("Image", sys.image_version);
    row("Time", sys.ntp_synced ? "synchronised (" + sys.timezone + ")" : "not synchronised yet");
    const s = sys.ssh || {};
    $("ssh-toggle").textContent = s.enabled ? "Turn off" : "Turn on";
    $("ssh-info").textContent = (s.active ? "On - ssh <your-user>@" + (s.ip || "lyra.local") : "Off") + " · " + (s.keys || 0) + " key(s)" +
      (s.password_auth ? " · password login allowed" : " · keys only");
    $("ssh-pw").checked = !!s.password_auth;
    $("sys-verbose").checked = !!sys.verbose_boot;
  }
  const sshSet = (extra) => act(async () => {
    const s = (sys && sys.ssh) || {};
    sys = await api("POST", "/api/system/ssh", Object.assign({ enabled: !!s.enabled }, extra)); renderSys();
  });
  $("ssh-toggle").onclick = () => {
    const s = (sys && sys.ssh) || {};
    if (!s.enabled && !s.keys && !s.password_auth && !confirm("No SSH key added yet and password login is off - you will not be able to log in until you add a key. Turn on anyway?")) return;
    sshSet({ enabled: !s.enabled })();
  };
  $("ssh-pw").onchange = (e) => {
    if (e.target.checked && !confirm("Allow password login over SSH? Use a strong password for the admin user.")) { e.target.checked = false; return; }
    sshSet({ password_auth: e.target.checked })();
  };
  $("ssh-addkey").onclick = act(async () => {
    const v = await ask({ title: "Add SSH public key", text: "Paste one line from ~/.ssh/id_ed25519.pub (starts with ssh-ed25519).",
      fields: [{ name: "k", label: "Public key" }], validate: (x) => /^(ssh-|ecdsa-|sk-)/.test(x.k.trim()) ? null : "That does not look like a public key.", ok: "Add" });
    if (v) { await sshSet({ add_key: v.k.trim() })(); toast("Key added"); }
  });
  $("ssh-clear").onclick = () => { if (confirm("Remove all SSH keys added here?")) sshSet({ clear_keys: true })(); };
  $("sys-verbose").onchange = (e) => act(async () => { sys = await api("POST", "/api/system/verbose-boot", { enabled: e.target.checked }); renderSys(); toast("Applies on the next boot"); })();

  const loadAll = () => { loadUpd(); loadDisp().catch((e) => toast(e.message)); };
  window.addEventListener("hashchange", () => { if (location.hash === "#device") loadAll(); });
  if (location.hash === "#device") loadAll();

  // ---- keyboard gesture: 5x Backspace within 3 s, never inside a text field ----------------------
  let bs = [];
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Backspace" || e.ctrlKey || e.altKey || e.metaKey) return;
    const t = e.target;
    if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) return;   // normal editing
    e.preventDefault();                                     // never browser "back"
    const now = Date.now();
    bs = bs.filter((x) => now - x <= 3000); bs.push(now);
    if (bs.length >= 5) { bs = []; if (window.lyraVideos && window.lyraVideos.open) window.lyraVideos.open(); }
  });
})();
