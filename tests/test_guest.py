import subprocess
from pathlib import Path

import pytest

from labcloud import guest


def test_probe_parses_values(monkeypatch):
    monkeypatch.setattr(
        guest, "ssh_run", lambda *a, **k: (0, "DISK=87\nSSHD=active\nFAILS=6\n", "")
    )
    p = guest.probe_machine(Path("/k"), "alice", 2201)
    assert (p.reachable, p.disk_pct, p.sshd_active, p.failed_logins) == (
        True,
        87,
        True,
        6,
    )
    assert p.error is None


def test_probe_survives_missing_journal(monkeypatch):
    monkeypatch.setattr(
        guest,
        "ssh_run",
        lambda *a, **k: (0, "DISK=20\nSSHD=active\nFAILS=unknown\n", ""),
    )
    p = guest.probe_machine(Path("/k"), "alice", 2201)
    assert p.failed_logins is None and p.reachable


def test_probe_missing_metrics_are_none_not_zero(monkeypatch):
    monkeypatch.setattr(guest, "ssh_run", lambda *a, **k: (0, "", ""))
    p = guest.probe_machine(Path("/k"), "alice", 2201)
    assert p.reachable is True
    assert p.disk_pct is None and p.sshd_active is None and p.failed_logins is None


@pytest.mark.parametrize(
    "sshd, expected",
    [("active", True), ("inactive", False), ("failed", False), ("unknown", None)],
)
def test_probe_maps_sshd_state(monkeypatch, sshd, expected):
    monkeypatch.setattr(guest, "ssh_run", lambda *a, **k: (0, f"SSHD={sshd}\n", ""))
    assert guest.probe_machine(Path("/k"), "alice", 2201).sshd_active is expected


def test_unreachable_probe(monkeypatch):
    monkeypatch.setattr(guest, "ssh_run", lambda *a, **k: (255, "", "Connection refused"))
    p = guest.probe_machine(Path("/k"), "alice", 2201)
    assert p.reachable is False and p.disk_pct is None and p.error
    assert "Connection refused" in p.error


def test_ssh_run_timeout_is_unreachable_not_crash(monkeypatch):
    def fake_run(args, **kw):
        raise subprocess.TimeoutExpired(args, kw.get("timeout", 0))

    monkeypatch.setattr(subprocess, "run", fake_run)
    rc, out, err = guest.ssh_run(Path("/k"), "alice", 2201, "true", timeout_s=3)
    assert rc == 255 and out == "" and err


def _fake_run(seen, rc=0, stdout="", stderr=""):
    class R:
        returncode = rc

    R.stdout = stdout
    R.stderr = stderr

    def fake(args, **kw):
        seen["args"] = args
        seen["kw"] = kw
        return R()

    return fake


def test_ssh_options(monkeypatch):
    seen = {}
    monkeypatch.setattr(subprocess, "run", _fake_run(seen))
    guest.ssh_run(Path("/k"), "alice", 2201, "true")
    args = seen["args"]
    assert "BatchMode=yes" in args and "StrictHostKeyChecking=no" in args
    assert "UserKnownHostsFile=/dev/null" in args and "ConnectTimeout=3" in args
    assert args[0] == "ssh" and args[1] == "-i" and args[2] == "/k"
    assert args[3] == "-p" and args[4] == "2201"
    assert args[-2:] == ["alice@127.0.0.1", "true"]


def test_wait_ready_polls_until_marker(monkeypatch):
    calls = []

    def fake_ssh(*a, **k):
        calls.append(a)
        return (0 if len(calls) == 3 else 255, "", "")

    monkeypatch.setattr(guest, "ssh_run", fake_ssh)
    monkeypatch.setattr(guest.time, "sleep", lambda s: None)
    assert guest.wait_ready(Path("/k"), "alice", 2201, 30) is True
    assert len(calls) == 3
    assert guest.DEFAULT_READY_PATH in calls[0][3]


def test_wait_ready_times_out(monkeypatch):
    now = [0.0]

    monkeypatch.setattr(guest, "ssh_run", lambda *a, **k: (255, "", "refused"))
    monkeypatch.setattr(guest.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    monkeypatch.setattr(guest.time, "monotonic", lambda: now[0])
    assert guest.wait_ready(Path("/k"), "alice", 2201, 5) is False


def test_wait_ready_stays_within_budget(monkeypatch):
    now = [0.0]
    seen = []

    def hung_ssh(*a, **k):
        seen.append(k["timeout_s"])
        now[0] += 1.0  # each probe burns a second and fails
        return (255, "", "timeout")

    monkeypatch.setattr(guest, "ssh_run", hung_ssh)
    monkeypatch.setattr(guest.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(guest.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))

    assert guest.wait_ready(Path("/k"), "alice", 2201, 7) is False
    assert now[0] <= 7
    assert all(t <= 7 for t in seen)


def test_probe_script_reports_unknown_without_journal_group(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "id").write_text("#!/bin/sh\necho 'alice sudo'\n")
    # Readable journal: only the missing group may force FAILS=unknown.
    (bin_dir / "journalctl").write_text(
        "#!/bin/sh\necho 'Failed publickey for x'\n"
    )
    for tool in ("id", "journalctl"):
        (bin_dir / tool).chmod(0o755)

    out = subprocess.run(
        ["sh", "-c", guest.PROBE_SCRIPT],
        capture_output=True,
        text=True,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
    ).stdout
    assert "FAILS=unknown" in out

    monkeypatch.setattr(guest, "ssh_run", lambda *a, **k: (0, out, ""))
    assert guest.probe_machine(Path("/k"), "alice", 2201).failed_logins is None
