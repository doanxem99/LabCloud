from conftest import make_machine
from labcloud.repo import consume_console_token, create_console_token


def test_console_token_single_use(conn, user_id, machine_id):
    token = create_console_token(conn, machine_id=machine_id, user_id=user_id, now=100)
    assert consume_console_token(conn, token, machine_id, user_id, now=101)
    row = conn.execute("SELECT used_at FROM console_tokens").fetchone()
    assert row["used_at"] == 101
    assert not consume_console_token(conn, token, machine_id, user_id, now=102)


def test_console_token_expiry_and_binding(conn, user_id, machine_id):
    token = create_console_token(conn, machine_id=machine_id, user_id=user_id, now=100)
    assert not consume_console_token(conn, token, machine_id, user_id, now=161)
    assert not consume_console_token(conn, token, machine_id, 999, now=101)


def test_console_token_expiry_boundary_is_exclusive(conn, user_id, machine_id):
    token = create_console_token(conn, machine_id=machine_id, user_id=user_id, now=100)
    assert not consume_console_token(conn, token, machine_id, user_id, now=160)


def test_nothing_plaintext_stored(conn, user_id, machine_id):
    token = create_console_token(conn, machine_id=machine_id, user_id=user_id, now=100)
    row = conn.execute("SELECT token_hash FROM console_tokens").fetchone()
    assert row["token_hash"] != token and len(row["token_hash"]) == 64


def test_console_token_bound_to_machine(conn, user_id, machine_id):
    other, _ = make_machine(conn, user_id, "m2")
    token = create_console_token(conn, machine_id=machine_id, user_id=user_id, now=100)
    assert not consume_console_token(conn, token, other, user_id, now=101)
    assert consume_console_token(conn, token, machine_id, user_id, now=101)


def test_console_token_default_ttl_is_60s(conn, user_id, machine_id):
    create_console_token(conn, machine_id=machine_id, user_id=user_id, now=500)
    row = conn.execute("SELECT created_at, expires_at FROM console_tokens").fetchone()
    assert (row["created_at"], row["expires_at"]) == (500, 560)


def test_console_token_unknown_token_rejected(conn, user_id, machine_id):
    assert not consume_console_token(conn, "nope", machine_id, user_id, now=100)
