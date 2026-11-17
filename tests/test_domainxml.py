import xml.etree.ElementTree as ET

from labcloud.domainxml import domain_xml
from labcloud.driver import MachineSpec


def make_spec(tmp_path):
    return MachineSpec(
        uuid="11111111-1111-1111-1111-111111111111",
        name="alice-01",
        vcpu=2,
        ram_mb=2048,
        disk_gb=20,
        ssh_port=2201,
        overlay_path=tmp_path / "v.qcow2",
        seed_path=tmp_path / "s.iso",
    )


def test_domain_xml_has_size_disk_and_forwarded_ssh(tmp_path):
    spec = make_spec(tmp_path)
    xml = domain_xml(spec)
    assert "<vcpu>2</vcpu>" in xml
    assert "<memory unit='MiB'>2048</memory>" in xml
    assert str(spec.overlay_path) in xml and str(spec.seed_path) in xml
    assert "type='user'" in xml
    assert "start='2201'" in xml and "to='22'" in xml
    assert "virtio" in xml


def test_domain_xml_is_kvm_with_virtio_disk_readonly_seed_and_serial(tmp_path):
    root = ET.fromstring(domain_xml(make_spec(tmp_path)))
    assert root.get("type") == "kvm"
    disks = root.findall("./devices/disk")
    assert [disk.get("device") for disk in disks] == ["disk", "cdrom"]
    driver = disks[0].find("driver")
    assert driver.get("name") == "qemu" and driver.get("type") == "qcow2"
    assert disks[0].find("target").get("bus") == "virtio"
    assert disks[1].find("readonly") is not None
    assert root.find("./devices/serial") is not None
    assert root.find("./devices/console") is not None
