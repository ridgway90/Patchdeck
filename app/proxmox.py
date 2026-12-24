"""Talks to a Proxmox VE host over SSH and runs commands on it and inside its LXCs."""
import asyncio
import json
import os
import re
import secrets
import shlex
import time

import asyncssh

from . import apps, windows

APT_FAMILY = {"debian", "ubuntu", "devuan", "raspbian", "linuxmint", "pop", "kali"}
APK_FAMILY = {"alpine"}

# Lists pending updates. Prints __UPDATE_FAILED__ if the package index could not be refreshed.
APT_LOCK = "-o DPkg::Lock::Timeout=300"
APT_LIST = (
    "apt-get -o DPkg::Lock::Timeout=60 update -qq >/dev/null 2>&1 || echo __UPDATE_FAILED__; "
    "apt list --upgradable 2>/dev/null"
)
APK_LIST = (
    "apk update -q >/dev/null 2>&1 || echo __UPDATE_FAILED__; "
    "apk version -l '<' 2>/dev/null"
)
APT_UPGRADE = (
    "export DEBIAN_FRONTEND=noninteractive; "
    f"apt-get {APT_LOCK} update && "
    f"apt-get {APT_LOCK} -y -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold dist-upgrade && "
    f"apt-get {APT_LOCK} -y autoremove"
)
APK_UPGRADE = "apk update && apk upgrade"
CT_REBOOT = "[ -f /var/run/reboot-required ] && echo yes || echo no"
# A PVE host needs a reboot if a package asked for one, or a newer kernel is installed than the running one.
HOST_REBOOT = (
    "running=$(uname -r); "
    "newest=$(ls /boot/vmlinuz-* 2>/dev/null | sed 's|/boot/vmlinuz-||' | sort -V | tail -n 1); "
    "{ [ -f /var/run/reboot-required ] || { [ -n \"$newest\" ] && [ \"$running\" != \"$newest\" ]; }; } "
    "&& echo yes || echo no"
)

APT_LINE = re.compile(r"^(\S+?)/\S+\s+(\S+)\s+\S+\s+\[upgradable from: ([^\]]+)\]")
APK_LINE = re.compile(r"^(\S+)-(\d[^\s-]*(?:-r\d+)?)\s+<\s+(\S+)")
SNAP_NAME = re.compile(r"(pre-update-\d{8}-\d{6})")
SNAP_BAD = ("prepare", "delete")  # a snapshot stuck half-made or half-removed (e.g. the host rebooted meanwhile)
# Locks that are left behind when a snapshot or backup is cut short. Others (migrate, create, disk…) are never cleared.
STALE_LOCKS = ("snapshot", "snapshot-delete", "backup")
# Running Proxmox tasks that a reboot would cut short, as they show in the process list.
BUSY_TASKS = "[U]PID:[^ ]*:(vzdump|qmsnapshot|vzsnapshot|qmdelsnapshot|vzdelsnapshot|qmrollback|vzrollback):"
RC_MARK = "__PATCHDECK_RC__"
HEALTH_WAIT = int(os.environ.get("PATCHDECK_HEALTH_WAIT", "20"))  # seconds to watch a stack after updating it


DOCKER_ENV = 'export HOME="${HOME:-/root}"; '
DOCKER_LS = (DOCKER_ENV + "command -v docker >/dev/null 2>&1 || { echo __NODOCKER__; exit 0; }; "
             "docker compose version >/dev/null 2>&1 || { echo __NOCOMPOSE__; exit 0; }; "
             "docker compose ls --all --format json")


def compose_args(name, files):
    args = ["-p", shlex.quote(name)]
    for f in files:
        args += ["-f", shlex.quote(f)]
    return " ".join(args)


def images_script(stacks):
    """For each stack: its image refs, and the registry digests of the local copies."""
    parts = []
    for st in stacks:
        parts.append(
            f"echo {shlex.quote('__STACK__ ' + st['name'])}; "
            f"docker compose {compose_args(st['name'], st['files'])} config --images 2>/dev/null | sort -u | "
            "while read -r img; do echo \"__IMG__ $img\"; "
            "docker image inspect --format '{{json .RepoDigests}}' \"$img\" 2>/dev/null || echo __MISSING__; done; "
            f"echo __PS__; docker compose {compose_args(st['name'], st['files'])} ps -a --format json 2>/dev/null; "
            "echo __ENDPS__")
    return DOCKER_ENV + "; ".join(parts)


def stack_problems(containers):
    """What is wrong with a stack's containers, as short sentences starting with the service name.
    A container that exited with code 0 is fine (a one-shot job); one that crashed is not."""
    out = []
    for c in containers:
        svc, state, health, code = c["service"], c["state"], c["health"], c["exit"]
        if state == "restarting":
            out.append(f"{svc} is restarting")
        elif state == "dead":
            out.append(f"{svc} is dead")
        elif state == "created":
            out.append(f"{svc} was created but never started")
        elif state == "exited" and code != 0:
            out.append(f"{svc} exited with code {code}")
        elif health == "unhealthy":
            out.append(f"{svc} is unhealthy")
    return out


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def parse_ps(lines):
    """`docker compose ps --format json` is one object per line, or one array, depending on the version."""
    containers = []
    for line in lines:
        try:
            data = json.loads(line)
        except ValueError:
            continue
        for c in data if isinstance(data, list) else [data]:
            if isinstance(c, dict):
                containers.append({"service": c.get("Service") or c.get("Name") or "container",
                                   "state": (c.get("State") or "").lower(), "health": (c.get("Health") or "").lower(),
                                   "exit": _int(c.get("ExitCode"))})
    return containers, stack_problems(containers)


def health_script(stacks, wait):
    """Note each container's restart count, wait, then read their state again, so a crash loop shows
    up even if the container happens to be running at the moment we look."""
    fmt = ('{{index .Config.Labels "com.docker.compose.service"}}|{{.State.Status}}|{{.State.ExitCode}}|'
           '{{.RestartCount}}|{{if .State.Health}}{{.State.Health.Status}}{{end}}|{{.Id}}')

    def sample():
        parts = []
        for st in stacks:
            ids = f"docker compose {compose_args(st['name'], st['files'])} ps -a -q 2>/dev/null"
            parts.append(f"echo {shlex.quote('__STACK__ ' + st['name'])}; for id in $({ids}); do "
                         f"docker inspect --format {shlex.quote('__C__ ' + fmt)} \"$id\" 2>/dev/null; done")
        return "; ".join(parts)
    return DOCKER_ENV + f"echo __BEFORE__; {sample()}; sleep {int(wait)}; echo __AFTER__; {sample()}"


def parse_health(out, stacks, wait):
    """{stack name: [problem, ...]} from the two samples of health_script."""
    before, after, phase, cur = {}, {}, None, None
    for line in out.splitlines():
        line = line.strip()
        if line == "__BEFORE__":
            phase = before
        elif line == "__AFTER__":
            phase = after
        elif phase is None:
            continue
        elif line.startswith("__STACK__ "):
            cur = line[10:]
            phase.setdefault(cur, [])
        elif line.startswith("__C__ ") and cur is not None:
            f = line[6:].split("|")
            if len(f) >= 6:
                phase[cur].append({"service": f[0] or "container", "state": f[1], "exit": _int(f[2]),
                                   "restarts": _int(f[3]), "health": f[4], "id": f[5]})
    result = {}
    for st in stacks:
        name = st["name"]
        now = after.get(name, [])
        if not now:
            result[name] = ["couldn't list the stack's containers (is Docker running?)"]
            continue
        base = {c["id"]: c["restarts"] for c in before.get(name, [])}
        problems = stack_problems(now)
        flagged = {p.split(" ", 1)[0] for p in problems}
        for c in now:
            delta = c["restarts"] - base.get(c["id"], c["restarts"])
            if delta >= 1 and c["service"] not in flagged:
                problems.append(f"{c['service']} restarted {delta} time{'s' if delta != 1 else ''} in {wait} s (crash loop?)")
        result[name] = problems
    return result


def parse_images(out, stacks):
    by_name = {st["name"]: st for st in stacks}
    cur, img, ps = None, None, None
    for line in out.splitlines():
        line = line.strip()
        if ps is not None:  # inside a stack's container listing
            if line == "__ENDPS__":
                if cur is not None:
                    cur["containers"], cur["problems"] = parse_ps(ps)
                ps = None
            else:
                ps.append(line)
            continue
        if line == "__PS__":
            ps = []
        elif line.startswith("__STACK__ "):
            cur, img = by_name.get(line[10:]), None
        elif line.startswith("__IMG__ ") and cur is not None:
            img = {"ref": line[8:], "digests": [], "missing": False}
            cur["images"].append(img)
        elif img is not None and line == "__MISSING__":
            img["missing"] = True
        elif img is not None and line.startswith("["):
            try:
                img["digests"] = [d.split("@", 1)[1] for d in json.loads(line) if "@" in d]
            except ValueError:
                pass


def stack_update_script(name, files, prune=True):
    args = compose_args(name, files)
    script = (DOCKER_ENV + f"cd {shlex.quote(os.path.dirname(files[0]) or '/')} && "
              f"docker compose --ansi never {args} pull && docker compose --ansi never {args} up -d")
    if prune:
        script += " && docker image prune -f"
    return script


def cleanup_script(fam, o):
    """Shell snippet that clears caches and logs after an update and reports the space freed.
    fam: 'apt' | 'apk' | None (Docker steps only). Returns None when nothing is switched on."""
    steps = []
    if o.get("package_cache") and fam == "apt":
        steps.append("apt-get clean")
    if o.get("package_cache") and fam == "apk":
        steps.append("apk cache clean || rm -rf /var/cache/apk/*")
    if o.get("journal") and fam:
        steps.append("command -v journalctl && journalctl --vacuum-size=%dM" % int(o.get("journal_mb", 100)))
    docker = []
    if o.get("docker_build_cache"):
        docker.append("docker builder prune -f")
    if o.get("docker_old_images"):
        docker.append("docker image prune -a -f --filter until=%dh" % (int(o.get("docker_old_days", 7)) * 24))
    if docker:
        steps.append("command -v docker && docker info && { " + "; ".join(docker) + "; }")
    if not steps:
        return None
    body = "\n".join(f"( {st} ) >/dev/null 2>&1 || true" for st in steps)
    return (DOCKER_ENV + "used() { df -P / | awk 'NR==2{print $3}'; }\nb=$(used)\n" + body + "\n"
            "a=$(used)\nf=$(( (${b:-0} - ${a:-0}) / 1024 )) 2>/dev/null || f=0\n"
            'if [ "${f:-0}" -gt 0 ]; then echo "Cleanup freed $f MB"; else echo "Cleanup: nothing to free"; fi\ntrue')


# Measures how much space a cleanup could free (read-only). Prints key=value lines.
SCAN = (
    'echo "disk=$(df -Pk / | awk \'NR==2{print $3" "$2}\')"\n'
    'echo "pkg=$( { du -sk /var/cache/apt/archives /var/cache/apk 2>/dev/null; } | awk \'{s+=$1} END{print s+0}\')"\n'
    'echo "journal=$( { du -sk /var/log/journal 2>/dev/null; } | awk \'{s+=$1} END{print s+0}\')"\n'
    "if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then\n"
    "  docker system df --format '{{.Type}}|{{.Reclaimable}}' 2>/dev/null | sed 's/^/docker=/'\n"
    "fi\n"
)
SIZE = re.compile(r"([\d.]+)\s*([kKMGT]?)i?B", re.I)
UNITS = {"": 1, "k": 1e3, "m": 1e6, "g": 1e9, "t": 1e12}


def parse_size(text):
    m = SIZE.match((text or "").strip())
    return int(float(m.group(1)) * UNITS[m.group(2).lower()]) if m else 0


def parse_scan(out):
    """Turn the SCAN output into byte counts."""
    res = {"disk_used": None, "disk_total": None, "pkg": 0, "journal": 0, "docker_images": None, "docker_build": None}
    for line in out.splitlines():
        key, _, val = line.strip().partition("=")
        try:
            if key == "disk":
                used, total = val.split()
                res["disk_used"], res["disk_total"] = int(used) * 1024, int(total) * 1024
            elif key in ("pkg", "journal"):
                res[key] = int(val) * 1024
            elif key == "docker":
                kind, _, rec = val.partition("|")
                if kind == "Images":
                    res["docker_images"] = parse_size(rec)
                elif kind == "Build Cache":
                    res["docker_build"] = parse_size(rec)
        except ValueError:
            continue
    return res


def family(ostype):
    if ostype == "mswindows":
        return "win"
    if ostype in APT_FAMILY:
        return "apt"
    if ostype in APK_FAMILY:
        return "apk"
    return None


def parse_packages(fam, out):
    pkgs = []
    for line in out.splitlines():
        m = (APT_LINE if fam == "apt" else APK_LINE).match(line.strip())
        if not m:
            continue
        if fam == "apt":
            pkgs.append({"name": m.group(1), "from": m.group(3), "to": m.group(2)})
        else:
            pkgs.append({"name": m.group(1), "from": m.group(2), "to": m.group(3)})
    return pkgs


def ct_cmd(vmid, inner):
    """Run a shell snippet inside an LXC via pct exec."""
    return f"pct exec {int(vmid)} -- sh -c {shlex.quote(inner)}"


HOST_KINDS = {"pve": "Proxmox VE", "pbs": "Proxmox Backup Server", "debian": "Debian/Ubuntu server",
              "truenas": "TrueNAS SCALE"}
APP_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")  # TrueNAS app names, safe to put in a command


def parse_json(text, default=None):
    try:
        return json.loads((text or "").strip())
    except ValueError:
        return default


def parse_truenas_update(version_out, check_out):
    """(packages, reboot, warning) from `system.version` and `update.check_available`."""
    current = parse_json(version_out, (version_out or "").strip()) or "TrueNAS"
    short = lambda v: re.sub(r"^TrueNAS-(SCALE-)?", "", str(v))
    current = short(current)
    data = parse_json(check_out)
    if not isinstance(data, dict) or "status" not in data:
        return [], False, "Could not check for a TrueNAS update"
    status = data["status"]
    if status == "AVAILABLE":
        return [{"name": "TrueNAS SCALE", "from": current, "to": short(data.get("version") or "newer version")}], False, None
    return [], status == "REBOOT_REQUIRED", None


def parse_truenas_apps(out):
    """Turn `app.query` output into stack-shaped entries (one per app) that the UI already knows how to show."""
    apps = parse_json(out)
    if not isinstance(apps, list):
        raise RuntimeError("Unexpected answer from app.query")
    stacks = []
    for a in sorted(apps, key=lambda a: str(a.get("name", "")).lower()):
        name = str(a.get("name") or "")
        if not APP_NAME.match(name):
            continue
        meta = a.get("metadata") if isinstance(a.get("metadata"), dict) else {}
        title = meta.get("title") or name
        have = a.get("human_version") or a.get("version") or ""
        latest = a.get("latest_human_version") or a.get("latest_version") or ""
        upgrade, pull = bool(a.get("upgrade_available")), bool(a.get("image_updates_available"))
        images = []
        if upgrade:
            images.append({"ref": f"{title} {have} → {latest}".replace("  ", " "), "status": "update", "note": None})
        if pull:
            images.append({"ref": f"{title} container images", "status": "update", "note": "newer images are available"})
        if not images:
            images.append({"ref": f"{title} {have}".strip(), "status": "current", "note": None})
        stacks.append({"name": name, "status": str(a.get("state") or "").lower(), "files": [], "images": images,
                       "updates": 1 if (upgrade or pull) else 0, "truenas": True, "upgrade": upgrade, "pull": pull,
                       "problems": [] if str(a.get("state")).upper() in ("RUNNING", "DEPLOYING", "STOPPED") else
                       [f"app is {str(a.get('state') or 'in an unknown state').lower()}"]})
    return stacks


class Host:
    def __init__(self, name, address, port=22, user="root", key_file=None,
                 known_hosts=None, console_url=None, host_console_url=None, kind="pve"):
        self.name = name
        self.kind = kind if kind in HOST_KINDS else "pve"
        self.win_drivers = False  # include driver updates for Windows VMs
        self.address = address
        self.port = port
        self.user = user
        self.key_file = key_file
        self.known_hosts = known_hosts
        self.console_url = console_url
        self.host_console_url = host_console_url

    def _connect(self):
        if self.known_hosts and not os.path.exists(self.known_hosts):
            raise RuntimeError("Host fingerprint not trusted yet; set it up in Settings")
        return asyncssh.connect(
            self.address, port=self.port, username=self.user,
            client_keys=[self.key_file] if self.key_file else None,
            known_hosts=self.known_hosts, connect_timeout=15,
            keepalive_interval=30,
        )

    @staticmethod
    async def _run(conn, cmd, timeout=300, check=True):
        try:
            r = await conn.run(cmd, check=False, timeout=timeout)
        except asyncssh.TimeoutError:
            raise RuntimeError(f"`{cmd.split(' --')[0][:60]}` timed out after {int(timeout)}s") from None
        if check and r.exit_status != 0:
            err = (r.stderr or r.stdout or "").strip().splitlines()
            raise RuntimeError(f"`{cmd.split(' --')[0][:60]}` failed: {err[-1] if err else r.exit_status}")
        return r.stdout or ""

    # ---------- running things in a target (host, container or VM) ----------

    async def _exec(self, conn, kind, vmid, script, timeout=300):
        if kind == "vm":
            _, out, _ = await self._guest_exec(conn, vmid, script, timeout)
            return out
        return await self._run(conn, ct_cmd(vmid, script) if kind == "lxc" else script, timeout=timeout)

    async def run_in(self, kind, vmid, script, on_line):
        """Run a long command in a target, streaming its output. Returns the exit code."""
        if kind == "vm":
            return await self.run_vm(vmid, script, on_line)
        return await self.stream(ct_cmd(vmid, script) if kind == "lxc" else script, on_line)

    async def _docker(self, conn, kind, vmid):
        """Compose stacks in a target with their images, or None when Docker isn't installed."""
        out = await self._exec(conn, kind, vmid, DOCKER_LS, 60)
        if "__NODOCKER__" in out:
            return None
        if "__NOCOMPOSE__" in out:
            return {"stacks": [], "error": "Docker is installed but the Compose plugin isn't (docker compose)"}
        listed = json.loads(out.strip() or "[]")
        stacks = [{"name": st["Name"], "status": st.get("Status", ""),
                   "files": [f for f in st.get("ConfigFiles", "").split(",") if f], "images": [],
                   "containers": [], "problems": []}
                  for st in listed]
        stacks = [st for st in stacks if st["files"]]
        if stacks:
            parse_images(await self._exec(conn, kind, vmid, images_script(stacks), 180), stacks)
        return {"stacks": stacks, "error": None}

    async def _add_docker(self, conn, entry, kind, vmid):
        try:
            d = await self._docker(conn, kind, vmid)
        except Exception as e:
            entry["stacks"], entry["docker_error"] = [], f"Couldn't read Docker stacks: {e}"
            return
        entry["stacks"] = d["stacks"] if d else None
        entry["docker_error"] = d["error"] if d else None

    async def _add_app(self, conn, entry, vmid):
        """Note the community-scripts app in a container, if it has one (/usr/bin/update)."""
        try:
            app = apps.parse_detect(await self._exec(conn, "lxc", vmid, apps.DETECT, 30))
            if app:  # which OS helper a script's run_os_update would reach in this container
                app["os_family"] = {"apt": "debian", "apk": "alpine"}.get(family(entry.get("os")))
            entry["app"] = app
        except Exception:
            entry["app"] = None  # not worth failing the whole check over

    async def check_app(self, vmid, os=None):
        entry = {"os": os}
        async with self._connect() as conn:
            await self._add_app(conn, entry, vmid)
        return entry

    async def stack_health(self, kind, vmid, stacks, wait=HEALTH_WAIT):
        """Watch some compose stacks for `wait` seconds. Returns {stack name: [problem, ...]}."""
        async with self._connect() as conn:
            out = await self._exec(conn, kind, vmid, health_script(stacks, wait), wait + 90)
        return parse_health(out, stacks, wait)

    async def _add_truenas_apps(self, conn, entry):
        try:
            entry["stacks"] = parse_truenas_apps(await self._mc(conn, "app.query"))
            entry["docker_error"] = None
        except Exception as e:
            entry["stacks"], entry["docker_error"] = None, f"Couldn't list the apps: {e}"

    async def check_docker(self, kind, vmid):
        if self.kind == "truenas":
            return await self.check_truenas_apps()
        entry = {}
        async with self._connect() as conn:
            await self._add_docker(conn, entry, kind, vmid)
        return entry

    # ---------- checks ----------

    def mc(self, method, *args, job=False):
        """A midclt (TrueNAS middleware) call as a shell command; args are sent as JSON.

        Admin users can usually talk to the middleware directly; if that is refused, it is tried
        again through sudo (which then has to work without a password)."""
        call = " ".join(["$M", "call"] + (["-job"] if job else []) + [method] + [shlex.quote(json.dumps(a)) for a in args])
        if self.user == "root":
            return call.replace("$M", "midclt", 1)
        return f"M=midclt; midclt call system.version >/dev/null 2>&1 || M='sudo -n midclt'; {call}"

    async def _mc(self, conn, method, *args):
        r = await conn.run(self.mc(method, *args), check=False, timeout=120)
        if r.exit_status != 0:
            err = ((r.stderr or "") + (r.stdout or "")).strip()
            if "password is required" in err or "a terminal is required" in err:
                raise RuntimeError(f"{self.user} isn't allowed to use the TrueNAS middleware directly and sudo asks for a "
                                   "password: turn on 'Allow all sudo commands with no password' for this user in TrueNAS "
                                   "(Credentials → Local Users), or make it a full administrator")
            raise RuntimeError(err.splitlines()[-1] if err else f"{method} failed")
        return r.stdout or ""

    async def check_truenas_apps(self):
        """The TrueNAS apps as stack-shaped entries, with the app update state."""
        entry = {"stacks": None, "docker_error": None}
        async with self._connect() as conn:
            try:
                entry["stacks"] = parse_truenas_apps(await self._mc(conn, "app.query"))
            except Exception as e:
                entry["docker_error"] = f"Couldn't list the apps: {e}"
        return entry

    async def _check_truenas(self, conn):
        info = {"packages": [], "reboot": False, "warning": None, "checked_at": time.time()}
        try:
            version = await self._mc(conn, "system.version")
            info["packages"], info["reboot"], info["warning"] = parse_truenas_update(
                version, await self._mc(conn, "update.check_available"))
        except Exception as e:
            info["warning"] = f"Could not check for a TrueNAS update: {e}"
        return info

    async def _check_self(self, conn):
        if self.kind == "truenas":
            return await self._check_truenas(conn)
        out = await self._run(conn, f"{APT_LIST}; echo __REBOOT__; {HOST_REBOOT}")
        listing, _, reboot = out.partition("__REBOOT__")
        return {
            "packages": parse_packages("apt", listing),
            "reboot": reboot.strip() == "yes",
            "warning": "Could not refresh package lists" if "__UPDATE_FAILED__" in listing else None,
            "checked_at": time.time(),
        }

    async def _ct_config(self, conn, vmid):
        out = await self._run(conn, f"pct config {int(vmid)}", timeout=30)
        cfg = {}
        for line in out.splitlines():
            k, sep, v = line.partition(":")
            if sep:
                cfg[k.strip()] = v.strip()
        return cfg

    @staticmethod
    def _entry(g, kind):
        return {"vmid": int(g["vmid"]), "type": kind, "name": g.get("name") or str(g["vmid"]),
                "status": g.get("status"), "lock": g.get("lock"), "os": None, "packages": [], "reboot": False,
                "error": None, "warning": None, "checked_at": time.time(),
                "stacks": None, "docker_error": None, "unsupported": False, "app": None,
                "disk_used": g.get("disk") if kind == "lxc" and g.get("maxdisk") else None,
                "disk_total": g.get("maxdisk") if kind == "lxc" and g.get("maxdisk") else None}

    @staticmethod
    def _fill(entry, fam, out):
        listing, _, reboot = out.partition("__REBOOT__")
        entry["packages"] = parse_packages(fam, listing)
        entry["reboot"] = reboot.strip() == "yes"
        if "__UPDATE_FAILED__" in listing:
            entry["warning"] = "Could not refresh package lists"

    async def _check_ct(self, conn, ct):
        entry = self._entry(ct, "lxc")
        vmid = entry["vmid"]
        try:
            cfg = await self._ct_config(conn, vmid)
            entry["os"] = cfg.get("ostype")
            entry["name"] = ct.get("name") or cfg.get("hostname") or str(vmid)
            if entry["status"] != "running":
                return entry
            fam = family(entry["os"])
            if not fam:
                entry["error"], entry["unsupported"] = f"Unsupported OS type: {entry['os']}", True
                return entry
            listing_cmd = APT_LIST if fam == "apt" else APK_LIST
            self._fill(entry, fam, await self._run(conn, ct_cmd(vmid, f"{listing_cmd}; echo __REBOOT__; {CT_REBOOT}")))
            await self._add_docker(conn, entry, "lxc", vmid)
            await self._add_app(conn, entry, vmid)
        except Exception as e:  # one broken container should not fail the whole host
            entry["error"] = str(e)
        return entry

    # VMs are reached through the QEMU guest agent (qm guest exec), so they need
    # qemu-guest-agent installed and the agent option enabled on the VM.

    async def _guest_exec(self, conn, vmid, inner, timeout=180):
        out = await self._run(conn, f"qm guest exec {int(vmid)} --timeout {timeout} -- sh -c {shlex.quote(inner)}",
                              timeout=timeout + 30)
        d = json.loads(out)
        if not d.get("exited"):
            raise RuntimeError("Command inside the VM did not finish in time")
        return int(d.get("exitcode", 1)), d.get("out-data", ""), d.get("err-data", "")

    async def _ps(self, conn, vmid, script, timeout=300):
        """Run a PowerShell script in a Windows VM through the guest agent."""
        out = await self._run(conn, windows.ps_command(vmid, script, timeout), timeout=timeout + 30)
        d = json.loads(out)
        if not d.get("exited"):
            raise RuntimeError("PowerShell inside the VM did not finish in time")
        return int(d.get("exitcode", 1)), d.get("out-data", ""), d.get("err-data", "")

    async def run_windows(self, vmid, on_line, max_hours=6):
        """Install Windows updates via a SYSTEM scheduled task and follow its log."""
        tag = windows.new_tag()
        start, log = windows.start_script(tag, self.win_drivers)
        conn = await self._connect()
        try:
            rc, out, err = await self._ps(conn, vmid, start, 120)
            if rc != 0 or "started" not in out:
                raise RuntimeError(f"Could not start Windows Update in the VM: {(err or out).strip()[-300:]}")
            offset, buf, fails, deadline = 0, "", 0, time.time() + max_hours * 3600
            while time.time() < deadline:
                await asyncio.sleep(5)
                try:
                    if conn is None:
                        conn = await self._connect()
                    _, out, _ = await self._ps(conn, vmid, windows.poll_script(log, offset), 60)
                    fails = 0
                except Exception:
                    fails += 1
                    if conn is not None:
                        conn.close()
                        conn = None
                    if fails > 36:
                        raise RuntimeError(f"Lost contact with the VM's guest agent; Windows Update may still be running. Log: {log}")
                    continue
                head, _, data = out.partition("\n")
                head = head.strip().lstrip("\ufeff")
                if head.startswith("__LEN__"):
                    offset = int(head[7:] or offset)
                buf += data
                *lines, buf = buf.split("\n")
                for line in lines:
                    line = line.rstrip("\r").lstrip("\ufeff")
                    if line.startswith(windows.RC_MARK):
                        try:
                            await self._ps(conn, vmid, windows.cleanup_script(tag), 60)
                        except Exception:
                            pass
                        return int(line[len(windows.RC_MARK):] or 1)
                    if line:
                        on_line(line)
            raise RuntimeError(f"Windows Update is still running after {max_hours} hours. Log: {log}")
        finally:
            if conn is not None:
                conn.close()

    async def _agent_ok(self, conn, vmid):
        r = await conn.run(f"qm guest cmd {int(vmid)} ping", check=False, timeout=25)
        return r.exit_status == 0

    async def _check_vm(self, conn, vm):
        entry = self._entry(vm, "vm")
        vmid = entry["vmid"]
        if entry["status"] != "running":
            return entry
        try:
            if not await self._agent_ok(conn, vmid):
                entry["error"] = "Guest agent not responding: install qemu-guest-agent in the VM and enable it in the VM's Options"
                return entry
            info = json.loads(await self._run(conn, f"qm guest cmd {vmid} get-osinfo", timeout=25))
            entry["os"] = info.get("id") or "unknown"
            entry["os_name"] = info.get("pretty-name")
            fam = family(entry["os"])
            if fam == "win":
                rc, out, err = await self._ps(conn, vmid, windows.CHECK.replace(
                    "__CRITERIA__", windows.criteria(self.win_drivers)), 900)
                if rc != 0:
                    raise RuntimeError(f"Windows Update search failed: {(err or out).strip()[-300:]}")
                entry["packages"], entry["reboot"], os_name = windows.parse_check(out)
                entry["os_name"] = os_name or entry["os_name"]
                return entry
            if not fam:
                entry["error"], entry["unsupported"] = f"Unsupported OS: {info.get('pretty-name') or entry['os']}", True
                return entry
            listing_cmd = APT_LIST if fam == "apt" else APK_LIST
            _, out, _ = await self._guest_exec(conn, vmid, f"{listing_cmd}; echo __REBOOT__; {CT_REBOOT}")
            self._fill(entry, fam, out)
            await self._add_docker(conn, entry, "vm", vmid)
        except Exception as e:
            entry["error"] = str(e)
        return entry

    async def _guests(self, conn):
        node = (await self._run(conn, "hostname", timeout=15)).strip()
        q = shlex.quote(node)
        lxc = json.loads(await self._run(conn, f"pvesh get /nodes/{q}/lxc --output-format json", timeout=60))
        qemu = json.loads(await self._run(conn, f"pvesh get /nodes/{q}/qemu --output-format json", timeout=60))
        qemu = [v for v in qemu if not v.get("template")]
        return node, [(g, "lxc") for g in lxc] + [(g, "vm") for g in qemu]

    async def _check_guest(self, conn, g, kind):
        return await (self._check_ct(conn, g) if kind == "lxc" else self._check_vm(conn, g))

    async def check(self, exclude=()):
        """Full check: host packages plus every LXC and VM on the node."""
        async with self._connect() as conn:
            if self.kind != "pve":
                node = (await self._run(conn, "hostname", timeout=15)).strip()
                host_info = await self._check_self(conn)
                if self.kind == "debian":
                    await self._add_docker(conn, host_info, "host", None)
                elif self.kind == "truenas":
                    await self._add_truenas_apps(conn, host_info)
                return {"node": node, "host": host_info, "containers": [],
                        "checked_at": time.time(), "error": None}
            host_info = await self._check_self(conn)
            node, guests = await self._guests(conn)
            sem = asyncio.Semaphore(4)

            async def one(g, kind):
                async with sem:
                    return await self._check_guest(conn, g, kind)

            results = await asyncio.gather(*(one(g, k) for g, k in guests if int(g["vmid"]) not in exclude))
        return {"node": node, "host": host_info, "containers": sorted(results, key=lambda e: e["vmid"]),
                "checked_at": time.time(), "error": None}

    async def check_guest(self, vmid):
        async with self._connect() as conn:
            _, guests = await self._guests(conn)
            match = next(((g, k) for g, k in guests if int(g["vmid"]) == int(vmid)), None)
            if match is None:
                raise RuntimeError(f"Guest {vmid} no longer exists")
            return await self._check_guest(conn, *match)

    async def check_self(self):
        async with self._connect() as conn:
            return await self._check_self(conn)

    # ---------- actions ----------

    async def stream(self, cmd, on_line):
        """Run cmd detached on the host and stream its output. Returns the command's exit code.

        The command keeps running if the SSH connection drops (or Patchdeck's network blips);
        the log is then followed again from where it stopped.
        """
        log = f"/tmp/patchdeck-{secrets.token_hex(6)}.log"
        inner = f"( {cmd} ); echo {RC_MARK}$?"  # subshell: the marker is written even if cmd exits
        # The log is created before the job starts so following it can never race its creation.
        start = f": > {log}; setsid nohup sh -c {shlex.quote(inner)} >> {log} 2>&1 < /dev/null & echo $!"
        async with self._connect() as conn:
            pid = int((await self._run(conn, start, timeout=30)).strip())
        offset, buf, rc, fails = 0, b"", None, 0
        mark = RC_MARK.encode()
        while rc is None:
            try:
                async with self._connect() as conn:
                    follow = f"tail -c +{offset + 1} -F --pid={pid} {log} 2>/dev/null"
                    async with conn.create_process(follow, encoding=None) as proc:
                        while True:
                            chunk = await proc.stdout.read(65536)
                            if not chunk:
                                break
                            fails = 0
                            offset += len(chunk)
                            buf += chunk
                            *lines, buf = buf.split(b"\n")
                            for raw in lines:
                                if raw.startswith(mark):
                                    rc = int(raw[len(mark):].strip() or 1)
                                else:
                                    on_line(raw.decode("utf-8", "replace").rstrip("\r"))
                        await proc.wait()
                        finished = proc.exit_status is not None  # None: the connection went away
                    if rc is not None:
                        await conn.run(f"rm -f {log}", check=False, timeout=30)
                    elif finished:
                        break  # the job ended without reporting an exit code
            except (OSError, asyncssh.Error, asyncio.TimeoutError) as e:
                finished = False
            if rc is None and not finished:
                fails += 1
                if fails > 20:
                    break
                if fails == 1:
                    on_line("(connection to the host lost; the update keeps running, reconnecting…)")
                await asyncio.sleep(min(30, 3 * fails))
        if rc is None:
            raise RuntimeError(f"Lost track of the update before it finished. It may still be running on "
                               f"the host; its output is in {log}. Run a check again in a few minutes.")
        return rc

    async def run_vm(self, vmid, inner, on_line, max_hours=4):
        """Run a command inside a VM through the guest agent and follow its log.

        The command is started with systemd-run (or setsid when there's no systemd) so it isn't
        killed if the upgrade restarts qemu-guest-agent itself, then the log is polled.
        """
        tag = secrets.token_hex(6)
        log = f"/var/tmp/patchdeck-{tag}.log"
        body = f"( {inner} ) >> {log} 2>&1; echo {RC_MARK}$? >> {log}"
        start = (f": > {log}; if command -v systemd-run >/dev/null 2>&1; then "
                 f"systemd-run --unit=patchdeck-{tag} --collect --quiet sh -c {shlex.quote(body)}; "
                 f"else setsid nohup sh -c {shlex.quote(body)} >/dev/null 2>&1 < /dev/null & fi")
        conn = await self._connect()
        try:
            rc, out, err = await self._guest_exec(conn, vmid, start, 60)
            if rc != 0:
                raise RuntimeError(f"Could not start the update in the VM: {(err or out).strip()}")
            offset, buf, fails, deadline = 0, "", 0, time.time() + max_hours * 3600
            while time.time() < deadline:
                await asyncio.sleep(3)
                try:
                    if conn is None:
                        conn = await self._connect()
                    _, out, _ = await self._guest_exec(conn, vmid, f"tail -c +{offset + 1} {log}", 60)
                    fails = 0
                except Exception:
                    fails += 1  # the agent restarts while it upgrades itself; keep trying for a while
                    if conn is not None:
                        conn.close()
                        conn = None
                    if fails > 40:
                        raise RuntimeError(f"Lost contact with the VM's guest agent; the update may still be running. Log: {log}")
                    continue
                offset += len(out.encode())
                buf += out
                *lines, buf = buf.split("\n")
                for line in lines:
                    if line.startswith(RC_MARK):
                        try:
                            await self._guest_exec(conn, vmid, f"rm -f {log}", 30)
                        except Exception:
                            pass
                        return int(line[len(RC_MARK):] or 1)
                    on_line(line)
            raise RuntimeError(f"The update in the VM is still running after {max_hours} hours. Log: {log}")
        finally:
            if conn is not None:
                conn.close()

    async def reboot_guest(self, vmid, kind, on_line, wait=300):
        tool = "pct" if kind == "lxc" else "qm"
        async with self._connect() as conn:
            # Windows can spend a long time "working on updates" while shutting down
            await self._run(conn, f"{tool} reboot {int(vmid)} --timeout {max(300, wait)}", timeout=max(300, wait) + 120)
            on_line("Reboot command sent, waiting for it to come back…")
            end = time.time() + wait
            while time.time() < end:
                await asyncio.sleep(5)
                status = await conn.run(f"{tool} status {int(vmid)}", check=False, timeout=30)
                if "running" not in (status.stdout or ""):
                    continue
                if kind == "lxc" or await self._agent_ok(conn, vmid):
                    on_line("Back up.")
                    return True
        on_line(f"Still not back after {wait // 60} minutes; check it in Proxmox.")
        return False

    async def scan(self, kind, vmid):
        """How much a cleanup could free in a host or guest. Read-only."""
        async with self._connect() as conn:
            if kind == "lxc":
                out = await self._run(conn, ct_cmd(vmid, SCAN), timeout=120)
            elif kind == "vm":
                _, out, _ = await self._guest_exec(conn, vmid, SCAN, 120)
            else:
                out = await self._run(conn, SCAN, timeout=120)
        return parse_scan(out)

    async def backups_running(self):
        """True while a backup or snapshot is running on this host (rebooting then cuts it short and leaves
        the guest locked, with a half-made snapshot)."""
        async with self._connect() as conn:
            r = await conn.run(f"pgrep -x vzdump; pgrep -f '{BUSY_TASKS}'", check=False, timeout=30)
            return bool((r.stdout or "").strip())

    async def reboot_self(self):
        async with self._connect() as conn:
            if self.kind == "truenas":  # the middleware way first, then plain shutdown
                sudo = "" if self.user == "root" else "sudo -n "
                cmd = f"{self.mc('system.reboot', 'Patchdeck: rebooting after updates')} || {sudo}shutdown -r +1 'Patchdeck: rebooting after updates'"
                await self._run(conn, cmd, timeout=60)
                return
            await self._run(conn, "shutdown -r +1 'Patchdeck: rebooting after updates'", timeout=30)

    def truenas_app_cmd(self, name, upgrade, pull):
        """Shell command that updates one TrueNAS app: the app version, or just its container images."""
        if not APP_NAME.match(name):
            raise RuntimeError(f"Odd app name: {name}")
        steps = []
        if upgrade:
            steps.append(self.mc("app.upgrade", name, {"app_version": "latest"}, job=True))
        elif pull:
            steps.append(self.mc("app.pull_images", name, {"redeploy": True}, job=True))
        return " && ".join(steps) or "true"

    async def truenas_app_state(self, name):
        """The app's state right now (RUNNING, STOPPED, CRASHED …), or None if unknown."""
        async with self._connect() as conn:
            apps = parse_json(await self._mc(conn, "app.query", [["name", "=", name]]), [])
        return str(apps[0].get("state")).upper() if apps else None

    def upgrade_cmd(self, vmid=None, fam="apt"):
        if vmid is None and self.kind == "truenas":
            return self.mc("update.run", {"reboot": False}, job=True)
        if vmid is None:
            return APT_UPGRADE
        return ct_cmd(vmid, APT_UPGRADE if fam == "apt" else APK_UPGRADE)

    async def _snapshots(self, conn, vmid, kind):
        """[{name, bad}] for the guest's snapshots; bad = stuck half-made or half-removed."""
        tool, api = ("pct", "lxc") if kind == "lxc" else ("qm", "qemu")
        try:
            out = await self._run(conn, f"pvesh get /nodes/$(hostname)/{api}/{int(vmid)}/snapshot --output-format json", timeout=60)
            return [{"name": s["name"], "bad": s.get("snapstate") in SNAP_BAD}
                    for s in json.loads(out) if s.get("name") and s["name"] != "current"]
        except Exception:  # fall back to the plain listing (can't tell broken ones apart)
            out = await self._run(conn, f"{tool} listsnapshot {int(vmid)}", timeout=60)
            return [{"name": n, "bad": False} for n in sorted(set(SNAP_NAME.findall(out)))]

    async def _lock(self, conn, vmid, kind):
        tool = "pct" if kind == "lxc" else "qm"
        cfg = await self._run(conn, f"{tool} config {int(vmid)}", timeout=60, check=False)
        m = re.search(r"^lock:\s*(\S+)", cfg or "", re.M)
        return m.group(1) if m else None

    async def _repair(self, conn, vmid, kind, on_line):
        """Clear a stale snapshot/backup lock and remove snapshots left half-made. Refuses while Proxmox is
        still working on the guest, and never touches other kinds of lock."""
        tool = "pct" if kind == "lxc" else "qm"
        out = await self._run(conn, "pvesh get /nodes/$(hostname)/tasks --source active --output-format json", timeout=60)
        busy = [t.get("type", "task") for t in json.loads(out or "[]")
                if str(t.get("id")) == str(int(vmid)) or t.get("type") == "vzdump"]  # a backup job may span guests
        if busy:
            raise RuntimeError(f"Proxmox is still running {', '.join(busy)} for this guest; try again when it has finished")
        lock = await self._lock(conn, vmid, kind)
        if lock and lock not in STALE_LOCKS:
            raise RuntimeError(f"The guest is locked for '{lock}', which Patchdeck won't clear; check it in Proxmox")
        if lock:
            on_line(f"Clearing the stale '{lock}' lock…")
            await self._run(conn, f"{tool} unlock {int(vmid)}", timeout=60)
        fixed = []
        for s in await self._snapshots(conn, vmid, kind):
            if s["bad"] and (SNAP_NAME.fullmatch(s["name"]) or s["name"] == "vzdump"):
                on_line(f"Removing the half-finished snapshot {s['name']}…")
                await self._run(conn, f"{tool} delsnapshot {int(vmid)} {s['name']} --force", timeout=900)
                fixed.append(s["name"])
        return lock, fixed

    async def repair_guest(self, vmid, kind, on_line):
        async with self._connect() as conn:
            return await self._repair(conn, vmid, kind, on_line)

    async def snapshot(self, vmid, kind="lxc", on_line=None):
        tool = "pct" if kind == "lxc" else "qm"
        name = time.strftime("pre-update-%Y%m%d-%H%M%S")
        say = on_line or (lambda _line: None)
        async with self._connect() as conn:
            lock = await self._lock(conn, vmid, kind)
            if lock:  # e.g. left behind when the host rebooted mid-snapshot
                say(f"The guest is locked ('{lock}'); checking whether that is stale…")
                await self._repair(conn, vmid, kind, say)
            await self._run(conn, f"{tool} snapshot {int(vmid)} {name} --description 'Taken by patchdeck before updating'", timeout=900)
        return name

    async def prune_snapshots(self, vmid, keep, kind="lxc"):
        """Keep the newest `keep` Patchdeck snapshots (0 = none). Half-made ones are removed first and
        never count as one of the kept."""
        tool = "pct" if kind == "lxc" else "qm"
        removed = []
        async with self._connect() as conn:
            snaps = [s for s in await self._snapshots(conn, vmid, kind) if SNAP_NAME.fullmatch(s["name"])]
            for s in (s for s in snaps if s["bad"]):
                await self._run(conn, f"{tool} delsnapshot {int(vmid)} {s['name']} --force", timeout=900)
                removed.append(s["name"])
            good = sorted(s["name"] for s in snaps if not s["bad"])
            for n in (good[:-keep] if keep > 0 else good):
                await self._run(conn, f"{tool} delsnapshot {int(vmid)} {n}", timeout=900)
                removed.append(n)
        return removed
