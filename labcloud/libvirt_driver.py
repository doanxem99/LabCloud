import xml.etree.ElementTree as ET

from labcloud.domainxml import domain_xml
from labcloud.driver import MachineSpec

_URI = "qemu:///system"


class LibvirtDriver:
    """Drives real KVM domains through libvirt. For the provisioner process only."""

    def __init__(self) -> None:
        import libvirt

        self._libvirt = libvirt
        self._conn = libvirt.open(_URI)
        if self._conn is None:
            raise RuntimeError(f"cannot connect to libvirt at {_URI}")
        self._states = {
            libvirt.VIR_DOMAIN_RUNNING: "running",
            libvirt.VIR_DOMAIN_BLOCKED: "stopped",
            libvirt.VIR_DOMAIN_PAUSED: "stopped",
            libvirt.VIR_DOMAIN_SHUTDOWN: "stopped",
            libvirt.VIR_DOMAIN_SHUTOFF: "stopped",
            libvirt.VIR_DOMAIN_CRASHED: "stopped",
            libvirt.VIR_DOMAIN_PMSUSPENDED: "stopped",
        }

    def create(self, spec: MachineSpec) -> None:
        domain = self._conn.defineXML(domain_xml(spec))
        if domain is None:
            raise RuntimeError(f"libvirt refused to define domain {spec.name}")
        try:
            domain.setAutostart(1)
            domain.create()
        except self._libvirt.libvirtError:
            try:
                self.destroy(spec)
            except self._libvirt.libvirtError:
                pass  # keep the original failure
            raise

    def destroy(self, spec: MachineSpec) -> None:
        domain = self._lookup(spec)
        if domain is None:
            return
        try:
            domain.destroy()
        except self._libvirt.libvirtError:
            pass  # already stopped
        domain.undefineFlags(
            self._libvirt.VIR_DOMAIN_UNDEFINE_NVRAM
            | self._libvirt.VIR_DOMAIN_UNDEFINE_MANAGED_SAVE
        )

    def start(self, spec: MachineSpec) -> None:
        domain = self._lookup(spec)
        if domain is None:
            raise LookupError(f"domain {spec.name} is not defined")
        domain.create()

    def state(self, spec: MachineSpec) -> str:
        # Only a truly absent domain is "missing". Every other libvirt error is
        # transient and must reach the caller, which leaves the machine running.
        domain = self._lookup(spec)
        if domain is None:
            return "missing"
        return self._states.get(domain.state()[0], "unknown")

    def vnc_port(self, spec: MachineSpec) -> int | None:
        """The domain's live VNC port, or None while libvirt has not assigned one."""
        domain = self._lookup(spec)
        if domain is None:
            return None
        root = ET.fromstring(domain.XMLDesc(0))
        graphics = root.find(".//graphics[@type='vnc']")
        if graphics is None:
            return None
        try:
            port = int(graphics.get("port", ""))
        except ValueError:
            return None
        return port if port > 0 else None

    def _lookup(self, spec: MachineSpec):
        try:
            return self._conn.lookupByUUIDString(spec.uuid)
        except self._libvirt.libvirtError as error:
            if error.get_error_code() == self._libvirt.VIR_ERR_NO_DOMAIN:
                return None
            raise
