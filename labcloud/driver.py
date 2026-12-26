from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


@dataclass
class MachineSpec:
    uuid: str
    name: str
    vcpu: int
    ram_mb: int
    disk_gb: int
    ssh_port: int
    overlay_path: Path
    seed_path: Path
    base_image: Path
    vnc_password: str = ""


class ProvisionerDriver(Protocol):
    def create(self, spec: MachineSpec) -> None: ...

    def destroy(self, spec: MachineSpec) -> None: ...

    def start(self, spec: MachineSpec) -> None: ...

    def stop(self, spec: MachineSpec) -> None: ...

    def state(self, spec: MachineSpec) -> str: ...

    def vnc_port(self, spec: MachineSpec) -> int | None: ...
