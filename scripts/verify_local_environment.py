"""Read-only checks for the isolated local ALPA development environment."""
from __future__ import annotations

import argparse
import ipaddress
from pathlib import Path
import sys

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

# Direct script execution places scripts/ at sys.path[0]. Add the repository
# root explicitly so the existing application package and settings load.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from app.core.config import settings


EXPECTED_HOST = "127.0.0.1"
EXPECTED_PORT = 5432
EXPECTED_DATABASE = "alpa_galaxy_local"
EXPECTED_USER = "alpa_local_user"


class DatabaseIdentityMismatch(Exception):
    pass


class DatabaseUnavailable(Exception):
    pass


def normalize_address(value: object) -> str | None:
    if value is None:
        return None
    try:
        address = ipaddress.ip_address(str(value).strip())
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return str(address.ipv4_mapped)
    return str(address)


def identity_mismatches(database, current_user, session_user, server_address, server_port) -> list[str]:
    actual = {
        "database": str(database) if database is not None else None,
        "username": str(current_user) if current_user is not None else None,
        "session_user": str(session_user) if session_user is not None else None,
        "host": normalize_address(server_address),
        "port": int(server_port) if server_port is not None else None,
    }
    expected = {
        "database": EXPECTED_DATABASE,
        "username": EXPECTED_USER,
        "session_user": EXPECTED_USER,
        "host": EXPECTED_HOST,
        "port": EXPECTED_PORT,
    }
    return [f"{name} expected={expected[name]!r} actual={actual[name]!r}"
            for name in expected if actual[name] != expected[name]]


def verify_database() -> None:
    url = make_url(settings.DATABASE_URL)
    configured_mismatches = []
    for name, expected, actual in (
        ("host", EXPECTED_HOST, url.host),
        ("port", EXPECTED_PORT, url.port),
        ("database", EXPECTED_DATABASE, url.database),
        ("username", EXPECTED_USER, url.username),
    ):
        if actual != expected:
            configured_mismatches.append(f"{name} expected={expected!r} actual={actual!r}")
    if configured_mismatches:
        raise DatabaseIdentityMismatch("Database target rejected: " + "; ".join(configured_mismatches))

    engine = create_engine(
        url,
        pool_pre_ping=True,
        connect_args={"connect_timeout": 4},
    )
    try:
        with engine.connect() as connection:
            with connection.begin():
                connection.execute(text("SET TRANSACTION READ ONLY"))
                current = connection.execute(text(
                    "SELECT current_database(), current_user, session_user, "
                    "host(inet_server_addr()), inet_server_port()"
                )).one()
                mismatches = identity_mismatches(*current)
                if mismatches:
                    raise DatabaseIdentityMismatch("Connected PostgreSQL identity mismatch: " + "; ".join(mismatches))
    except DatabaseIdentityMismatch as exc:
        raise exc
    except SQLAlchemyError:
        raise DatabaseUnavailable(
            "Could not verify the local PostgreSQL database. Confirm PostgreSQL is running and the private password is correct."
        ) from None
    finally:
        engine.dispose()
    print("Read-only PostgreSQL verification passed for alpa_galaxy_local.")


def verify_redis() -> None:
    try:
        from redis import Redis

        Redis.from_url(
            settings.REDIS_URL,
            socket_connect_timeout=2,
            socket_timeout=2,
        ).ping()
    except Exception:
        raise RuntimeError("Could not verify local Redis at 127.0.0.1:6379.") from None
    print("Local Redis connectivity verified.")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--skip-redis", action="store_true", help="Allow REST-only development without Redis.")
    args = parser.parse_args()
    try:
        verify_database()
    except DatabaseIdentityMismatch as exc:
        print(str(exc), file=sys.stderr)
        return 3
    except DatabaseUnavailable as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if not args.skip_redis:
        try:
            verify_redis()
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            return 4
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:
        # Keep connection errors and configuration values out of console logs.
        raise SystemExit("Local environment verification failed; sensitive connection details were suppressed.") from None
