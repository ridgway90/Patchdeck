"""Patchdeck: a small update dashboard for Proxmox hosts and their LXC containers."""
import asyncio
import base64
import contextlib
import copy
import datetime as dt
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import secrets
import time
from pathlib import Path

import yaml
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import apps, registry, sshsetup
from .apps import APP
from .notify import discord
from .proxmox import (APK_UPGRADE, APT_UPGRADE, HEALTH_WAIT, HOST_KINDS, Host, cleanup_script, family,
                      stack_update_script)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("patchdeck")
logging.getLogger("asyncssh").setLevel(logging.WARNING)

CONFIG_PATH = Path(os.environ.get("PATCHDECK_CONFIG", "/data/config.yaml"))
DATA_DIR = Path(os.environ.get("PATCHDECK_DATA", CONFIG_PATH.parent))
STATIC = Path(__file__).parent / "static"


# ---------------------------------------------------------------- config
# config.yaml is the source of truth. The Settings page edits it (RAW) and the app reloads
# the derived values (CFG and the globals below) without a restart. Env vars override secrets.

TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def read_raw():
    return yaml.safe_load(CONFIG_PATH.read_text()) or {}


def hhmm(t):
    # YAML reads an unquoted 18:30 as the number 1110 (minutes); turn it back into "18:30".
    return f"{t // 60:02d}:{t % 60:02d}" if isinstance(t, int) else str(t)


def normalise_maintenance(cfg):
    """Maintenance windows + per-target schedules. Migrates the older single-window format
    (maintenance.enabled/days/start/end + maintenance_only)."""
    mw = cfg.get("maintenance") if isinstance(cfg.get("maintenance"), dict) else {}
    windows = mw.get("windows")
    if windows is None:
        windows = []
        if mw.get("enabled"):
            windows = [{"name": "Default", "days": mw.get("days", list(range(7))),
                        "start": mw.get("start", "02:00"), "end": mw.get("end", "05:00")}]
    out, seen = [], set()
    for w in windows:
        name = str(w.get("name") or "").strip()
        if not name or name in seen:
            raise ValueError("Each maintenance window needs a unique name")
        seen.add(name)
        start, end = hhmm(w.get("start", "02:00")), hhmm(w.get("end", "05:00"))
        for t in (start, end):
            if not TIME_RE.match(t):
                raise ValueError(f"Invalid time {t!r} in window {name!r}, use HH:MM")
        if start == end:
            raise ValueError(f"Window {name!r}: start and end can't be the same")
        days = sorted({int(d) for d in w.get("days", range(7))})
        if any(d < 0 or d > 6 for d in days):
            raise ValueError(f"Window {name!r}: invalid day")
        out.append({"name": name, "days": days, "start": start, "end": end})
    schedules = {}
    for key, pol in (cfg.get("schedules") or {}).items():
        pol = pol or {}
        win = pol.get("window")
        if win not in seen:
            continue  # its window was removed
        schedules[str(key)] = {"window": win, "auto": bool(pol.get("auto")), "reboot": bool(pol.get("reboot"))}
    for key in cfg.get("maintenance_only") or []:  # old format
        if out:
            schedules.setdefault(str(key), {"window": out[0]["name"], "auto": False, "reboot": False})
    return {"windows": out}, schedules


def clamp(value, low, high, default):
    try:
        return min(high, max(low, int(value)))
    except (TypeError, ValueError):
        return default


EVERY_HOURS = (0, 1, 2, 3, 4, 6, 8, 12)  # 0 = off; otherwise a check on the hour every N hours


def effective(raw):
    cfg = copy.deepcopy(raw)
    for key in ("auth", "ssh", "schedule", "discord", "snapshots"):
        if not isinstance(cfg.get(key), dict):
            cfg[key] = {}
    cfg["schedule"].setdefault("check_times", ["08:00"])
    cfg["schedule"].setdefault("days", list(range(7)))
    try:
        cfg["schedule"]["every_hours"] = int(cfg["schedule"].get("every_hours") or 0)
    except (TypeError, ValueError):
        raise ValueError("schedule.every_hours must be a number of hours")
    if cfg["schedule"]["every_hours"] not in EVERY_HOURS:
        raise ValueError(f"schedule.every_hours must be one of {sorted(EVERY_HOURS)}")
    dc = cfg["discord"]
    dc["on_check"] = "off" if dc.get("on_check") == "off" else "new"  # (the old "always" mode is gone)
    dc["daily"] = bool(dc.get("daily", True))
    dc["daily_time"] = hhmm(dc.get("daily_time") or "08:00")
    if not TIME_RE.match(str(dc["daily_time"])):
        raise ValueError(f"Invalid discord.daily_time {dc['daily_time']!r}, use HH:MM")
    cfg["exclude"] = cfg.get("exclude") or []
    dk = cfg.get("docker") if isinstance(cfg.get("docker"), dict) else {}
    logins = []
    for lg in dk.get("logins") or []:
        if isinstance(lg, dict) and lg.get("username"):
            logins.append({"registry": registry.normalise_registry(lg.get("registry")),
                           "username": str(lg["username"]), "token": str(lg.get("token") or "")})
    if os.environ.get("DOCKERHUB_USERNAME") and os.environ.get("DOCKERHUB_TOKEN"):
        logins = [lg for lg in logins if lg["registry"] != "registry-1.docker.io"]
        logins.append({"registry": "registry-1.docker.io", "username": os.environ["DOCKERHUB_USERNAME"],
                       "token": os.environ["DOCKERHUB_TOKEN"], "env": True})
    wn = cfg.get("windows_updates") if isinstance(cfg.get("windows_updates"), dict) else {}
    cfg["windows_updates"] = {"drivers": bool(wn.get("drivers", False))}
    cfg["docker"] = {"enabled": bool(dk.get("enabled", True)), "prune": bool(dk.get("prune", True)),
                     "health_check": bool(dk.get("health_check", True)), "logins": logins}
    ap = cfg.get("apps") if isinstance(cfg.get("apps"), dict) else {}
    env_token = os.environ.get("PATCHDECK_GITHUB_TOKEN") or ""
    cl = cfg.get("cleanup") if isinstance(cfg.get("cleanup"), dict) else {}
    cfg["cleanup"] = {"enabled": bool(cl.get("enabled", True)), "package_cache": bool(cl.get("package_cache", True)),
                      "journal": bool(cl.get("journal", True)), "journal_mb": clamp(cl.get("journal_mb"), 10, 10000, 100),
                      "docker_build_cache": bool(cl.get("docker_build_cache", True)),
                      "docker_old_images": bool(cl.get("docker_old_images", False)),
                      "docker_old_days": clamp(cl.get("docker_old_days"), 1, 365, 7)}
    cfg["apps"] = {"enabled": bool(ap.get("enabled", True)), "token": env_token or str(ap.get("github_token") or ""),
                   "token_from_env": bool(env_token), "show_manual": bool(ap.get("show_manual", True))}
    cfg["maintenance"], cfg["schedules"] = normalise_maintenance(cfg)
    hosts = []
    for h in cfg.get("hosts") or []:
        if isinstance(h, dict) and h.get("name") and h.get("address"):
            hosts.append({**h, "name": str(h["name"]), "address": str(h["address"])})
        else:
            log.warning("Ignoring host entry without a name and address in config.yaml: %r", h)
    cfg["hosts"] = hosts
    if os.environ.get("PATCHDECK_PASSWORD"):
        cfg["auth"]["password"] = os.environ["PATCHDECK_PASSWORD"]
    if os.environ.get("DISCORD_WEBHOOK"):
        cfg["discord"]["webhook"] = os.environ["DISCORD_WEBHOOK"]
    if not cfg["auth"].get("password") and not cfg["auth"].get("disabled"):
        raise SystemExit("Set auth.password in config.yaml (or PATCHDECK_PASSWORD).")
    cfg["schedule"]["check_times"] = [hhmm(t) for t in cfg["schedule"]["check_times"] or []]
    for t in cfg["schedule"]["check_times"]:
        if not TIME_RE.match(str(t)):
            raise ValueError(f"Invalid check time {t!r}, use HH:MM")
    return cfg


RAW = read_raw()
CFG = effective(RAW)
HOSTS = {}
HOST_LOCKS = {}
SCHEDULE_CHANGED = asyncio.Event()
DAILY_CHANGED = asyncio.Event()
MAINT_CHANGED = asyncio.Event()


def apply_config():
    """Rebuild everything derived from CFG."""
    global SSH, KNOWN_HOSTS, KEY_FILE, HOSTS, SNAP, EXCLUDE, DISCORD, WINDOWS, SCHEDULES, DOCKER, APPS, CLEANUP
    SSH = CFG["ssh"]
    kh = SSH.get("known_hosts", str(DATA_DIR / "known_hosts"))
    KNOWN_HOSTS = None if kh in ("none", "off", False) else kh
    KEY_FILE = SSH.get("key_file", str(DATA_DIR / "id_ed25519"))
    HOSTS = {
        h["name"]: Host(
            name=h["name"], address=h["address"], port=int(h.get("port", 22)),
            user=h.get("user") or ("truenas_admin" if h.get("type") == "truenas" else SSH.get("user", "root")),
            key_file=h.get("key_file", KEY_FILE),
            known_hosts=KNOWN_HOSTS,
            console_url=h.get("console_url", CFG.get("console_url")),
            host_console_url=h.get("host_console_url", CFG.get("host_console_url")),
            kind=h.get("type", "pve"),
        )
        for h in CFG["hosts"]
    }
    for name, h in HOSTS.items():
        HOST_LOCKS.setdefault(name, asyncio.Lock())
        h.win_drivers = CFG["windows_updates"]["drivers"]
    SNAP = {"enabled": bool(CFG["snapshots"].get("enabled", True)),
            "keep": int(CFG["snapshots"].get("keep", 2)),
            "on_failure": CFG["snapshots"].get("on_failure", "abort")}
    EXCLUDE = {int(v) for v in CFG["exclude"]}
    DISCORD = CFG["discord"]
    DOCKER = CFG["docker"]
    CLEANUP = CFG["cleanup"]
    APPS = CFG["apps"]
    WINDOWS = CFG["maintenance"]["windows"]
    SCHEDULES = CFG["schedules"]


apply_config()
if KNOWN_HOSTS is None:
    log.warning("SSH host key checking is DISABLED (ssh.known_hosts: none)")


def save_config():
    """Validate RAW, write it to config.yaml (keeping a one-time backup), and reload."""
    global CFG
    cfg = effective(RAW)
    backup = CONFIG_PATH.with_name(CONFIG_PATH.name + ".bak")
    if CONFIG_PATH.exists() and not backup.exists():
        shutil.copy2(CONFIG_PATH, backup)
    tmp = CONFIG_PATH.with_suffix(".tmp")
    text = ("# Managed by Patchdeck's Settings page; comments are not preserved.\n"
            + yaml.safe_dump(RAW, sort_keys=False, allow_unicode=True))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # holds secrets: never world-readable
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(tmp, 0o600)
    tmp.replace(CONFIG_PATH)
    CFG = cfg
    apply_config()
    SCHEDULE_CHANGED.set()
    DAILY_CHANGED.set()
    MAINT_CHANGED.set()


@contextlib.contextmanager
def config_edit():
    """Edit RAW inside this block; it is validated and saved on exit. If anything fails, RAW is
    put back as it was, so one rejected change can't poison later saves."""
    backup = copy.deepcopy(RAW)
    try:
        yield
        save_config()
    except HTTPException:
        RAW.clear(); RAW.update(backup)
        raise
    except (ValueError, SystemExit) as e:
        RAW.clear(); RAW.update(backup)
        raise HTTPException(400, str(e) or "Invalid settings")
    except (TypeError, AttributeError, KeyError):
        RAW.clear(); RAW.update(backup)
        raise HTTPException(400, "Invalid settings")
    except BaseException:
        RAW.clear(); RAW.update(backup)
        raise


# ---------------------------------------------------------------- state

STATE_FILE = DATA_DIR / "state.json"
JOBS_FILE = DATA_DIR / "jobs.json"


def _load(path, default):
    try:
        return json.loads(path.read_text())
    except Exception:
        return default


STATE = _load(STATE_FILE, {"hosts": {}})
STATE.setdefault("hosts", {})
STATE.setdefault("known", None)    # every update seen so far, by exact version; None until first seeded
STATE.pop("notified", None)
STATE.setdefault("scheduled", [])  # updates waiting for the maintenance window
STATE.setdefault("reboots", [])    # reboots Patchdeck was asked to do and hasn't confirmed done yet
STATE.setdefault("cleanup", {})    # last disk-usage scan per target, for the Cleanup page
STATE["next_check"] = None


def save_state():
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(STATE))
    tmp.replace(STATE_FILE)


class Job:
    def __init__(self, kind, host, vmid=None, name=None, snapshot=False, batch=None, auto=False):
        self.id = secrets.token_hex(6)
        self.kind, self.host, self.vmid, self.name = kind, host, vmid, name
        self.snapshot, self.batch, self.auto = snapshot, batch, auto
        self.quiet = False  # maintenance-window jobs report in one summary instead
        self.reboot = False  # reboot afterwards if the update leaves a reboot pending
        self.stack = None    # set for a Docker Compose stack update
        self.window = None   # the maintenance window this job runs in, if any
        self.status = "queued"
        self.summary = ""
        self.lines = []
        self.created, self.started, self.finished = time.time(), None, None
        self.subs = set()

    def log(self, line):
        self.lines.append(line)
        if len(self.lines) > 5000:
            del self.lines[:1000]
        for q in self.subs:
            q.put_nowait(("line", line))

    def start(self):
        self.status, self.started = "running", time.time()
        for q in self.subs:
            q.put_nowait(("status", self.status))

    def finish(self, status, summary=""):
        self.status, self.summary, self.finished = status, summary, time.time()
        self.log(f"── {status.upper()}{': ' + summary if summary else ''}")
        for q in self.subs:
            q.put_nowait(("end", status))
        save_jobs()

    def public(self):
        return {k: getattr(self, k) for k in
                ("id", "kind", "host", "vmid", "name", "status", "summary", "created", "started", "finished",
                 "batch", "stack")}

    @classmethod
    def restore(cls, d):
        j = cls(d["kind"], d["host"], d.get("vmid"), d.get("name"))
        j.stack = None
        for k, v in d.items():
            setattr(j, k, v)
        if j.status in ("queued", "running"):
            j.status, j.summary = "failed", "Interrupted by restart"
        j.subs = set()
        return j


JOBS = {}
for d in _load(JOBS_FILE, []):
    j = Job.restore(d)
    JOBS[j.id] = j
TASKS = set()


def save_jobs():
    recent = sorted(JOBS.values(), key=lambda j: j.created)[-60:]
    for j in list(JOBS):
        if JOBS[j] not in recent:
            del JOBS[j]
    data = [dict(j.public(), lines=j.lines[-400:]) for j in recent]
    tmp = JOBS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    tmp.replace(JOBS_FILE)


def spawn(coro):
    t = asyncio.create_task(coro)
    TASKS.add(t)
    t.add_done_callback(TASKS.discard)
    return t


def active_job(host, vmid, stack=None):
    return next((j for j in JOBS.values() if j.host == host and j.vmid == vmid and j.stack == stack
                 and j.kind == "update" and j.status in ("queued", "running")), None)


def active_cleanup(host, vmid):
    return next((j for j in JOBS.values() if j.host == host and j.vmid == vmid and j.kind == "cleanup"
                 and j.status in ("queued", "running")), None)


def find_ct(host, vmid):
    h = STATE["hosts"].get(host) or {}
    return next((c for c in h.get("containers", []) if c["vmid"] == vmid), None)


def find_target(host, vmid):
    """The state entry for a guest, or the host's own entry when vmid is None."""
    return STATE["hosts"].get(host, {}).get("host") if vmid is None else find_ct(host, vmid)


def find_stack(host, vmid, stack):
    """A Docker stack of a target, or (for the reserved name APP) its community-scripts app."""
    t = find_target(host, vmid) or {}
    if stack == APP:
        return t.get("app")
    return next((st for st in t.get("stacks") or [] if st["name"] == stack), None)


def target_kind(host, vmid):
    return "host" if vmid is None else (find_ct(host, vmid) or {}).get("type", "lxc")


def target_name(host, vmid, stack=None):
    base = f"{host} (host)" if vmid is None else (find_ct(host, vmid) or {}).get("name", str(vmid))
    if stack == APP:
        return f"{base} / app"
    return f"{base} / {stack}" if stack else base


async def annotate_apps(entries):
    """Work out which community-scripts apps have a newer version."""
    if APPS["enabled"]:
        await apps.annotate([e for e in entries if e], token=APPS["token"])


async def annotate_extras(entry):
    await annotate_docker([entry])
    await annotate_apps([entry])


async def annotate_docker(entries):
    """Ask registries whether each stack's images have newer versions."""
    targets = [e for e in entries if e and e.get("stacks")]
    if not targets or not DOCKER["enabled"]:
        return
    reg = registry.Registry(logins={lg["registry"]: (lg["username"], lg["token"])
                                    for lg in DOCKER["logins"] if lg["token"]})
    try:
        # TrueNAS apps carry their own update state from TrueNAS; there is no registry to ask
        await asyncio.gather(*(registry.annotate([s for s in e["stacks"] if not s.get("truenas")], reg)
                               for e in targets))
    finally:
        await reg.close()


# ---------------------------------------------------------------- checks

async def run_check(job):
    h = HOSTS.get(job.host)
    if h is None:
        job.start()
        return job.finish("failed", "Host was removed")
    async with HOST_LOCKS[job.host]:
        job.start()
        job.log(f"Connecting to {h.address}…")
        try:
            result = await h.check(exclude=EXCLUDE)
            if DOCKER["enabled"]:
                job.log("Checking Docker images against their registries…")
                await annotate_docker([result["host"]] + result["containers"])
            if APPS["enabled"] and any(c.get("app") for c in result["containers"]):
                job.log("Checking community-scripts apps against GitHub…")
                await annotate_apps(result["containers"])
            STATE["hosts"][job.host] = result
            save_state()
            reconcile_reboots(job.host, result)
            n_ct = sum(len(c["packages"]) for c in result["containers"])
            for c in result["containers"]:
                detail = (c["status"] if c["status"] != "running" else
                          c["error"] or f"{len(c['packages'])} updates")
                job.log(f"  {c['vmid']:>5}  {c['name']:<24} {detail}")
                for st in c.get("stacks") or []:
                    job.log(f"         🐳 {st['name']:<21} {st.get('updates', 0)} image update(s)")
                    for p in st.get("problems") or []:
                        job.log(f"            ⚠ {p}")
                a = c.get("app")
                if app_visible(a):
                    job.log(f"         🧩 {(a.get('name') or 'app'):<21} " + (
                        f"{a['updates']} app update(s)" if a.get("status") == "update"
                        else "current" if a.get("status") == "current"
                        else "update by hand" if a.get("status") == "manual" else "can't check"))
            job.finish("success", f"host {len(result['host']['packages'])} · containers {n_ct} updates")
        except Exception as e:
            prev = STATE["hosts"].get(job.host, {})
            prev["error"] = str(e)
            STATE["hosts"][job.host] = prev
            save_state()
            job.log(f"ERROR: {e}")
            job.finish("failed", str(e))


async def check_all(auto=False):
    jobs = [Job("check", name, auto=auto) for name in HOSTS]
    for j in jobs:
        JOBS[j.id] = j
    await asyncio.gather(*(run_check(j) for j in jobs))
    if auto:
        await notify_check()
    return jobs


def pending_targets():
    out = []
    for hname in HOSTS:
        h = STATE["hosts"].get(hname)
        if not h:
            continue
        if h.get("host", {}).get("packages"):
            out.append((hname, None, f"{hname} (host)", h["host"]["packages"]))
        for c in h.get("containers", []):
            if c["packages"]:
                out.append((hname, c["vmid"], c["name"], c["packages"]))
    return out


def pending_stacks():
    """(host, vmid, stack name, display name, number of images with updates)."""
    out = []
    for hname in HOSTS:
        h = STATE["hosts"].get(hname) or {}
        for vmid, t in [(None, h.get("host") or {})] + [(c["vmid"], c) for c in h.get("containers", [])]:
            if vmid in EXCLUDE or (vmid is not None and t.get("status") != "running"):
                continue
            for st in t.get("stacks") or []:
                if st.get("updates"):
                    out.append((hname, vmid, st["name"], target_name(hname, vmid, st["name"]), st["updates"]))
    return out


def pending_apps():
    """(host, vmid, app) for every running container whose community-scripts app has an update."""
    out = []
    for hname in HOSTS:
        h = STATE["hosts"].get(hname) or {}
        for c in h.get("containers", []):
            a = c.get("app")
            if a and a.get("updates") and c["vmid"] not in EXCLUDE and c.get("status") == "running":
                out.append((hname, c["vmid"], a))
    return out


def app_summary(a):
    return ", ".join(f"{x['app']} {x['installed']} → {x['latest']}" for x in a.get("components", [])
                     if x.get("status") == "update")


def current_items():
    """Every update that is pending right now: {key: {target, where, text}}. The key names the exact
    version (name + new version, image digest, app version), so a newer version is a new item."""
    items = {}
    for h, v, name, pk in pending_targets():
        for p in pk:
            text = (f"{p['name']} {p['from']} → {p['to']}" if p.get("from")
                    else p["name"] if p["to"] in ("", p["name"]) else f"{p['name']} {p['to']}")
            items[f"{h}:{v}:{p['name']}:{p['to']}"] = {"h": h, "v": v, "target": name, "text": text}
    for h, v, st, name, _ in pending_stacks():
        stack = find_stack(h, v, st) or {}
        if not DOCKER["enabled"] and not stack.get("truenas"):  # (TrueNAS apps ignore the Docker switch)
            continue
        for i in stack.get("images", []):
            if i.get("status") == "update":
                items[f"{h}:{v}:{st}:{i['ref']}:{i.get('remote')}"] = {
                    "h": h, "v": v, "target": target_name(h, v), "text": f"{st} · {i['ref']}"}
    if APPS["enabled"]:
        for h, v, a in pending_apps():
            for x in a["components"]:
                if x.get("status") == "update":
                    items[f"{h}:{v}:app:{x['app']}:{x['latest']}"] = {
                        "h": h, "v": v, "target": target_name(h, v),
                        "text": f"{x['app']} {x['installed']} → {x['latest']}"}
    return items


def trusted_prefixes():
    """Targets whose last check can be believed. An update is only forgotten when one of these no
    longer lists it: a guest that couldn't be checked, or is stopped, says nothing either way."""
    ok = set()
    for hname, h in STATE["hosts"].items():
        if hname not in HOSTS or h.get("error"):
            continue
        if not (h.get("host") or {}).get("warning"):
            ok.add(f"{hname}:None:")
        for c in h.get("containers", []):
            if not c.get("error") and not c.get("warning") and c.get("status") == "running":
                ok.add(f"{hname}:{c['vmid']}:")
    return ok


def update_ledger():
    """Compare what is pending with what has been seen before. Returns the items that are new.

    STATE["known"] remembers every update we have seen (by exact version) until a check we can trust
    says it's gone, so a check that fails for a moment, or an update that disappears and returns,
    doesn't look new. The first time through (or after an upgrade) everything is taken as already known."""
    items = current_items()
    first_run = STATE.get("known") is None
    known = STATE["known"] = STATE.get("known") or {}
    ok = trusted_prefixes()
    guests = {hn: {c["vmid"] for c in h.get("containers", [])} for hn, h in STATE["hosts"].items()}
    for k in list(known):
        hname, vmid = k.split(":", 2)[:2]
        gone = hname not in HOSTS or (vmid != "None" and int(vmid) not in guests.get(hname, set()))
        if gone or (k not in items and any(k.startswith(pre) for pre in ok)):
            del known[k]
    now = time.time()
    new = {}
    for k, it in items.items():
        if k not in known:
            known[k] = {"first": 0 if first_run else now}  # (what was already pending isn't "new today")
            new[k] = it
        known[k]["text"], known[k]["target"] = it["text"], it["target"]
    save_state()
    return {} if first_run else new


def where(it):
    return f"`{it['h']}`" if it["v"] is None else f"`{it['h']}/{it['v']}`"


def group_items(items, limit=4):
    """Lines: one per target, then its first few items."""
    by = {}
    for it in items:
        by.setdefault((it["h"], it["v"], it["target"]), []).append(it)
    lines = []
    for (_, _, name), its in by.items():
        lines.append(f"• **{name}** {where(its[0])}")
        lines += [f"　· {i['text']}" for i in its[:limit]]
        if len(its) > limit:
            lines.append(f"　· …and {len(its) - limit} more")
    return lines


async def notify_check():
    """After a scheduled check: tell Discord only about updates it hasn't heard of before."""
    new = update_ledger()
    if not new or DISCORD.get("on_check", "new") == "off" or not DISCORD.get("webhook"):
        return
    waiting = len(STATE["known"]) - len(new)
    lines = [f"🔔 **{len(new)} new update{'s' if len(new) != 1 else ''} found**"] + group_items(new.values())
    if waiting:
        lines.append(f"{waiting} other{'s' if waiting != 1 else ''} still waiting" + (
            f" · overview at {DISCORD['daily_time']}" if DISCORD.get("daily") else ""))
    if CFG.get("base_url"):
        lines.append(f"<{CFG['base_url']}>")
    await discord(DISCORD["webhook"], "\n".join(lines))


def overview_text():
    now = time.time()
    known = STATE.get("known") or {}
    items = [dict(it, **{"h": k.split(":", 2)[0], "v": None if k.split(":", 2)[1] == "None" else int(k.split(":", 2)[1]),
                         "fresh": now - it.get("first", 0) < 86400})
             for k, it in known.items()]
    lines = [f"☀️ **Daily overview** · {dt.datetime.now().strftime('%a %d %b')}"]
    if not items:
        lines.append(f"✅ Everything is up to date on {len(HOSTS)} host{'s' if len(HOSTS) != 1 else ''}")
    else:
        fresh = sum(1 for i in items if i["fresh"])
        lines.append(f"🔔 **{len(items)} update{'s' if len(items) != 1 else ''} waiting**"
                     + (f" · 🆕 {fresh} new in the last 24h" if fresh else ""))
        by = {}
        for i in items:
            by.setdefault((i["h"], i["v"], i["target"]), []).append(i)
        for (_, _, name), its in by.items():
            n_new = sum(1 for i in its if i["fresh"])
            lines.append(f"• **{name}** {where(its[0])}: {len(its)}" + (f" (🆕 {n_new})" if n_new else ""))
    reboot = [f"{hn}" for hn, h in STATE["hosts"].items() if (h.get("host") or {}).get("reboot")]
    reboot += [c["name"] for h in STATE["hosts"].values() for c in h.get("containers", []) if c.get("reboot")]
    if reboot:
        lines.append(f"🔁 Reboot needed: {', '.join(reboot)}")
    if STATE.get("scheduled"):
        lines.append(f"🌙 {len(STATE['scheduled'])} update{'s' if len(STATE['scheduled']) != 1 else ''} queued for a maintenance window")
    errors = [f"{n}/{c['name']}" for n, h in STATE["hosts"].items() for c in h.get("containers", [])
              if c.get("error") and not c.get("unsupported") and c["vmid"] not in EXCLUDE]
    errors += [n for n, h in STATE["hosts"].items() if h.get("error")]
    if errors:
        lines.append(f"⚠️ Could not check: {', '.join(errors)}")
    if CFG.get("base_url"):
        lines.append(f"<{CFG['base_url']}>")
    return "\n".join(lines)


async def send_overview():
    if not DISCORD.get("webhook") or not HOSTS:
        return
    last = max([h.get("checked_at") or 0 for h in STATE["hosts"].values()] or [0])
    if time.time() - last > 1800:  # make sure the overview is about now, not last night
        await check_all(auto=False)
    update_ledger()  # anything found by that check is in the overview, so it isn't announced again
    await discord(DISCORD["webhook"], overview_text())


def next_daily(now=None):
    now = now or dt.datetime.now()
    hh, mm = map(int, DISCORD.get("daily_time", "08:00").split(":"))
    c = dt.datetime.combine(now.date(), dt.time(hh, mm))
    return c if c > now else c + dt.timedelta(days=1)


async def daily_loop():
    while True:
        DAILY_CHANGED.clear()
        wait = None
        if DISCORD.get("daily") and DISCORD.get("webhook"):
            wait = max(1, (next_daily() - dt.datetime.now()).total_seconds())
        try:
            await asyncio.wait_for(DAILY_CHANGED.wait(), timeout=wait)
            continue
        except asyncio.TimeoutError:
            pass
        try:
            await send_overview()
        except Exception:
            log.exception("Daily overview failed")
        await asyncio.sleep(61)  # never twice in one minute


# ---------------------------------------------------------------- updates

BACKUP_WAIT = int(os.environ.get("PATCHDECK_BACKUP_WAIT", "7200"))  # seconds to wait for a backup before a reboot


async def backups_clear(job, h):
    """Before rebooting: wait (up to BACKUP_WAIT) for any backup on the host to finish.
    False if one is still running, so the reboot is postponed and stays flagged for the next window."""
    deadline = time.time() + BACKUP_WAIT
    told = False
    while True:
        try:
            if not await h.backups_running():
                return True
        except Exception as e:
            job.log(f"Couldn't check for running backups ({e}); carrying on")
            return True
        if not told:
            job.log(f"A backup is running on {job.host}; waiting for it to finish before rebooting…")
            told = True
        if time.time() >= deadline:
            job.log(f"Still running after {BACKUP_WAIT // 60} minutes; the reboot is postponed")
            return False
        await asyncio.sleep(30)


async def take_snapshot(job, h, kind):
    job.log("Taking snapshot…")
    try:
        snap = await h.snapshot(job.vmid, kind, job.log)
        job.log(f"Snapshot created: {snap}")
        try:  # trim now, so a failed update doesn't leave them piling up (the new one always stays)
            await prune_snapshots(job, h, kind, max(SNAP["keep"], 1))
        except Exception as e:
            job.log(f"Couldn't remove old snapshots: {e}")
    except Exception as e:
        job.log(f"Snapshot failed: {e}")
        if SNAP["on_failure"] == "abort":
            raise RuntimeError("Snapshot failed, update aborted (change this under Settings → Snapshots)")
        job.log("Continuing without a snapshot")
        job.snapshot = False


async def prune_snapshots(job, h, kind, keep):
    removed = await h.prune_snapshots(job.vmid, keep, kind)
    if removed:
        job.log(f"Removed snapshots: {', '.join(removed)}")


async def prune_after_update(job, h, kind, rc):
    """After a successful update, trim to the number to keep (0 removes them all)."""
    if rc != 0 or not job.snapshot or kind == "host":
        return
    try:
        await prune_snapshots(job, h, kind, SNAP["keep"])
    except Exception as e:
        job.log(f"Couldn't remove old snapshots: {e}")


async def run_cleanup(job, h, kind, fam):
    """Clear caches and logs in the target after a successful update. Never fails the update."""
    if not CLEANUP["enabled"] or fam == "win" or h.kind == "truenas":  # an appliance: nothing to clear by hand
        return
    script = cleanup_script(fam, CLEANUP)
    if not script:
        return
    job.log("Cleaning up…")
    try:
        await h.run_in(kind, job.vmid, script, job.log)
    except Exception as e:
        job.log(f"Cleanup failed (the update itself is fine): {e}")


SCANNING = set()
SCAN_SEM = asyncio.Semaphore(4)


def cleanup_targets(host):
    """(vmid, kind) of the host itself and every running Linux guest that the Cleanup page covers."""
    out = [] if HOSTS[host].kind == "truenas" else [(None, "host")]
    for c in (STATE["hosts"].get(host) or {}).get("containers", []):
        if c["vmid"] in EXCLUDE or c.get("status") != "running" or c.get("os") == "mswindows" or c.get("unsupported"):
            continue
        out.append((c["vmid"], c.get("type", "lxc")))
    return out


def start_scan(host, vmid):
    key = target_key(host, vmid)
    if key in SCANNING or host not in HOSTS:
        return False
    SCANNING.add(key)  # marked now, so the very next state fetch already shows it
    spawn(run_scan(host, vmid, key))
    return True


async def run_scan(host, vmid, key):
    try:
        async with SCAN_SEM:
            res = await HOSTS[host].scan(target_kind(host, vmid), vmid)
        res.update(scanned_at=time.time(), error=None)
    except Exception as e:
        res = {"scanned_at": time.time(), "error": str(e)[:200] or e.__class__.__name__}
    finally:
        SCANNING.discard(key)
    STATE["cleanup"][key] = res
    save_state()


async def run_repair_job(job):
    """Clear a stale lock and half-made snapshots left on a guest by an interrupted snapshot or backup."""
    h = HOSTS[job.host]
    async with HOST_LOCKS[job.host]:
        job.start()
        try:
            kind = target_kind(job.host, job.vmid)
            job.log(f"Checking {job.name}…")
            lock, fixed = await h.repair_guest(job.vmid, kind, job.log)
            if not lock and not fixed:
                job.log("Nothing to repair: no lock and no half-finished snapshots.")
            try:
                await recheck(job)
            except Exception as e:
                job.log(f"Re-check failed: {e}")
            bits = ([f"cleared the '{lock}' lock"] if lock else []) + \
                   ([f"removed {len(fixed)} half-finished snapshot{'s' if len(fixed) != 1 else ''}"] if fixed else [])
            job.finish("success", ", ".join(bits) or "nothing to repair")
        except Exception as e:
            job.log(f"ERROR: {e}")
            job.finish("failed", str(e))


async def run_cleanup_job(job, opts):
    """Manual cleanup of one target from the Cleanup page."""
    h = HOSTS[job.host]
    async with HOST_LOCKS[job.host]:
        job.start()
        try:
            kind = target_kind(job.host, job.vmid)
            fam = "apt" if job.vmid is None else family((find_ct(job.host, job.vmid) or {}).get("os") or "")
            if fam == "win":
                raise RuntimeError("Windows isn't covered by cleanup")
            script = cleanup_script(fam, opts)
            if not script:
                raise RuntimeError("Nothing is switched on to clean up")
            job.log(f"Cleaning up {job.name}…")
            freed = []

            def on_line(line):
                job.log(line)
                if line.startswith("Cleanup freed"):
                    freed.append(line.replace("Cleanup freed", "").strip())

            rc = await h.run_in(kind, job.vmid, script, on_line)
            if rc != 0:
                return job.finish("failed", f"exit code {rc}")
            job.finish("success", f"freed {freed[0]}" if freed else "nothing to free")
        except Exception as e:
            job.log(f"ERROR: {e}")
            job.finish("failed", str(e))
    start_scan(job.host, job.vmid)  # so the page shows the new figures


async def refresh_docker(host, vmid):
    h = HOSTS[host]
    d = await h.check_docker(target_kind(host, vmid), vmid)
    await annotate_docker([d])
    target = find_target(host, vmid)
    if target is not None:
        target["stacks"], target["docker_error"] = d.get("stacks"), d.get("docker_error")
        save_state()


async def refresh_app(host, vmid):
    d = await HOSTS[host].check_app(vmid, (find_ct(host, vmid) or {}).get("os"))
    await annotate_apps([d])
    target = find_target(host, vmid)
    if target is not None:
        target["app"] = d.get("app")
        save_state()


async def run_app_update(job):
    """Run a container's own community-scripts `update` command."""
    h = HOSTS[job.host]
    async with HOST_LOCKS[job.host]:
        job.start()
        try:
            app = find_stack(job.host, job.vmid, APP)
            if not app:
                raise RuntimeError("App not in the last check; run a check first")
            before = app.get("updates", 0)
            if job.snapshot:
                await take_snapshot(job, h, "lxc")
            job.log(f"$ update   (community-scripts: {app.get('name') or 'app'})")
            rc = await h.run_in("lxc", job.vmid, apps.UPDATE_CMD, apps.clean_output(job.log))
            await prune_after_update(job, h, "lxc", rc)
            if rc == 0:
                await run_cleanup(job, h, "lxc", family((find_ct(job.host, job.vmid) or {}).get("os") or ""))
            job.log("Re-checking…")
            try:
                await refresh_app(job.host, job.vmid)
                after = find_stack(job.host, job.vmid, APP) or {}
                if after.get("status") in ("unknown", "manual"):
                    result = "ran the update command · Patchdeck can't verify the result"
                else:
                    result = f"{before} → {after.get('updates', 0)} app update(s)"
            except Exception as e:
                job.log(f"Re-check failed: {e}")
                result = "ran the update command · re-check failed, run a check"
            if rc == 124:
                job.finish("failed", "timed out after 60 minutes (the script may be waiting for input)")
            elif rc != 0:
                job.finish("failed", f"exit code {rc}")
            else:
                job.finish("success", result)
        except Exception as e:
            job.log(f"ERROR: {e}")
            job.finish("failed", str(e))
    await notify_update(job)


async def run_stack_update(job):
    h = HOSTS[job.host]
    async with HOST_LOCKS[job.host]:
        job.start()
        try:
            st = find_stack(job.host, job.vmid, job.stack)
            if not st:
                raise RuntimeError("Stack not in the last check; run a check first")
            kind = target_kind(job.host, job.vmid)
            before = st.get("updates", 0)
            if job.snapshot and kind != "host":
                await take_snapshot(job, h, kind)
            problems = []
            if st.get("truenas"):
                job.log(f"$ midclt call -job app.{'upgrade' if st.get('upgrade') else 'pull_images'} {st['name']}   (TrueNAS app)")
                rc = await h.stream(h.truenas_app_cmd(st["name"], st.get("upgrade"), st.get("pull")), job.log)
                if rc == 0:
                    await asyncio.sleep(5)  # let it start before looking at its state
                    try:
                        state = await h.truenas_app_state(st["name"])
                        if state and state not in ("RUNNING", "DEPLOYING"):
                            problems.append(f"the app is {state.lower()} after the update")
                            job.log(f"⚠ {problems[-1]}")
                        else:
                            job.log(f"The app is {(state or 'in an unknown state').lower()}.")
                    except Exception as e:
                        job.log(f"Couldn't check the app's state: {e}")
            else:
                job.log(f"$ docker compose pull && docker compose up -d   ({st['name']})")
                rc = await h.run_in(kind, job.vmid, stack_update_script(st["name"], st["files"], DOCKER["prune"]), job.log)
            if rc == 0 and DOCKER["health_check"] and not st.get("truenas"):
                job.log(f"Watching the stack for {HEALTH_WAIT} s to check it started properly…")
                try:
                    problems = (await h.stack_health(kind, job.vmid, [st])).get(st["name"], [])
                    for p in problems:
                        job.log(f"⚠ {p}")
                    if not problems:
                        job.log("The stack looks healthy.")
                except Exception as e:
                    job.log(f"Couldn't check the stack's health: {e}")
            await prune_after_update(job, h, kind, rc)
            if rc == 0:
                await run_cleanup(job, h, kind, None)
            job.log("Re-checking images…")
            try:
                await refresh_docker(job.host, job.vmid)
                after = find_stack(job.host, job.vmid, job.stack) or {}
                result = f"{before} → {after.get('updates', 0)} {'app' if st.get('truenas') else 'image'} update(s)"
            except Exception as e:
                job.log(f"Re-check failed: {e}")
                result = "updated · re-check failed, run a check"
            if rc != 0:
                job.finish("failed", f"exit code {rc}")
            elif problems:
                job.finish("warning", f"updated, but the stack is not healthy: {'; '.join(problems)}")
            else:
                job.finish("success", result)
        except Exception as e:
            job.log(f"ERROR: {e}")
            job.finish("failed", str(e))
    await notify_update(job)


async def run_update(job):
    if job.stack == APP:
        return await run_app_update(job)
    if job.stack:
        return await run_stack_update(job)
    h = HOSTS[job.host]
    async with HOST_LOCKS[job.host]:
        job.start()
        if job.reboot:  # written down before anything happens, so it survives Patchdeck going down mid-way
            want_reboot(job.host, job.vmid, job.window)
        try:
            if job.vmid is None:
                before = len(STATE["hosts"].get(job.host, {}).get("host", {}).get("packages", []))
                job.log(f"$ {'TrueNAS update (midclt update.run)' if h.kind == 'truenas' else 'apt-get dist-upgrade'} on {job.host}")
                rc = await h.stream(h.upgrade_cmd(), job.log)
                kind, fam = "host", "apt"
            else:
                ct = find_ct(job.host, job.vmid)
                if not ct:
                    raise RuntimeError("Not in the last check; run a check first")
                kind = ct.get("type", "lxc")
                fam = family(ct["os"])
                if not fam:
                    raise RuntimeError(f"Unsupported OS: {ct['os']}")
                before = len(ct["packages"])
                if job.snapshot:
                    await take_snapshot(job, h, kind)
                job.log(f"$ {({'apt': 'apt-get dist-upgrade', 'apk': 'apk upgrade', 'win': 'Windows Update'})[fam]} in {ct['name']}")
                if fam == "win":
                    job.log("(Windows output arrives through the guest agent every few seconds; searching alone can take minutes)")
                    rc = await h.run_windows(job.vmid, job.log)
                elif kind == "vm":
                    job.log("(VM output arrives through the guest agent every few seconds)")
                    rc = await h.run_vm(job.vmid, APT_UPGRADE if fam == "apt" else APK_UPGRADE, job.log)
                else:
                    rc = await h.stream(h.upgrade_cmd(job.vmid, fam), job.log)
            await prune_after_update(job, h, kind, rc)
            if rc == 0:
                await run_cleanup(job, h, kind, fam)
            job.log("Re-checking…")
            notes = []
            if rc != 0 and job.reboot:
                clear_reboot(job.host, job.vmid)  # a failed update isn't followed by a reboot
            try:
                after = await recheck(job)
            except Exception as e:
                after = None
                job.log(f"Re-check failed: {e}")
                notes.append("re-check failed, run a check")
            if rc == 0 and after and after.get("reboot") and job.reboot:
                try:
                    if not await backups_clear(job, h):
                        notes.append("reboot postponed, a backup is running")
                        raise RuntimeError("__postponed__")
                    mark_reboot_try(job.host, job.vmid)
                    if kind == "host":
                        job.log("Reboot required: rebooting the host in 1 minute")
                        await h.reboot_self()
                        notes.append("rebooting")
                        spawn(delayed_check(job.host, 420))
                    else:
                        job.log(f"Reboot required: rebooting {job.name}…")
                        is_win = (find_ct(job.host, job.vmid) or {}).get("os") == "mswindows"
                        if await h.reboot_guest(job.vmid, kind, job.log, wait=1200 if is_win else 300):
                            notes.append("rebooted")
                            try:
                                after = await recheck(job)
                                if after.get("reboot"):
                                    notes.append("another reboot needed")
                            except Exception as e:
                                job.log(f"Re-check after reboot failed: {e}")
                        else:
                            notes.append("rebooting, not back yet")
                except Exception as e:
                    if str(e) != "__postponed__":
                        job.log(f"Reboot failed: {e}")
                        notes.append("reboot failed")
            elif after and after.get("reboot"):
                notes.append("reboot required")
            if rc != 0:
                job.finish("failed", f"exit code {rc}")
            else:
                head = f"{before} → {len(after['packages'])} pending" if after else "updated"
                job.finish("success", " · ".join([head] + notes))
        except Exception as e:
            job.log(f"ERROR: {e}")
            job.finish("failed", str(e))
    if job.reboot:
        MAINT_CHANGED.set()  # a window may now be able to retry this target
    await notify_update(job)


async def recheck(job):
    h = HOSTS[job.host]
    if job.vmid is None:
        after = await h.check_self()
        if h.kind in ("debian", "truenas"):  # check_self doesn't look at Docker/apps, so keep that part current too
            d = await h.check_docker("host", None)
            after["stacks"], after["docker_error"] = d.get("stacks"), d.get("docker_error")
            await annotate_docker([after])
        STATE["hosts"][job.host]["host"] = after
    else:
        after = await h.check_guest(job.vmid)
        await annotate_extras(after)  # a fresh check has no Docker/app verdicts until they're looked up
        cts = STATE["hosts"][job.host]["containers"]
        cts[:] = [after if c["vmid"] == job.vmid else c for c in cts]
    save_state()
    reconcile_target(job.host, job.vmid, after)
    return after


async def delayed_check(host, delay):
    """Re-check a host after it has had time to reboot."""
    await asyncio.sleep(delay)
    if host in HOSTS:
        j = Job("check", host)
        JOBS[j.id] = j
        await run_check(j)


async def notify_update(job):
    if job.quiet or not DISCORD.get("on_update", True) or not DISCORD.get("webhook"):
        return
    group = [job]
    if job.batch:
        group = [j for j in JOBS.values() if j.batch == job.batch]
        if any(j.status in ("queued", "running") for j in group):
            return  # the last job in the batch sends the summary
    icon = {"success": "✅", "failed": "❌", "warning": "⚠️"}
    lines = ["🛠️ **Update run finished**" if len(group) > 1 else ""]
    for j in group:
        lines.append(f"{icon.get(j.status, '•')} **{j.name}** `{j.host}`: {j.summary}")
    await discord(DISCORD["webhook"], "\n".join(l for l in lines if l))


def queue_update(host, vmid, snapshot, batch=None, reboot=False, stack=None):
    if host not in HOSTS:
        raise HTTPException(404, "Unknown host")
    if active_job(host, vmid, stack):
        raise HTTPException(409, "An update for this target is already queued or running")
    job = Job("update", host, vmid, target_name(host, vmid, stack), snapshot=snapshot and vmid is not None, batch=batch)
    job.reboot = bool(reboot) and not stack
    job.stack = stack
    JOBS[job.id] = job
    if is_scheduled(host, vmid, stack):  # updating now replaces a pending maintenance-window update
        unschedule(host, vmid, stack)
    spawn(run_update(job))
    return job


# ---------------------------------------------------------------- scheduler

def next_run(now=None):
    sched = CFG["schedule"]
    times = {tuple(map(int, t.split(":"))) for t in sched.get("check_times") or []}
    n = int(sched.get("every_hours") or 0)
    if n:
        times |= {(h, 0) for h in range(0, 24, n)}
    times = sorted(times)
    days = {int(d) for d in sched.get("days", range(7))}
    if not times or not days or not HOSTS:
        return None
    now = now or dt.datetime.now()
    for offset in range(8):
        day = (now + dt.timedelta(days=offset)).date()
        if day.weekday() not in days:
            continue
        for hh, mm in times:
            c = dt.datetime.combine(day, dt.time(hh, mm))
            if c > now:
                return c
    return None


async def scheduler():
    if not STATE["hosts"] and HOSTS:
        await check_all(auto=False)
    while True:
        SCHEDULE_CHANGED.clear()
        nxt = next_run()
        STATE["next_check"] = nxt.timestamp() if nxt else None
        wait = max(1, (nxt - dt.datetime.now()).total_seconds()) if nxt else None
        try:
            await asyncio.wait_for(SCHEDULE_CHANGED.wait(), timeout=wait)
            continue  # settings changed: work out the next run again
        except asyncio.TimeoutError:
            pass
        try:
            await check_all(auto=True)
        except Exception:
            log.exception("Scheduled check failed")


# ---------------------------------------------------------------- pending reboots
# When an update is asked to reboot afterwards, that wish is written down (and saved) before anything
# happens, so it survives Patchdeck itself going down, for example because its own host rebooted
# first. It is cleared only when a check shows the target no longer needs a reboot. Until then each
# maintenance window retries the reboot, up to MAX_REBOOT_RETRIES times, then gives up and says so.

MAX_REBOOT_RETRIES = 3
REBOOT_COOLDOWN = 900  # seconds after an attempt before Patchdeck judges it, or tries again


def reboot_entry(host, vmid):
    return next((r for r in STATE["reboots"] if r["host"] == host and r["vmid"] == vmid), None)


def want_reboot(host, vmid, window=None):
    e = reboot_entry(host, vmid)
    if e is None:
        e = {"host": host, "vmid": vmid, "name": target_name(host, vmid), "window": window,
             "retries": 0, "gave_up": False, "since": time.time()}
        STATE["reboots"].append(e)
    else:  # a new request starts over
        e.update(window=window or e.get("window"), retries=0, gave_up=False)
    save_state()
    MAINT_CHANGED.set()


def clear_reboot(host, vmid):
    n = len(STATE["reboots"])
    STATE["reboots"] = [r for r in STATE["reboots"] if not (r["host"] == host and r["vmid"] == vmid)]
    if len(STATE["reboots"]) != n:
        save_state()


def reconcile_target(host, vmid, entry):
    """A fresh look at a target: if it no longer needs a reboot, the wish is fulfilled."""
    if entry is not None and not entry.get("error") and not entry.get("reboot"):
        clear_reboot(host, vmid)


def reconcile_reboots(host, result):
    for r in list(STATE["reboots"]):
        if r["host"] != host:
            continue
        t = result.get("host") if r["vmid"] is None else \
            next((c for c in result.get("containers", []) if c["vmid"] == r["vmid"]), None)
        reconcile_target(host, r["vmid"], t)


def mark_reboot_try(host, vmid):
    e = reboot_entry(host, vmid)
    if e is not None:
        e["last_try"] = time.time()
        save_state()


def reboot_ready(e):
    """Worth retrying now: not given up, not in the middle of an update, and long enough since the
    last attempt for the target to have come back (so a reboot just issued isn't repeated)."""
    return (not e.get("gave_up") and e["host"] in HOSTS and not active_job(e["host"], e["vmid"])
            and time.time() - e.get("last_try", 0) > REBOOT_COOLDOWN)


def reboot_window_name(entry):
    """Where a reboot is retried: the window the update ran in, else the target's own schedule
    window, else the first window. None when there are no windows (then nothing is retried)."""
    for name in (entry.get("window"), SCHEDULES.get(target_key(entry["host"], entry["vmid"]), {}).get("window")):
        if name and window_named(name):
            return name
    return WINDOWS[0]["name"] if WINDOWS else None


def reboot_plan(host, vmid):
    e = reboot_entry(host, vmid)
    if not e:
        return None
    name = reboot_window_name(e)
    win = None
    if name:
        occ = occurrence(window_named(name))
        if occ and e.get("last_try") and occ[0].timestamp() <= e["last_try"]:  # this one is already used up
            occ = occurrence(window_named(name), occ[1] + dt.timedelta(seconds=1))
        win = {"name": name, "start": occ[0].timestamp() if occ else None, "end": occ[1].timestamp() if occ else None}
    return {"window": win, "retries": e.get("retries", 0),
            "gave_up": bool(e.get("gave_up")), "max": MAX_REBOOT_RETRIES}


async def run_reboot(job):
    """One retry of a pending reboot, inside a maintenance window."""
    h = HOSTS.get(job.host)
    if h is None:
        job.start()
        return job.finish("failed", "Host was removed")
    async with HOST_LOCKS[job.host]:
        job.start()
        try:
            job.log("Checking whether a reboot is still pending…")
            after = await recheck(job)  # a check that finds nothing pending also clears the flag
            e = reboot_entry(job.host, job.vmid)
            if e is None or not after.get("reboot"):
                clear_reboot(job.host, job.vmid)
                return job.finish("success", "no reboot is pending any more")
            if e.get("retries", 0) >= MAX_REBOOT_RETRIES:
                e["gave_up"] = True
                save_state()
                job.log(f"Still pending after {MAX_REBOOT_RETRIES} reboot attempts.")
                return job.finish("failed", f"still needs a reboot after {MAX_REBOOT_RETRIES} attempts; "
                                            "Patchdeck has stopped trying, reboot it by hand")
            if not await backups_clear(job, h):
                return job.finish("warning", "postponed: a backup is running (not counted as a try)")
            e["retries"] = n = e.get("retries", 0) + 1
            e["last_try"] = time.time()
            save_state()
            kind = target_kind(job.host, job.vmid)
            if kind == "host":
                job.log(f"Rebooting {job.host} in 1 minute (attempt {n} of {MAX_REBOOT_RETRIES})…")
                await h.reboot_self()
                spawn(delayed_check(job.host, 420))
                return job.finish("success", f"rebooting (attempt {n} of {MAX_REBOOT_RETRIES}); "
                                             "the flag clears once it has been checked again")
            job.log(f"Rebooting {job.name} (attempt {n} of {MAX_REBOOT_RETRIES})…")
            is_win = (find_ct(job.host, job.vmid) or {}).get("os") == "mswindows"
            if not await h.reboot_guest(job.vmid, kind, job.log, wait=1200 if is_win else 300):
                return job.finish("warning", f"rebooted (attempt {n} of {MAX_REBOOT_RETRIES}) but it isn't back yet")
            after = await recheck(job)
            if after.get("reboot"):
                return job.finish("warning", f"rebooted (attempt {n} of {MAX_REBOOT_RETRIES}) but a reboot is still pending")
            job.finish("success", f"rebooted (attempt {n} of {MAX_REBOOT_RETRIES})")
        except Exception as ex:
            job.log(f"ERROR: {ex}")
            job.finish("failed", str(ex))


async def run_reboot_retries(w, end):
    """At a window: retry every pending reboot that belongs to it (guests before their host)."""
    entries = [e for e in STATE["reboots"] if reboot_window_name(e) == w["name"] and reboot_ready(e)]
    if not entries:
        return
    done = []

    async def per_host(host, es):
        for e in sorted(es, key=lambda x: x["vmid"] is None):
            if dt.datetime.now() >= end:
                return
            job = Job("reboot", host, e["vmid"], e["name"])
            job.quiet, job.window = True, w["name"]
            JOBS[job.id] = job
            await run_reboot(job)
            done.append(job)

    by_host = {}
    for e in entries:
        by_host.setdefault(e["host"], []).append(e)
    await asyncio.gather(*(per_host(h, es) for h, es in by_host.items()))
    if DISCORD.get("webhook") and done:
        icon = {"success": "✅", "failed": "❌", "warning": "⚠️"}
        lines = [f"🔁 **{w['name']}** pending reboots"]
        lines += [f"{icon.get(j.status, '•')} **{j.name}** `{j.host}`: {j.summary}" for j in done]
        await discord(DISCORD["webhook"], "\n".join(lines))


# ---------------------------------------------------------------- maintenance windows

def target_key(host, vmid, stack=None):
    return f"{host}/{'host' if vmid is None else vmid}" + (f":{stack}" if stack else "")


def _same(i, host, vmid, stack):
    return i["host"] == host and i["vmid"] == vmid and i.get("stack") == stack


def is_scheduled(host, vmid, stack=None):
    return any(_same(i, host, vmid, stack) for i in STATE["scheduled"])


def scheduled_item(host, vmid, stack=None):
    return next((i for i in STATE["scheduled"] if _same(i, host, vmid, stack)), None)


def unschedule(host, vmid, stack=None):
    STATE["scheduled"] = [i for i in STATE["scheduled"] if not _same(i, host, vmid, stack)]
    save_state()
    MAINT_CHANGED.set()


def window_named(name):
    return next((w for w in WINDOWS if w["name"] == name), None)


def item_window(item):
    w = window_named(item.get("window")) or (WINDOWS[0] if WINDOWS else None)
    return w["name"] if w else None


def occurrence(w, now=None):
    """The run of window `w` in progress now, or its next one, as (start, end)."""
    if not w.get("days"):
        return None
    now = now or dt.datetime.now()
    sh, sm = map(int, w["start"].split(":"))
    eh, em = map(int, w["end"].split(":"))
    for offset in range(-1, 8):  # -1: a window that started yesterday may still be open
        day = (now + dt.timedelta(days=offset)).date()
        if day.weekday() not in w["days"]:
            continue
        start = dt.datetime.combine(day, dt.time(sh, sm))
        end = dt.datetime.combine(day, dt.time(eh, em))
        if end <= start:
            end += dt.timedelta(days=1)
        if end > now:
            return start, end
    return None


def window_info(name):
    w = window_named(name)
    occ = occurrence(w) if w else None
    return {"name": name, "start": occ[0].timestamp() if occ else None,
            "end": occ[1].timestamp() if occ else None} if w else None


def schedule_target(host, vmid, snapshot, reboot, window=None, stack=None):
    if host not in HOSTS:
        raise HTTPException(404, "Unknown host")
    if not WINDOWS:
        raise HTTPException(400, "Add a maintenance window in Settings first")
    window = window or SCHEDULES.get(target_key(host, vmid, stack), {}).get("window") or WINDOWS[0]["name"]
    if not window_named(window):
        raise HTTPException(400, "Unknown maintenance window")
    if active_job(host, vmid, stack):
        raise HTTPException(409, "An update for this target is already running")
    item = scheduled_item(host, vmid, stack)
    if item is None:
        item = {"host": host, "vmid": vmid, "stack": stack, "name": target_name(host, vmid, stack),
                "added": time.time()}
        STATE["scheduled"].append(item)
    item.update(window=window, snapshot=bool(snapshot) and vmid is not None, reboot=bool(reboot) and not stack)
    save_state()
    MAINT_CHANGED.set()


def split_key(key):
    """'pve1/105:immich' -> ('pve1', 105, 'immich'); 'pbs/host' -> ('pbs', None, None)."""
    host, _, rest = key.rpartition("/")
    target, _, stack = rest.partition(":")
    return host, (None if target == "host" else int(target)), (stack or None)


async def queue_auto_updates(w):
    """At the start of a window: re-check the hosts involved, then queue every target set to
    auto-update in this window that has updates waiting."""
    keys = [k for k, p in SCHEDULES.items() if p["auto"] and p["window"] == w["name"]]
    hosts = sorted({split_key(k)[0] for k in keys} & set(HOSTS))
    if not hosts:
        return
    jobs = [Job("check", h, auto=True) for h in hosts]
    for j in jobs:
        JOBS[j.id] = j
    await asyncio.gather(*(run_check(j) for j in jobs))
    for k in keys:
        host, vmid, stack = split_key(k)
        if host not in HOSTS or is_scheduled(host, vmid, stack) or active_job(host, vmid, stack):
            continue
        target = find_target(host, vmid)
        if not target or (vmid is not None and target.get("status") != "running"):
            continue
        pending = (find_stack(host, vmid, stack) or {}).get("updates") if stack else len(target.get("packages") or [])
        if pending:
            STATE["scheduled"].append({"host": host, "vmid": vmid, "stack": stack, "name": target_name(host, vmid, stack),
                                       "added": time.time(), "window": w["name"],
                                       "snapshot": SNAP["enabled"] and vmid is not None,
                                       "reboot": SCHEDULES[k]["reboot"] and not stack, "auto": True})
    save_state()


async def run_window(w, end, auto, reboots=False):
    try:
        if auto:
            await queue_auto_updates(w)
        await run_maintenance(w, end)
        if reboots:  # after the updates, so a reboot never interrupts one
            await run_reboot_retries(w, end)
    except Exception:
        log.exception("Maintenance window %s failed", w["name"])
    finally:
        RUNNING_WINDOWS.discard(w["name"])
        MAINT_CHANGED.set()


async def run_maintenance(w, end):
    batch = "mw-" + secrets.token_hex(3)
    items = [i for i in STATE["scheduled"] if item_window(i) == w["name"]]
    if not items:
        return
    done, skipped = [], []
    log.info("Maintenance window %s: %d update(s)", w["name"], len(items))

    async def per_host(host, its):
        # Docker stacks first, then OS updates; the host itself (may reboot) last
        its.sort(key=lambda i: (i["vmid"] is None, not i.get("stack")))
        for it in its:
            if dt.datetime.now() >= end:
                return  # window over: leave the rest for next time
            STATE["scheduled"] = [x for x in STATE["scheduled"] if x is not it]
            save_state()
            stack = it.get("stack")
            if host not in HOSTS or active_job(host, it["vmid"], stack):
                continue
            if stack:
                pending = (find_stack(host, it["vmid"], stack) or {}).get("updates")
            else:
                pending = len((find_target(host, it["vmid"]) or {}).get("packages") or []) or None
            if not pending:
                skipped.append(it["name"])
                continue
            job = Job("update", host, it["vmid"], it["name"], snapshot=it.get("snapshot"), batch=batch)
            job.quiet, job.reboot, job.stack, job.window = True, bool(it.get("reboot")), stack, w["name"]
            JOBS[job.id] = job
            await run_update(job)
            done.append(job)

    by_host = {}
    for it in items:
        by_host.setdefault(it["host"], []).append(it)
    await asyncio.gather(*(per_host(h, its) for h, its in by_host.items()))

    left = [x for x in STATE["scheduled"] if any(x is i for i in items)]
    if DISCORD.get("webhook") and (done or left):
        icon = {"success": "✅", "failed": "❌", "warning": "⚠️"}
        lines = [f"🌙 **{w['name']}** maintenance window finished"]
        lines += [f"{icon.get(j.status, '•')} **{j.name}** `{j.host}`: {j.summary}" for j in done]
        if skipped:
            lines.append(f"➖ Already up to date: {', '.join(skipped)}")
        if left:
            lines.append(f"⏭️ Not reached before the window closed, moved to the next one: "
                         f"{', '.join(x['name'] for x in left)}")
        await discord(DISCORD["webhook"], "\n".join(lines))


RUNNING_WINDOWS = set()
AUTO_DONE = set()  # (window name, start) already auto-queued


async def maintenance_loop():
    while True:
        MAINT_CHANGED.clear()
        now = dt.datetime.now()
        wakes = []
        for w in WINDOWS:
            occ = occurrence(w, now)
            if not occ:
                continue
            start, end = occ
            if now < start:
                wakes.append(start)
                continue
            wakes.append(end)
            if w["name"] in RUNNING_WINDOWS:
                continue
            key = (w["name"], start.timestamp())
            wants_auto = key not in AUTO_DONE and any(
                p["auto"] and p["window"] == w["name"] for p in SCHEDULES.values())
            has_items = any(item_window(i) == w["name"] for i in STATE["scheduled"])
            reboot_key = ("reboot", w["name"], start.timestamp())  # reboot retries run once per window
            wants_reboot = reboot_key not in AUTO_DONE and any(
                reboot_window_name(e) == w["name"] and reboot_ready(e) for e in STATE["reboots"])
            for e in STATE["reboots"]:  # look again when an attempt's cooldown ends while the window is open
                if reboot_key not in AUTO_DONE and not e.get("gave_up") and e.get("last_try") \
                        and reboot_window_name(e) == w["name"]:
                    ready_at = dt.datetime.fromtimestamp(e["last_try"] + REBOOT_COOLDOWN + 1)
                    if now < ready_at < end:
                        wakes.append(ready_at)
            if wants_auto or has_items or wants_reboot:
                AUTO_DONE.add(key)
                if wants_reboot:
                    AUTO_DONE.add(reboot_key)
                RUNNING_WINDOWS.add(w["name"])
                spawn(run_window(w, end, wants_auto, wants_reboot))
        wake = min(wakes) if wakes else None
        wait = max(1, (wake - now).total_seconds()) if wake else None
        try:
            await asyncio.wait_for(MAINT_CHANGED.wait(), timeout=wait)
        except asyncio.TimeoutError:
            pass


async def startup_reboot_check():
    """After Patchdeck starts (often because its own host just rebooted), check the targets with a
    pending reboot so the ones that did reboot are confirmed and cleared."""
    if not STATE["reboots"]:
        return
    await asyncio.sleep(float(os.environ.get("PATCHDECK_STARTUP_CHECK_DELAY", "45")))
    hosts = sorted({r["host"] for r in STATE["reboots"]} & set(HOSTS))
    jobs = [Job("check", h, auto=True) for h in hosts]
    for j in jobs:
        JOBS[j.id] = j
    await asyncio.gather(*(run_check(j) for j in jobs))


@contextlib.asynccontextmanager
async def lifespan(app):
    tasks = [spawn(scheduler()), spawn(maintenance_loop()), spawn(startup_reboot_check()), spawn(daily_loop())]
    yield
    for t in tasks:
        t.cancel()


# ---------------------------------------------------------------- web

app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
AUTH = CFG["auth"]

# ---- sign-in: a login page and a signed cookie that lasts SESSION_DAYS (HTTP Basic still works for scripts)
SESSION_COOKIE = "patchdeck_session"
SESSION_DAYS = clamp(AUTH.get("session_days"), 1, 365, 30)
PUBLIC_PATHS = {"/healthz", "/login", "/api/login", "/static/style.css"}
LOGIN_FAILS = {}  # client -> times of recent failed sign-ins


def session_key():
    """Signing key: a random secret kept in data/ (so sessions survive restarts) mixed with the password,
    so changing the password signs everyone out."""
    secret = os.environ.get("PATCHDECK_SESSION_SECRET", "").encode()
    if not secret:
        path = DATA_DIR / "session.key"
        try:
            secret = path.read_bytes()
        except OSError:
            secret = secrets.token_bytes(32)
            try:
                path.write_bytes(secret)
                path.chmod(0o600)
            except OSError:
                log.warning("Couldn't save %s: sessions will end when Patchdeck restarts", path)
    return hashlib.sha256(secret + b"|" + str(AUTH.get("password", "")).encode()).digest()


SESSION_KEY = session_key()


def b64u(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def make_session(user, issued=None):
    now = int(time.time())
    body = b64u(json.dumps({"u": user, "i": issued or now, "e": now + SESSION_DAYS * 86400}).encode())
    return f"{body}.{b64u(hmac.new(SESSION_KEY, body.encode(), hashlib.sha256).digest())}"


def read_session(token):
    """The session's payload if the cookie is genuine and not expired, else None."""
    try:
        body, _, sig = (token or "").partition(".")
        want = b64u(hmac.new(SESSION_KEY, body.encode(), hashlib.sha256).digest())
        if not body or not hmac.compare_digest(sig.encode(), want.encode()):
            return None
        data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        if data["e"] < time.time() or not secrets.compare_digest(str(data["u"]).encode(),
                                                                 AUTH.get("username", "admin").encode()):
            return None
        return data
    except Exception:
        return None


def basic_ok(request):
    header = request.headers.get("authorization", "")
    if not header.startswith("Basic "):
        return False
    try:
        user, _, pw = base64.b64decode(header[6:]).decode().partition(":")
        return bool(secrets.compare_digest(user.encode(), AUTH.get("username", "admin").encode())
                    & secrets.compare_digest(pw.encode(), str(AUTH["password"]).encode()))
    except Exception:
        return False


def set_session(request, response, token):
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_DAYS * 86400, httponly=True, samesite="lax",
                        secure=secure, path="/")


@app.middleware("http")
async def guard(request: Request, call_next):
    path = request.url.path
    # Browsers re-send cookies and Basic credentials on cross-site form posts; a custom header blocks that (CSRF).
    if request.method == "POST" and path != "/healthz" and request.headers.get("x-patchdeck") != "1":
        return JSONResponse({"detail": "Missing X-Patchdeck header"}, status_code=403)
    session = None
    if not AUTH.get("disabled") and path not in PUBLIC_PATHS:
        session = read_session(request.cookies.get(SESSION_COOKIE))
        if not session and not basic_ok(request):
            if path.startswith("/api/"):
                return JSONResponse({"detail": "Not signed in"}, status_code=401)
            if path == "/":
                return RedirectResponse("/login", status_code=303)
            return Response(status_code=401)
    response = await call_next(request)
    if path.startswith("/static/"):  # always revalidate (cheap, ETag) so an update shows up without a hard refresh
        response.headers["Cache-Control"] = "no-cache"
    if session and time.time() - session["i"] > 86400:  # active users stay signed in: renew once a day
        set_session(request, response, make_session(session["u"]))
    return response


@app.get("/login")
async def login_page(request: Request):
    if AUTH.get("disabled") or read_session(request.cookies.get(SESSION_COOKIE)):
        return RedirectResponse("/", status_code=303)
    return FileResponse(STATIC / "login.html", headers={"Cache-Control": "no-cache"})


@app.post("/api/login")
async def api_login(request: Request):
    body = await _body(request)
    who = request.client.host if request.client else "?"
    now = time.time()
    recent = [t for t in LOGIN_FAILS.get(who, []) if now - t < 300]
    if len(recent) >= 5:
        raise HTTPException(429, "Too many wrong attempts. Wait a few minutes and try again.")
    user, pw = str(body.get("username", "")), str(body.get("password", ""))
    if not (secrets.compare_digest(user.encode(), AUTH.get("username", "admin").encode())
            & secrets.compare_digest(pw.encode(), str(AUTH["password"]).encode())):
        LOGIN_FAILS[who] = recent + [now]
        await asyncio.sleep(1)  # slows guessing down
        raise HTTPException(401, "Wrong username or password")
    LOGIN_FAILS.pop(who, None)
    response = JSONResponse({"ok": True})
    set_session(request, response, make_session(user))
    return response


@app.post("/api/logout")
async def api_logout():
    response = JSONResponse({"ok": True})
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})  # never show it from cache after signing out


app.mount("/static", StaticFiles(directory=STATIC), name="static")


def fill(template, **kw):
    if not template:
        return None
    try:
        return template.format(**kw)
    except (KeyError, IndexError, ValueError):
        return template


@app.get("/api/state")
async def get_state(request: Request):
    body = json.dumps(build_state(), separators=(",", ":")).encode()
    etag = f'"{hashlib.sha1(body).hexdigest()}"'
    headers = {"ETag": etag, "Cache-Control": "no-cache"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="application/json", headers=headers)


def build_state():
    hosts = []
    for name, h in HOSTS.items():
        s = STATE["hosts"].get(name, {})
        node = s.get("node", name)
        default_ct = f"https://{h.address}:8006/?console=lxc&xtermjs=1&vmid={{vmid}}&node={{node}}"
        default_vm = f"https://{h.address}:8006/?console=kvm&novnc=1&vmid={{vmid}}&node={{node}}"
        default_host = {"pve": f"https://{h.address}:8006/?console=shell&xtermjs=1&node={{node}}",
                        "pbs": f"https://{h.address}:8007/", "truenas": f"https://{h.address}/"}.get(h.kind)
        containers = []
        for c in s.get("containers", []):
            if c["vmid"] in EXCLUDE:
                continue
            c = dict(c)
            default = default_vm if c.get("type") == "vm" else default_ct
            c["console"] = fill(h.console_url or default, vmid=c["vmid"], node=node,
                                name=c["name"], address=h.address, host=name)
            j = active_job(name, c["vmid"])
            c["job"] = j.public() if j else None
            c["scheduled"] = sched_public(name, c["vmid"])
            c["schedule"] = SCHEDULES.get(target_key(name, c["vmid"]))
            c.setdefault("type", "lxc")
            c["stacks"] = deco_stacks(name, c["vmid"], c.get("stacks"))
            c["app"] = deco_app(name, c["vmid"], c.get("app"))
            c["reboot_plan"] = reboot_plan(name, c["vmid"])
            c["cleanup"] = cleanup_public(name, c["vmid"], c)
            containers.append(c)
        hj = active_job(name, None)
        hosts.append({
            "name": name, "address": h.address, "node": node, "kind": h.kind,
            "scheduled": sched_public(name, None),
            "schedule": SCHEDULES.get(target_key(name, None)),
            "reboot_plan": reboot_plan(name, None),
            "cleanup": cleanup_public(name, None, None),
            "host": ({**s["host"], "stacks": deco_stacks(name, None, s["host"].get("stacks"))}
                     if s.get("host") else None),
            "containers": containers,
            "checked_at": s.get("checked_at"), "error": s.get("error"),
            "console": fill(h.host_console_url or default_host, node=node, address=h.address, host=name),
            "job": hj.public() if hj else None,
            "checking": any(j.kind == "check" and j.host == name and j.status in ("queued", "running")
                            for j in JOBS.values()),
        })
    jobs = sorted(JOBS.values(), key=lambda j: j.created, reverse=True)[:25]
    return {"hosts": hosts, "jobs": [j.public() for j in jobs], "next_check": STATE.get("next_check"),
            "snapshot_default": SNAP["enabled"], "snapshot_keep": SNAP["keep"],
            "windows": [window_info(w["name"]) for w in WINDOWS],
            "scheduled_count": len(STATE["scheduled"]),
            "cleanup_defaults": CLEANUP, "scanning": bool(SCANNING)}


def cleanup_public(host, vmid, ct):
    """What the Cleanup page shows for one target."""
    if vmid is not None and (ct is None or ct.get("status") != "running" or ct.get("os") == "mswindows"
                             or ct.get("unsupported")):
        return {"supported": False}
    key = target_key(host, vmid)
    j = active_cleanup(host, vmid)
    return {"supported": True, "scan": STATE["cleanup"].get(key), "scanning": key in SCANNING,
            "job": j.public() if j else None}


def deco_stacks(host, vmid, stacks):
    if stacks is None:
        return None
    if not DOCKER["enabled"]:  # the Docker switch doesn't hide TrueNAS apps
        stacks = [st for st in stacks if st.get("truenas")]
        if not stacks:
            return None
    out = []
    for st in stacks:
        j = active_job(host, vmid, st["name"])
        out.append({**st, "job": j.public() if j else None,
                    "scheduled": sched_public(host, vmid, st["name"]),
                    "schedule": SCHEDULES.get(target_key(host, vmid, st["name"]))})
    return out


def app_visible(app):
    """Plain-OS apps are never shown; apps that can only be updated by hand when the setting says so."""
    if not app or not APPS["enabled"] or app.get("status") == "os":
        return False
    return APPS["show_manual"] or app.get("status") != "manual"


def deco_app(host, vmid, app):
    if not app_visible(app):
        return None
    j = active_job(host, vmid, APP)
    return {**app, "job": j.public() if j else None, "scheduled": sched_public(host, vmid, APP),
            "schedule": SCHEDULES.get(target_key(host, vmid, APP))}


def sched_public(host, vmid, stack=None):
    item = scheduled_item(host, vmid, stack)
    if not item:
        return None
    return {"window": window_info(item_window(item)), "reboot": item.get("reboot", False),
            "snapshot": item.get("snapshot", False), "auto": item.get("auto", False)}


@app.post("/api/schedule")
async def api_schedule(request: Request):
    b = await _body(request)
    vmid = b.get("vmid")
    schedule_target(b.get("host"), int(vmid) if vmid is not None else None,
                    bool(b.get("snapshot")), bool(b.get("reboot")), b.get("window"), b.get("stack") or None)
    return {"ok": True}


@app.post("/api/schedule/cancel")
async def api_schedule_cancel(request: Request):
    b = await _body(request)
    vmid = b.get("vmid")
    unschedule(b.get("host"), int(vmid) if vmid is not None else None, b.get("stack") or None)
    return {"ok": True}


@app.post("/api/check")
async def api_check(request: Request):
    body = await _body(request)
    names = [body["host"]] if body.get("host") else list(HOSTS)
    jobs = []
    for n in names:
        if n not in HOSTS:
            raise HTTPException(404, "Unknown host")
        j = Job("check", n)
        JOBS[j.id] = j
        spawn(run_check(j))
        jobs.append(j.public())
    return {"jobs": jobs}


@app.post("/api/update")
async def api_update(request: Request):
    body = await _body(request)
    vmid = body.get("vmid")
    job = queue_update(body.get("host"), int(vmid) if vmid is not None else None,
                       bool(body.get("snapshot")), reboot=bool(body.get("reboot")), stack=body.get("stack") or None)
    return job.public()


@app.post("/api/update-all")
async def api_update_all(request: Request):
    body = await _body(request)
    # mode "now": update now, except targets with their own maintenance schedule, which go to
    # their window unless "override" is set. mode "schedule": everything goes to a window.
    batch = secrets.token_hex(4)
    snap, reboot = bool(body.get("snapshot")), bool(body.get("reboot"))
    jobs, scheduled = [], 0
    targets = [(h, v, None) for h, v, _, _ in pending_targets()]
    if body.get("include_docker") and DOCKER["enabled"]:
        targets += [(h, v, st) for h, v, st, _, _ in pending_stacks()]
    if body.get("include_docker") and APPS["enabled"]:
        targets += [(h, v, APP) for h, v, _ in pending_apps()]
    for host, vmid, stack in targets:
        if vmid is None and not body.get("include_hosts"):
            if not (stack and stack != APP and (find_stack(host, vmid, stack) or {}).get("truenas")):
                continue  # (apps on a TrueNAS box are updated without touching the system itself)
        ct = find_ct(host, vmid) if vmid is not None else None
        if ct and ct.get("status") != "running":
            continue
        if active_job(host, vmid, stack):
            continue
        has_policy = target_key(host, vmid, stack) in SCHEDULES
        if body.get("mode") == "schedule" or (has_policy and not body.get("override") and WINDOWS):
            window = None if has_policy else body.get("window")
            schedule_target(host, vmid, snap, reboot, window, stack)
            scheduled += 1
        elif not is_scheduled(host, vmid, stack) or body.get("override"):
            jobs.append(queue_update(host, vmid, snap, batch=batch, reboot=reboot, stack=stack).public())
    return {"jobs": jobs, "scheduled": scheduled}


def cleanup_options(body):
    """The settings' cleanup options, overridden by whatever the page sent."""
    o = dict(CLEANUP)
    sent = body if isinstance(body, dict) else {}
    for k in ("package_cache", "journal", "docker_build_cache", "docker_old_images"):
        if k in sent:
            o[k] = bool(sent[k])
    o["journal_mb"] = clamp(sent.get("journal_mb"), 10, 10000, o["journal_mb"])
    o["docker_old_days"] = clamp(sent.get("docker_old_days"), 1, 365, o["docker_old_days"])
    return o


@app.post("/api/cleanup/scan")
async def api_cleanup_scan(request: Request):
    """Measure what a cleanup could free, for one host (and its guests) or all of them."""
    body = await _body(request)
    names = [body["host"]] if body.get("host") else list(HOSTS)
    n = 0
    for name in names:
        if name not in HOSTS:
            raise HTTPException(404, "Unknown host")
        for vmid, _ in cleanup_targets(name):
            n += start_scan(name, vmid)
    return {"scanning": n}


@app.post("/api/repair")
async def api_repair(request: Request):
    body = await _body(request)
    host, vmid = body.get("host"), body.get("vmid")
    if host not in HOSTS:
        raise HTTPException(404, "Unknown host")
    if vmid is None or not find_ct(host, int(vmid)):
        raise HTTPException(404, "Unknown guest")
    vmid = int(vmid)
    if active_job(host, vmid) or any(j.kind == "repair" and j.host == host and j.vmid == vmid
                                     and j.status in ("queued", "running") for j in JOBS.values()):
        raise HTTPException(409, "This guest is busy with another job")
    job = Job("repair", host, vmid, target_name(host, vmid))
    JOBS[job.id] = job
    spawn(run_repair_job(job))
    return job.public()


@app.post("/api/cleanup/run")
async def api_cleanup_run(request: Request):
    body = await _body(request)
    opts = cleanup_options(body.get("options"))
    jobs = []
    for t in body.get("targets") or []:
        host, vmid = t.get("host"), t.get("vmid")
        vmid = int(vmid) if vmid is not None else None
        if host not in HOSTS:
            raise HTTPException(404, "Unknown host")
        if (vmid, target_kind(host, vmid)) not in [(v, k) for v, k in cleanup_targets(host)]:
            continue
        if active_cleanup(host, vmid) or active_job(host, vmid):
            continue  # busy with an update or another cleanup
        job = Job("cleanup", host, vmid, target_name(host, vmid))
        JOBS[job.id] = job
        spawn(run_cleanup_job(job, opts))
        jobs.append(job.public())
    if not jobs:
        raise HTTPException(409, "Nothing to clean up (the targets are busy or not running)")
    return {"jobs": jobs}


@app.get("/api/jobs/{job_id}")
async def api_job(job_id: str):
    j = JOBS.get(job_id) or _404()
    return dict(j.public(), lines=j.lines)


@app.get("/api/jobs/{job_id}/stream")
async def api_job_stream(job_id: str):
    j = JOBS.get(job_id) or _404()

    async def gen():
        q = asyncio.Queue()
        j.subs.add(q)
        try:
            for line in list(j.lines):
                yield _sse("line", line)
            if j.status not in ("queued", "running"):
                yield _sse("end", j.status)
                return
            while True:
                try:
                    kind, val = await asyncio.wait_for(q.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                yield _sse(kind, val)
                if kind == "end":
                    return
        finally:
            j.subs.discard(q)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _sse(event, data):
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def _404():
    raise HTTPException(404, "No such job")


async def _body(request):
    try:
        return await request.json()
    except Exception:
        return {}


# ---------------------------------------------------------------- settings

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
ADDR_RE = re.compile(r"^[A-Za-z0-9._:%\-]{1,253}$")
KEY_FILES = {"ssh-ed25519": "ed25519", "ssh-rsa": "rsa", "rsa-sha2-256": "rsa", "rsa-sha2-512": "rsa"}


def host_busy(name):
    return any(j.host == name and j.status in ("queued", "running") for j in JOBS.values())


def get_host(body):
    name = body.get("name")
    if name not in HOSTS:
        raise HTTPException(404, "Unknown host")
    return HOSTS[name]


def bad(msg):
    raise HTTPException(400, msg)


def settings_payload():
    pub = sshsetup.public_key(KEY_FILE)
    nxt = next_run()
    return {
        "hosts": [{
            "name": h.name, "address": h.address, "port": h.port, "user": h.user, "type": h.kind,
            "user_set": any(x.get("name") == h.name and x.get("user") for x in RAW.get("hosts") or []),
            "trusted": sshsetup.is_trusted(KNOWN_HOSTS, h.address, h.port) if KNOWN_HOSTS else None,
            "busy": host_busy(h.name),
            "connected": bool(STATE["hosts"].get(h.name, {}).get("checked_at"))
                         and not STATE["hosts"].get(h.name, {}).get("error"),
        } for h in HOSTS.values()],
        "key": {"path": KEY_FILE, "public": pub,
                "authorize_cmd": sshsetup.authorize_command(pub) if pub else None},
        "host_key_checking": KNOWN_HOSTS is not None,
        "schedule": {"check_times": CFG["schedule"]["check_times"],
                     "days": CFG["schedule"]["days"],
                     "every_hours": CFG["schedule"]["every_hours"],
                     "next": nxt.timestamp() if nxt else None},
        "discord": {"webhook_set": bool(DISCORD.get("webhook")),
                    "from_env": bool(os.environ.get("DISCORD_WEBHOOK")),
                    "on_check": DISCORD.get("on_check", "new"),
                    "daily": bool(DISCORD.get("daily", True)),
                    "daily_time": DISCORD.get("daily_time", "08:00"),
                    "on_update": bool(DISCORD.get("on_update", True))},
        "snapshots": SNAP,
        "cleanup": CLEANUP,
        "windows_updates": CFG["windows_updates"],
        "apps": {"enabled": APPS["enabled"], "token_set": bool(APPS["token"]), "from_env": APPS["token_from_env"],
                 "show_manual": APPS["show_manual"]},
        "docker": {"enabled": DOCKER["enabled"], "prune": DOCKER["prune"], "health_check": DOCKER["health_check"],
                   "health_wait": HEALTH_WAIT,
                   "logins": [{"registry": lg["registry"], "username": lg["username"],
                               "token_set": bool(lg["token"]), "from_env": bool(lg.get("env"))}
                              for lg in DOCKER["logins"]]},
        "windows": [{**w, "next_start": (window_info(w["name"]) or {}).get("start")} for w in WINDOWS],
        "schedules": SCHEDULES,
        "targets": [{"host": n, "kind": h.kind,
                     "stacks": [st["name"] for st in (STATE["hosts"].get(n, {}).get("host") or {}).get("stacks") or []],
                     "containers": [
            {"vmid": c["vmid"], "name": c["name"], "type": c.get("type", "lxc"),
             "stacks": [st["name"] for st in c.get("stacks") or []], "app": app_visible(c.get("app")),
             "app_manual": (c.get("app") or {}).get("status") in ("manual", "unknown")}
            for c in STATE["hosts"].get(n, {}).get("containers", []) if c["vmid"] not in EXCLUDE]}
            for n, h in HOSTS.items()],
        "host_kinds": HOST_KINDS,
        "base_url": CFG.get("base_url") or "",
        "auth_enabled": not AUTH.get("disabled"), "session_days": SESSION_DAYS,
        "exclude": sorted(EXCLUDE),
    }


@app.get("/api/settings")
async def api_settings():
    return settings_payload()


@app.post("/api/settings")
async def api_settings_save(request: Request):
    b = await _body(request)
    with config_edit():
        renames = apply_settings(b)
    if renames:  # keep queued updates pointing at renamed windows
        for it in STATE["scheduled"]:
            if it.get("window") in renames:
                it["window"] = renames[it["window"]]
        save_state()
    return settings_payload()


def apply_settings(b):
    """Apply a settings request to RAW (not saved here). Returns maintenance-window renames."""
    renames = {}
    if "schedule" in b:
        sc = b["schedule"]
        times = sorted({str(t).strip() for t in sc.get("check_times", [])})
        for t in times:
            if not TIME_RE.match(t):
                bad(f"Invalid time {t!r}; use HH:MM")
        days = sorted({int(d) for d in sc.get("days", [])})
        if any(d < 0 or d > 6 for d in days):
            bad("Invalid day")
        RAW.setdefault("schedule", {})
        RAW["schedule"]["check_times"] = times
        RAW["schedule"]["days"] = days
        try:
            every = int(sc.get("every_hours") or 0)
        except (TypeError, ValueError):
            every = -1
        if every not in EVERY_HOURS:
            bad("Invalid check interval")
        RAW["schedule"]["every_hours"] = every
    if "discord" in b:
        d = b["discord"]
        RAW.setdefault("discord", {})
        if d.get("clear_webhook"):
            RAW["discord"]["webhook"] = ""
        elif d.get("webhook"):
            hook = str(d["webhook"]).strip()
            if not hook.startswith(("https://", "http://")):
                bad("The webhook should be a URL starting with https://")
            RAW["discord"]["webhook"] = hook
        if "on_check" in d:
            if d["on_check"] not in ("always", "new", "off"):  # ("always" is what an old, cached page sends)
                bad("Invalid notification mode")
            RAW["discord"]["on_check"] = "off" if d["on_check"] == "off" else "new"
        if "daily" in d:
            RAW["discord"]["daily"] = bool(d["daily"])
        if "daily_time" in d:
            t = str(d["daily_time"]).strip()
            if not TIME_RE.match(t):
                bad("Invalid overview time; use HH:MM")
            RAW["discord"]["daily_time"] = t
        if "on_update" in d:
            RAW["discord"]["on_update"] = bool(d["on_update"])
    if "snapshots" in b:
        sn = b["snapshots"]
        keep = int(sn.get("keep", SNAP["keep"]))
        if not 0 <= keep <= 50:
            bad("Keep must be between 0 and 50")
        if sn.get("on_failure", "abort") not in ("abort", "continue"):
            bad("Invalid snapshot failure option")
        RAW["snapshots"] = {"enabled": bool(sn.get("enabled", True)), "keep": keep,
                            "on_failure": sn.get("on_failure", "abort")}
    if "windows" in b:
        windows = [{"name": str(w.get("name", "")).strip(), "days": w.get("days", []),
                    "start": str(w.get("start", "")), "end": str(w.get("end", ""))} for w in b["windows"]]
        renames = {str(w.get("was")): str(w.get("name", "")).strip() for w in b["windows"]
                   if w.get("was") and w.get("was") != w.get("name")}
        RAW["maintenance"] = {"windows": windows}
        RAW.pop("maintenance_only", None)
        # keep schedules pointing at renamed windows
        scheds = copy.deepcopy(RAW.get("schedules") or SCHEDULES)
        for pol in scheds.values():
            if pol and pol.get("window") in renames:
                pol["window"] = renames[pol["window"]]
        RAW["schedules"] = scheds
    if "schedules" in b:
        # Merge: only the targets sent are changed (null removes one). Targets the page didn't
        # list, such as a stack whose guest was unreachable at the last check, keep theirs.
        names = {str(w.get("name")) for w in (RAW.get("maintenance") or {}).get("windows", [])} \
            if "windows" in b else {w["name"] for w in WINDOWS}
        scheds = copy.deepcopy(RAW.get("schedules") or SCHEDULES)
        for key, pol in (b["schedules"] or {}).items():
            if pol and pol.get("window") in names:
                scheds[str(key)] = {"window": pol["window"], "auto": bool(pol.get("auto")),
                                    "reboot": bool(pol.get("reboot"))}
            else:
                scheds.pop(str(key), None)
        hosts = {h.get("name") for h in RAW.get("hosts") or []}
        RAW["schedules"] = {k: v for k, v in scheds.items() if k.rpartition("/")[0] in hosts}
        RAW.pop("maintenance_only", None)
    if "apps" in b:
        a = b["apps"]
        raw = RAW.get("apps") if isinstance(RAW.get("apps"), dict) else {}
        new = {"enabled": bool(a.get("enabled", raw.get("enabled", True))), "github_token": raw.get("github_token") or "",
               "show_manual": bool(a.get("show_manual", raw.get("show_manual", True)))}
        if a.get("clear_token"):
            new["github_token"] = ""
        elif str(a.get("github_token") or "").strip():  # a blank field keeps the saved token
            new["github_token"] = str(a["github_token"]).strip()
        RAW["apps"] = new
    if "cleanup" in b:
        c = b["cleanup"]
        for k, lo, hi in (("journal_mb", 10, 10000), ("docker_old_days", 1, 365)):
            if k in c and not lo <= int(c[k] or 0) <= hi:
                bad(f"{k.replace('_', ' ').capitalize()} must be between {lo} and {hi}")
        merged = dict(RAW.get("cleanup") or {}) if isinstance(RAW.get("cleanup"), dict) else {}
        merged.update({k: (int(c[k]) if k in ("journal_mb", "docker_old_days") else bool(c[k]))
                       for k in CLEANUP if k in c})
        RAW["cleanup"] = merged
    if "windows_updates" in b:
        RAW["windows_updates"] = {"drivers": bool(b["windows_updates"].get("drivers"))}
    if "docker" in b:
        d = b["docker"]
        raw = RAW.get("docker") if isinstance(RAW.get("docker"), dict) else {}
        new = {"enabled": bool(d.get("enabled", raw.get("enabled", True))),
               "prune": bool(d.get("prune", raw.get("prune", True))),
               "health_check": bool(d.get("health_check", raw.get("health_check", True))),
               "logins": raw.get("logins") or []}
        if "logins" in d:
            # Tokens are never sent to the browser: an empty token keeps the saved one.
            saved = {registry.normalise_registry(lg.get("registry")): lg for lg in raw.get("logins") or []}
            logins, seen = [], set()
            for lg in d["logins"]:
                reg_name = registry.normalise_registry(lg.get("registry"))
                user = str(lg.get("username") or "").strip()
                if not user:
                    continue
                if reg_name in seen:
                    bad(f"Two logins for {reg_name}")
                seen.add(reg_name)
                token = str(lg.get("token") or "").strip() or (saved.get(reg_name) or {}).get("token", "")
                if not token:
                    bad(f"Enter the password or access token for {reg_name}")
                logins.append({"registry": reg_name, "username": user, "token": token})
            new["logins"] = logins
        RAW["docker"] = new
    if "base_url" in b:
        RAW["base_url"] = str(b["base_url"]).strip()
    if "exclude" in b:
        try:
            RAW["exclude"] = sorted({int(v) for v in b["exclude"]})
        except (TypeError, ValueError):
            bad("Excluded IDs must be numbers")
    return renames


@app.post("/api/settings/github-test")
async def api_github_test(request: Request):
    b = await _body(request)
    token = str(b.get("token") or "").strip() or APPS["token"]
    ok, msg = await apps.test_token(token)
    return {"ok": ok, "message": msg}


@app.post("/api/settings/registry-test")
async def api_registry_test(request: Request):
    b = await _body(request)
    reg_name = registry.normalise_registry(b.get("registry"))
    user = str(b.get("username") or "").strip()
    token = str(b.get("token") or "").strip()
    if not token:  # test the saved token
        token = next((lg["token"] for lg in DOCKER["logins"] if lg["registry"] == reg_name), "")
    if not user or not token:
        bad("Enter a username and token first")
    ok, msg = await registry.test_login(reg_name, user, token)
    return {"ok": ok, "message": msg}


@app.post("/api/settings/discord-test")
async def api_discord_test():
    if not DISCORD.get("webhook"):
        bad("No webhook configured")
    try:
        await discord(DISCORD["webhook"], "👋 Test message from Patchdeck. Notifications are working.", raise_errors=True)
    except Exception as e:
        bad(f"Discord rejected the message: {e}")
    return {"ok": True}


@app.post("/api/hosts")
async def api_host_save(request: Request):
    b = await _body(request)
    name, address = str(b.get("name", "")).strip(), str(b.get("address", "")).strip()
    try:
        port = int(b.get("port") or 22)
    except (TypeError, ValueError):
        bad("Port must be a number")
    if not NAME_RE.match(name):
        bad("Name: letters, numbers, dot, dash or underscore (max 40)")
    if not ADDR_RE.match(address):
        bad("Enter an IP address or hostname")
    if not 1 <= port <= 65535:
        bad("Port must be 1-65535")
    kind = b.get("type") or "pve"
    if kind not in HOST_KINDS:
        bad("Unknown host type")
    user = str(b.get("user") or "").strip()
    if user and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,31}", user):
        bad("SSH user: letters, numbers, dot, dash or underscore")
    original = b.get("original")
    renamed = bool(original) and name != original
    if original and host_busy(original):
        raise HTTPException(409, "This host has a check or update running")
    with config_edit():
        hosts = RAW.get("hosts") or []
        RAW["hosts"] = hosts
        if original:
            entry = next((h for h in hosts if h.get("name") == original), None)
            if entry is None:
                raise HTTPException(404, "Unknown host")
            if renamed and any(h.get("name") == name for h in hosts):
                raise HTTPException(409, "A host with that name already exists")
            entry.update(name=name, address=address)
            if user:
                entry["user"] = user
            else:
                entry.pop("user", None)
            if kind == "pve":
                entry.pop("type", None)
            else:
                entry["type"] = kind
            if port == 22:
                entry.pop("port", None)
            else:
                entry["port"] = port
            if renamed:  # carry its maintenance schedules over to the new name
                RAW["schedules"] = {(name + k[len(original):] if k.startswith(original + "/") else k): v
                                    for k, v in copy.deepcopy(RAW.get("schedules") or SCHEDULES).items()}
        else:
            if any(h.get("name") == name for h in hosts):
                raise HTTPException(409, "A host with that name already exists")
            hosts.append({"name": name, "address": address, **({"user": user} if user else {}),
                          **({"port": port} if port != 22 else {}),
                          **({"type": kind} if kind != "pve" else {})})
    if renamed:  # ...and its last check results and queued updates
        if original in STATE["hosts"]:
            STATE["hosts"][name] = STATE["hosts"].pop(original)
        for it in STATE["scheduled"]:
            if it["host"] == original:
                it["host"] = name
                it["name"] = target_name(name, it["vmid"], it.get("stack"))
        for r in STATE["reboots"]:
            if r["host"] == original:
                r["host"] = name
                r["name"] = target_name(name, r["vmid"])
        save_state()
        MAINT_CHANGED.set()
    return settings_payload()


@app.post("/api/hosts/delete")
async def api_host_delete(request: Request):
    b = await _body(request)
    h = get_host(b)
    if host_busy(h.name):
        raise HTTPException(409, "This host has a check or update running")
    with config_edit():
        RAW["hosts"] = [x for x in RAW.get("hosts") or [] if x.get("name") != h.name]
        RAW["schedules"] = {k: v for k, v in copy.deepcopy(RAW.get("schedules") or SCHEDULES).items()
                            if not k.startswith(h.name + "/")}
    STATE["hosts"].pop(h.name, None)
    STATE["scheduled"] = [i for i in STATE["scheduled"] if i["host"] != h.name]
    STATE["reboots"] = [r for r in STATE["reboots"] if r["host"] != h.name]
    save_state()
    return settings_payload()


@app.post("/api/hosts/fingerprint")
async def api_host_fingerprint(request: Request):
    h = get_host(await _body(request))
    try:
        info = sshsetup.describe(await sshsetup.fetch_host_key(h.address, h.port))
    except Exception as e:
        bad(sshsetup.explain(e))
    kind = KEY_FILES.get(info["type"], "ecdsa" if info["type"].startswith("ecdsa") else "ed25519")
    info["verify_cmd"] = f"ssh-keygen -lf /etc/ssh/ssh_host_{kind}_key.pub"
    return info


@app.post("/api/hosts/trust")
async def api_host_trust(request: Request):
    b = await _body(request)
    h = get_host(b)
    if not KNOWN_HOSTS:
        bad("Host key checking is disabled in config.yaml")
    try:
        await sshsetup.trust(KNOWN_HOSTS, h.address, h.port, str(b.get("fingerprint", "")))
    except Exception as e:
        bad(sshsetup.explain(e))
    return settings_payload()


@app.post("/api/hosts/install-key")
async def api_host_install_key(request: Request):
    b = await _body(request)
    h = get_host(b)
    pub = sshsetup.public_key(KEY_FILE)
    if not pub:
        bad("Generate Patchdeck's SSH key first")
    if not b.get("password"):
        bad("Enter the host's root password")
    try:
        await sshsetup.install_key(h.address, h.port, h.user, str(b["password"]), KNOWN_HOSTS, pub)
    except Exception as e:
        bad(sshsetup.explain(e))
    return {"ok": True}


@app.post("/api/hosts/test")
async def api_host_test(request: Request):
    h = get_host(await _body(request))
    try:
        result = await sshsetup.test(h.address, h.port, h.user, h.key_file, KNOWN_HOSTS)
    except Exception as e:
        bad(sshsetup.explain(e))
    st = STATE["hosts"].get(h.name) or {}
    if (not st.get("checked_at") or st.get("error")) and not host_busy(h.name):
        j = Job("check", h.name)  # a host that works but was never checked shows as "Ready" only after a check
        JOBS[j.id] = j
        spawn(run_check(j))
    return result


@app.post("/api/key/generate")
async def api_key_generate():
    try:
        sshsetup.generate_key(KEY_FILE)
    except Exception as e:
        bad(str(e))
    return settings_payload()
