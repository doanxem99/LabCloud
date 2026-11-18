import pytest

from labcloud.validate import (
    SIZES,
    MachineSize,
    parse_ports,
    resolve_size,
    size_options,
    validate_dev,
    validate_machine_name,
    validate_username,
)


def test_sizes_match_global_constraints():
    assert SIZES == {
        "small": MachineSize(1, 1024, 10),
        "medium": MachineSize(2, 2048, 20),
        "large": MachineSize(4, 4096, 40),
        "desktop": MachineSize(2, 4096, 20),
    }


def test_desktop_size_values():
    assert (
        SIZES["desktop"].vcpu,
        SIZES["desktop"].ram_mb,
        SIZES["desktop"].disk_gb,
    ) == (2, 4096, 20)
    assert resolve_size("desktop") == SIZES["desktop"]


def test_size_options_hide_desktop_when_missing():
    assert "desktop" not in size_options(False)
    assert "desktop" in size_options(True)
    assert "desktop" not in size_options()


def test_resolve_size_known_name():
    assert resolve_size("large") == MachineSize(4, 4096, 40)


def test_resolve_size_rejects_unknown_name():
    with pytest.raises(ValueError):
        resolve_size("huge")


def test_dev_limits():
    with pytest.raises(ValueError):
        validate_dev(8, 1024, 10, [])
    assert validate_dev(2, 1536, 12, []).ram_mb == 1536


def test_dev_accepts_bounds():
    assert validate_dev(1, 512, 8, []) == MachineSize(1, 512, 8)
    assert validate_dev(4, 6144, 40, []) == MachineSize(4, 6144, 40)


@pytest.mark.parametrize(
    "vcpu, ram_mb, disk_gb",
    [
        (0, 1024, 10),
        (5, 1024, 10),
        (1, 511, 10),
        (1, 6145, 10),
        (1, 1024, 7),
        (1, 1024, 41),
    ],
)
def test_dev_rejects_out_of_range(vcpu, ram_mb, disk_gb):
    with pytest.raises(ValueError):
        validate_dev(vcpu, ram_mb, disk_gb, [])


def test_dev_accepts_eight_ports():
    assert validate_dev(2, 2048, 20, list(range(3000, 3008))) == MachineSize(2, 2048, 20)


def test_dev_rejects_nine_ports():
    with pytest.raises(ValueError):
        validate_dev(2, 2048, 20, list(range(3000, 3009)))


def test_dev_rejects_invalid_port():
    with pytest.raises(ValueError):
        validate_dev(2, 2048, 20, [70000])


@pytest.mark.parametrize("name", ["abc", "dev", "lab-1", "a" * 32])
def test_machine_name_accepts(name):
    assert validate_machine_name(name) == name


@pytest.mark.parametrize(
    "name",
    ["", "ab", "a" * 33, "Abc", "1abc", "a_b", "-abc", "a b", "abc-", "a--"],
)
def test_machine_name_rejects(name):
    with pytest.raises(ValueError):
        validate_machine_name(name)


def test_machine_name_strips_surrounding_space():
    assert validate_machine_name(" dev ") == "dev"


def test_machine_name_allows_reserved_user_names():
    assert validate_machine_name("admin") == "admin"


@pytest.mark.parametrize("name", ["alice", "dev", "admin", "a" * 32])
def test_username_accepts(name):
    assert validate_username(name) == name


@pytest.mark.parametrize(
    "name",
    ["", "ab", "a" * 33, "Alice", "a_b", "root", "labcloud"],
)
def test_username_rejects(name):
    with pytest.raises(ValueError):
        validate_username(name)


def test_ports_parse_and_limits():
    assert parse_ports("443, 8080,443") == [443, 8080]
    with pytest.raises(ValueError):
        parse_ports("22," + ",".join(str(p) for p in range(5000, 5010)))


def test_ports_preserve_order():
    assert parse_ports("9000,22,443") == [9000, 22, 443]


def test_ports_empty_text():
    assert parse_ports("") == []
    assert parse_ports("  ") == []


def test_ports_ignore_blank_segments():
    assert parse_ports("22,") == [22]


@pytest.mark.parametrize("text", ["0", "65536", "abc", "22,x", "-1"])
def test_ports_reject_invalid(text):
    with pytest.raises(ValueError):
        parse_ports(text)
