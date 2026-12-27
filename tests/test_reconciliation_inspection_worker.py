import unittest
from unittest.mock import patch

from scripts.run_reconciliation_inspection_worker import inspect_once, run_cycle, run_forever


class _FakeLockConnection:
    dialect = type("Dialect", (), {"name": "postgresql"})()

    def __init__(self, acquired=True):
        self.acquired = acquired
        self.events = []

    def scalar(self, statement, parameters=None):
        sql = str(statement)
        if "pg_try_advisory_lock" in sql:
            self.events.append("lock")
            return self.acquired
        if "pg_advisory_unlock" in sql:
            self.events.append("unlock")
            return True
        raise AssertionError("Unexpected SQL statement.")

    def commit(self):
        self.events.append("commit")

    def close(self):
        self.events.append("close")


class _FakeReadConnection:
    dialect = type("Dialect", (), {"name": "postgresql"})()

    def __init__(self, events):
        self.events = events

    def __enter__(self):
        self.events.append("read_connection_open")
        return self

    def __exit__(self, *_args):
        self.events.append("read_connection_close")

    def exec_driver_sql(self, statement):
        self.events.append(statement)

    def rollback(self):
        self.events.append("rollback")


class ReconciliationInspectionWorkerTests(unittest.TestCase):
    def test_inspection_uses_a_lock_and_read_only_transaction(self):
        lock_connection = _FakeLockConnection()
        events = lock_connection.events
        read_connection = _FakeReadConnection(events)
        connections = iter((lock_connection, read_connection))

        with patch("scripts.run_reconciliation_inspection_worker.readiness"), \
                patch(
                    "scripts.run_reconciliation_inspection_worker.inspect_reconciliation",
                    return_value={"safe_counts": [{"status": "pending", "count": 1}]},
                ):
            result = inspect_once(lambda: next(connections))

        self.assertEqual(result["mode"], "read_only")
        self.assertEqual(events[0], "lock")
        self.assertIn("SET TRANSACTION READ ONLY", events)
        self.assertLess(events.index("SET TRANSACTION READ ONLY"), events.index("rollback"))
        self.assertIn("unlock", events)

    def test_overlapping_worker_exits_without_inspection(self):
        lock_connection = _FakeLockConnection(acquired=False)
        inspected = False

        def inspect():
            nonlocal inspected
            inspected = True

        result = inspect_once(lambda: lock_connection)
        self.assertEqual(result, {"status": "skipped_lock"})
        self.assertFalse(inspected)
        self.assertIn("close", lock_connection.events)

    def test_lock_is_released_after_inspection_error(self):
        lock_connection = _FakeLockConnection()
        connections = iter((lock_connection, _FakeReadConnection(lock_connection.events)))

        with patch("scripts.run_reconciliation_inspection_worker.readiness"), \
                patch(
                    "scripts.run_reconciliation_inspection_worker.inspect_reconciliation",
                    side_effect=ValueError("private exception text"),
                ):
            with self.assertRaisesRegex(ValueError, "private exception text"):
                inspect_once(lambda: next(connections))

        self.assertIn("unlock", lock_connection.events)
        self.assertEqual(lock_connection.events[-1], "close")

    def test_cycle_retries_with_bounded_backoff_and_sanitizes_errors(self):
        attempts = 0
        delays = []

        def inspect():
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise RuntimeError("synthetic private error marker")
            return {"status": "inspection_complete", "mode": "read_only", "tables": {}}

        result = run_cycle(3, inspect=inspect, sleep=delays.append)
        self.assertEqual(result["status"], "inspection_complete")
        self.assertEqual(result["attempt"], 3)
        self.assertEqual(delays, [1, 2])
        self.assertNotIn("synthetic private error marker", str(result))

    def test_failed_cycle_reports_type_without_exception_details(self):
        result = run_cycle(
            2,
            inspect=lambda: (_ for _ in ()).throw(ValueError("customer@example.invalid")),
            sleep=lambda _delay: None,
        )
        self.assertEqual(result["status"], "inspection_failed")
        self.assertEqual(result["error_type"], "ValueError")
        self.assertNotIn("customer@example.invalid", str(result))

    def test_worker_requires_explicit_enable_and_hosted_security(self):
        with patch("scripts.run_reconciliation_inspection_worker.settings.RECONCILIATION_INSPECTION_ENABLED", False):
            with self.assertRaisesRegex(RuntimeError, "disabled"):
                run_forever()

        with patch("scripts.run_reconciliation_inspection_worker.settings.RECONCILIATION_INSPECTION_ENABLED", True), \
                patch("scripts.run_reconciliation_inspection_worker.settings.ALPA_HOSTED_SECURITY", False):
            with self.assertRaisesRegex(RuntimeError, "Hosted security"):
                run_forever()


if __name__ == "__main__":
    unittest.main()
