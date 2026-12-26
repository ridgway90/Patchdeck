# Patchdeck

![Patchdeck](screenshot.png)

A small, self-hosted update dashboard for Proxmox VE hosts and their LXC containers.

- Lists every LXC on each host, grouped by host, with pending update counts and package lists
- **Update** buttons per container, per host, and **Update all containers**
- Optional Proxmox **snapshot before update**, with old pre-update snapshots pruned automatically
- **Live log** of each update in the page
- **Console** buttons that open the Proxmox console (or Nexterm, or any URL you configure)
- Scheduled checks with **Discord** alerts for *new* updates only (remembered by exact version), a **daily overview** at a time you choose, plus a message when updates finish
- **Containers and VMs**: LXCs through `pct exec`, VMs through the QEMU guest agent
  (install `qemu-guest-agent` in the VM and enable *QEMU Guest Agent* in its Options)
- **Update dialog**: update now or schedule for a maintenance window, snapshot first,
  and reboot afterwards if the update needs it
- **Maintenance windows and schedules**: several named windows; give any container, VM or
  host a window, optionally updating automatically in it; one Discord summary per window
- **Docker Compose stacks** inside containers, VMs and Debian/Ubuntu servers: Patchdeck asks each
  image's registry (Docker Hub, GHCR, lscr.io, Quay…) whether a newer version exists, without
  pulling anything, and updates a stack with `docker compose pull && up -d`, now or in a window
- **community-scripts apps**: containers made with the community-scripts have an `update` command that
  updates the app itself (Seerr, Jellyfin, …); Patchdeck shows when one has a new version and runs it
- **Proxmox Backup Server**, plain Debian/Ubuntu servers and **TrueNAS SCALE** can be added as hosts too
- Debian, Ubuntu, Devuan and Alpine guests, and **Windows VMs** (Windows Update through the guest agent)

It connects only to your Proxmox hosts over SSH and runs commands inside containers with
`pct exec`, so containers need no SSH server, key or agent. New containers are picked up automatically.

## Install (Debian LXC)

Run as root in a fresh Debian container (unprivileged is fine; no special features needed):

```bash
apt update && apt install -y git python3-venv
```

```bash
git clone https://github.com/ridgway90/Patchdeck /opt/patchdeck && cd /opt/patchdeck && python3 -m venv venv && venv/bin/pip install -r requirements.txt
```

Create a minimal config with a login password:

```bash
mkdir -p data && chmod 700 data && printf 'auth:\n  username: admin\n  password: CHANGE-ME\n' > data/config.yaml
```

```bash
cp patchdeck.service /etc/systemd/system/ && systemctl daemon-reload && systemctl enable --now patchdeck
```

Set the container's timezone so scheduled checks run at your local time (e.g. `timedatectl set-timezone Europe/London`).

Or with Docker: create `data/config.yaml` the same way, then `docker compose up -d --build`.

## Setup (in the web UI)

Open `http://<ip>:8080`, sign in, and go to **Settings**:

1. **Generate SSH key**: Patchdeck creates its own key in `data/`.
2. **Add a host**: name, IP, SSH port and type (Proxmox VE, Proxmox Backup Server, or another
   Debian/Ubuntu server) for each machine.
3. **Trust the fingerprint**: Patchdeck shows the host's SSH fingerprint and the command to check
   it on the host (`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` in the Proxmox shell).
   Confirm they match and click **It matches, trust it**.
4. **Install key**: enter the host's root password once (it's used to add the key and is not stored),
   or copy the command shown and paste it into the host's shell yourself.
5. **Test connection**, then go back to the Updates page and click **Check now**.

Also in Settings: maintenance windows and per-guest maintenance schedules, check schedule (days and times), Discord webhook and test message, snapshot
defaults, the dashboard address used in Discord links, and container IDs to hide.

Settings are saved to `data/config.yaml` (the first save keeps a copy as `config.yaml.bak`).
You can still edit the file by hand; see `config.example.yaml` for every option, then
`systemctl restart patchdeck`.

## Updating Patchdeck

```bash
cd /opt/patchdeck && git pull && venv/bin/pip install -r requirements.txt && systemctl restart patchdeck
```

## Windows VMs

Windows VMs (Windows Server 2016+ / Windows 10+) are checked and updated with Windows' own
Windows Update service, driven through the QEMU guest agent; nothing else is installed in the VM.

- **Needs** the QEMU guest agent from the VirtIO guest tools (`virtio-win-guest-tools.exe` on the
  virtio-win ISO) and *QEMU Guest Agent* enabled in the VM's Options in Proxmox.
- **Check** lists pending updates (KB, title, size) and whether Windows wants a reboot. Optional
  and preview updates and feature upgrades are left out, like Windows' own automatic updates.
  Driver updates are left out unless *Include driver updates for Windows VMs* is ticked in
  Settings → General.
- **Update** starts a one-off scheduled task inside the VM, running as SYSTEM, which searches,
  downloads and installs the updates and writes a log that Patchdeck shows every few seconds.
  The task and its files are removed afterwards.
- **Reboot afterwards** uses `qm reboot` and waits up to 20 minutes for Windows to finish
  "working on updates" and the guest agent to come back.
- Windows keeps its own automatic update schedule; Patchdeck checks and updates alongside it.
  Snapshots, maintenance windows and auto-update work as for Linux guests.

## community-scripts apps

Containers created with the [community-scripts](https://community-scripts.org) get an `update`
command that updates the application itself, which is separate from the operating system's packages.
A 🧩 row under such a container shows its state:

- Patchdeck reads the version the script recorded in the container (`/root/.<app>`), finds the app's
  GitHub repository from the app's public script in the community-scripts repository (read as text,
  never run), and compares it with the latest GitHub release, which is what the script itself does.
- **App update** (or **Run update…** when Patchdeck can't tell) runs the container's own
  `update` command, streams its output, and re-checks afterwards. Snapshots, maintenance windows and
  auto-update work as for the rest; it gives up after 60 minutes in case the script waits for input.
- **Update by hand** is for apps that have their own updater and no version to compare in advance (the
  script doesn't use GitHub releases, or pins a version; AdGuard Home on Alpine runs `AdGuardHome
  --update`). Patchdeck can't tell whether there is anything to install, so the row offers **Run update…**
  as a quiet button, and **Auto** and **Update all** leave it out, since they only act on a known update.
  If you'd rather not see these rows, untick *Also list apps that have to be updated by hand* in
  Settings → App updates.
- **Can't check right now** means a lookup failed (GitHub unreachable or rate-limited, the app's script
  couldn't be read, or no installed version is recorded); it clears on a later check.
- Patchdeck needs outbound HTTPS to `raw.githubusercontent.com` and `api.github.com`. GitHub allows
  60 anonymous lookups an hour per IP; results are cached, but a token (no permissions needed) in
  Settings → App updates raises that to 5,000. It can also be set with `PATCHDECK_GITHUB_TOKEN`.
- Containers whose `update` only upgrades OS packages with `apt` or `apk` (the plain Debian, Ubuntu and
  Alpine scripts, Cloudflared, the Docker script on Alpine, …) get no 🧩 row: their packages already
  appear in the normal package check. A script that does anything else, such as running the app's own
  updater or Docker's installer, keeps its row.
- Turn the whole thing off under Settings → App updates.

This follows the community-scripts' own conventions, which change from time to time; if an app that
should be detected shows "Can't check", please open an issue with the output of
`pct exec <id> -- sh -c 'head -n 20 /usr/bin/update; ls -la /root'`.

## Docker stacks

Any container, VM or Debian/Ubuntu server with Docker and the Compose plugin has its stacks listed
under it (anything that shows up in `docker compose ls`). Each check compares the digest of every
local image with the digest of the same tag in its registry:

- **New version**: the tag now points at a different image. **Update…** runs `docker compose pull`
  and `docker compose up -d` in the stack's folder, then `docker image prune -f` (can be turned off
  in Settings → General). Snapshots, maintenance windows and auto-update work as for OS updates.
- Each stack shows the folder its compose file is in (the stack's name is the folder's name unless the
  compose file sets one, so a file in `/root` is a stack called `root`). If a container in a stack is
  restarting, dead, exited with an error, or reports itself unhealthy, the row says so (for example
  `⚠ radarr is restarting`). A container that exited with code 0, such as a one-shot setup job, is fine.
- **After updating a stack**, Patchdeck watches it for about 20 seconds (restart counts and container
  states) and, if a container is crash-looping or has stopped with an error, finishes the update as a
  **warning** instead of a success, with the reason, and flags it in the Discord message. This can be
  turned off in Settings → Docker.
- **Local build**: images built from a Dockerfile can't be compared and are skipped.
- **Can't check**: private images, pinned digests, or a registry rate limit. Lookups use `HEAD`
  requests, which Docker Hub allows about 100 an hour per IP for anonymous clients; a homelab
  checked a few times a day stays well below that.

**Registry logins** (Settings → Docker): add a Docker Hub username and a read-only personal access
token to raise Docker Hub's limit, or a login for ghcr.io or a private registry so its private
images can be checked. **Test login** confirms it works and, for Docker Hub, shows how many lookups
are left. Tokens are stored in `config.yaml` and never sent back to the browser. Docker Hub can also
be set with the `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` environment variables.

Patchdeck needs outbound HTTPS to the registries for this. Turn it off under Settings → General.

## TrueNAS SCALE

Add it in Settings as a host of type **TrueNAS SCALE**. Patchdeck talks to it over SSH with
`midclt` (TrueNAS's own middleware client), so there is no API key to create.

- **Apps**: each app shows up as its own row, with a pill when a new app version or newer container
  images are available. Update one now or in a maintenance window; Patchdeck runs `app.upgrade`
  (or `app.pull_images` when only the images changed) and warns if the app isn't running afterwards.
  Apps are updated by **Update all** without touching the system itself.
- **System update**: shown as a pending update on the host; updating installs it, and "reboot if
  required" reboots through TrueNAS (with the usual pending-reboot retries).
- **SSH user**: TrueNAS disables root SSH by default. Patchdeck assumes `truenas_admin` for TrueNAS
  hosts (change it in the host's *SSH user* box). That user needs *SSH password login enabled* (only
  while you click **Install key**), in *Credentials → Local Users*. Patchdeck runs `midclt` as that
  user, which works for a full administrator such as `truenas_admin`. If TrueNAS refuses, it retries
  through `sudo -n`, which then needs *Allow all sudo commands with no password* on that user.
- TrueNAS CORE (FreeBSD) isn't supported. Cleanup doesn't apply to a TrueNAS box.

## Discord alerts

- **New updates only.** Patchdeck remembers every update it has told you about by its exact version
  (`openssl 3.0.1 → 3.0.2`, a Windows KB, a Docker image digest, an app version). It alerts once; a
  newer version of the same package is a new alert. An update is only forgotten when a check that
  worked shows it gone, so a guest that fails to check, or is stopped, for a moment doesn't make the
  same update look new when it returns.
- **Daily overview** (default 08:00, change or turn off in Settings): everything waiting, what is new
  in the last 24 hours, reboots needed, updates queued for a window, and anything that couldn't be checked.
- Alerts are not repeated by extra scheduled checks (hourly or otherwise), and the first check after
  upgrading treats what is already pending as known.

## Pending reboots

When you tick "reboot if required" on an update, Patchdeck writes a pending-reboot flag for that host or guest
**before** anything happens, and keeps it in `data/state.json`, so it survives Patchdeck itself being restarted
(for example when it runs on the host that reboots first).

- The flag is only cleared when a fresh check shows the target no longer needs a reboot (or the update failed, so
  there is nothing to reboot for).
- If it is still set, Patchdeck tries again the next time the target's maintenance window opens, up to **3 times**.
  It also re-checks on start-up, so a missed reboot is picked up after a restart.
- After 3 tries it gives up, sends a Discord message and shows "gave up after 3 tries" on the row. Run another
  update with "reboot if required" to start over.
- Retries only happen in a maintenance window. With no window configured nothing is retried automatically.
- A target is not retried within 15 minutes of an attempt, so a reboot that is still in progress isn't repeated.

## Backups and snapshots

- Before any reboot (after an update, or a pending-reboot retry) Patchdeck checks the host for a running `vzdump`
  backup and waits for it to finish, up to 2 hours (`PATCHDECK_BACKUP_WAIT`, in seconds). If one is still running the
  reboot is postponed, not counted as a try, and stays flagged for the next maintenance window.
- A reboot also waits for running snapshots, not just backups. If a guest still ends up locked (for example the
  host rebooted mid-snapshot), the row shows a 🔒 pill: click it to clear the stale lock and remove the half-finished
  snapshot. Patchdeck checks that Proxmox isn't still working on the guest first, only clears snapshot/backup locks,
  and only removes its own `pre-update-…` snapshots and a leftover `vzdump` one. The same repair runs automatically
  before Patchdeck takes a new snapshot of a locked guest.
- Pre-update snapshots are trimmed as soon as a new one is taken, so only the newest few remain (default **2**,
  change it under Settings → Snapshots), even when the update fails, and again after a successful update. Set it
  to **0** to remove them all once an update has succeeded. Your PBS or vzdump backups are untouched.

## Cleanup after updates

After each successful update Patchdeck clears the things that quietly fill a small boot disk, and the job log says
how much was freed ("Cleanup freed 640 MB"). Everything can be switched off under Settings → Cleanup after updates:

- package cache (`apt-get clean`, `apk cache clean`) and journald logs (trimmed to 100 MB by default),
- Docker build cache (`docker builder prune`) after a stack update or an update of a container that runs Docker,
- optionally, Docker images not used by any container for more than 7 days (off by default).

The **Cleanup** page does the same on demand: "Scan disk usage" measures what could be freed on each host and guest
(root disk bar, package cache, logs, Docker build cache, unused images), and "Clean" or "Clean selected" runs it with
the options at the top of the page. Cleanup jobs show in Recent activity with the space they freed.

Docker volumes are never touched. A failed cleanup never fails the update. Containers whose root disk is 80% full
or more get a 💾 pill in the list (90%+ turns red). The disk figure comes from Proxmox, so it is shown for LXCs.

## Security notes

- The SSH key gives root on your Proxmox hosts. Keep `data/` private and only expose Patchdeck
  on your LAN or Tailscale, not the internet.
- The root password typed into **Install key** is sent to Patchdeck and then to the host over SSH;
  it is never written to disk.
- Signing in uses a login page and a cookie that keeps the browser signed in for 30 days (`auth.session_days`),
  renewed whenever you use Patchdeck. The cookie is signed with a random secret in `data/session.key` mixed with
  your password, so changing the password signs everyone out. Five wrong passwords in a row lock that address out
  for five minutes. Use HTTPS (e.g. `tailscale serve`) if you reach it from outside your LAN; the cookie is then
  marked secure. Scripts can still send HTTP Basic credentials with their requests.

## How updates run

- Containers: `apt-get dist-upgrade` (keeping existing config files) or `apk upgrade`.
- Hosts: `apt-get dist-upgrade`, as Proxmox recommends. Patchdeck doesn't reboot anything; it shows
  **Reboot needed** when a new kernel is installed or a package asks for a reboot.
- Updates run detached on the host, so a dropped connection won't kill `apt` halfway; Patchdeck
  reconnects and carries on showing the output.
- `apt` waits up to 5 minutes for another package manager (e.g. unattended-upgrades) to finish
  instead of failing straight away.
- Updates on the same host run one at a time; different hosts run in parallel.
- If a snapshot fails (e.g. the container's storage doesn't support snapshots), the update is
  aborted unless `snapshots.on_failure: continue` is set. Untick **Snapshot first** to skip it.
