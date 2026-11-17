# LabCloud — Design

Date: 2026-11-17
Status: draft, awaiting approval
Approach: A — one codebase, three processes (web, provisioner, poller), Python.

## Intent

A student or small lab shares one powerful server. Making a safe machine for one
person takes hours of manual work. LabCloud makes it one web page and about a
minute, then keeps the machine safe and watched without anyone remembering to.

Three loops:

- **Create** — pick a size, click Create, get a Linux VM with SSH in ~1 minute.
- **Secure** — firewall, key-only SSH, automatic security updates, applied at
  creation, never a manual checklist.
- **Watch** — background bot checks every VM and sends Telegram alerts for a
  filling disk, a dead service, and repeated failed logins.

Phase 1 runs on the developer's laptop. Phase 2 moves to a cloud host and real
people. Phase 1 must prove the whole path end to end, and must already contain
the multi-user machinery, exercised by seeded fake users.

## Success bar for phase 1

One real person (the developer) completes the full path:

1. Log in to the web app as a seeded admin.
2. Pick a size, optionally open developer mode, paste a public key, click Create.
3. Within ~60 seconds the machine page shows a working VM and an SSH command.
4. SSH into that VM from the Windows host with the matching private key.
5. Trigger a disk alert, a dead-service alert, and a failed-login alert; each
   arrives in Telegram once, with a recovery message later.
6. Delete the VM; the RAM and host port return to the pool.
7. Same code path works for seeded fake users; quota and per-user isolation are
   covered by tests. No dev bypass.

## Goals

- One-command install on Ubuntu 24.04 inside WSL2, after the one-time WSL
  memory raise.
- Real KVM VMs from a pinned Ubuntu cloud image, no cloud account.
- Web process holds no hypervisor credential.
- Every machine hardened at boot: ufw deny incoming except SSH, key-only SSH,
  unattended security upgrades on.
- Alerting without Prometheus: one poller, SSH-based checks, deduplicated
  Telegram messages.
- Multi-user model in place: accounts, roles, per-user machine ownership,
  quotas, seeded fake users for tests.

## Non-goals (phase 1)

- Cloud provisioning, multiple hosts, live migration.
- Real user signup, email, OAuth, password reset.
- TLS, public DNS, domain names. The app binds `127.0.0.1`.
- Snapshots, backups, restore, images catalog, GPU passthrough, Windows guests.
- Prometheus, Grafana, dashboards, metrics history.
- Billing, quotas beyond a simple per-user count and a global RAM budget.
- Web terminal, SSH proxy, port-knocking, VPN.
- Container workloads, Kubernetes, Terraform, Ansible.

## Anti-goals

- The web process running as root or in the `libvirt` group.
- Storing a private key, or asking a user for one.
- Accepting raw libvirt XML or arbitrary cloud-init from a browser.
- Silent failure: every failed job leaves a visible machine state and a reason.
- Hardening that depends on a human remembering a step.

## Constraints from the laptop

- ROG Zephyrus G14, Ryzen 7 5800HS (8C/16T), 16 GB RAM total.
- Windows + WSL2 Ubuntu 24.04, kernel 6.18, systemd running.
- `/dev/kvm` exists, `svm` present: nested KVM works.
- WSL is capped at 4 GB by `C:\Users\ASUS\.wslconfig`. Setup raises it to 10 GB
  and runs `wsl --shutdown`.
- 895 GB free disk.
- Guest RAM budget: 8 GB total, so at most two Medium VMs or one Large.
- WSL2 uses NAT. Windows reaches a WSL listener through localhost forwarding.
  A VM's SSH is published on `127.0.0.1:<port>` from inside WSL.

## Approaches considered

**A. One codebase, three processes — chosen.** FastAPI + server-rendered pages,
SQLite as store and queue, privileged provisioner, SSH poller. Smallest thing
that keeps the real trust boundary. Fits the laptop.

**B. Split services** (SPA, Postgres, Redis/Celery, Prometheus/Grafana). Closer
to a production shape, but 1.5–2 GB RAM and six daemons on a 16 GB laptop.
Rejected for phase 1; the internal seams (job table, driver interface, alert
state) leave room to split later.

**C. Incus/LXD containers.** Fast and light, but shared kernel, weaker isolation,
and the product says VM. Rejected; fallback only if RAM becomes the wall.

## Architecture

```
browser
  |  HTTP, localhost only
web (uvicorn, unprivileged user "labcloud-web")
  |  INSERT job / UPDATE machine   (SQLite, WAL)
SQLite: users, machines, jobs, alerts, audit
  |  claim job (UPDATE ... RETURNING)
provisioner (user "labcloud", group libvirt, no sudo)
  |  libvirt socket
libvirtd / QEMU/KVM
  |  qcow2 overlay + NoCloud seed ISO
VM

poller (user "labcloud") --SSH--> each VM (management key)
  |  Telegram Bot API
```

Trust rules:

- Web process: no libvirt socket, no sudo, no SSH key, no Telegram token.
- Provisioner: only component allowed to talk to libvirt and to write the image
  directory. Runs unprivileged in the `libvirt` group.
- Poller: read-only checks over SSH, own management key, Telegram token in a
  0600 config file.
- Database is the only channel between web and provisioner. A job is a row, so
  a provisioner crash does not lose work.

## Decided by the user

- Laptop first, cloud later. The provisioner gets a driver interface so the
  cloud switch does not touch the web app.
- Only a public key reaches the server; the private key stays on the user's
  machine. Show the fingerprint before Create.
- Web app holds no hypervisor credential. Four stages: browser, web, queue,
  provisioner → libvirt.
- Two watch layers: host-side data from libvirt, inside-VM data from a small
  read-only agent. Phase 1 implements inside-VM checks with a central SSH
  poller instead of node_exporter, to keep one process and no extra stack.
- Multi-user code exists in phase 1, tested with seeded fake users.

## Calls made by the designer

These are proposals, cheap to change:

1. **Stack:** Python 3.12, FastAPI, Jinja2 + HTMX, SQLite (WAL), `libvirt-python`,
   `qemu-img`, `genisoimage`, `asyncssh`, `httpx`, `argon2-cffi`. No Node, no
   Redis, no Postgres.
2. **Base image:** Ubuntu 24.04 cloud image (qcow2), downloaded once during
   install, checksum pinned, stored as a read-only backing file. Each VM gets a
   qcow2 overlay. No image catalog in phase 1.
3. **Queue:** a `jobs` table. One provisioner worker claims one job at a time
   with a transaction, state machine `queued → running → done | failed`, error
   text stored. No broker.
4. **SSH reachability:** each VM uses a libvirt user-mode interface with
   `<portForward>` mapping host port `2201+` on `0.0.0.0` inside WSL to guest
   port 22. Binding `0.0.0.0` keeps Windows localhost forwarding reliable; the
   WSL NAT address is not reachable from the LAN. Windows connects to
   `localhost:<port>`. If the installed libvirt rejects `portForward`, fall back
   to the default NAT network plus one forwarder per VM, recorded in the machine
   row.
5. **Accounts:** local accounts only. Argon2id password hashes, signed HttpOnly
   session cookie, CSRF token on writes. Roles `admin` and `user`. First admin
   created by an install/seed command. Fake users created by a seed command with
   known test passwords.
6. **Sizes:** Small 1 vCPU / 1 GB / 10 GB disk, Medium 2 / 2 / 20, Large 4 / 4 /
   40. Developer mode exposes vCPU (1–4), RAM (512 MB–6 GB), disk (8–40 GB) and
   up to 8 extra TCP ports to allow. No image choice, no raw XML.
7. **Quota:** 2 machines per user, 8 GB guest RAM globally, checked inside the
   same transaction that creates the job. Admin can exceed the per-user count.
8. **Delete:** a machine can be deleted by its owner or an admin. Delete stops
   the domain, removes the overlay and seed ISO, frees the port, and is the only
   lifecycle verb in phase 1 (no stop/start/reboot in the UI).
9. **SSH access:** cloud-init creates the owner's account with the pasted key,
   sudo, and no password. A separate LabCloud management key is installed for
   the poller and admin recovery, and is never shown in the browser.
10. **Hardening applied by cloud-init:** ufw default deny incoming, allow the
    chosen ports (always 22), `PasswordAuthentication no`,
    `PermitRootLogin prohibit-password`, `unattended-upgrades` enabled for
    security pockets. No fail2ban in phase 1.
11. **Watch cadence:** every 60 s per running machine. Checks: SSH reachable,
    root filesystem used > 85% warn and > 92% critical, `sshd` active, and
    ≥ 5 failed SSH logins in 10 minutes. Alerts deduplicated per machine and
    check type, repeated at most every 6 h while firing, plus one recovery
    message when the condition clears. Stopped or deleted machines are skipped.
12. **Telegram:** bot token and chat id in `/etc/labcloud/config.toml` (0600),
    read by the poller only. Missing config logs a warning and disables sending;
    checks still run.
13. **Failure compensation:** a failed create destroys the domain, overlay, seed
    ISO, forward and port reservation, marks the job failed, and shows the reason
    on the machine page.
14. **UI:** server-rendered. Pages: login, machine list, machine detail (status,
    SSH command, key fingerprint, alerts, delete), create form with developer
    mode, admin users list. HTMX polling refreshes job status.
15. **Logging:** structured JSON to journald for provisioner and poller, one
    line per job transition and per alert. Web logs request id + user id.
16. **Tests:** pytest with a fake provisioner driver and temporary SQLite. Unit
    tests for key parsing, quota transaction, job state machine, stale-job
    reclaim, delete-in-flight ordering, alert dedupe and escalation, port
    allocation, and cloud-init rendering. One manual end-to-end script creates a
    real VM, waits for SSH, checks hardening inside the guest, generates failed
    logins, waits for the Telegram alert, and deletes the machine.

## Data model

- `users`: id, username (unique, DNS-safe), password_hash, role, created_at.
- `machines`: id, owner_id, name (unique per owner), state
  (`creating|running|stopped|failed|deleting|deleted`), vcpu, ram_mb, disk_gb,
  ssh_port, ssh_user, pubkey_fingerprint, extra_ports (JSON), domain_uuid,
  volume_path, seed_path, autostart, created_at, deleted_at, last_error.
  `deleted` is a soft-delete tombstone: hidden from lists, excluded from quota,
  kept so audit and alert history survive.
- `jobs`: id, machine_id, kind (`create|delete`), state, attempts, locked_at,
  created_at, started_at, finished_at, error.
- `alerts`: id, machine_id, check (`disk|sshd|auth|reachable`), severity,
  state (`firing|resolved`), first_seen, last_sent, resolved_at, detail.
- `audit`: id, user_id, action, machine_id, at, detail.

Indexes: `machines(owner_id)`, unique `machines(ssh_port)`,
`jobs(state, created_at)`, `alerts(machine_id, check)`.

## Create flow

1. Browser submits name, size (or developer values), public key, extra ports.
2. Web validates name, key (OpenSSH format), quota, port count; hashes nothing;
   inserts a `machines` row in `creating` and a `create` job; redirects.
3. Provisioner claims the job, allocates the lowest free port, renders
   cloud-init, makes the seed ISO and overlay, defines and starts the domain.
4. Provisioner waits for the guest SSH port, then a marker file written by
   cloud-init (`/var/lib/labcloud/ready`), up to 120 s.
5. Provisioner marks machine `running`, job `done`. The detail page shows
   `ssh -i <key> <user>@localhost -p <port>`.
6. Any error: compensate, mark failed, store the reason.

## Lifecycle, recovery and reconciliation

- **Reboot:** every domain is defined with autostart on. When WSL and libvirtd
  come back, running machines come back. On start, the provisioner walks
  machines in `running`, starts any domain that is not running, and marks a
  machine `stopped` only if the start fails, with the reason in `last_error`.
  The poller skips `stopped` machines, so a dead domain raises no false
  `reachable` alert.
- **Stale jobs:** a `running` job whose `locked_at` is older than 5 minutes is
  reclaimed. A stale `create` is compensated as failed (a retry could build a
  second domain), never retried. A stale `delete` is retried, because cleanup is
  idempotent. `attempts` caps delete at 3.
- **Delete of an in-flight create:** an owner may delete a machine in
  `creating`. A queued create job is cancelled and compensated. A running create
  is allowed to finish, then the delete job runs. Order is preserved by machine
  and job id since there is one worker.
- **Delete failure:** the machine enters `deleting`, is retried on the next
  provisioner start, then `failed` after 3 attempts. The host port and guest RAM
  are released only after the domain is undefined and the files are gone, so a
  half-deleted machine cannot leak a port that a new machine then reuses.
- **Quota:** counts machines in `creating`, `running` and `stopped`. `failed`
  and `deleted` do not hold a slot, so a failed create cannot lock a user out.
  The global RAM budget sums `creating` and `running` only. Admin bypasses the
  per-user count, never the global RAM budget. Both checks run in the same
  transaction that inserts the job.
- **Journal access for failed logins:** Ubuntu 24.04 cloud images log sshd to
  the journal and the auth log may be absent. Cloud-init adds the machine owner
  to the `systemd-journal` group, so the poller reads `journalctl -u ssh` as that
  user, with no sudo and no sudoers rule. The check counts lines matching
  `Failed publickey`, `Invalid user`, and `Connection closed by authenticating
  user` in the last 10 minutes. The end-to-end test produces these lines by
  attempting keyless logins from the host.
- **Management key:** install generates
  `/etc/labcloud/ssh/management_ed25519` (`0700` dir, `0600` key, owned by
  `labcloud`). The provisioner reads the public half to render cloud-init; the
  poller reads the private half. The web user `labcloud-web` has no access to
  that directory. `labcloud-web` reaches the database through a shared
  `labcloud` group on `/var/lib/labcloud` (WAL files need group write there).
- **Alert escalation:** a severity change is a state transition and sends
  immediately. Dedupe key is machine + check + severity, repeated at most every
  6 h per key. Recovery sends once, when the condition clears entirely.
- **Install prerequisite:** WSL must have at least 8 GB. If it does not, install
  prints the exact `C:\Users\ASUS\.wslconfig` lines, exits, and tells the user
  to run `wsl --shutdown` and rerun. It never edits a Windows file from inside
  WSL, and it cannot restart the WSL instance it is running in.

## Watch flow

1. Poller loads running machines and probes each over SSH with a short timeout.
2. It collects disk use, `sshd` state, and recent failed-auth count, and
   optionally libvirt domain state for the host layer.
3. Each condition updates or resolves an `alerts` row and sends at most one
   Telegram message per state transition or 6-hour repeat.
4. Poller keeps running if one machine is unreachable; that becomes the
   `reachable` alert.

## Security notes

- Key input is validated and re-serialized, never shell-interpolated.
- All libvirt calls go through the Python binding or argument lists; no shell
  strings built from user input.
- The seed ISO contains the public key only.
- Session cookie signed with a secret generated at install; CSRF on all writes.
- Login rate limited per IP and username (in-memory, per process).
- `/machines` always filters by owner unless the session is admin.
- The web app listens on `127.0.0.1` only in phase 1.

## Phase 2 door

`ProvisionerDriver` with `create`, `delete`, `status`, `address`. Phase 1 ships
`LibvirtDriver`. A cloud driver later implements the same interface; job table,
web app, and poller stay as they are except the poller's address lookup.

## Open questions for the builder

- Exact libvirt `portForward` support on the installed version, and the NAT +
  forwarder fallback shape.
- Whether the cloud image's default user setup or a custom cloud-init user
  proves simpler with sudo and the management key.
- Timing budget: image pre-download, overlay creation, cloud-init completion.
  Target 60 s, hard timeout 120 s.
