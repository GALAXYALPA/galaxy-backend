"""Run isolated Phase 2 integration/regression tests with outbound I/O blocked."""
from __future__ import annotations

import ipaddress
import os
from pathlib import Path
import socket
import sys
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url


def _guard_database_target() -> None:
    url = os.environ.get("PHASE2_TEST_DATABASE_URL", "")
    parsed = make_url(url)
    if parsed.host != "127.0.0.1" or not (parsed.database or "").startswith("phase2_test_"):
        raise SystemExit("Refusing test run: DB must be loopback and named phase2_test_*.")
    try:
        expected_host_port = int(os.environ.get("PHASE2_TEST_HOST_PORT", ""))
    except ValueError:
        raise SystemExit("Refusing test run: an explicitly verified local PostgreSQL port is required.") from None
    if parsed.port != expected_host_port or not 1 <= expected_host_port <= 65535:
        raise SystemExit("Refusing test run: URL host port does not match the verified PostgreSQL listener.")
    expected_user = os.environ.get("PHASE2_TEST_DATABASE_USER", "")
    if expected_user not in {"alpa_test", "alpa_local_user"} or parsed.username != expected_user:
        raise SystemExit("Refusing test run: database role is not an approved local integration-test role.")
    if os.environ.get("DATABASE_URL") != url:
        raise SystemExit("Refusing test run: DATABASE_URL must exactly match the isolated test URL.")
    engine = create_engine(url, pool_pre_ping=True, connect_args={"connect_timeout": 5})
    try:
        with engine.connect() as connection:
            row = connection.execute(text("""
                SELECT current_database(), current_user, session_user,
                       host(inet_server_addr()), inet_server_port()
            """)).one()
            if row[0] != parsed.database or row[1] != expected_user or row[2] != expected_user:
                raise SystemExit("Refusing test run: connected PostgreSQL database or role identity did not match.")
            if os.environ.get("PHASE2_TEST_NATIVE_POSTGRES") == "true" and (row[3] != "127.0.0.1" or row[4] != 5432):
                raise SystemExit("Refusing test run: native PostgreSQL server identity was not loopback:5432.")
            if inspect(connection).get_table_names():
                raise SystemExit("Refusing test run: database is not empty before integration initialization.")
    finally:
        engine.dispose()


def _block_non_loopback_connections() -> None:
    """Prevent accidental provider requests while permitting local PostgreSQL."""
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def is_local(address) -> bool:
        if not isinstance(address, tuple) or not address:
            return False
        host = address[0]
        if isinstance(host, str) and host.casefold() == "localhost":
            return True
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return False

    def guarded_connect(sock, address):
        if not is_local(address):
            raise OSError("Test runner blocked a non-loopback network connection.")
        return original_connect(sock, address)

    def guarded_connect_ex(sock, address):
        if not is_local(address):
            raise OSError("Test runner blocked a non-loopback network connection.")
        return original_connect_ex(sock, address)

    socket.socket.connect = guarded_connect
    socket.socket.connect_ex = guarded_connect_ex


def main() -> int:
    _guard_database_target()
    _block_non_loopback_connections()
    repo_root = Path(os.environ.get("ALPA_TEST_PROJECT_ROOT") or Path(__file__).resolve().parents[1]).resolve()
    if not (repo_root / "tests").is_dir() or not (repo_root / "alembic.ini").is_file():
        raise SystemExit("Refusing test run: selected project root is not an ALPA backend checkout.")
    sys.path.insert(0, str(repo_root))
    pattern = os.environ.get("PHASE2_TEST_PATTERN", "test*.py")
    test_name = os.environ.get("PHASE2_TEST_NAME", "")
    excluded = tuple(filter(None, os.environ.get("PHASE2_TEST_EXCLUDE", "").split(",")))
    import pytest

    test_root = repo_root / "tests"
    if pattern == "test_phase2.py":
        targets = [str(test_root / pattern)]
    elif pattern == "test*.py":
        targets = [str(test_root)]
    else:
        raise SystemExit("Refusing test run: unsupported guarded test discovery pattern.")

    args = ["-q", "-ra", "--tb=short", *targets]
    for marker in excluded:
        if marker in {"test_phase2.", "tests.test_phase2.", "tests/test_phase2.py"}:
            args.append(f"--ignore={test_root / 'test_phase2.py'}")
        else:
            raise SystemExit("Refusing test run: unsupported test exclusion marker.")
    if test_name:
        args.extend(["-k", test_name])
    return int(pytest.main(args))


if __name__ == "__main__":
    raise SystemExit(main())
