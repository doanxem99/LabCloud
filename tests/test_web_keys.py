from conftest import TEST_PUBKEY, csrf, login

SECOND_PUBKEY = (
    "ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBBJFm"
    "On5f27S5peHzAfxaeHqxPWfizOFw1ipwEge9bzwsSt5dZ0VVFK9KLJtouAuqSRSqZIIUAT9kympW"
    "kUTKcg8= carol@pc"
)


def test_add_list_and_delete_ssh_key(client, normal_user, conn):
    login(client, "alice")
    page = client.get("/account/keys")
    assert page.status_code == 200
    assert "existing machines keep this key until deleted" in page.text.lower()

    r = client.post(
        "/account/keys",
        data={"name": "Laptop", "pubkey": TEST_PUBKEY, "csrf": csrf(client)},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"].startswith("/account/keys?flash=")

    listed = client.get("/account/keys").text
    assert "Laptop" in listed and "SHA256:" in listed
    key_id = conn.execute("SELECT id FROM ssh_keys").fetchone()["id"]

    del_r = client.post(
        f"/account/keys/{key_id}/delete",
        data={"csrf": csrf(client)},
        follow_redirects=False,
    )
    assert del_r.status_code == 303
    assert "Laptop" not in client.get("/account/keys").text


def test_duplicate_key_per_user_rejected_but_other_user_allowed(
    client, seeded_user, normal_user
):
    login(client, "alice")
    token = csrf(client)
    assert (
        client.post(
            "/account/keys",
            data={"name": "k1", "pubkey": TEST_PUBKEY, "csrf": token},
            follow_redirects=False,
        ).status_code
        == 303
    )
    dup = client.post(
        "/account/keys",
        data={"name": "k2", "pubkey": TEST_PUBKEY, "csrf": token},
    )
    assert dup.status_code == 400 and "already added" in dup.text.lower()

    client.post("/logout", data={"csrf": token})
    login(client, "admin")
    assert (
        client.post(
            "/account/keys",
            data={"name": "admin-k", "pubkey": TEST_PUBKEY, "csrf": csrf(client)},
            follow_redirects=False,
        ).status_code
        == 303
    )


def test_user_cannot_see_or_delete_another_users_key(
    client, seeded_user, normal_user, conn
):
    login(client, "admin")
    client.post(
        "/account/keys",
        data={"name": "admin-secret-key", "pubkey": SECOND_PUBKEY, "csrf": csrf(client)},
    )
    admin_key_id = conn.execute(
        "SELECT id FROM ssh_keys WHERE user_id = ?", (seeded_user,)
    ).fetchone()["id"]
    client.post("/logout", data={"csrf": csrf(client)})

    login(client, "alice")
    assert "admin-secret-key" not in client.get("/account/keys").text
    r = client.post(
        f"/account/keys/{admin_key_id}/delete",
        data={"csrf": csrf(client)},
    )
    assert r.status_code == 404
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM ssh_keys WHERE id = ?", (admin_key_id,)
        ).fetchone()[0]
        == 1
    )
