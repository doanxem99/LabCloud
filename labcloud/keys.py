import base64
import binascii
import hashlib
import re
import struct

KEY_TYPES = frozenset({"ssh-ed25519", "ssh-rsa", "ecdsa-sha2-nistp256"})
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
MAX_PUBKEY_LEN = 8192


_BLOB_FIELDS = {
    "ssh-ed25519": 2,
    "ssh-rsa": 3,
    "ecdsa-sha2-nistp256": 3,
}


def _check_blob(key_type: str, blob: bytes) -> None:
    if len(blob) < 4:
        raise ValueError("public key body is truncated")
    (length,) = struct.unpack(">I", blob[:4])
    end = 4 + length
    if end > len(blob):
        raise ValueError("public key body is truncated")
    if blob[4:end].decode("ascii", "replace") != key_type:
        raise ValueError("public key type does not match its body")
    if end == len(blob):
        raise ValueError("public key body has no key data")
    offset = end
    fields = 1
    while offset < len(blob):
        if offset + 4 > len(blob):
            raise ValueError("public key body has trailing bytes")
        (length,) = struct.unpack(">I", blob[offset : offset + 4])
        offset += 4
        if offset + length > len(blob):
            raise ValueError("public key body is truncated")
        offset += length
        fields += 1
    if fields != _BLOB_FIELDS[key_type]:
        raise ValueError("public key body has trailing bytes")


def normalize_pubkey(text: str) -> tuple[str, str]:
    if len(text) > MAX_PUBKEY_LEN:
        raise ValueError("public key is too long")
    if not text or CONTROL_RE.search(text):
        raise ValueError("public key must be one line without control characters")
    parts = text.split()
    if len(parts) < 2:
        raise ValueError("public key needs a type and a base64 body")
    key_type = parts[0]
    body = parts[1]
    comment = " ".join(parts[2:])
    if key_type not in KEY_TYPES:
        raise ValueError(f"unsupported key type: {key_type}")
    try:
        blob = base64.b64decode(body, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("public key body is not valid base64") from None
    _check_blob(key_type, blob)
    digest = hashlib.sha256(blob).digest()
    fingerprint = "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")
    line = f"{key_type} {body}" + (f" {comment}" if comment else "")
    return line, fingerprint
