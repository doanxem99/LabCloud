CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('admin', 'user')),
    must_change_password INTEGER NOT NULL DEFAULT 0,
    session_epoch INTEGER NOT NULL DEFAULT 0,
    disabled INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS ssh_keys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    name TEXT NOT NULL,
    pubkey TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    UNIQUE (user_id, fingerprint)
);

CREATE TABLE IF NOT EXISTS machines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id INTEGER NOT NULL REFERENCES users(id),
    name TEXT NOT NULL,
    state TEXT NOT NULL CHECK (
        state IN ('creating', 'running', 'stopped', 'failed', 'deleting', 'deleted')
    ),
    vcpu INTEGER NOT NULL,
    ram_mb INTEGER NOT NULL,
    disk_gb INTEGER NOT NULL,
    image TEXT NOT NULL DEFAULT 'base',
    ssh_port INTEGER UNIQUE,
    vnc_port INTEGER,
    vnc_password TEXT,
    ssh_user TEXT NOT NULL,
    pubkey TEXT NOT NULL,
    authorized_keys TEXT,
    pubkey_fingerprint TEXT,
    extra_ports TEXT NOT NULL DEFAULT '[]',
    domain_uuid TEXT,
    volume_path TEXT,
    seed_path TEXT,
    autostart INTEGER NOT NULL DEFAULT 1,
    restart_requested INTEGER NOT NULL DEFAULT 0,
    checked_at INTEGER,
    disk_pct INTEGER,
    created_at INTEGER NOT NULL,
    deleted_at INTEGER,
    last_error TEXT,
    UNIQUE (owner_id, name)
);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    machine_id INTEGER NOT NULL REFERENCES machines(id),
    kind TEXT NOT NULL CHECK (kind IN ('create', 'delete')),
    state TEXT NOT NULL CHECK (
        state IN ('queued', 'running', 'done', 'failed', 'cancelled')
    ),
    attempts INTEGER NOT NULL DEFAULT 0,
    locked_at INTEGER,
    created_at INTEGER NOT NULL,
    started_at INTEGER,
    finished_at INTEGER,
    error TEXT
);

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    machine_id INTEGER NOT NULL REFERENCES machines(id),
    "check" TEXT NOT NULL CHECK ("check" IN ('disk', 'sshd', 'auth', 'reachable')),
    severity TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('firing', 'resolved')),
    first_seen INTEGER NOT NULL,
    last_sent INTEGER,
    resolved_at INTEGER,
    detail TEXT,
    UNIQUE (machine_id, "check", severity)
);

CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER REFERENCES users(id),
    action TEXT NOT NULL,
    machine_id INTEGER REFERENCES machines(id),
    at INTEGER NOT NULL,
    detail TEXT
);

CREATE TABLE IF NOT EXISTS console_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash TEXT NOT NULL UNIQUE,
    machine_id INTEGER NOT NULL REFERENCES machines(id),
    user_id INTEGER REFERENCES users(id),
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    used_at INTEGER
);

CREATE TABLE IF NOT EXISTS app_meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE INDEX IF NOT EXISTS idx_machines_owner ON machines(owner_id);
CREATE INDEX IF NOT EXISTS idx_ssh_keys_user ON ssh_keys(user_id);
CREATE INDEX IF NOT EXISTS idx_jobs_state_created ON jobs(state, created_at);
CREATE INDEX IF NOT EXISTS idx_alerts_machine_check ON alerts(machine_id, "check");
CREATE INDEX IF NOT EXISTS idx_console_tokens_expires ON console_tokens(expires_at);
