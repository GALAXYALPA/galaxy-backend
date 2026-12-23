"""Run isolated Phase 2 integration/regression tests with outbound I/O blocked."""
from __future__ import annotations

import ipaddress
import os
from pathlib import Path
import socket
import sys
import unittest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url


def _guard_database_target() -> None:
    url = os.environ.get("PHASE2_TEST_DATABASE_URL", "")
    parsed = make_url(url)
    if parsed.host != "127.0.0.1" or not (parsed.database or "").startswith("phase2_test_"):
        raise SystemExit("Refusing test run: DB must be loopback and named phase2_test_*.")
    if os.environ.get("DATABASE_URL") != url:
        raise SystemExit("Refusing test run: DATABASE_URL must exactly match the isolated test URL.")
    engine = create_engine(url, pool_pre_ping=True, connect_args={"connect_timeout": 5})
    try:
        with engine.connect() as connection:
            row = connection.execute(text("""
                SELECT current_database(), current_user, session_user,
                       host(inet_server_addr()), inet_server_port()
            """)).one()
            if row[0] != parsed.database or row[1] != "alpa_test" or row[2] != "alpa_test":
                raise SystemExit("Refusing test run: connected PostgreSQL database or role identity did not match.")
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


def _filter_suite(suite: unittest.TestSuite, text: str, excluded: tuple[str, ...]) -> unittest.TestSuite:
    result = unittest.TestSuite()
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            nested = _filter_suite(item, text, excluded)
            if nested.countTestCases():
                result.addTests(nested)
        else:
            identifier = item.id().casefold()
            if any(marker.casefold() in identifier for marker in excluded):
                continue
            if not text or text.casefold() in identifier:
                result.addTest(item)
    return result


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
    suite = unittest.TestLoader().discover("tests", pattern=pattern, top_level_dir="tests")
    suite = _filter_suite(suite, test_name, excluded)
    if not suite.countTestCases():
        print("No tests matched the requested Phase 2 selection.", file=sys.stderr)
        return 2
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
