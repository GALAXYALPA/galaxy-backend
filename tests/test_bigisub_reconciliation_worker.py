from __future__ import annotations

from datetime import datetime, timezone
import json
from unittest.mock import patch

from app.api.v1.routes.admin_bigisub import admin_get_bigisub_reconciliation_worker
from app.core.config import Settings
from scripts.run_bigisub_reconciliation_worker import publish_heartbeat, run_cycle


class RedisCapture:
    def __init__(self):
        self.value = None
        self.options = None

    def set(self, key, value, **options):
        self.value = (key, value)
        self.options = options


def test_worker_is_disabled_by_default_and_interval_is_bounded():
    assert Settings(_env_file=None).BIGISUB_RECONCILIATION_WORKER_ENABLED is False
    assert Settings(_env_file=None).BIGISUB_RECONCILIATION_INTERVAL_SECONDS == 300


def test_cycle_emits_aggregate_only_heartbeat():
    published = []
    result = run_cycle(
        lambda: {
            "status": "ok", "checked": 4, "fulfilled": 2, "refunded": 1,
            "pending": 1, "customer_id": "private", "reference": "private",
        },
        published.append,
    )
    assert result["cycle_status"] == "ok"
    assert result["checked"] == 4
    assert result["fulfilled"] == 2
    assert result["refunded"] == 1
    assert result["pending"] == 1
    assert "customer_id" not in result and "reference" not in result
    assert published == [result]


def test_cycle_failure_is_sanitized_and_remains_visible():
    published = []

    def fail():
        raise RuntimeError("provider URL and credential must never be copied")

    result = run_cycle(fail, published.append)
    assert result["cycle_status"] == "error"
    assert result["error_type"] == "RuntimeError"
    assert "provider URL" not in str(result)
    assert published == [result]


def test_heartbeat_uses_shared_key_and_expiring_ttl():
    client = RedisCapture()
    event = {
        "checked_at": "2026-12-29T00:00:00+00:00", "cycle_status": "ok",
        "checked": 1, "fulfilled": 1, "refunded": 0, "pending": 0,
        "error_type": "must not be persisted",
    }
    publish_heartbeat(client, event, 300)
    assert client.value[0] == "alpa:worker:bigisub-utility-reconciliation:heartbeat:v1"
    assert client.options == {"ex": 900}
    assert "must not be persisted" not in client.value[1]


def test_heartbeat_ttl_has_safe_minimum():
    client = RedisCapture()
    publish_heartbeat(client, {"checked_at": "x", "cycle_status": "ok"}, 30)
    assert client.options == {"ex": 90}


def test_admin_worker_status_exposes_only_sanitized_heartbeat_fields():
    class RedisRead:
        def get(self, _key):
            return json.dumps({
                "checked_at": datetime.now(timezone.utc).isoformat(),
                "cycle_status": "ok", "checked": 2, "fulfilled": 1,
                "refunded": 0, "pending": 1, "provider_url": "private",
            })

        def close(self):
            pass

    with patch("redis.Redis.from_url", return_value=RedisRead()):
        response = admin_get_bigisub_reconciliation_worker(admin=None)
    assert response["status"] == "disabled"
    assert response["heartbeat"]["checked"] == 2
    assert "provider_url" not in response["heartbeat"]

