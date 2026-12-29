from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from scripts import run_phase2_tests


class _Result:
    def __init__(self, row):
        self.row = row

    def one(self):
        return self.row


class _Connection:
    def __init__(self, row):
        self.row = row

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, _statement):
        return _Result(self.row)


class _Engine:
    def __init__(self, row):
        self.row = row

    def connect(self):
        return _Connection(self.row)

    def dispose(self):
        pass


class _Inspector:
    def get_table_names(self):
        return []


class Phase2RunnerDatabaseGuardTests(unittest.TestCase):
    def setUp(self):
        self.database = "phase2_test_0123456789abcdef0123456789abcdef"
        self.url = (
            "postgresql+psycopg2://alpa_local_user:synthetic@127.0.0.1:5432/"
            + self.database
        )
        self.environment = patch.dict(
            os.environ,
            {
                "DATABASE_URL": self.url,
                "PHASE2_TEST_DATABASE_URL": self.url,
                "PHASE2_TEST_DATABASE_USER": "alpa_local_user",
                "PHASE2_TEST_HOST_PORT": "5432",
                "PHASE2_TEST_NATIVE_POSTGRES": "true",
            },
            clear=True,
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def _allow_identity(self, row):
        engine = _Engine(row)
        with (
            patch.object(run_phase2_tests, "create_engine", return_value=engine),
            patch.object(run_phase2_tests, "inspect", return_value=_Inspector()),
        ):
            run_phase2_tests._guard_database_target()

    def test_accepts_empty_phase2_database_on_native_loopback_identity(self):
        self._allow_identity(
            (self.database, "alpa_local_user", "alpa_local_user", "127.0.0.1", 5432)
        )

    def test_rejects_non_loopback_database_url_before_connecting(self):
        external_url = self.url.replace("127.0.0.1", "10.0.0.5")
        os.environ["DATABASE_URL"] = external_url
        os.environ["PHASE2_TEST_DATABASE_URL"] = external_url
        with patch.object(run_phase2_tests, "create_engine") as create_engine:
            with self.assertRaises(SystemExit):
                run_phase2_tests._guard_database_target()
            create_engine.assert_not_called()

    def test_rejects_database_without_phase2_test_prefix(self):
        other_url = self.url.replace(self.database, "alpa_galaxy_local")
        os.environ["DATABASE_URL"] = other_url
        os.environ["PHASE2_TEST_DATABASE_URL"] = other_url
        with self.assertRaises(SystemExit):
            run_phase2_tests._guard_database_target()

    def test_rejects_unverified_client_port(self):
        other_url = self.url.replace(":5432/", ":5433/")
        os.environ["DATABASE_URL"] = other_url
        os.environ["PHASE2_TEST_DATABASE_URL"] = other_url
        with self.assertRaises(SystemExit):
            run_phase2_tests._guard_database_target()

    def test_rejects_nonapproved_database_role(self):
        os.environ["PHASE2_TEST_DATABASE_USER"] = "postgres"
        with self.assertRaises(SystemExit):
            run_phase2_tests._guard_database_target()

    def test_rejects_server_identity_mismatch(self):
        engine = _Engine(
            (self.database, "alpa_local_user", "alpa_local_user", "192.168.1.20", 5432)
        )
        with (
            patch.object(run_phase2_tests, "create_engine", return_value=engine),
            patch.object(run_phase2_tests, "inspect", return_value=_Inspector()),
        ):
            with self.assertRaises(SystemExit):
                run_phase2_tests._guard_database_target()


if __name__ == "__main__":
    unittest.main()
