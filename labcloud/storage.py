import subprocess
from pathlib import Path


def create_overlay(base_image: Path, overlay: Path, disk_gb: int) -> None:
    subprocess.run(
        [
            "qemu-img",
            "create",
            "-f",
            "qcow2",
            "-b",
            str(base_image),
            "-F",
            "qcow2",
            str(overlay),
            f"{disk_gb}G",
        ],
        check=True,
    )


def remove_files(*paths: Path) -> None:
    for path in paths:
        path.unlink(missing_ok=True)
