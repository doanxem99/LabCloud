# Phase 2: laptop host + Tailscale, admin and two invited users — design

Date: 2026-11-20
Status: draft, awaiting approval
Builds on: phase 1 and the VM console feature

## Intent

Run LabCloud for two real people plus the admin on the existing laptop, reachable only through a Tailscale tailnet. Each person gets an account, manages their own SSH keys, creates a machine, reaches it by native SSH over Tailscale, and can open the browser console. No public exposure.

## Success bar

1. One admin and two invited users can reach the LabCloud web UI at the laptop's MagicDNS HTTPS name after joining the tailnet.
2. The admin creates their accounts with one-time passwords; each user changes the password on first login.
3. Each user adds at least one SSH public key.
4. A user creates a Small machine; the detail page shows an SSH command using the laptop's MagicDNS name.
5. The user runs that command from their own laptop over Tailscale and logs in.
6. The user opens the console and sees the VM screen.
7. Admin sees all machines and the audit trail; each user sees only their own.
8. Telegram alerts still reach the admin.

## Non-goals

- Public internet access, Cloudflare Tunnel, port forwarding on the router.
- Open signup, email verification, email password reset.
- Per-user Telegram alerts; alerts stay admin-only.
- VM snapshots, VM backups, live migration, multiple hosts.
- Billing, SSO, OIDC, Tailscale identity as the LabCloud login.
- Windows or non-Linux guests.

## Constraints

- Host: ROG Zephyrus G14, 16 GB RAM, Windows + WSL2 Ubuntu 24.04, 10 GB WSL.
- Tailscale Free allows three users total and the admin counts as one, so the cap is admin plus two invitees. Each invitee installs Tailscale and accepts an invite.
- Tailscale runs inside WSL. Windows Tailscale cannot reach WSL loopback ports.
- WSL stays in NAT mode (`networkingMode=nat`). Mirrored mode would expose 2201-2299 on the LAN, so it is forbidden here and asserted by a test step.
- Web binds `127.0.0.1:8000`; Tailscale Serve terminates TLS and proxies it.
- VM SSH ports 2201-2299 are reachable only on the tailnet interface. libvirt keeps forwarding on `0.0.0.0`; privacy comes from WSL NAT plus the tailnet ACL, verified from a non-tailnet host.
- Laptop must stay awake, on power, with WSL running. This is the main reliability limit.
- Guest RAM budget stays 8 GB; two Small machines or one Desktop.

## Approaches considered

**Network**

- A public IP + TLS: not available on the laptop.
- Cloudflare Tunnel: HTTP only, SSH needs another tunnel, adds a third party. Rejected.
- Tailscale Serve for web + tailnet-reachable VM ports: chosen. Private, TLS, stable MagicDNS.

**Identity**

- Tailscale identity as LabCloud login: Tailscale Serve does not inject a verified user header, so the app would trust an unverified header. Rejected.
- Local LabCloud accounts with one-time passwords: chosen. Keeps the existing auth and audit model.

**SSH**

- Browser console only: contradicts "SSH access". Rejected.
- Native SSH over Tailscale: chosen. Users connect to `laptop.tailnet.ts.net:2201`.

## Host and network

- Install `tailscale` in WSL; enable `tailscaled`; `tailscale up --operator=$USER`.
- Enable MagicDNS and HTTPS certificates for the tailnet in the Tailscale admin console.
- `tailscale serve --bg 8000` publishes `https://<node>.<tailnet>.ts.net` to `127.0.0.1:8000`.
- Do not enable Tailscale Funnel. No public route.
- Tailnet ACL: only the admin and the two invitee accounts may reach the laptop node, TCP 443 and 2201-2299.
- VM SSH: libvirt user networking forwards host ports on `0.0.0.0`; Tailscale in WSL exposes them on the tailnet node. The public IP is never involved.
- Windows: `powercfg` disables sleep and lid-close suspend while on AC. A Task Scheduler task at logon starts WSL and the LabCloud units. Both are documented and scripted; they need one admin run.
- Firewall: no router change. Windows firewall does not forward these ports.

## Accounts and sessions

- Keep `users`; add `must_change_password INTEGER NOT NULL DEFAULT 0` and `session_epoch INTEGER NOT NULL DEFAULT 0`.
- Admin creates a user with a one-time password (minimum 12 characters). `must_change_password=1`.
- The app generates the one-time password (20 random characters) and shows it once to the admin. No email, no Telegram delivery; the admin passes it on out of band.
- First login redirects to `GET/POST /account/password`; a successful change clears the flag.
- Changing your own password requires the current password. The forced first change does not, because the user just authenticated with the one-time password.
- The new password must differ from the one-time password and be at least 12 characters.
- Sessions carry `session_epoch`. A password change or an admin reset increments it, so every older cookie for that user stops working immediately. The user is re-issued a session at change time.
- Users cannot create other users. Admin can reset a password to a new one-time value; this sets the flag again and bumps the epoch.
- Login, password change, key add/remove, create, delete, console open write audit rows.
- Existing seeded fake users stay for tests only. Production seeds admin only; before inviting anyone, confirm `users` holds no `testuser*` rows.
- Cookie `secure` flag follows a new setting `[network] cookie_secure`, false by default so plain-HTTP dev and tests are unchanged, true in the deployed config behind Serve.

## SSH keys

- New table `ssh_keys(id, user_id, name, pubkey, fingerprint, created_at)`, unique `(user_id, fingerprint)`.
- User page `/account/keys`: add (name + paste public key), list fingerprints, delete.
- A user may delete a key. Machines already built keep the key material installed at create; the page warns "existing machines keep this key until deleted".
- Create form lists the user's keys with checkboxes; at least one required. The selected key lines are copied into `machines.authorized_keys` (JSON) at create time, so later key deletion does not change existing machines.
- `cloudinit.render_user_data` accepts a list of keys instead of one `pubkey`; management key stays separate.
- Keep the phase-1 `machines.pubkey` column for old rows; new rows also fill `authorized_keys`.

## Quotas and admin

- Per-user limit 2 machines, global 8 GB guest RAM. Desktop is 4 GB, so one Desktop at a time.
- Admin page: users (role, machine count, must-change flag, reset password), all machines, audit tail (last 200).
- Admin cannot read user private keys; only public key fingerprints are stored.
- Deleting a user is out of scope; disable is out of scope for this phase.

## SSH command

- New setting `[network] ssh_host`, default the Tailscale node name, for example `labcloud-laptop.tailnet.ts.net`.
- Machine detail shows `ssh -i <your-key> <ssh_user>@<ssh_host> -p <port>`.
- If `ssh_host` is empty, show `localhost` with a warning that the command only works on the host.
- The console remains available for every running machine.

## Backups and operations

- `scripts/backup.sh` writes a compressed database + config copy to `/var/lib/labcloud/backups/` with 7-day retention, run by `labcloud-backup.timer` daily.
- The database copy uses SQLite's own backup API (`VACUUM INTO` or `.backup`), never a plain file copy: WAL means a copy can be torn or stale.
- VMs are not backed up; README states that laptop loss loses VM disks.
- README: Tailscale install, ACL, MagicDNS, HTTPS, Serve, power settings, Task Scheduler, user onboarding order, admin-plus-two-user limit.
- Logs stay journald; no log shipping.

## Data model changes

- `users.must_change_password INTEGER NOT NULL DEFAULT 0`
- `users.session_epoch INTEGER NOT NULL DEFAULT 0`
- `ssh_keys` table as above, unique `(user_id, fingerprint)`
- `machines.authorized_keys TEXT` (JSON list); existing rows may be NULL
- `app_meta` keys: `tailscale_hostname` optional, written by install when known
- Additive migrations only.

## Testing

- Unit: forced password change redirect/clear, one-time reset, current-password requirement, wrong current password rejected, session epoch invalidates an old cookie, key CRUD and fingerprint validation, create requires a selected key, snapshots keys into the machine, SSH command uses `ssh_host`, quota unchanged, secure cookie flag follows config.
- Authz: user cannot see another user's keys or machines; admin can.
- Console: existing tests remain; SSH host does not change token behavior.
- Manual tailnet e2e: invite a test user, login, change password, add key, create Small, SSH from a second device, open console, delete.
- Backup: after a write, `scripts/backup.sh` produces a copy that opens and contains the write; retention trims old files.
- No public-port test: from a non-tailnet host, the web host and 2201 are unreachable. Also confirm WSL is in NAT mode, because mirrored mode would break this.

## Gate before user features

Two host facts must be proven first, because a wrong answer changes the plan, not the docs:

1. `tailscale serve` proxies the console WebSocket (`/console/ws` with the `labcloud-token.` subprotocol) end to end. Test with `curl` upgrade headers and the real page.
2. A tailnet peer can open a TCP connection to a WSL listener on port 2201.

If either fails, stop and revisit before building accounts and keys.

## Risks

- Tailscale-in-WSL is the critical unknown: whether tailnet peers can reach WSL listeners on 2201-2299, and whether Serve proxies the console WebSocket. Both are gate tests before user features.
- Laptop sleep, WSL shutdown, or Windows update stops the service. Documented, not solved.
- Tailscale Free allows 3 users total including the admin, so a third invitee needs a paid plan.
- Existing phase-1 machines keep single-key cloud-init until recreated.
- Backup covers the database and config, not VM disks.

## Resolved decisions

These were open questions from the builder review; each is now fixed so the plan is not blocked on a guess.

| Question | Decision | Why |
|---|---|---|
| VM SSH bind address | Keep `0.0.0.0` in domain XML; privacy from WSL NAT plus ACL; assert NAT mode | Bind to the tailnet IP would break on IP change and on every host restart |
| Session rotation | `users.session_epoch` in the cookie, bumped on password change and reset | Stateless cookies would otherwise stay valid for 24 h after a reset |
| Console over Serve | Assumed supported, proven by a gate test before user features | A failure moves the console off Serve; big scope change |
| One-time password | App-generated, shown once to the admin, passed on out of band | No email, no per-user Telegram, no weak admin-chosen secrets |
| Current password on change | Required for a self-change; not required for the forced first change | The first change follows a fresh login with the one-time password |
| Secure cookies | New `[network] cookie_secure`, false by default, true when deployed behind Serve | Detection through a proxy is unreliable and would break dev and tests |
| Backup method | SQLite backup API, not a file copy | WAL makes a plain copy torn or stale |
| Seeded fake users | Tests only; confirm none in production before inviting | Known credentials behind the tailnet would be a hole |

## Open questions for the builder

- Exact WSL Tailscale mode that allows inbound tailnet connections to WSL listeners (normal TUN vs userspace). Test on the laptop first.
- Tailscale Serve certificate enablement and ACL syntax for ports 443 and 2201-2299.
- Windows Task Scheduler invocation that starts WSL after logon without an open terminal.
- Whether `tailscale serve --bg` survives WSL restart when tailscaled starts.
