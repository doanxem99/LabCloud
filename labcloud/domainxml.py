from xml.sax.saxutils import escape, quoteattr

from labcloud.driver import MachineSpec

# libvirt 10 schema: portForward needs proto, and describes ports with <range>
# (start on the host, optional to on the guest). portForward itself only works
# with the passt user-network backend.
_TEMPLATE = """<domain type='kvm'>
  <name>labcloud-{uuid}</name>
  <title>{name}</title>
  <uuid>{uuid}</uuid>
  <memory unit='MiB'>{ram_mb}</memory>
  <vcpu>{vcpu}</vcpu>
  <cpu mode='host-passthrough' check='none'/>
  <os>
    <type arch='x86_64'>hvm</type>
    <boot dev='hd'/>
  </os>
  <features>
    <acpi/>
    <apic/>
  </features>
  <devices>
    <disk type='file' device='disk'>
      <driver name='qemu' type='qcow2'/>
      <source file={overlay}/>
      <target dev='vda' bus='virtio'/>
    </disk>
    <disk type='file' device='cdrom'>
      <driver name='qemu' type='raw'/>
      <source file={seed}/>
      <target dev='sda' bus='sata'/>
      <readonly/>
    </disk>
    <interface type='user'>
      <backend type='passt'/>
      <model type='virtio'/>
      <portForward proto='tcp' address='0.0.0.0'>
        <range start='{ssh_port}' to='22'/>
      </portForward>
    </interface>
    <graphics type='vnc' listen='127.0.0.1' autoport='yes'{vnc_passwd}/>
    <serial type='pty'>
      <target port='0'/>
    </serial>
    <console type='pty'>
      <target type='serial' port='0'/>
    </console>
  </devices>
</domain>
"""


def domain_xml(spec: MachineSpec) -> str:
    vnc_passwd = (
        f" passwd={quoteattr(spec.vnc_password)}" if spec.vnc_password else ""
    )
    return _TEMPLATE.format(
        name=escape(spec.name),
        uuid=escape(spec.uuid),
        ram_mb=spec.ram_mb,
        vcpu=spec.vcpu,
        overlay=quoteattr(str(spec.overlay_path)),
        seed=quoteattr(str(spec.seed_path)),
        ssh_port=spec.ssh_port,
        vnc_passwd=vnc_passwd,
    )
