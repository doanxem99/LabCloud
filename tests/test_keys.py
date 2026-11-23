import pytest

from labcloud.keys import normalize_pubkey

ED25519 = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIJc1gIc1k8m0lF0bT7rN0mC1sQ7pQ8m7k9m0sQ7pQ8m7"
    " alice@laptop"
)
ED25519_BODY = ED25519.split()[1]

RSA = (
    "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQC/1Lm2P/VhakJBE282oU2vNVPU1keQK0BaBU+p"
    "/Dn3qySnvZHvVu+RpcW1Ri+D1a5uBzbAWNRVtAGJj3wYJfAoPEyFrIKCxVfX5tAKTGjYgZ4FJE5K"
    "SpTz0yIn5i/zTg+BJVKfvmakX+3etrJtNIrIBHFWc/3Yu85fyYyBifN/lxqa57tnBOw6cjldTHY4"
    "OS3EUcK3o7eTQm4SzgQWCXE908FyJP4MSRNCwXYbToOeC3vL3dpRRB1nOgtW9sr0qByy3+VpqGlw"
    "MZCRp8g0T5uzB8qnLcdOLUHn1KzjBmOaD9s3YtmqL/1LY/UQ/GFz+YC/T+v+sT/3fnhuHeEQn3lV"
    " bob@pc"
)

ECDSA = (
    "ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBBJFm"
    "On5f27S5peHzAfxaeHqxPWfizOFw1ipwEge9bzwsSt5dZ0VVFK9KLJtouAuqSRSqZIIUAT9kympW"
    "kUTKcg8= carol@pc"
)


def test_ed25519_key_fingerprint():
    line, fp = normalize_pubkey(ED25519)
    assert line.startswith("ssh-ed25519 AAAAC3Nza")
    assert fp.startswith("SHA256:") and len(fp) > 12


def test_fingerprint_matches_ssh_keygen():
    _, fp = normalize_pubkey(ED25519)
    assert fp == "SHA256:H79FsbuCIV33G3QEoCAFgLGCof4G+4kWw9AhXWXJUx8"


@pytest.mark.parametrize(
    "text, fingerprint",
    [
        (RSA, "SHA256:H2GFsnF8VCmLxi7OOSOCuU1pKOl+O4QCrAoE1pXUF5c"),
        (ECDSA, "SHA256:rjxEBxGEv54UhIlD4gXv/ljzaN0TjVOwl1mPsKWPddY"),
    ],
)
def test_supported_key_types_match_ssh_keygen(text, fingerprint):
    line, fp = normalize_pubkey(text)
    assert line == text
    assert fp == fingerprint


def test_fingerprint_has_no_base64_padding():
    _, fp = normalize_pubkey(ECDSA)
    assert "=" not in fp


def test_line_keeps_type_body_and_comment():
    assert normalize_pubkey(ED25519) == (
        ED25519,
        "SHA256:H79FsbuCIV33G3QEoCAFgLGCof4G+4kWw9AhXWXJUx8",
    )


def test_comment_is_optional():
    text = f"ssh-ed25519 {ED25519_BODY}"
    assert normalize_pubkey(text)[0] == text


def test_whitespace_is_normalized():
    text = f"ssh-ed25519   {ED25519_BODY}   alice@laptop"
    assert normalize_pubkey(text)[0] == ED25519


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "ssh-rsa not-base64",
        "hello world",
        "ssh-rsa AAAA",
        "ssh-dss " + ED25519_BODY,
        "ssh-rsa " + ED25519_BODY,
        "ssh-ed25519 " + ED25519_BODY + "\n",
        "ssh-ed25519 " + ED25519_BODY + " ali\nce",
        "ssh-ed25519 " + ED25519_BODY + "\r\n",
        "ssh-ed25519 " + ED25519_BODY + " ali\tce",
        "ssh-ed25519 " + ED25519_BODY + " ali\x00ce",
        "ssh-ed25519 " + ED25519_BODY + " ali\x7fce",
    ],
)
def test_bad_keys_rejected(bad):
    with pytest.raises(ValueError):
        normalize_pubkey(bad)


def test_oversized_key_rejected():
    huge = f"ssh-ed25519 {ED25519_BODY} " + ("a" * 9000)
    with pytest.raises(ValueError, match="too long"):
        normalize_pubkey(huge)
