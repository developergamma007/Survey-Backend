#!/usr/bin/env python3
"""Print a bcrypt hash for PLATFORM_ADMIN_PASSWORD_HASH (never commit the plain password)."""
import getpass
import sys

import bcrypt


def main() -> int:
    if len(sys.argv) > 1:
        password = sys.argv[1]
    else:
        password = getpass.getpass("New platform admin password: ")
        confirm = getpass.getpass("Confirm password: ")
        if password != confirm:
            print("Passwords do not match.", file=sys.stderr)
            return 1
    if len(password) < 10:
        print("Use at least 10 characters.", file=sys.stderr)
        return 1
    hashed = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
    print("\nAdd to Survey-Backend .env on the server (do not commit .env):\n")
    print("PLATFORM_ADMIN_USERNAME=your-new-admin@your-domain.example")
    print(f"PLATFORM_ADMIN_PASSWORD_HASH={hashed}")
    print("PLATFORM_ADMIN_ENABLE_LEGACY=false")
    print("\nRestart the backend (pm2) after saving .env.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())