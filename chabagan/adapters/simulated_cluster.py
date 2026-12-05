"""Remediation port, simulated-cluster adapter (no real Kubernetes, Istio or Argo CD is touched).

Holds the live value of every object/field the platform changed, in the shared store, and applies
each side effect at most once per idempotency key: a replay returns the stored outcome and changes
nothing. A live change to an object owned by a self-healing GitOps controller is reverted, as the
controller would. `open_revert_pr` is simulated as a revert pull request that is approved, merged and
synced by the controller (Checkpoint 3 replaces this with the Git pull-request Saga adapter)."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS cluster_live (target TEXT, field TEXT, value TEXT, updated_at TEXT, updated_by TEXT,
  PRIMARY KEY (target, field));
CREATE TABLE IF NOT EXISTS cluster_effects (idempotency_key TEXT PRIMARY KEY, action_id TEXT, tool TEXT, target TEXT,
  field TEXT, before TEXT, after TEXT, applied_at TEXT, result_json TEXT);
CREATE TABLE IF NOT EXISTS cluster_observations (id TEXT PRIMARY KEY, data_json TEXT NOT NULL);
"""


class SimulatedCluster:
    name = "simulated"

    def __init__(self, db_path: str):
        self.path = db_path
        with self._conn() as c:
            c.executescript(SCHEMA)

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _key(scope: str | None, target: str) -> str:
        # each replayed dataset is its own simulated cluster: scenario A's rollback never leaks into F
        return f"{scope}::{target}" if scope else target

    def live_value(self, target: str, field: str | None, scope: str | None = None) -> str | None:
        with self._conn() as c:
            r = c.execute("SELECT value FROM cluster_live WHERE target=? AND field=?",
                          (self._key(scope, target), field or "")).fetchone()
        return r["value"] if r else None

    def effects(self, key: str | None = None) -> list[dict]:
        with self._conn() as c:
            rows = c.execute("SELECT * FROM cluster_effects" + (" WHERE idempotency_key=?" if key else "") + " ORDER BY applied_at",
                             (key,) if key else ()).fetchall()
        return [dict(r) | {"result": json.loads(r["result_json"])} for r in rows]

    def observe_after(self, incident, requests, metrics, cfg) -> dict:
        from .post_action import sample
        return sample(self, incident, requests, metrics, cfg)

    def apply(self, action: dict[str, Any], dry_run: bool, idempotency_key: str) -> dict[str, Any]:
        if not idempotency_key:
            raise ValueError("every write needs an idempotency key")
        target, field, tool = self._key(action.get("scope"), action["target"]), action.get("field") or "", action.get("tool")
        now = datetime.now(timezone.utc).isoformat()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            done = c.execute("SELECT result_json FROM cluster_effects WHERE idempotency_key=?", (idempotency_key,)).fetchone()
            if done:
                return json.loads(done["result_json"]) | {"replayed": True}
            row = c.execute("SELECT value FROM cluster_live WHERE target=? AND field=?", (target, field)).fetchone()
            before = row["value"] if row else action.get("from_value")
            after = action.get("to_value")
            if action.get('enforce_expected_value'):
                if str(before) != str(action.get('from_value')):
                    raise ValueError('Field-level revert conflict: approved baseline changed before sync')
                for related in action.get('related_changes') or []:
                    current = c.execute('SELECT value FROM cluster_live WHERE target=? AND field=?', (target,related['field'])).fetchone()
                    if current and str(current['value']) != str(related.get('current_value')):
                        raise ValueError('Related field changed before sync: '+related['field'])
            if dry_run:
                return {"dry_run": True, "target": action["target"], "field": field, "before": before, "would_set": after,
                        "related_changes": action.get('related_changes', []), "simulated": True}
            result: dict[str, Any] = {"target": action["target"], "field": field, "before": before, "after": after, "applied_at": now,
                                      "simulated": True, "replayed": False}
            ctrl = action.get("self_heal_controller")
            if action.get("kind") == "escalate":
                result |= {"after": None, "note": "ownership handed to a human; no system changed"}
            elif tool == "open_revert_pr":
                result |= {"pull_request": f"PR-{idempotency_key[-6:]}", "merged": True, "synced_by": (ctrl or {}).get("name", "gitops"),
                           "note": "simulated: revert PR opened, approved, merged and synced by the GitOps controller"}
                self._set(c, target, field, after, now, "gitops-sync")
            elif ctrl:
                # a live change on a self-healed object: applied, then reverted by the controller
                result |= {"reverted_by": f"{ctrl.get('name')}/{ctrl.get('app')}",
                           "live_value_after": before,
                           "note": f"self-heal reverted the out-of-band change within {ctrl.get('revert_within_seconds')} s"}
                self._set(c, target, field, before, now, f"{ctrl.get('name')} self-heal")
            else:
                self._set(c, target, field, after, now, "cha-bagan-ops")
            if not result.get('reverted_by') and action.get('kind') in ('roll_back', 'open_revert_pr'):
                for related in action.get('related_changes') or []:
                    self._set(c, target, related['field'], related['previous_value'], now, 'cha-bagan-ops')
                result['related_changes'] = action.get('related_changes') or []
            c.execute("INSERT INTO cluster_effects VALUES (?,?,?,?,?,?,?,?,?)",
                      (idempotency_key, action.get("id"), tool, target, field, before, after, now, json.dumps(result)))
            return result

    @staticmethod
    def _set(c: sqlite3.Connection, target: str, field: str, value: Any, now: str, by: str) -> None:
        c.execute("INSERT INTO cluster_live VALUES (?,?,?,?,?) ON CONFLICT(target, field) DO UPDATE SET value=excluded.value, "
                  "updated_at=excluded.updated_at, updated_by=excluded.updated_by", (target, field, None if value is None else str(value), now, by))
