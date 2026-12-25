#!/usr/bin/env python3
"""Validate required production secrets without ever printing their values."""

from pathlib import Path
import sys

from cryptography.fernet import Fernet


ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = ROOT / ".env"
REQUIRED = (
    "POSTGRES_PASSWORD",
    "SECRET_KEY",
    "CHAT_KEY_ENCRYPTION_KEY",
    "PASSWORD_VAULT_KEY",
)


def load_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        values[name.strip()] = value.strip().strip("\"'")
    return values


def main() -> int:
    if not ENV_FILE.is_file():
        print("FAIL: .env is missing; copy .env.example and fill secrets using a secure method.", file=sys.stderr)
        return 1
    if ENV_FILE.stat().st_mode & 0o077:
        print("FAIL: .env permissions are too broad; run chmod 600 .env.", file=sys.stderr)
        return 1

    values = load_env(ENV_FILE)
    missing = [name for name in REQUIRED if not values.get(name)]
    if missing:
        print("FAIL: missing required .env variables: " + ", ".join(missing), file=sys.stderr)
        return 1

    for name in ("CHAT_KEY_ENCRYPTION_KEY", "PASSWORD_VAULT_KEY"):
        try:
            Fernet(values[name].encode("ascii"))
        except (ValueError, UnicodeEncodeError):
            print(f"FAIL: {name} is not a valid Fernet key; do not replace it blindly.", file=sys.stderr)
            return 1

    if values.get("POSTGRES_DB", "it_inventory") != "it_inventory":
        print("FAIL: POSTGRES_DB must be it_inventory for this Compose configuration.", file=sys.stderr)
        return 1

    print("OK: required production variables exist, .env permissions are restricted, and chat key format is valid.")
    print("Keep CHAT_KEY_ENCRYPTION_KEY unchanged and retain a separate protected backup of it.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())