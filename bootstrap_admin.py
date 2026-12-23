"""
bootstrap_admin.py

Secure one-time CLI command to create the first administrator account
for SQLBench-OpenEnv.

Usage (interactive — recommended):
    python bootstrap_admin.py --username admin --email admin@example.com

Usage (non-interactive / piped password from secret manager):
    printf '%s\\n' "$ADMIN_PASSWORD" | python bootstrap_admin.py \\
        --username admin --email admin@example.com --password-stdin

Passwords are never accepted as command-line arguments and never printed.
"""

import argparse
import getpass
import sys

from auth import create_initial_admin
from benchmark.models import User
from database import SessionLocal, init_db


def _prompt_password() -> str:
    password = getpass.getpass("Admin password (min 8 chars): ")
    confirm = getpass.getpass("Confirm admin password: ")
    if password != confirm:
        raise ValueError("Passwords do not match.")
    return password


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Create the initial administrator account for SQLBench-OpenEnv."
    )
    parser.add_argument(
        "--username",
        help="Administrator username (3-64 alphanumeric/._- chars).",
    )
    parser.add_argument(
        "--email",
        help="Administrator email address.",
    )
    parser.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read password from stdin (first line) for non-interactive setup.",
    )
    args = parser.parse_args(argv)

    init_db()
    db = SessionLocal()
    try:
        if db.query(User).filter(User.is_admin.is_(True)).first() is not None:
            print("Error: An administrator account already exists.", file=sys.stderr)
            return 1

        username = args.username or input("Admin username: ").strip()
        email = args.email or input("Admin email: ").strip()

        if args.password_stdin:
            password = sys.stdin.readline().rstrip("\r\n")
            if not password:
                print("Error: No password provided on stdin.", file=sys.stderr)
                return 1
        else:
            password = _prompt_password()

        admin = create_initial_admin(
            db=db,
            username=username,
            email=email,
            password=password,
        )
        print(f"Administrator account '{admin.username}' created successfully.")
        return 0
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except Exception:
        print("Error: Failed to create administrator account.", file=sys.stderr)
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
