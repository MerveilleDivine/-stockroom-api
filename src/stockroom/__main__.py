import argparse
import getpass
import json
import os

from . import auth
from .database import connect
from .migration import require_current_schema, upgrade
from .reconciliation import discrepancies, MAX_DISCREPANCIES
from .service import DomainError
from .worker import expire_due, MAX_BATCH


def main():
    parser = argparse.ArgumentParser(prog="python -m stockroom")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate", help="Apply versioned migrations")
    commands.add_parser("reconcile", help="Check inventory balances without changing data")
    cleanup = commands.add_parser("cleanup", help="Remove a bounded batch of expired sessions and old rate counters")
    cleanup.add_argument("--limit", type=int, default=auth.CLEANUP_LIMIT, choices=range(1, auth.CLEANUP_LIMIT + 1), metavar="1-1000")
    expiry = commands.add_parser("expire-reservations", help="Release a bounded batch of overdue reservations")
    expiry.add_argument("--limit", type=int, default=MAX_BATCH, choices=range(1, MAX_BATCH + 1), metavar="1-100")
    admin = commands.add_parser("create-admin", help="Provision an administrator locally")
    admin.add_argument("email")
    customer = commands.add_parser("create-customer", help="Provision a customer locally")
    customer.add_argument("email")
    args = parser.parse_args()
    engine, sessions = connect(os.getenv("DATABASE_URL", "sqlite:///stockroom.db"))
    try:
        if args.command == "migrate":
            upgrade(engine)
            print("Database migrations applied.")
        elif args.command == "reconcile":
            require_current_schema(engine)
            with sessions() as db:
                issues = discrepancies(db)
            print(json.dumps({"discrepancies": issues, "limit": MAX_DISCREPANCIES}))
            if issues:
                raise SystemExit(1)
        elif args.command == "cleanup":
            require_current_schema(engine)
            with sessions() as db:
                sessions_removed, counters_removed = auth.cleanup(db, limit=args.limit)
            print(f"Removed {sessions_removed} sessions and {counters_removed} counters.")
        elif args.command == "expire-reservations":
            require_current_schema(engine)
            print(f"Expired {expire_due(sessions, args.limit)} reservations.")
        else:
            require_current_schema(engine)
            password = getpass.getpass("Password (at least 12 characters): ")
            if password != getpass.getpass("Confirm password: "):
                parser.error("Passwords do not match")
            with sessions() as db:
                role = "admin" if args.command == "create-admin" else "customer"
                user = auth.create_user(db, args.email, password, role=role)
            print(f"{role.capitalize()} created: {user.email}")
    except DomainError as exc:
        parser.error(exc.code)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
