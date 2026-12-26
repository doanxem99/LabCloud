import xml.etree.ElementTree as ET

from labcloud.domainxml import domain_xml
from labcloud.driver import MachineSpec
from labcloud.libvirt_driver import LibvirtDriver


def _spec(tmp_path, uuid: str, name: str) -> MachineSpec:
    return MachineSpec(
        uuid=uuid,
        name=name,
        vcpu=1,
        ram_mb=1024,
        disk_gb=10,
        ssh_port=2201,
        overlay_path=tmp_path / "v.qcow2",
        seed_path=tmp_path / "s.iso",
        base_image=tmp_path / "base.qcow2",
    )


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
        base_image=tmp_path / "base.qcow2",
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
    assert "<cpu mode='host-passthrough' check='none'/>" in xml
    assert "<graphics type='vnc' listen='127.0.0.1' autoport='yes'/>" in xml


def test_domain_xml_vnc_password_only_when_set(tmp_path):
    spec = make_spec(tmp_path)
    assert "passwd=" not in domain_xml(spec)
    spec.vnc_password = "s3cret-pw"
    root = ET.fromstring(domain_xml(spec))
    graphics = root.find("./devices/graphics")
    assert graphics.get("type") == "vnc"
    assert graphics.get("passwd") == "s3cret-pw"
    assert "passwd=" in domain_xml(spec)


def test_domain_name_is_uuid_based_and_title_keeps_human_name(tmp_path):
    first = ET.fromstring(
        domain_xml(_spec(tmp_path, "11111111-1111-1111-1111-111111111111", "same"))
    )
    second = ET.fromstring(
        domain_xml(_spec(tmp_path, "22222222-2222-2222-2222-222222222222", "same"))
    )
    assert first.findtext("name") == "labcloud-11111111-1111-1111-1111-111111111111"
    assert second.findtext("name") == "labcloud-22222222-2222-2222-2222-222222222222"
    assert first.findtext("name") != second.findtext("name")
    assert first.findtext("title") == second.findtext("title") == "same"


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


class _FakeDomain:
    def __init__(self, xml: str) -> None:
        self._xml = xml

    def XMLDesc(self, flags: int) -> str:
        return self._xml


def _driver_with_xml(monkeypatch, xml: str) -> LibvirtDriver:
    driver = LibvirtDriver.__new__(LibvirtDriver)
    monkeypatch.setattr(driver, "_lookup", lambda spec: _FakeDomain(xml))
    return driver


def test_libvirt_vnc_port_reads_assigned_port(tmp_path, monkeypatch):
    spec = make_spec(tmp_path)
    xml = domain_xml(spec).replace(
        "<graphics type='vnc' listen='127.0.0.1' autoport='yes'/>",
        "<graphics type='vnc' port='5907' autoport='no' listen='127.0.0.1'/>",
    )
    assert _driver_with_xml(monkeypatch, xml).vnc_port(spec) == 5907


def test_libvirt_vnc_port_is_none_without_an_assigned_port(tmp_path, monkeypatch):
    spec = make_spec(tmp_path)
    autoport = domain_xml(spec).replace("autoport='yes'", "autoport='no' port='-1'")
    assert _driver_with_xml(monkeypatch, autoport).vnc_port(spec) is None
    assert _driver_with_xml(monkeypatch, "<domain><devices/></domain>").vnc_port(spec) is None
