import unittest

from sqlalchemy import create_engine, text

from app.services.reconciliation_inspection import inspect_reconciliation


class ReconciliationInspectionTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite+pysqlite:///:memory:")
        with self.engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TABLE paystack_deposits "
                "(mode TEXT, status TEXT, source TEXT, reference TEXT, amount_kobo INTEGER)"
            )
            connection.exec_driver_sql(
                "CREATE TABLE paystack_withdrawals "
                "(status TEXT, provider_status TEXT, refund_id TEXT, reference TEXT)"
            )
            connection.exec_driver_sql(
                "CREATE TABLE paystack_virtual_accounts "
                "(mode TEXT, status TEXT, consent_version TEXT, number TEXT)"
            )
            connection.exec_driver_sql(
                "CREATE TABLE paystack_events "
                "(mode TEXT, kind TEXT, processed BOOLEAN, reference TEXT)"
            )
            connection.exec_driver_sql(
                "CREATE TABLE utility_intents "
                "(state TEXT, refund_transaction TEXT, recipient TEXT, cost_kobo INTEGER)"
            )
            connection.exec_driver_sql(
                "CREATE TABLE kyc_attempts (environment TEXT, status TEXT, user_id TEXT)"
            )
            connection.exec_driver_sql(
                "CREATE TABLE crypto_exchanges (provider TEXT, status TEXT, user_id TEXT)"
            )
            connection.exec_driver_sql(
                "INSERT INTO paystack_deposits VALUES "
                "('live','pending','checkout','private-ref',150000),"
                "('live','credited','checkout','private-ref-2',150000)"
            )
            connection.exec_driver_sql(
                "INSERT INTO paystack_withdrawals VALUES ('pending','pending',NULL,'private-ref')"
            )
            connection.exec_driver_sql(
                "INSERT INTO paystack_virtual_accounts VALUES ('live','active','paystack-dva-v1','0123456789')"
            )
            connection.exec_driver_sql(
                "INSERT INTO paystack_events VALUES ('live','charge.success',FALSE,'private-ref')"
            )
            connection.exec_driver_sql(
                "INSERT INTO utility_intents VALUES ('uncertain',NULL,'private-recipient',5000)"
            )
            connection.exec_driver_sql(
                "INSERT INTO kyc_attempts VALUES ('live','pending','private-user')"
            )
            connection.exec_driver_sql(
                "INSERT INTO crypto_exchanges VALUES ('changenow','waiting','private-user')"
            )

    def tearDown(self):
        self.engine.dispose()

    def test_inspection_returns_aggregate_status_without_personal_fields(self):
        # The production function requires PostgreSQL. Its SQL is exercised
        # through an equivalent read-only SQLite dialect adapter in this test.
        class PostgreSQLDialectConnection:
            dialect = type("Dialect", (), {"name": "postgresql"})()

            def __init__(self, connection):
                self.connection = connection

            def execute(self, statement):
                return self.connection.execute(statement)

        with self.engine.connect() as raw:
            result = inspect_reconciliation(PostgreSQLDialectConnection(raw))

        self.assertEqual(result["paystack_deposits"], [
            {"mode": "live", "status": "credited", "source": "checkout", "count": 1},
            {"mode": "live", "status": "pending", "source": "checkout", "count": 1},
        ])
        self.assertEqual(result["paystack_webhook_events"][0]["processed"], False)
        self.assertEqual(result["paystack_virtual_accounts"][0]["consent_recorded"], True)
        self.assertEqual(result["bigisub_purchase_intents"][0]["state"], "uncertain")
        serialized = str(result)
        for private_value in ("private-ref", "private-recipient", "private-user", "0123456789", "150000"):
            self.assertNotIn(private_value, serialized)

        with self.engine.connect() as connection:
            self.assertEqual(connection.scalar(text("SELECT count(*) FROM utility_intents")), 1)

    def test_non_postgresql_database_is_rejected(self):
        with self.engine.connect() as connection:
            with self.assertRaisesRegex(RuntimeError, "requires PostgreSQL"):
                inspect_reconciliation(connection)


if __name__ == "__main__":
    unittest.main()
