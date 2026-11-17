"""Command line entrypoint: schema init and seeded users."""

import argparse
import getpass
import os
import sys

from labcloud.config import load_settings
from labcloud.db import connect, init_db
from labcloud.repo import create_user, get_user_by_username
from labcloud.security import hash_password
from labcloud.validate import validate_username

MIN_ADMIN_PASSWORD = 8
TEST_USER_PASSWORD = "labcloud-test"


class SeedError(ValueError):
    """A seed would collide with an existing username, so nothing was created."""


def seed_admin(conn, username: str, password: str) -> int:
    username = validate_username(username)
    if len(password) < MIN_ADMIN_PASSWORD:
        raise ValueError(f"admin password must be at least {MIN_ADMIN_PASSWORD} characters")
    if get_user_by_username(conn, username) is not None:
        raise SeedError(f"user {username!r} already exists")
    return create_user(conn, username, hash_password(password), role="admin")


def _fake_usernames(count: int) -> list[str]:
    return [f"test{i}" for i in range(1, count + 1)]


def seed_fake_users(conn, count: int, password: str = TEST_USER_PASSWORD) -> list[int]:
    usernames = _fake_usernames(count)
    existing = [name for name in usernames if get_user_by_username(conn, name) is not None]
    if existing:
        raise SeedError(f"users already exist: {', '.join(existing)}")
    # one hash for all: the shared password is printed by the CLI anyway
    password_hash = hash_password(password)
    return [create_user(conn, name, password_hash, role="user") for name in usernames]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m labcloud.cli",
        description="Initialise the LabCloud database and seed users.",
    )
    subcommands = parser.add_subparsers(dest="command", required=True)
    subcommands.add_parser("init-db", help="create the database schema")
    admin = subcommands.add_parser("seed-admin", help="create an admin user")
    admin.add_argument("--username", default="admin")
    users = subcommands.add_parser("seed-users", help="create fake test users")
    users.add_argument("--count", type=int, default=3)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    conn = None
    try:
        settings = load_settings()
        conn = connect(settings.db_path)
        init_db(conn)
        if args.command == "init-db":
            print(f"initialised {settings.db_path}")
        elif args.command == "seed-admin":
            password = os.environ.get("LABCLOUD_ADMIN_PASSWORD")
            if not password:
                try:
                    password = getpass.getpass("Admin password: ")
                except (EOFError, KeyboardInterrupt):
                    print("error: admin password required", file=sys.stderr)
                    return 1
            user_id = seed_admin(conn, args.username, password)
            print(f"created admin {args.username!r} (id {user_id})")
        else:
            ids = seed_fake_users(conn, args.count)
            print(f"created {len(ids)} test users with password {TEST_USER_PASSWORD!r}")
            for name in _fake_usernames(args.count):
                print(name)
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        if conn is not None:
            conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
