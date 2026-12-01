"use strict";
/* Cleanup view: see how much space each host and guest could free, and clear it on demand.
   Uses $, esc, api, toast, store, ago, fmtSize, setHtml, state, refresh from app.js. */

const CL_OPTS = ["package_cache", "journal", "docker_build_cache", "docker_old_images"];
let clPicked = new Set();

function clOptions() {
  const d = (state && state.cleanup_defaults) || {};
  const saved = store.get("cleanupOpts", {});
  return {
    package_cache: d.package_cache, journal: d.journal, docker_build_cache: d.docker_build_cache,
    docker_old_images: d.docker_old_images, journal_mb: d.journal_mb || 100, docker_old_days: d.docker_old_days || 7,
    ...saved,
  };
}

const clKey = (host, vmid) => `${host}/${vmid === null || vmid === undefined ? "host" : vmid}`;

function clBar(scan) {
  if (!scan || scan.error || !scan.disk_total) return `<span class="muted">—</span>`;
  const pct = Math.round((scan.disk_used / scan.disk_total) * 100);
  const tone = pct >= 90 ? "bad" : pct >= 80 ? "warn" : "ok";
  return `<div class="cl-disk" title="${fmtSize(scan.disk_used)} of ${fmtSize(scan.disk_total)} used">
    <div class="cl-bar"><span class="${tone}" style="width:${Math.min(100, pct)}%"></span></div><span class="cl-pct">${pct}%</span></div>`;
}

function clFree(scan, o) {
  if (!scan) return `<span class="muted">Not scanned</span>`;
  if (scan.error) return `<span class="err" title="${esc(scan.error)}">${esc(scan.error)}</span>`;
  const bits = [];
  const add = (label, bytes, on) => { if (bytes) bits.push(`<span class="cl-chip${on ? "" : " off"}" title="${on ? "" : "Switched off above"}">${label} ${fmtSize(bytes) || "&lt; 1 KB"}</span>`); };
  add("Packages", scan.pkg, o.package_cache);
  add("Logs", scan.journal, o.journal);
  add("Docker cache", scan.docker_build, o.docker_build_cache);
  add("Unused images", scan.docker_images, o.docker_old_images);
  return bits.length ? bits.join("") : `<span class="muted">Nothing much to clear</span>`;
}

function clRow(host, vmid, name, sub, c, o) {
  const key = clKey(host.name, vmid);
  if (!c || !c.supported) return "";
  const busy = c.job || c.scanning;
  const state_ = c.job ? `<button class="pill info running" data-log="${esc(c.job.id)}">${c.job.status === "queued" ? "Queued" : "Cleaning"}</button>`
    : c.scanning ? `<span class="pill info running">Scanning</span>` : "";
  return `
    <div class="row cl-row">
      <label class="cl-pick"><input type="checkbox" data-pick="${esc(key)}" ${clPicked.has(key) ? "checked" : ""} ${busy ? "disabled" : ""}>
        <span class="ct-name"><strong>${esc(name)}</strong>${vmid !== null ? `<span class="vmid">${vmid}</span>` : ""}<span class="os">${esc(sub)}</span></span></label>
      <div>${clBar(c.scan)}</div>
      <div class="cl-free">${clFree(c.scan, o)}</div>
      <div class="state">${state_}${c.scan && !busy ? `<span class="muted cl-when">${ago(c.scan.scanned_at)}</span>` : ""}
        <button class="btn small" data-clean="${esc(key)}" ${busy ? "disabled" : ""}>Clean</button></div>
    </div>`;
}

function clEligible(h) {
  const keys = [];
  if (h.cleanup && h.cleanup.supported && !h.cleanup.job && !h.cleanup.scanning) keys.push(clKey(h.name, null));
  for (const c of h.containers) {
    if (c.cleanup && c.cleanup.supported && !c.cleanup.job && !c.cleanup.scanning) keys.push(clKey(h.name, c.vmid));
  }
  return keys;
}

function clHost(h, o) {
  const rows = [clRow(h, null, `${h.name} (host)`, h.kind === "pve" ? "Proxmox VE" : h.kind === "pbs" ? "Backup Server" : "Server", h.cleanup, o)];
  for (const c of h.containers) rows.push(clRow(h, c.vmid, c.name, c.type === "vm" ? "VM" : "LXC", c.cleanup, o));
  const body = rows.join("");
  if (!body) return "";
  const keys = clEligible(h);
  const on = keys.filter((k) => clPicked.has(k)).length;
  return `
    <section class="panel" data-host="${esc(h.name)}">
      <div class="host-head">
        <div class="host-title"><strong>${esc(h.name)}</strong><span>${esc(h.address)}</span></div>
        <div class="host-actions">
          <label class="cl-all"><input type="checkbox" data-pick-host="${esc(h.name)}" ${keys.length && on === keys.length ? "checked" : ""}
            ${on > 0 && on < keys.length ? 'data-partial="1"' : ""} ${keys.length ? "" : "disabled"}> Select all</label>
          <button class="btn small" data-scan-host="${esc(h.name)}">Scan</button>
        </div>
      </div>
      <div class="rows">${body}</div>
    </section>`;
}

function renderCleanup() {
  const root = $("#view-cleanup");
  if (!state || !root || root.hidden) return;
  if (root.contains(document.activeElement) && document.activeElement.tagName === "INPUT" && document.activeElement.type === "number") return;
  const o = clOptions();
  const box = (k, text) => `<label class="check"><input type="checkbox" data-opt="${k}" ${o[k] ? "checked" : ""}> <span>${text}</span></label>`;
  const picked = clPicked.size;
  const hosts = state.hosts.map((h) => clHost(h, o)).join("");
  setHtml(root, `
    <section class="panel cl-tools">
      <div class="cl-options">
        ${box("package_cache", "Package cache")}
        <span class="cl-inline">${box("journal", "Trim logs to")}<input type="number" data-num="journal_mb" min="10" max="10000" value="${o.journal_mb}"> MB</span>
        ${box("docker_build_cache", "Docker build cache")}
        <span class="cl-inline">${box("docker_old_images", "Docker images unused for")}<input type="number" data-num="docker_old_days" min="1" max="365" value="${o.docker_old_days}"> days</span>
      </div>
      <p class="hint">Volumes are never touched. "Clean" uses the options above; the automatic cleanup after updates is set under
        <a href="#settings">Settings</a>.</p>
      <div class="cl-buttons">
        <button class="btn" data-scan-all ${state.scanning ? "disabled" : ""}>${state.scanning ? "Scanning…" : "Scan disk usage"}</button>
        <button class="btn" data-clean-all ${clAllKeys().length ? "" : "disabled"}>Clean all${clAllKeys().length ? ` (${clAllKeys().length})` : ""}</button>
        <button class="btn primary" data-clean-picked ${picked ? "" : "disabled"}>Clean selected${picked ? ` (${picked})` : ""}</button>
      </div>
    </section>
    ${hosts || `<section class="panel empty-state"><strong>No hosts yet</strong><p class="muted">Add your hosts in <a href="#settings">Settings</a>.</p></section>`}`);
  root.querySelectorAll("[data-partial]").forEach((el) => { el.indeterminate = true; });
}

function clAllKeys() {
  return state ? state.hosts.flatMap(clEligible) : [];
}

function clTargets(keys) {
  return keys.map((k) => {
    const i = k.lastIndexOf("/");
    const host = k.slice(0, i), id = k.slice(i + 1);
    return { host, vmid: id === "host" ? null : Number(id) };
  });
}

async function clRun(keys, btn) {
  if (!keys.length) return;
  if (btn) btn.disabled = true;
  try {
    const r = await api("/api/cleanup/run", { targets: clTargets(keys), options: clOptions() });
    toast(`Cleaning ${r.jobs.length} target${r.jobs.length === 1 ? "" : "s"}…`);
    clPicked.clear();
  } catch (e) { toast(e.message); }
  refresh();
}

$("#view-cleanup").addEventListener("click", async (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  if (b.dataset.log) return openLog(b.dataset.log);
  if (b.dataset.clean) return clRun([b.dataset.clean], b);
  if (b.hasAttribute("data-clean-picked")) return clRun([...clPicked], b);
  if (b.hasAttribute("data-clean-all")) {
    const keys = clAllKeys();
    if (keys.length && confirm(`Clean ${keys.length} target${keys.length === 1 ? "" : "s"} with the options shown above?`)) clRun(keys, b);
    return;
  }
  if (b.hasAttribute("data-scan-all") || b.dataset.scanHost) {
    b.disabled = true;
    try { await api("/api/cleanup/scan", b.dataset.scanHost ? { host: b.dataset.scanHost } : {}); } catch (err) { toast(err.message); }
    refresh();
  }
});

$("#view-cleanup").addEventListener("change", (e) => {
  const t = e.target;
  if (t.dataset.pickHost !== undefined) {
    const h = state.hosts.find((x) => x.name === t.dataset.pickHost);
    for (const k of h ? clEligible(h) : []) t.checked ? clPicked.add(k) : clPicked.delete(k);
    return renderCleanup();
  }
  if (t.dataset.pick) { t.checked ? clPicked.add(t.dataset.pick) : clPicked.delete(t.dataset.pick); return renderCleanup(); }
  const saved = store.get("cleanupOpts", {});
  if (t.dataset.opt) saved[t.dataset.opt] = t.checked;
  else if (t.dataset.num) saved[t.dataset.num] = Number(t.value) || undefined;
  else return;
  store.set("cleanupOpts", saved);
  renderCleanup();
});
