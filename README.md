# LabCloud

Self-service KVM lab machines on one laptop. A web UI lets each user create a
small Ubuntu VM from a pinned cloud image, reach it over SSH on localhost, and
delete it again. The host watches each machine and sends Telegram alerts when a
machine is unreachable, low on disk, has a failed `sshd`, or is hit by failed
logins.

Everything runs inside one WSL2 Ubuntu 24.04 instance: one web process, one
provisioner, one poller, `libvirtd`, and QEMU guests. The web app listens on
`127.0.0.1:8000` only.

## Processes

| Unit | User | Job |
| --- | --- | --- |
| `labcloud-web` | `labcloud-web` | FastAPI UI on `127.0.0.1:8000`; no libvirt access, no SSH key |
| `labcloud-provisioner` | `labcloud` (group `libvirt`) | Turns queued jobs into domains, reconciles after reboot, deletes safely |
| `labcloud-poller` | `labcloud` | Probes running guests over SSH, evaluates alerts, sends Telegram messages |

Shared state is SQLite at `/var/lib/labcloud/labcloud.db`. The provisioner and
poller read the management key at `/etc/labcloud/ssh/management_ed25519`; the
web user cannot. Images live in `/var/lib/libvirt/images/labcloud`.

## Prerequisites

- Windows with WSL2 and an Ubuntu 24.04 distro.
- Hardware virtualization exposed to WSL (`/dev/kvm` must exist).
- systemd enabled in WSL: `[boot]` `systemd=true` in `/etc/wsl.conf` inside
  Ubuntu.
- At least 8 GB of WSL RAM. The installer refuses below that. 10 GB is
  recommended because guests come out of the same pool.

Create or edit `%UserProfile%\.wslconfig`:

```ini
[wsl2]
memory=10GB

[general]
instanceIdleTimeout=-1
```

Then create or edit `/etc/wsl.conf` inside Ubuntu:

```ini
[boot]
systemd=true
```

`instanceIdleTimeout=-1` keeps WSL from shutting down when it looks idle. After
changing either file, run this in Windows PowerShell:

```powershell
wsl --shutdown
```

Warning: `wsl --shutdown` stops every WSL distro immediately, including running
LabCloud VMs and services. Close or save work first. Reopen Ubuntu 24.04; the
new memory limit, idle timeout and systemd setting apply to the next WSL start.

## Install

Run from the repository root inside WSL. The password is read without echo and
is never part of a command line or shell history:

```bash
sudo bash -c '
  read -rs -p "LabCloud admin password: " LABCLOUD_ADMIN_PASSWORD
  echo
  export LABCLOUD_ADMIN_PASSWORD
  bash scripts/install.sh
  status=$?
  unset LABCLOUD_ADMIN_PASSWORD
  exit $status
'
```

The password is used once to seed the `admin` user and is never written to a
file. Without it the install still completes; seed the admin later with:

```bash
sudo bash -c '
  read -rs -p "LabCloud admin password: " LABCLOUD_ADMIN_PASSWORD
  echo
  LABCLOUD_CONFIG=/etc/labcloud/config.toml \
    LABCLOUD_ADMIN_PASSWORD="$LABCLOUD_ADMIN_PASSWORD" \
    /usr/sbin/runuser -u labcloud -- \
    /opt/labcloud/.venv/bin/python -m labcloud.cli seed-admin
  status=$?
  unset LABCLOUD_ADMIN_PASSWORD
  exit $status
'
```

The installer is idempotent: it keeps an existing config, management key,
database and base image, downloads and verifies the base image only when it is
missing, updates `/opt/labcloud` from the current checkout, reinstalls the
Python package, and restarts the units. An existing base image is never
replaced. It installs
`qemu-system-x86`, `qemu-utils`, `libvirt-daemon-system`, `libvirt-clients`,
`genisoimage`, `python3-venv`, `python3-libvirt` and `passt` (the user-mode
`portForward` backend used by libvirt 10).

After install the services should be active:

```bash
systemctl status labcloud-web labcloud-provisioner labcloud-poller libvirtd
journalctl -u labcloud-web -u labcloud-provisioner -u labcloud-poller -f
```

## Desktop image (one-time build)

The **Desktop** size boots to XFCE and is served through the browser console. It
needs one extra image built from the pinned base. The installer never builds it;
when the file is missing, the installer only prints the command.

Prerequisites: a finished install, about 8 GB of free disk and a fast network
(the XFCE packages are downloaded while the one-time image build runs), and your
normal user in the `libvirt` group:

```bash
id -nG | grep -qw libvirt || sudo usermod -aG libvirt "$USER"
```

Log out and back in after adding the group, then run as your normal user. Do not
use `sudo`; the images directory is group-writable for exactly this reason:

```bash
bash scripts/build-desktop-image.sh
```

The script boots a temporary domain `labcloud-desktop-build` (2 vCPU, 4 GB RAM,
20 GB disk, host port 2299), installs `xfce4`, `xfce4-terminal`, `lightdm` and
`dbus-x11`, configures lightdm to autologin as `admin`, verifies that an XFCE
session starts, shuts the guest down and converts the overlay into a standalone
qcow2 at `/var/lib/libvirt/images/labcloud/noble-desktop.qcow2`. It prints the
path and size when done. Expect 10-20 minutes and about 4 GB of disk for the
image; the 20 GB guest disk is sparse.

The script is idempotent. An existing image is printed and left alone; it never
replaces the file at the default path. Running machines keep using the old
image as their backing file, so do not delete or overwrite it while any VM
created from it still exists. To rebuild, build under a new file name and keep
the old image until those VMs are gone:

```bash
LABCLOUD_DESKTOP_IMAGE=/var/lib/libvirt/images/labcloud/noble-desktop-v2.qcow2 \
  bash scripts/build-desktop-image.sh
```

Then set `[images] desktop` in `/etc/labcloud/config.toml` to the new path and
restart the provisioner (`sudo systemctl restart labcloud-provisioner`). New
Desktop machines use the new image; keep the old file until every machine
created from it is deleted. A failed run removes the temporary domain, overlay
and seed ISO and exits non-zero.

The Desktop size appears in the web UI only after the provisioner's next
reconcile cycle, which records `desktop_image_ready=1` when the file exists
(at most a minute, or `sudo systemctl restart labcloud-provisioner`).

Autologin is console-only. SSH on the forwarded port stays key-only, and the
guest SSH user is still your LabCloud username, not `admin`.

Paths can be overridden with `LABCLOUD_IMAGES_DIR`, `LABCLOUD_BASE_IMAGE` and
`LABCLOUD_DESKTOP_IMAGE`; the last one must match `[images] desktop` in
`/etc/labcloud/config.toml` if you changed it.

## Log in and create a machine

Open <http://127.0.0.1:8000> and log in as `admin` with the password you passed
to the installer. Create demo users with:

```bash
sudo /usr/sbin/runuser -u labcloud -- env LABCLOUD_CONFIG=/etc/labcloud/config.toml \
  /opt/labcloud/.venv/bin/python -m labcloud.cli seed-users --count 3
```

That creates `test1`, `test2`, `test3` with the shared password
`labcloud-test`.

To create a machine, open **New machine**, enter a name, paste an SSH public key
(e.g. the contents of `~/.ssh/id_ed25519.pub`), and choose a size. The SSH user
is your LabCloud username. The first boot takes up to about two minutes while
cloud-init applies hardening. When the machine shows `running`, connect with the
command on its page:

```bash
ssh -i ~/.ssh/id_ed25519 -p 2201 admin@127.0.0.1
```

The page also lists the extra ports opened in the guest firewall. Those ports
are not forwarded to the host; only the SSH port is reachable. Delete a machine
from its page; the port and disk are released only after the domain and files
are gone.

### Machine controls and quota

Each machine page has **Stop**, **Start** and **Restart** buttons. Stop keeps the
disk and frees the machine's RAM for other machines; Start checks the RAM budget
first and refuses with a quota error when the machine would not fit. A stopped
machine is no longer probed and sends no alerts. Failed machines offer **Create
again**, which frees the name and reopens the form prefilled. Deleted machine
rows are renamed to `<name>-<id>` so the name can be reused.

Machines and the New machine page show `You use N of 2 machines. X of 8 GB RAM
is free.` Sizes that do not fit the free RAM are disabled in the form; the
server rechecks the quota on submit.

The machine list shows the last poll result (`Checked 40 s ago, disk 43 %`).
A banner appears on every page when the provisioner or poller heartbeat is
missing or older than five minutes.

### SSH key help and port tunnels

The New machine and SSH keys pages show how to create a key and print the
public key on Windows PowerShell (`type $env:USERPROFILE\.ssh\id_ed25519.pub`)
and on macOS or Linux (`cat ~/.ssh/id_ed25519.pub`).

For each extra guest port the machine page prints a tunnel command:

```bash
ssh -N -L 8080:localhost:8080 -p 2201 admin@<host>
```

Extra ports stay guest-only; the tunnel carries them over SSH.

### Rescue console login

Cloud-init configures `getty@tty1` with autologin for the machine's SSH user, so
the browser console lands in a shell even when SSH is broken. This means anyone
who can open the console gets a shell without a password. The console is limited
to the machine owner and admins, and SSH stays key-only.

## Telegram alerts

1. In Telegram, message `@BotFather`, run `/newbot`, and copy the token.
2. Send any message to your new bot.
3. Read your chat id:

   ```bash
   curl -s "https://api.telegram.org/bot<TOKEN>/getUpdates" | grep -o '"chat":{"id":[-0-9]*'
   ```

4. Edit `/etc/labcloud/config.toml`:

   ```toml
   [telegram]
   bot_token = "<token>"
   chat_id = "<chat id>"
   ```

5. Restart the poller:

   ```bash
   sudo systemctl restart labcloud-poller
   ```

Alerts fire on transitions (unreachable, disk above threshold, `sshd` down,
failed-login burst), repeat at most every 6 hours, and send a recovery message
when the condition clears. Without Telegram configured, alerts still appear on
the machine page and are logged, but nothing is sent.

## Configuration

Two files under `/etc/labcloud`:

- `config.toml` (`0600`, owned by `labcloud`) is the full configuration read by
  the provisioner and the poller.
- `web.toml` (`0640`, owned by `labcloud`) holds only what the web process
  needs: the database path, session secret, `[network]`, `[quota]`
  (`ram_budget_mb`, `per_user`) and `[ssh]` port bounds (`port_start`,
  `port_end`). The installer regenerates it from `config.toml` on every run, so
  the web process never sees the Telegram token or the management key.

Sections and defaults in `config.toml`:

```toml
[db]
path = "/var/lib/labcloud/labcloud.db"

[images]
dir = "/var/lib/libvirt/images/labcloud"
base = "/var/lib/libvirt/images/labcloud/noble-server-cloudimg-amd64.img"
desktop = "/var/lib/libvirt/images/labcloud/noble-desktop.qcow2"

[ssh]
management_key = "/etc/labcloud/ssh/management_ed25519"
port_start = 2201
port_end = 2299

[web]
session_secret = "<generated at install>"

[telegram]
bot_token = ""
chat_id = ""

[quota]
ram_budget_mb = 8192
per_user = 2

[timing]
create_timeout_s = 120
job_poll_interval_s = 2
poll_interval_s = 60
alert_repeat_s = 21600
```

Restart the affected units after editing `config.toml`. Because the web process
reads `web.toml`, changes to `[db] path`, `[web] session_secret`, `[network]`,
`[quota]` settings, or `[ssh]` `port_start`/`port_end` need a rerun of
`scripts/install.sh` to rewrite `web.toml`, followed by
`sudo systemctl restart labcloud-web` (restart the provisioner and poller too
so they read the updated `config.toml`). Changing `session_secret` logs every
user out.

## Tests

Unit tests use the repository virtualenv:

```bash
.venv/bin/pytest -q
```

They cover the repository SQL and leases, provisioning compensation, delete
ordering, domain XML, cloud-init, alert state, the web auth and machine flows,
and the CLI. No test talks to libvirt or boots a guest.

## End-to-end test

With the installer finished, the admin seeded, and the services running, run
as root with the admin password in `LABCLOUD_ADMIN_PASSWORD`:

```bash
sudo bash -c '
  read -rs -p "LabCloud admin password: " LABCLOUD_ADMIN_PASSWORD
  echo
  export LABCLOUD_ADMIN_PASSWORD
  bash scripts/e2e.sh
  status=$?
  unset LABCLOUD_ADMIN_PASSWORD
  exit $status
'
```

The script logs in, creates a machine, waits for it to become `running` within
120 seconds, verifies SSH and guest hardening, then triggers and waits for the
disk, dead-service and failed-login alerts plus the disk and reachable recovery
messages. A stopped sshd is observed as a `reachable` alert because the poller
reaches the guest over SSH; phase 1 has no separate service checker. The script
asserts a `telegram sent` log line for each transition when Telegram is
configured, deletes the machine, and checks that the port is released. It prints
`E2E PASS` only when every check holds; any other outcome prints the failing
check and exits non-zero. The disk and dead-service alert checks run in this
script; the Windows-host SSH check stays manual.

The spec's Windows-host SSH check is manual. Create a machine from the web UI,
then run this from a Windows terminal:

```powershell
ssh -i C:\path\to\key -p <port> admin@localhost
```

Do not run that check from inside WSL; WSL cannot test Windows localhost
forwarding.

## Phase 2: Tailscale host and invited users

Phase 2 keeps the same single host but makes it reachable by two invited users
over a Tailscale tailnet. Nothing is exposed to the public internet.

### Gate checks (run these first)

Two host facts decide the design. Run both before inviting anyone.

1. A tailnet peer can reach a WSL listener. In WSL, start a throwaway listener
   and connect from another device on the tailnet:

```bash
python3 -m http.server 2299 --bind 0.0.0.0
```

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://<tailnet-name>:2299/
```

   Expected `200`. Confirm WSL is in NAT mode while you are here: `wslinfo
   --networking-mode` should print `nat`. Mirrored mode would expose VM ports to
   your LAN.

2. Tailscale Serve proxies the console WebSocket. After the steps below, open a
   machine console over the HTTPS name and confirm the screen appears.

If either check fails, stop and revisit the design; the console and SSH paths
depend on them.

Confirm the negative case too. From a machine that is not on the tailnet, both
of these must fail to connect:

```bash
curl -m 5 https://<tailnet-name>/ ; echo "exit=$?"
curl -m 5 -o /dev/null -w '%{http_code}\n' http://<public-or-lan-ip>:2201/
```

The first must time out or refuse, and the second must not open a TCP connection.
An SSH port answering from outside the tailnet means the WSL networking mode or
the host firewall changed.

### Tailscale inside WSL

Install Tailscale inside WSL, not on Windows. Windows Tailscale cannot reach WSL
listeners.

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo systemctl enable --now tailscaled
sudo tailscale up --operator="$USER"
```

In the Tailscale admin console, enable MagicDNS and HTTPS certificates for the
tailnet. Then publish the web UI:

```bash
tailscale serve --bg 8000
tailscale serve status
```

The app still binds `127.0.0.1:8000`; Serve terminates TLS. Do not run
`tailscale funnel`; that would make it public.

Set the public name and secure cookies in `/etc/labcloud/config.toml` and
`/etc/labcloud/web.toml` (the installer copies `[network]` from the first to the
second):

```toml
[network]
ssh_host = "labcloud-laptop.tailnet.ts.net"
cookie_secure = true
```

Replace the name with your node's MagicDNS name. Then restart the web:

```bash
sudo systemctl restart labcloud-web
```

### Tailnet ACL

Restrict the tailnet to the admin and the two invitees. Find the node's tailnet
address with `tailscale ip -4`, then declare it as a host alias; grants do not
accept MagicDNS names directly. Example policy (`tailnet -> Access controls`):

```json
{
  "hosts": {
    "labcloud-laptop": "100.101.102.103"
  },
  "grants": [
    {
      "src": ["autogroup:admin", "user@example.com", "friend@example.com"],
      "dst": ["labcloud-laptop"],
      "ip": ["tcp:443", "tcp:2201-2299"]
    }
  ]
}
```

Users need only TCP 443 for the web UI and one SSH port each.

### Windows stays awake

The laptop is the server. On AC power, disable sleep and lid-close suspend:

```powershell
powercfg /change standby-timeout-ac 0
powercfg /change hibernate-timeout-ac 0
powercfg /setacvalueindex SCHEME_CURRENT 4f971e89-eebd-4455-a8de-9e59040e7347 5ca83367-6e45-459f-a27b-476b1d01c936 0
powercfg /setactive SCHEME_CURRENT
```

Add a Task Scheduler task at logon that starts WSL and the services:

```powershell
schtasks /create /tn LabCloud /tr "wsl.exe -d Ubuntu-24.04 -u root systemctl start labcloud-web labcloud-provisioner labcloud-poller" /sc onlogon /rl highest
```

A Windows update or shutdown still stops the service. That limit is documented,
not solved.

### Invite users

1. Add the person to the tailnet; the free plan allows three users total, so the
   admin plus two invitees.
2. Before inviting, confirm the production database holds no known test accounts.
   The demo accounts `test1`-`test3` share a documented password, so they must
   never exist on a host that has invitees. The installer does not install a
   `sqlite3` CLI, so read the list through the product venv:

```bash
sudo /usr/sbin/runuser -u labcloud -- env LABCLOUD_CONFIG=/etc/labcloud/config.toml \
  /opt/labcloud/.venv/bin/python -c \
  'from labcloud.config import load_settings; from labcloud.db import connect; print([r["username"] for r in connect(load_settings().db_path).execute("SELECT username FROM users")])'
```

   Require that the output lists only `admin` and the people you invited. There
   is no delete-user action in the UI. For any `test*` account that exists,
   open **Users** and use **Reset password** to replace its shared password and
   sign out existing sessions, or remove the account before inviting anyone.
3. As admin, open **Users**, type a username, and press **Create user**. The app
   shows a 20-character one-time password once. Pass it to the person through a
   private channel.
4. The person logs in, is forced to choose a new password, then adds an SSH key
   under **SSH keys**.
5. Reset a forgotten password from the same page; that issues a new one-time
   password and signs out existing sessions.

### Backups

`labcloud-backup.timer` runs daily and writes
`/var/lib/labcloud/backups/labcloud-backup-<timestamp>.tar.gz` with a consistent
copy of the database (SQLite backup API, not a file copy) and `config.toml`. It
keeps seven days.

```bash
systemctl list-timers labcloud-backup.timer
sudo systemctl start labcloud-backup.service
```

Copy each fresh archive off-host to private encrypted storage that only you
control, for example from another trusted machine:

```bash
scp <user>@<host>:/var/lib/labcloud/backups/<archive>.tar.gz ~/labcloud-backups/
```

The archive is mode `0600` and contains the full database and `config.toml`,
including `session_secret` and any Telegram bot token. Keep every off-host copy
private; do not place it in a shared folder, sync it to public cloud storage, or
commit it to a repository.

Restore by stopping the services, extracting the archive into a staging
directory, then installing the two files to their real paths:

```bash
sudo systemctl stop labcloud-web labcloud-provisioner labcloud-poller
sudo install -d -m 0700 /var/lib/labcloud/restore
sudo tar -C /var/lib/labcloud/restore -xzf /var/lib/labcloud/backups/<archive>.tar.gz
sudo rm -f /var/lib/labcloud/labcloud.db /var/lib/labcloud/labcloud.db-wal /var/lib/labcloud/labcloud.db-shm
sudo install -o labcloud -g labcloud -m 0660 /var/lib/labcloud/restore/labcloud.db /var/lib/labcloud/labcloud.db
sudo install -o labcloud -g labcloud -m 0600 /var/lib/labcloud/restore/config.toml /etc/labcloud/config.toml
sudo rm -rf /var/lib/labcloud/restore
sudo systemctl start labcloud-provisioner labcloud-poller labcloud-web
```

The old `-wal` and `-shm` files must go with the old database, or SQLite
replays them onto the restored file.

VM disks are not backed up. Losing the laptop loses the machines; only accounts,
keys and settings survive.

## Known limits

- One host, one WSL instance. No clustering, no multi-user host isolation.
- The guest image is fixed to Ubuntu 24.04; there is no image catalog.
- No snapshots, VM-disk backups, VM restore, or migration. The database and
  config are backed up daily and can be restored; VM disks are not.
- The web UI is bound to `127.0.0.1` with no TLS of its own; remote access is
  tailnet-only through Tailscale Serve, which terminates TLS.
- Linux guests only, no GPU passthrough, no Windows guests.
- Two machines per user by default; the global RAM budget also caps creates.
- Machines are destroyed when deleted; deleting is immediate and permanent.
- SSH host ports are 2201-2299 and only SSH is forwarded to localhost; extra
  ports opened in developer mode stay guest-only.
- A stopped sshd surfaces as a `reachable` alert; phase 1 has no separate sshd
  service check.
- The web process is unprivileged, but it shares the `labcloud` group so the WAL
  database stays writable. It can therefore read the database, audit log and all
  users' public keys, plus the installed source tree; it cannot read
  `config.toml` or the management key, and it has no access to the guest image
  directory.
