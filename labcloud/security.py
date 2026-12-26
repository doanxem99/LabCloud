import secrets
import string
import threading
import time

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from itsdangerous import BadSignature, SignatureExpired, TimestampSigner, URLSafeTimedSerializer

SESSION_MAX_AGE_S = 86400
SESSION_SALT = "labcloud-session"
MIN_PASSWORD_LEN = 12
OTP_LENGTH = 20
OTP_ALPHABET = string.ascii_letters + string.digits


def generate_one_time_password(length: int = OTP_LENGTH) -> str:
    return "".join(secrets.choice(OTP_ALPHABET) for _ in range(length))

_hasher = PasswordHasher()
_hash_slots = threading.BoundedSemaphore(4)


def hash_password(password: str) -> str:
    with _hash_slots:
        return _hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        with _hash_slots:
            return _hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def new_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def _serializer(secret: str, now: int | None):
    # itsdangerous reads the wall clock; tests need a fixed clock, so inject it.
    class _Signer(TimestampSigner):
        def get_timestamp(self) -> int:
            return int(time.time()) if now is None else now

    return URLSafeTimedSerializer(secret, salt=SESSION_SALT, signer=_Signer)


def encode_session(
    secret: str,
    user_id: int,
    csrf: str,
    now: int | None = None,
    *,
    epoch: int = 0,
) -> str:
    return _serializer(secret, now).dumps({"uid": user_id, "csrf": csrf, "epoch": epoch})


def decode_session(
    secret: str,
    token: str,
    max_age_s: int = SESSION_MAX_AGE_S,
    now: int | None = None,
) -> dict | None:
    try:
        data = _serializer(secret, now).loads(token, max_age=max_age_s)
    except (BadSignature, SignatureExpired):
        return None
    if not isinstance(data, dict) or "uid" not in data or "csrf" not in data:
        return None
    epoch = data.get("epoch", 0)
    if not isinstance(epoch, int):
        return None
    return {"uid": data["uid"], "csrf": data["csrf"], "epoch": epoch}


class LoginLimiter:
    LIMIT = 5
    WINDOW_S = 300

    def __init__(self) -> None:
        self._fails: dict[str, list[int]] = {}

    def _recent(self, key: str, now: int) -> list[int]:
        cutoff = now - self.WINDOW_S
        recent = [t for t in self._fails.get(key, ()) if t > cutoff]
        if recent:
            self._fails[key] = recent
        else:
            # shortcut: stale keys are dropped only when touched again, upgrade if keys grow unbounded
            self._fails.pop(key, None)
        return recent

    def allow(self, key: str, now: int) -> bool:
        return len(self._recent(key, now)) < self.LIMIT

    def fail(self, key: str, now: int) -> None:
        self._recent(key, now)
        self._fails.setdefault(key, []).append(now)

    def reset(self, key: str) -> None:
        self._fails.pop(key, None)
