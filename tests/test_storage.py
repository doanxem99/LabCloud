import subprocess
from pathlib import Path

import pytest

from labcloud.storage import create_overlay, remove_files


def test_overlay_command(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: seen.update(args=args))
    create_overlay(Path("/base.img"), Path("/v.qcow2"), 20)
    args = seen["args"]
    assert args[:4] == ["qemu-img", "create", "-f", "qcow2"]
    assert "-b" in args and "20G" in args
    assert args[args.index("-b") + 1] == "/base.img"
    assert args[args.index("-F") + 1] == "qcow2"
    assert args[-1] == "20G" and args[-2] == "/v.qcow2"


def test_overlay_uses_check(monkeypatch):
    seen = {}
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: seen.update(kw))
    create_overlay(Path("/base.img"), Path("/v.qcow2"), 10)
    assert seen["check"] is True


def test_remove_files_ignores_missing(tmp_path):
    present = tmp_path / "present"
    present.write_text("x")
    missing = tmp_path / "missing"
    remove_files(present, missing)
    assert not present.exists()


def test_remove_files_accepts_no_paths():
    remove_files()


def test_remove_files_surfaces_other_errors(tmp_path):
    directory = tmp_path / "dir"
    directory.mkdir()
    with pytest.raises(IsADirectoryError):
        remove_files(directory)
