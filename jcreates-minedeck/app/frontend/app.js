"use strict";
// MineDeck frontend: vanilla JS, dark, responsive, no build step.

const $ = (id) => document.getElementById(id);
const state = {
  settings: { sounds: true },
  status: null,
  ws: null,
  wsTries: 0,
  activeTask: null,
  lastRunning: false,
  crashOffered: false,
  lastCrashed: false,
};

/* ---------------------------------------------------------------- sounds */
let audioCtx = null;
function beep(kind) {
  if (!state.settings.sounds) return;
  try {
    audioCtx = audioCtx || new (window.AudioContext || window.webkitAudioContext)();
    const now = audioCtx.currentTime;
    const mk = (f, t0, d, type = "sine", g = 0.07) => {
      const o = audioCtx.createOscillator(), v = audioCtx.createGain();
      o.type = type; o.frequency.value = f;
      v.gain.value = g;
      o.connect(v); v.connect(audioCtx.destination);
      o.start(now + t0); o.stop(now + t0 + d);
    };
    if (kind === "done") { mk(660, 0, .09); mk(880, .1, .13); }
    else if (kind === "fail") { mk(170, 0, .28, "square", .05); }
    else if (kind === "down") { mk(440, 0, .12); mk(300, .13, .2); }
    else if (kind === "up") { mk(520, 0, .08); mk(700, .09, .11); }
  } catch (e) {}
}

/* ---------------------------------------------------------------- toasts */
function toast(msg, isErr = false, html = false) {
  const el = document.createElement("div");
  el.className = "toast" + (isErr ? " err" : "");
  if (html) el.innerHTML = msg; else el.textContent = msg;
  $("toasts").appendChild(el);
  setTimeout(() => el.remove(), isErr ? 7000 : 5000);
}

/* ------------------------------------------------------------------ api */
async function api(path, opts = {}) {
  const res = await fetch(path, Object.assign({ credentials: "same-origin" }, opts));
  if (res.status === 401) { showLogin(); throw new Error("not signed in"); }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || data.error || res.statusText);
  return data;
}
const post = (path, body) => api(path, {
  method: "POST", headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body || {}),
});
const put = (path, body) => api(path, {
  method: "PUT", headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body || {}),
});

function fmtSize(n) {
  if (n == null) return "";
  if (n > 1 << 30) return (n / (1 << 30)).toFixed(1) + " GB";
  if (n > 1 << 20) return (n / (1 << 20)).toFixed(1) + " MB";
  if (n > 1024) return (n / 1024).toFixed(0) + " KB";
  return n + " B";
}
function fmtAgo(iso) {
  if (!iso) return "";
  const t = new Date(iso).getTime();
  if (isNaN(t)) return iso;
  const s = Math.max(0, (Date.now() - t) / 1000);
  if (s < 90) return Math.round(s) + "s ago";
  if (s < 5400) return Math.round(s / 60) + " min ago";
  if (s < 172800) return Math.round(s / 3600) + "h ago";
  return Math.round(s / 86400) + "d ago";
}
function fmtUptime(sec) {
  if (sec == null) return "";
  const h = Math.floor(sec / 3600), m = Math.floor(sec % 3600 / 60);
  return h ? h + "h " + m + "m up" : m + "m up";
}

/* ------------------------------------------------------------------ tabs */
document.querySelectorAll("#nav button").forEach((b) =>
  b.addEventListener("click", () => {
    document.querySelectorAll("#nav button").forEach((x) => x.classList.remove("active"));
    document.querySelectorAll(".tab").forEach((x) => x.classList.remove("active"));
    b.classList.add("active");
    $("tab-" + b.dataset.tab).classList.add("active");
    if (b.dataset.tab === "players") loadPlayers();
    if (b.dataset.tab === "backups") loadBackups();
    if (b.dataset.tab === "files") { loadFiles(); loadTrash(); }
    if (b.dataset.tab === "logs") loadLogs();
    if (b.dataset.tab === "control") loadSettings();
  }));

/* ------------------------------------------------------------------ login */
function showLogin() {
  $("app").classList.add("hidden");
  $("login").classList.remove("hidden");
}
$("login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("login-err").textContent = "";
  try {
    await post("/api/login", { password: $("login-pass").value });
    $("login-pass").value = "";
    $("login").classList.add("hidden");
    $("app").classList.remove("hidden");
    boot();
  } catch (err) {
    $("login-err").textContent = err.message === "not signed in" ? "Wrong password" : err.message;
  }
});

/* ---------------------------------------------------------------- status */
const es = { src: null };
function startSSE() {
  if (es.src) es.src.close();
  es.src = new EventSource("/api/events");
  es.src.onmessage = (ev) => { try { applyStatus(JSON.parse(ev.data)); } catch (e) {} };
}
function applyStatus(s) {
  state.status = s;
  const pill = $("status-pill");
  if (s.running) { pill.textContent = "up"; pill.className = "pill pill-up"; }
  else { pill.textContent = "down"; pill.className = "pill pill-down"; }
  if (s.running !== state.lastRunning) {
    beep(s.running ? "up" : "down");
    state.lastRunning = s.running;
  }
  $("ov-status").textContent = s.running ? "Running" : "Down";
  $("ov-status").style.color = s.running ? "var(--accent2)" : "var(--err)";
  $("ov-uptime").textContent = s.running && s.stats ? fmtUptime(s.stats.uptime) : "not running";
  $("ov-version").textContent = s.version ? ("version " + s.version) : "";
  const pl = s.players || {};
  $("ov-players").textContent = pl.count == null ? "-" : pl.count + (pl.max ? " / " + pl.max : "");
  $("ov-playerlist").textContent = (pl.list || []).join(", ");
  $("ov-mem").textContent = s.stats ? s.stats.mem_mb + " MB" : "-";
  $("ov-cpu").textContent = s.stats ? s.stats.cpu_pct + "%" : "-";
  $("ov-lastrestart").textContent = s.last_start ? fmtAgo(s.last_start.at) : "never";
  $("ov-laststop").textContent = s.last_stop ? ("last stop " + fmtAgo(s.last_stop.at)) : "";
  $("eula-banner").classList.toggle("hidden", !s.needs_eula);
  $("nojar-banner").classList.toggle("hidden", !!s.jar_found);
  const freshCrash = !!s.crashed && !state.lastCrashed;
  state.lastCrashed = !!s.crashed;
  if (freshCrash) state.crashOffered = false;
  $("crash-banner").classList.toggle("hidden", !s.crashed || state.crashOffered === true);
  if (freshCrash) { beep("fail"); toast("Looks like a crash - check Logs", true); }
}

/* ---------------------------------------------------------------- console */
function lineEl(entry) {
  const div = document.createElement("div");
  div.className = "log-line l-" + (entry.cls || "info");
  div.textContent = (entry.ts ? entry.ts.slice(11, 19) + " " : "") + entry.line;
  return div;
}
function appendLine(entry, pane) {
  const target = pane || $("console-pane");
  if (target.id === "console-pane" && /RCON (Client|Listener)/.test(entry.line || "")) return;
  target.appendChild(lineEl(entry));
  while (target.childElementCount > 2500) target.removeChild(target.firstChild);
  target.scrollTop = target.scrollHeight;
}
function wsConnect() {
  if (state.ws) { try { state.ws.close(); } catch (e) {} }
  const proto = location.protocol === "https:" ? "wss://" : "ws://";
  const ws = new WebSocket(proto + location.host + "/ws");
  state.ws = ws;
  ws.onopen = () => { state.wsTries = 0; $("console-pane").textContent = ""; };
  ws.onmessage = (ev) => {
    try {
      const m = JSON.parse(ev.data);
      if (m.type === "log") {
        appendLine(m, $("console-pane"));
        if ($("tab-logs").classList.contains("active")) appendLine(m, $("logs-pane"));
      }
    } catch (e) {}
  };
  ws.onclose = () => {
    state.wsTries += 1;
    setTimeout(wsConnect, Math.min(10000, 1000 * state.wsTries));
  };
}
function sendCmd(cmd) {
  if (!cmd) return;
  if (state.ws && state.ws.readyState === 1) state.ws.send(JSON.stringify({ type: "cmd", cmd }));
  else { post("/api/console", { cmd }).catch((e) => toast(e.message, true)); }
  beep("done");
}
$("console-send").addEventListener("click", () => { sendCmd($("console-cmd").value.trim()); $("console-cmd").value = ""; });
/* ------------------------------------------------- command autocomplete */
const MC_COMMANDS = ["advancement","ban","ban-ip","banlist","bossbar","clear","clone","damage","data","datapack","debug","defaultgamemode","deop","difficulty","effect","enchant","execute","experience","fill","fillbiome","forceload","function","gamemode","gamerule","give","help","item","kick","kill","list","locate","loot","me","msg","op","particle","place","playsound","recipe","reload","ride","rotate","save-all","save-off","save-on","say","schedule","scoreboard","seed","setblock","setidletimeout","setworldspawn","spectate","spreadplayers","stop","stopsound","summon","tag","team","teammsg","teleport","tellraw","tick","time","title","tp","transfer","trigger","whitelist","worldborder","xp"];
const MC_ARGS = {
  gamemode: ["creative","survival","adventure","spectator"],
  difficulty: ["peaceful","easy","normal","hard"],
  weather: ["clear","rain","thunder"],
  gamerule: ["keepInventory","doDaylightCycle","doMobSpawning","mobGriefing","doFireTick","announceAdvancements","commandBlockOutput","doWeatherCycle","pvp","randomTickSpeed","showCoordinates","spectatorsGenerateChunks"],
  whitelist: ["add","remove","list","on","off"],
  banlist: ["players","ips"],
  time: ["set","add","query"],
  effect: ["give","clear"],
  schedule: ["function","clear"],
};
const PLAYER_CMDS = ["kick","op","deop","ban","ban-ip","pardon","pardon-ip","tp","teleport","give","effect","summon","msg","w"];
function playerNames() {
  const s = state.status || {};
  return (s.players && s.players.list) || [];
}
let tabCtx = { head: null, matches: [], idx: 0, last: "" };
function tabComplete(input) {
  let text = input.value, head, tok;
  if (tabCtx.last && text === tabCtx.head + tabCtx.last + " ") {
    head = tabCtx.head; tok = "";            // same token, cycle the list
  } else {
    const mTok = text.match(/(\S*)$/);
    tok = mTok[1];
    head = text.slice(0, text.length - tok.length);
    const parts = head.trim().split(/\s+/).filter(Boolean);
    let cands;
    if (!parts.length) cands = MC_COMMANDS;
    else {
      const first = parts[0].toLowerCase();
      if (MC_ARGS[first] && parts.length < 2) cands = MC_ARGS[first];
      else if (first === "whitelist" && parts.length >= 2) cands = playerNames();
      else if (PLAYER_CMDS.includes(first)) cands = playerNames();
      else cands = MC_COMMANDS;
    }
    const key = tok.toLowerCase();
    tabCtx.head = head;
    tabCtx.matches = cands.filter(c => c.toLowerCase().startsWith(key) && c.toLowerCase() !== key);
    tabCtx.idx = 0;
  }
  if (!tabCtx.matches.length) { tabCtx.last = ""; return; }
  const pick = tabCtx.matches[tabCtx.idx % tabCtx.matches.length];
  tabCtx.idx++;
  tabCtx.last = pick;
  input.value = head + pick + " ";
}
$("console-cmd").addEventListener("keydown", (e) => {
  if (e.key === "Tab") { e.preventDefault(); tabComplete($("console-cmd")); return; }
  if (e.key !== "Tab") { tabCtx.head = null; tabCtx.last = ""; }
  if (e.key === "Enter") { sendCmd($("console-cmd").value.trim()); $("console-cmd").value = ""; }
});
$("console-cmd").addEventListener("input", () => { tabCtx.head = null; tabCtx.last = ""; });
document.querySelectorAll("[data-cmd]").forEach((b) =>
  b.addEventListener("click", () => sendCmd(b.dataset.cmd)));

/* ------------------------------------------------------------------ logs */
async function loadLogs() {
  const d = await api("/api/logs?lines=3000");
  const pane = $("logs-pane");
  pane.textContent = "";
  if (!d.exists) {
    appendLine({ line: "no latest.log yet - it appears when the server first starts", cls: "info" }, pane);
    $("logs-note").textContent = "";
    return;
  }
  for (const ln of d.lines) appendLine({ line: ln, cls: classifyFront(ln) }, pane);
  $("logs-note").textContent = "history loaded; new lines appear live";
}
function classifyFront(line) {
  if (line.includes("WARN")) return "warn";
  if (line.includes("ERROR") || line.includes("Exception")) return "error";
  if (line.includes("joined the game") || line.includes("left the game")) return "join";
  if (/<[^<>\n]{1,32}>/.test(line)) return "chat";
  if (line.includes("Starting minecraft server version") || line.includes("Done (")) return "banner";
  return "info";
}
$("logs-reload").addEventListener("click", loadLogs);
$("logs-mclogs").addEventListener("click", async () => {
  try {
    const d = await post("/api/logs/mclogs");
    toast('Uploaded: <a href="' + d.url + '" target="_blank" rel="noreferrer">' + d.url + "</a>", false, true);
  } catch (e) { toast("mclo.gs upload failed: " + e.message, true); }
});
$("crash-upload").addEventListener("click", async () => {
  try {
    const d = await post("/api/logs/mclogs");
    state.crashOffered = true;
    $("crash-banner").classList.add("hidden");
    toast('Log uploaded: <a href="' + d.url + '" target="_blank" rel="noreferrer">' + d.url + "</a>", false, true);
  } catch (e) { toast("mclo.gs upload failed: " + e.message, true); }
});
$("crash-dismiss").addEventListener("click", () => { state.crashOffered = true; $("crash-banner").classList.add("hidden"); });
$("eula-accept").addEventListener("click", async () => {
  try { await post("/api/control", { action: "accept-eula" }); toast("EULA accepted - press Start in Control"); }
  catch (e) { toast(e.message, true); }
});

/* --------------------------------------------------------------- players */
async function loadPlayers() {
  try {
    const d = await api("/api/status");
    const box = $("pl-online");
    box.textContent = "";
    const list = (d.players && d.players.list) || [];
    if (!list.length) { box.innerHTML = '<span class="empty">none right now</span>'; }
    for (const name of list) {
      const row = document.createElement("div");
      row.className = "player-row";
      const nm = document.createElement("span"); nm.textContent = name; nm.className = "name";
      const acts = document.createElement("div"); acts.className = "acts";
      for (const [label, cmd] of [["kick", "kick " + name], ["op", "op " + name], ["ban", "ban " + name]]) {
        const b = document.createElement("button");
        b.textContent = label;
        b.addEventListener("click", () => sendCmd(cmd));
        acts.appendChild(b);
      }
      row.append(nm, acts); box.appendChild(row);
    }
    const ops = await api("/api/files/content?path=ops.json").catch(() => null);
    const wl = await api("/api/files/content?path=whitelist.json").catch(() => null);
    const ban = await api("/api/files/content?path=banned-players.json").catch(() => null);
    fillSimple($("pl-ops"), ops && ops.content ? JSON.parse(ops.content) : [], "name");
    fillSimple($("pl-whitelist"), wl && wl.content ? JSON.parse(wl.content) : [], "name");
    fillSimple($("pl-banned"), ban && ban.content ? JSON.parse(ban.content) : [], "name");
  } catch (e) { toast(e.message, true); }
}
function fillSimple(el, arr, key) {
  el.textContent = "";
  if (!arr.length) { el.innerHTML = '<span class="empty">none</span>'; return; }
  for (const it of arr) {
    const name = typeof it === "string" ? it : (it[key] || it.name || "?");
    const row = document.createElement("div");
    row.className = "player-row";
    const nm = document.createElement("span"); nm.textContent = name; nm.className = "name";
    const acts = document.createElement("div"); acts.className = "acts";
    const rm = document.createElement("button"); rm.textContent = "remove";
    rm.addEventListener("click", () => sendCmd((el === $("pl-ops") ? "deop " : "whitelist remove ") + name));
    acts.appendChild(rm);
    row.append(nm, acts); el.appendChild(row);
  }
}
$("wl-add-btn").addEventListener("click", () => {
  const v = $("wl-add").value.trim(); if (v) { sendCmd("whitelist add " + v); $("wl-add").value = ""; }
});
$("wl-off-btn").addEventListener("click", () => sendCmd("whitelist off"));

/* --------------------------------------------------------------- backups */
async function loadBackups() {
  try {
    const d = await api("/api/backups");
    const box = $("bk-list");
    box.textContent = "";
    $("ov-backups").textContent = d.backups.length;
    $("ov-backupinfo").textContent = d.backups[0] ? ("newest " + fmtAgo(d.backups[0].created)) : "none yet";
    if (!d.backups.length) { box.innerHTML = '<span class="empty">no backups yet - make your first one</span>'; return; }
    for (const b of d.backups) {
      const item = document.createElement("div");
      item.className = "item";
      const nm = document.createElement("span"); nm.className = "name"; nm.textContent = b.name;
      const acts = document.createElement("div"); acts.className = "acts";
      const rs = document.createElement("button"); rs.textContent = "Restore"; rs.className = "warn";
      rs.addEventListener("click", async () => {
        if (!confirm("Restore " + b.name + "? The current server folder moves to the 30-day recycle bin and the server stops first.")) return;
        const t = await post("/api/backups/restore", { name: b.name });
        watchTask(t.task);
      });
      const del = document.createElement("button"); del.textContent = "Delete"; del.className = "danger";
      del.addEventListener("click", async () => {
        if (!confirm("Delete " + b.name + "? It goes to the 30-day recycle bin.")) return;
        await api("/api/backups/" + b.name, { method: "DELETE" });
        toast("Backup moved to the recycle bin"); beep("done"); loadBackups();
      });
      acts.append(rs, del);
      const meta = document.createElement("span"); meta.className = "meta";
      meta.textContent = fmtSize(b.size) + " · " + fmtAgo(b.created);
      item.append(nm, meta, acts); box.appendChild(item);
    }
  } catch (e) { toast(e.message, true); }
}
$("bk-create").addEventListener("click", async () => {
  try { const t = await post("/api/backups/create"); watchTask(t.task); }
  catch (e) { toast(e.message, true); }
});

/* ----------------------------------------------------------------- files */
let fmDir = "";
function crumb(p) { return "/" + p; }
async function loadFiles(path) {
  fmDir = path === undefined ? fmDir : path;
  $("fm-path").textContent = crumb(fmDir);
  try {
    const d = await api("/api/files?path=" + encodeURIComponent(fmDir));
    const box = $("fm-list");
    box.textContent = "";
    if (!d.entries.length) { box.innerHTML = '<span class="empty">empty folder</span>'; }
    for (const e of d.entries) {
      const item = document.createElement("div");
      item.className = "item";
      const nm = document.createElement("span"); nm.className = "name";
      nm.textContent = (e.dir ? "[dir] " : "") + e.name;
      const meta = document.createElement("span"); meta.className = "meta";
      meta.textContent = e.dir ? "" : fmtSize(e.size) + " · " + fmtAgo(new Date(e.mtime * 1000).toISOString());
      const acts = document.createElement("div"); acts.className = "acts";
      if (e.dir) {
        const open = document.createElement("button"); open.textContent = "Open";
        open.addEventListener("click", () => loadFiles(fmDir ? fmDir + "/" + e.name : e.name));
        acts.appendChild(open);
      } else {
        const dl = document.createElement("a");
        dl.href = "/api/files/download?path=" + encodeURIComponent(fmDir ? fmDir + "/" + e.name : e.name);
        dl.textContent = "Download"; dl.className = "ghost";
        const dlBtn = document.createElement("button"); dlBtn.textContent = "Download";
        dlBtn.addEventListener("click", () => { location.href = dl.href; });
        acts.appendChild(dlBtn);
        const ed = document.createElement("button"); ed.textContent = "Edit";
        ed.addEventListener("click", () => editFile(fmDir ? fmDir + "/" + e.name : e.name));
        acts.appendChild(ed);
      }
      const del = document.createElement("button"); del.textContent = "Delete"; del.className = "danger";
      del.addEventListener("click", async () => {
        if (!confirm("Delete " + e.name + "? It goes to the 30-day recycle bin.")) return;
        await post("/api/files/delete", { path: fmDir ? fmDir + "/" + e.name : e.name });
        toast("Moved to the recycle bin"); beep("done"); loadFiles();
      });
      acts.appendChild(del);
      item.append(nm, meta, acts); box.appendChild(item);
    }
  } catch (e) { toast(e.message, true); }
}
function editFile(path) {
  api("/api/files/content?path=" + encodeURIComponent(path)).then((d) => {
    const val = prompt("Editing " + path + " - save?", d.content);
    if (val === null) return;
    put("/api/files/content", { path, content: val }).then(() => { toast("Saved"); beep("done"); loadFiles(); })
      .catch((e) => toast(e.message, true));
  }).catch((e) => toast(e.message, true));
}
$("fm-up").addEventListener("click", () => {
  if (!fmDir) return;
  const parts = fmDir.split("/");
  parts.pop();
  loadFiles(parts.join("/"));
});
$("fm-mkdir").addEventListener("click", async () => {
  const name = prompt("New folder name"); if (!name) return;
  await post("/api/files/mkdir", { path: fmDir ? fmDir + "/" + name : name });
  loadFiles();
});
$("fm-upload").addEventListener("change", async () => {
  for (const f of $("fm-upload").files) {
    const fd = new FormData();
    fd.append("path", fmDir);
    fd.append("file", f);
    const res = await fetch("/api/files/upload", { method: "POST", body: fd, credentials: "same-origin" });
    if (!res.ok) toast("Upload failed: " + f.name, true);
  }
  toast("Upload finished"); beep("done"); loadFiles();
  $("fm-upload").value = "";
});
$("import-btn").addEventListener("click", async () => {
  const f = $("import-file").files[0];
  if (!f) { toast("Pick a zip first", true); return; }
  if (!confirm("Import " + f.name + "? Current server files move to the 30-day recycle bin first.")) return;
  const fd = new FormData();
  fd.append("file", f);
  try {
    const res = await fetch("/api/import", { method: "POST", body: fd, credentials: "same-origin" });
    const d = await res.json();
    if (!res.ok) throw new Error(d.detail || "import failed");
    watchTask(d.task);
  } catch (e) { toast(e.message, true); }
});
async function loadTrash() {
  try {
    const d = await api("/api/trash");
    const box = $("trash-list");
    box.textContent = "";
    if (!d.items.length) { box.innerHTML = '<span class="empty">empty - deleted things wait here ' + d.days + ' days</span>'; return; }
    for (const it of d.items) {
      const item = document.createElement("div");
      item.className = "item";
      const nm = document.createElement("span"); nm.className = "name"; nm.textContent = it.name;
      const meta = document.createElement("span"); meta.className = "meta";
      meta.textContent = fmtSize(it.size) + " · " + fmtAgo(it.moved_at) + " · " + it.kind;
      const acts = document.createElement("div"); acts.className = "acts";
      const rs = document.createElement("button"); rs.textContent = "Restore";
      rs.addEventListener("click", async () => {
        try { await post("/api/trash/restore", { id: it.id }); toast("Restored"); beep("done"); loadTrash(); loadFiles(); }
        catch (e) { toast(e.message, true); }
      });
      const del = document.createElement("button"); del.textContent = "Delete forever"; del.className = "danger";
      del.addEventListener("click", async () => {
        if (!confirm("Delete " + it.name + " forever?")) return;
        await post("/api/trash/delete", { id: it.id });
        toast("Deleted forever"); loadTrash();
      });
      acts.append(rs, del);
      item.append(nm, meta, acts); box.appendChild(item);
    }
  } catch (e) { toast(e.message, true); }
}

/* --------------------------------------------------------------- control */
$("ctl-start").addEventListener("click", async () => {
  try { await post("/api/control", { action: "start" }); toast("Starting - watch the console"); }
  catch (e) { toast(e.message, true); }
});
$("ctl-stop").addEventListener("click", async () => {
  if (!confirm("Stop the server? Players get kicked.")) return;
  try { const t = await post("/api/control", { action: "stop" }); if (t.task) watchTask(t.task); } catch (e) { toast(e.message, true); }
});
$("ctl-restart").addEventListener("click", async () => {
  if (!confirm("Restart the server? Players get kicked.")) return;
  try { const t = await post("/api/control", { action: "restart" }); if (t.task) watchTask(t.task); } catch (e) { toast(e.message, true); }
});
async function loadSettings() {
  const s = await api("/api/settings");
  state.settings = s;
  $("st-bken").checked = !!s.backup_enabled;
  $("st-bkhour").value = s.backup_hour;
  $("st-retention").value = s.retention_days;
  $("st-trash").value = s.trash_days;
  $("st-sounds").checked = !!s.sounds;
  const st = await api("/api/status");
  $("ctl-last").textContent = st.last_start ? ("last start " + fmtAgo(st.last_start.at)) : "never started yet";
}
$("st-save").addEventListener("click", async () => {
  try {
    const s = await put("/api/settings", {
      backup_enabled: $("st-bken").checked,
      backup_hour: parseInt($("st-bkhour").value || "4", 10),
      retention_days: parseInt($("st-retention").value || "3", 10),
      trash_days: parseInt($("st-trash").value || "30", 10),
      sounds: $("st-sounds").checked,
    });
    state.settings = s;
    toast("Settings saved"); beep("done");
  } catch (e) { toast(e.message, true); }
});

/* ----------------------------------------------------------------- tasks */
function watchTask(tid) {
  state.activeTask = tid;
  $("task-bar").classList.remove("hidden");
  pollTask();
}
let taskTimer = null;
async function pollTask() {
  clearTimeout(taskTimer);
  if (!state.activeTask) { $("task-bar").classList.add("hidden"); return; }
  try {
    const t = await api("/api/tasks/" + state.activeTask);
    $("task-label").textContent = t.name + (t.message ? " - " + t.message : "");
    $("task-fill").style.width = t.progress + "%";
    if (t.status === "done") {
      finishTask(t, false);
    } else if (t.status === "error") {
      finishTask(t, true);
    } else {
      taskTimer = setTimeout(pollTask, 1000);
    }
  } catch (e) { taskTimer = setTimeout(pollTask, 2000); }
}
function finishTask(t, isErr) {
  state.activeTask = null;
  $("task-fill").style.width = "100%";
  setTimeout(() => $("task-bar").classList.add("hidden"), 600);
  if (isErr) { toast(t.name + " failed: " + (t.message || "unknown error"), true); beep("fail"); }
  else { toast(t.name + " finished"); beep("done"); }
  loadBackups(); loadTrash(); loadFiles();
}

/* ------------------------------------------------------------------ boot */
async function boot() {
  try {
    state.settings = await api("/api/settings");
  } catch (e) {}
  startSSE();
  wsConnect();
  loadBackups();
  loadFiles();
  loadTrash();
  loadLogs();
}
api("/api/session/ok").then(() => { $("app").classList.remove("hidden"); boot(); })
  .catch(() => showLogin());
