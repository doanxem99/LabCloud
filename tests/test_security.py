from labcloud.security import (
    LoginLimiter,
    decode_session,
    encode_session,
    hash_password,
    new_csrf_token,
    verify_password,
)

MAX_AGE = 86400


def test_password_roundtrip():
    h = hash_password("hunter2")
    assert h != "hunter2" and verify_password("hunter2", h)
    assert not verify_password("wrong", h)


def test_password_hash_is_argon2id_with_salt():
    first = hash_password("hunter2")
    second = hash_password("hunter2")
    assert first.startswith("$argon2id$")
    assert first != second


def test_verify_password_rejects_garbage_hash():
    assert not verify_password("hunter2", "not-a-hash")
    assert not verify_password("hunter2", "")


def test_session_roundtrip_and_expiry():
    t = encode_session("secret", 7, "csrf", now=1000)
    assert decode_session("secret", t, now=1001) == {"uid": 7, "csrf": "csrf", "epoch": 0}
    assert decode_session("secret", t, now=1000 + 86401) is None
    assert decode_session("other", t, now=1001) is None


def test_session_expiry_boundary():
    t = encode_session("secret", 7, "csrf", now=1000)
    assert decode_session("secret", t, now=1000 + MAX_AGE) is not None
    assert decode_session("secret", t, now=1000 + MAX_AGE + 1) is None


def test_session_custom_max_age():
    t = encode_session("secret", 7, "csrf", now=1000)
    assert decode_session("secret", t, max_age_s=10, now=1011) is None
    assert decode_session("secret", t, max_age_s=10, now=1010) is not None


def test_session_rejects_tampered_and_garbage_tokens():
    t = encode_session("secret", 7, "csrf", now=1000)
    assert decode_session("secret", t[:-2] + "AA", now=1001) is None
    assert decode_session("secret", "garbage", now=1001) is None
    assert decode_session("secret", "", now=1001) is None


def test_session_roundtrip_uses_wall_clock_by_default():
    t = encode_session("secret", 3, "csrf")
    assert decode_session("secret", t) == {"uid": 3, "csrf": "csrf", "epoch": 0}


def test_session_tokens_differ_for_different_users():
    a = encode_session("secret", 1, "csrf", now=1000)
    b = encode_session("secret", 2, "csrf", now=1000)
    assert a != b


def test_csrf_tokens_are_unique_and_long():
    tokens = {new_csrf_token() for _ in range(20)}
    assert len(tokens) == 20
    assert all(len(t) >= 32 for t in tokens)


def test_limiter_blocks_after_five_failures():
    lim = LoginLimiter()
    for _ in range(4):
        lim.fail("1.2.3.4:admin", 100)
        assert lim.allow("1.2.3.4:admin", 100)
    lim.fail("1.2.3.4:admin", 100)
    assert not lim.allow("1.2.3.4:admin", 100)
    assert lim.allow("1.2.3.4:admin", 100 + 301)


def test_limiter_success_resets_key():
    lim = LoginLimiter()
    for _ in range(4):
        lim.fail("key", 0)
    lim.reset("key")
    for _ in range(4):
        lim.fail("key", 0)
    assert lim.allow("key", 0)


def test_limiter_keys_are_independent():
    lim = LoginLimiter()
    for _ in range(5):
        lim.fail("a", 10)
    assert not lim.allow("a", 10)
    assert lim.allow("b", 10)


def test_limiter_only_counts_failures_inside_window():
    lim = LoginLimiter()
    lim.fail("key", 0)
    for _ in range(4):
        lim.fail("key", 400)
    assert lim.allow("key", 400)
    lim.fail("key", 400)
    assert not lim.allow("key", 400)


def test_session_carries_epoch_with_zero_default():
    t0 = encode_session("secret", 7, "csrf", now=1000)
    assert decode_session("secret", t0, now=1001) == {"uid": 7, "csrf": "csrf", "epoch": 0}
    t3 = encode_session("secret", 7, "csrf", now=1000, epoch=3)
    assert decode_session("secret", t3, now=1001) == {"uid": 7, "csrf": "csrf", "epoch": 3}
