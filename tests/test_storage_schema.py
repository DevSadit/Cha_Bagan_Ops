import sqlite3

from chabagan.adapters.sqlite_store import SqliteStore


def test_plans_actions_and_idempotency_schema_survives_reopen(tmp_path):
    path = tmp_path / "platform.db"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE incidents (id TEXT PRIMARY KEY, dataset_id TEXT, scenario TEXT, service TEXT, status TEXT, "
            "severity TEXT, created_at TEXT, updated_at TEXT, data_json TEXT)"
        )
        connection.execute(
            "INSERT INTO incidents (id, scenario, data_json) VALUES (?, ?, ?)",
            ("INC-OLD", "A", '{"history":"kept"}'),
        )

    SqliteStore(path)

    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT data_json FROM incidents WHERE id = 'INC-OLD'").fetchone() == (
            '{"history":"kept"}',
        )
        expected = {
            "plans": {"id", "incident_id", "status", "created_at", "data_json"},
            "actions": {"id", "incident_id", "plan_id", "action_type", "status", "idempotency_key", "created_at", "data_json"},
            "idempotency_keys": {"key", "request_hash", "action_id", "outcome_json", "created_at"},
        }
        for table, columns in expected.items():
            actual = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            assert columns <= actual

        connection.execute(
            "INSERT INTO plans (id, incident_id, status, created_at, data_json) VALUES (?, ?, ?, ?, ?)",
            ("PLAN-1", "INC-1", "proposed", "2026-12-04T00:00:00Z", "{}"),
        )
        connection.execute(
            "INSERT INTO actions (id, incident_id, plan_id, action_type, status, idempotency_key, created_at, data_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("ACT-1", "INC-1", "PLAN-1", "retry", "pending", "KEY-1", "2026-12-04T00:00:00Z", "{}"),
        )
        connection.execute(
            "INSERT INTO idempotency_keys (key, request_hash, action_id, outcome_json, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ("KEY-1", "hash", "ACT-1", None, "2026-12-04T00:00:00Z"),
        )

    SqliteStore(path)
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT id FROM plans").fetchone() == ("PLAN-1",)
        assert connection.execute("SELECT idempotency_key FROM actions").fetchone() == ("KEY-1",)
        assert connection.execute("SELECT action_id FROM idempotency_keys").fetchone() == ("ACT-1",)
