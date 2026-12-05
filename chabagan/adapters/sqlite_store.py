"""SQLite adapter for the AuditStore port (event store + projections) and the fixture-backed
telemetry query ports. One transaction writes a projection with its history events, so a state
change is never stored without its audit record. Survives refresh and restart."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Iterator

from ..core.model import ChangeEvent, CounterSeries, Dataset, LogLine, MetricSeries, RequestObservation, ServiceInfo, TraceSpan, Window
from ..core.ports import FixtureBundle, IdempotencyConflict
from ..core.timeutil import parse_ts, to_iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS counters (prefix TEXT PRIMARY KEY, n INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS datasets (
  id TEXT PRIMARY KEY, scenario TEXT, title TEXT, reading TEXT, window_start TEXT, window_end TEXT, rps REAL,
  services_json TEXT, context_json TEXT, loaded_at TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS requests (
  dataset_id TEXT, id TEXT, ts TEXT, offset_s INTEGER, route TEXT, service TEXT, outcome TEXT, attempt INTEGER,
  is_canary INTEGER, mesh_rejected INTEGER, latency_ms INTEGER, PRIMARY KEY (dataset_id, id));
CREATE TABLE IF NOT EXISTS metrics (dataset_id TEXT, id TEXT, name TEXT, labels_json TEXT, window_start TEXT,
  window_end TEXT, value REAL, PRIMARY KEY (dataset_id, id));
CREATE TABLE IF NOT EXISTS logs (dataset_id TEXT, id TEXT, ts TEXT, service TEXT, level TEXT, message TEXT,
  trace_id TEXT, extra_json TEXT, PRIMARY KEY (dataset_id, id));
CREATE TABLE IF NOT EXISTS spans (dataset_id TEXT, id TEXT, trace_id TEXT, span_id TEXT, parent_span_id TEXT,
  service TEXT, span_kind TEXT, status_code TEXT, attributes_json TEXT, PRIMARY KEY (dataset_id, id));
CREATE TABLE IF NOT EXISTS changes (dataset_id TEXT, id TEXT, source TEXT, repository TEXT, path TEXT,
  object_kind TEXT, object_name TEXT, field TEXT, previous_value TEXT, current_value TEXT, commit_sha TEXT,
  author TEXT, committed_at TEXT, message TEXT, is_emergency INTEGER, merged_at TEXT, synced_at TEXT,
  PRIMARY KEY (dataset_id, id));
CREATE TABLE IF NOT EXISTS incidents (
  id TEXT PRIMARY KEY, dataset_id TEXT, scenario TEXT, service TEXT, status TEXT, severity TEXT,
  created_at TEXT, updated_at TEXT, data_json TEXT);
CREATE TABLE IF NOT EXISTS plans (
  id TEXT PRIMARY KEY, incident_id TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, data_json TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS plans_incident ON plans(incident_id, created_at);
CREATE TABLE IF NOT EXISTS actions (
  id TEXT PRIMARY KEY, incident_id TEXT NOT NULL, plan_id TEXT, action_type TEXT NOT NULL, status TEXT NOT NULL,
  idempotency_key TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, data_json TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS actions_incident ON actions(incident_id, created_at);
CREATE TABLE IF NOT EXISTS idempotency_keys (
  key TEXT PRIMARY KEY, request_hash TEXT NOT NULL, action_id TEXT, outcome_json TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE, entity_id TEXT, event_type TEXT, actor TEXT, role TEXT,
  timestamp TEXT, note TEXT, before_json TEXT, after_json TEXT, data_json TEXT);
CREATE INDEX IF NOT EXISTS events_entity ON events(entity_id, seq);
CREATE TABLE IF NOT EXISTS budget_ledger (incident_id TEXT PRIMARY KEY, service TEXT, errors INTEGER, total INTEGER,
  observed_seconds REAL, recorded_at TEXT);
CREATE INDEX IF NOT EXISTS requests_ds ON requests(dataset_id, offset_s);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value_json TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS action_reservations (key TEXT PRIMARY KEY, reserved_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS metric_samples (dataset_id TEXT, id TEXT, name TEXT, labels_json TEXT, start TEXT,
  step INTEGER, values_json TEXT, kind TEXT, PRIMARY KEY(dataset_id,id));
"""


def _j(v: Any) -> str | None:
    return None if v is None else json.dumps(v, default=str)


def _u(s: str | None) -> Any:
    return None if s is None else json.loads(s)


class SqliteStore:
    def __init__(self, path: str | Path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self._conn() as c:
            deadline = time.monotonic() + 10
            while True:
                try:
                    c.execute('PRAGMA journal_mode=WAL')
                    break
                except sqlite3.OperationalError as exc:
                    if 'locked' not in str(exc) or time.monotonic() >= deadline:
                        raise
                    time.sleep(.05)
            c.executescript(SCHEMA)
            from .jobs import SCHEMA as JOB_SCHEMA
            c.executescript(JOB_SCHEMA)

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

    def ping(self) -> bool:
        try:
            with self._conn() as c:
                c.execute("SELECT 1").fetchone()
            return True
        except sqlite3.Error:
            return False

    # ------------------------------------------------------------ ids
    def next_id(self, prefix: str) -> str:
        with self._lock, self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("INSERT INTO counters(prefix, n) VALUES (?, 1) ON CONFLICT(prefix) DO UPDATE SET n = n + 1", (prefix,))
            n = c.execute("SELECT n FROM counters WHERE prefix=?", (prefix,)).fetchone()[0]
        return f"{prefix}-{n:04d}"

    # ------------------------------------------------------------ datasets
    def save_bundle(self, b: FixtureBundle) -> None:
        ds = b.dataset
        did = ds.id
        with self._lock, self._conn() as c:
            c.execute("INSERT INTO datasets VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (did, ds.scenario, ds.title, ds.reading, to_iso(ds.window.start), to_iso(ds.window.end),
                       ds.window.requests_per_second, _j([s.__dict__ for s in ds.services]), _j(ds.context),
                       to_iso(ds.loaded_at), ds.status))
            c.executemany("INSERT INTO requests VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                          [(did, r.id, to_iso(r.timestamp), r.offset_s, r.route, r.service, r.outcome, r.attempt_number,
                            int(r.is_canary), int(r.mesh_rejected), r.latency_ms) for r in b.requests])
            c.executemany("INSERT INTO metrics VALUES (?,?,?,?,?,?,?)",
                          [(did, m.id, m.name, _j(m.labels), to_iso(m.window_start), to_iso(m.window_end), m.value) for m in b.metrics])
            c.executemany('INSERT INTO metric_samples VALUES(?,?,?,?,?,?,?,?)',
                          [(did, m.id, m.name, _j(m.labels), to_iso(m.start), m.step_seconds, _j(m.values), m.kind) for m in b.counters])
            c.executemany("INSERT INTO logs VALUES (?,?,?,?,?,?,?,?)",
                          [(did, lg.id, to_iso(lg.timestamp), lg.service, lg.level, lg.message, lg.trace_id, _j(lg.extra)) for lg in b.logs])
            c.executemany("INSERT INTO spans VALUES (?,?,?,?,?,?,?,?,?)",
                          [(did, s.id, s.trace_id, s.span_id, s.parent_span_id, s.service, s.span_kind, s.status_code,
                            _j(s.attributes)) for s in b.spans])
            c.executemany("INSERT INTO changes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          [(did, x.id, x.source, x.repository, x.path, x.object_kind, x.object_name, x.field, x.previous_value,
                            x.current_value, x.commit_sha, x.author, to_iso(x.committed_at), x.message, int(x.is_emergency),
                            to_iso(x.merged_at), to_iso(x.synced_at)) for x in b.changes])

    @staticmethod
    def _dataset(r: sqlite3.Row) -> Dataset:
        return Dataset(id=r["id"], scenario=r["scenario"], title=r["title"], reading=r["reading"],
                       window=Window(parse_ts(r["window_start"]), parse_ts(r["window_end"]), r["rps"]),
                       services=[ServiceInfo(**s) for s in _u(r["services_json"]) or []],
                       context=_u(r["context_json"]) or {}, loaded_at=parse_ts(r["loaded_at"]), status=r["status"])

    def get_dataset(self, dataset_id: str) -> Dataset | None:
        with self._conn() as c:
            r = c.execute("SELECT * FROM datasets WHERE id=?", (dataset_id,)).fetchone()
        return self._dataset(r) if r else None

    def list_datasets(self) -> list[Dataset]:
        with self._conn() as c:
            return [self._dataset(r) for r in c.execute("SELECT * FROM datasets ORDER BY loaded_at DESC")]

    def mark_dataset(self, dataset_id: str, status: str) -> None:
        with self._lock, self._conn() as c:
            c.execute("UPDATE datasets SET status=? WHERE id=?", (status, dataset_id))

    # ------------------------------------------------------------ incidents + events (one transaction)
    def commit(self, incident: dict | None, events: list[dict], ledger: dict | None = None,
               records: dict | None = None) -> None:
        records = records or {}
        try:
            self._commit_transaction(incident, events, ledger, records)
        except sqlite3.IntegrityError as exc:
            idem = records.get("idempotency")
            if idem and self.idempotency(idem["key"]):
                raise IdempotencyConflict(idem["key"]) from exc
            raise

    def _commit_transaction(self, incident: dict | None, events: list[dict], ledger: dict | None = None,
                            records: dict | None = None) -> None:
        """One transaction: projection + history events + budget ledger + plan/action/idempotency records.
        A duplicate idempotency key is translated by commit() after the transaction rolls back."""
        now = to_iso(datetime.now(timezone.utc))
        with self._lock, self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            records = records or {}
            idem = records.get("idempotency")
            if idem:
                c.execute("INSERT INTO idempotency_keys VALUES (?,?,?,?,?)",
                          (idem["key"], idem["request_hash"], idem.get("action_id"), _j(idem.get("outcome")), now))
            plans = list(records.get('plans') or [])
            if records.get('plan'):
                plans.append(records['plan'])
            for plan in plans:
                c.execute("INSERT INTO plans VALUES (?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET status=excluded.status, "
                          "data_json=excluded.data_json", (plan["id"], plan["incident_id"], plan.get("status", "proposed"),
                                                           plan.get("created_at") or now, _j(plan)))
            for a in records.get("actions") or []:
                c.execute("INSERT INTO actions VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET status=excluded.status, "
                          "idempotency_key=excluded.idempotency_key, data_json=excluded.data_json",
                          (a["id"], a["incident_id"], a.get("plan_id"), a["kind"], a.get("status", "proposed"),
                           a["idempotency_key"], now, _j(a)))
            if incident is not None:
                c.execute("""INSERT INTO incidents(id, dataset_id, scenario, service, status, severity, created_at, updated_at, data_json)
                             VALUES (?,?,?,?,?,?,?,?,?)
                             ON CONFLICT(id) DO UPDATE SET status=excluded.status, severity=excluded.severity,
                               updated_at=excluded.updated_at, data_json=excluded.data_json""",
                          (incident["id"], incident["dataset_id"], incident["scenario"], incident["service"], incident["status"],
                           incident.get("severity"), incident.get("created_at") or now, now, _j(incident)))
            recorded = list(events)
            if incident is not None:
                recorded.append({'entity_id': incident['id'], 'event_type': 'projection_checkpoint',
                                 'actor': 'platform', 'role': 'platform', 'timestamp': now,
                                 'note': 'Committed state for deterministic event replay',
                                 'data': {'incident': incident, 'ledger': ledger, 'records': records}})
                c.execute('INSERT INTO notifications VALUES(?,?,?,?,NULL)',
                          ('NTF-' + uuid.uuid4().hex, incident['id'], _j({'status': incident['status'],
                           'summary': incident.get('summary')}), time.time()))
            for e in recorded:
                c.execute("INSERT INTO events(id, entity_id, event_type, actor, role, timestamp, note, before_json, after_json, data_json)"
                          " VALUES (?,?,?,?,?,?,?,?,?,?)",
                          ('EVT-' + uuid.uuid4().hex, e["entity_id"], e["event_type"], e["actor"], e["role"], e["timestamp"], e["note"],
                           _j(e.get("before")), _j(e.get("after")), _j(e.get("data"))))
            if ledger:
                c.execute("INSERT INTO budget_ledger VALUES (?,?,?,?,?,?) ON CONFLICT(incident_id) DO UPDATE SET "
                          "errors=excluded.errors, total=excluded.total, observed_seconds=excluded.observed_seconds",
                          (ledger["incident_id"], ledger["service"], ledger["errors"], ledger["total"],
                           ledger["observed_seconds"], now))

    def replay_projection(self, incident_id: str) -> dict | None:
        """Rebuild state exclusively from the append-only event stream, without trusting its projection."""
        with self._conn() as conn:
            rows = conn.execute("SELECT data_json FROM events WHERE entity_id=? AND event_type='projection_checkpoint' ORDER BY seq",
                                (incident_id,)).fetchall()
        state = None
        for row in rows:
            state = _u(row['data_json'])['incident']
        return state

    def get_incident(self, incident_id: str) -> dict | None:
        with self._conn() as c:
            r = c.execute("SELECT data_json, updated_at FROM incidents WHERE id=?", (incident_id,)).fetchone()
        if not r:
            return None
        d = _u(r["data_json"])
        d["updated_at"] = r["updated_at"]
        return d

    def list_incidents(self, severity: str | None = None, status: str | None = None, service: str | None = None,
                       scenario: str | None = None) -> list[dict]:
        q, args = "SELECT data_json, updated_at FROM incidents WHERE 1=1", []
        for col, val in (("severity", severity), ("status", status), ("service", service), ("scenario", scenario)):
            if val:
                q += f" AND {col}=?"
                args.append(val)
        with self._conn() as c:
            rows = c.execute(q + " ORDER BY created_at DESC, id DESC", args).fetchall()
        out = []
        for r in rows:
            d = _u(r["data_json"])
            out.append({k: d.get(k) for k in ("id", "dataset_id", "scenario", "reading", "title", "service", "status",
                                              "severity", "severity_reason", "summary", "detected_at", "created_at",
                                              "error_budget_consumed", "review_flags", "decision")} | {"updated_at": r["updated_at"]})
        return out

    def history(self, entity_id: str) -> list[dict]:
        """Decision history for an incident, plan or action (plan/action events carry their id in data)."""
        with self._conn() as c:
            rows = c.execute("SELECT * FROM events WHERE entity_id=? OR json_extract(data_json, '$.action_id')=? "
                             "OR json_extract(data_json, '$.plan_id')=? ORDER BY seq", (entity_id, entity_id, entity_id)).fetchall()
        return [{"id": r["id"], "seq": r["seq"], "entity_id": r["entity_id"], "event_type": r["event_type"], "actor": r["actor"],
                 "role": r["role"], "timestamp": r["timestamp"], "note": r["note"], "before": _u(r["before_json"]),
                 "after": _u(r["after_json"]), "data": _u(r["data_json"]) if r["event_type"] != "projection_checkpoint" else {"source": "GET /incidents/{id}/event-projection"}} for r in rows]

    def all_events(self, limit: int = 200) -> list[dict]:
        with self._conn() as c:
            rows = c.execute("SELECT * FROM events ORDER BY seq DESC LIMIT ?", (limit,)).fetchall()
        return [{"id": r["id"], "entity_id": r["entity_id"], "event_type": r["event_type"], "actor": r["actor"], "role": r["role"],
                 "timestamp": r["timestamp"], "note": r["note"]} for r in rows]

    # ------------------------------------------------------------ idempotency, plans, actions, settings
    def idempotency(self, key: str) -> dict | None:
        with self._conn() as c:
            r = c.execute("SELECT * FROM idempotency_keys WHERE key=?", (key,)).fetchone()
        return None if not r else {"key": r["key"], "request_hash": r["request_hash"], "action_id": r["action_id"],
                                   "outcome": _u(r["outcome_json"]), "created_at": r["created_at"]}

    def actions(self, incident_id: str) -> list[dict]:
        with self._conn() as c:
            return [_u(r["data_json"]) for r in c.execute("SELECT data_json FROM actions WHERE incident_id=? ORDER BY created_at",
                                                          (incident_id,))]

    def reserve_action(self, key: str, at: str, limit: int) -> bool:
        """Serialize quota admission across connections; uncertain executions retain their reservation."""
        cutoff = to_iso(parse_ts(at) - timedelta(hours=1))
        with self._conn() as c:
            c.execute('BEGIN IMMEDIATE')
            if c.execute('SELECT 1 FROM action_reservations WHERE key=? AND reserved_at>=?', (key, cutoff)).fetchone():
                return True
            count = c.execute("""SELECT COUNT(*) FROM (
                SELECT key FROM action_reservations WHERE reserved_at >= ?
                UNION SELECT idempotency_key FROM actions
                WHERE action_type != 'escalate' AND json_extract(data_json, '$.executed_by.at') >= ?
            )""", (cutoff, cutoff)).fetchone()[0]
            if count >= limit:
                return False
            c.execute('INSERT INTO action_reservations VALUES (?,?) ON CONFLICT(key) DO UPDATE SET reserved_at=excluded.reserved_at', (key, at))
            return True

    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._conn() as c:
            r = c.execute("SELECT value_json FROM settings WHERE key=?", (key,)).fetchone()
        return default if not r else _u(r["value_json"])

    def set_setting(self, key: str, value: Any) -> None:
        with self._lock, self._conn() as c:
            c.execute("INSERT INTO settings VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, "
                      "updated_at=excluded.updated_at", (key, _j(value), to_iso(datetime.now(timezone.utc))))

    def budget_ledger(self, service: str) -> list[dict]:
        with self._conn() as c:
            rows = c.execute('SELECT b.*, d.window_start, d.window_end FROM budget_ledger b '
                             'JOIN incidents i ON i.id=b.incident_id JOIN datasets d ON d.id=i.dataset_id '
                             'WHERE b.service=? ORDER BY b.recorded_at', (service,)).fetchall()
        # Re-loading the same measurement window is evidence replay, not a second outage.
        unique = {}
        for row in rows:
            unique.setdefault((row['window_start'], row['window_end']), dict(row))
        return list(unique.values())

    # ------------------------------------------------------------ observations (evidence links)
    def observation(self, dataset_id: str, kind: str, record_id: str) -> dict | None:
        table = {"request": "requests", "metric": "metrics", "log": "logs", "span": "spans", "change": "changes"}.get(kind)
        if not table:
            return None
        with self._conn() as c:
            r = c.execute(f"SELECT * FROM {table} WHERE dataset_id=? AND id=?", (dataset_id, record_id)).fetchone()
        if not r:
            return None
        d = dict(r)
        for k in list(d):
            if k.endswith("_json"):
                d[k[:-5]] = _u(d.pop(k))
        return d

    def request_page(self, dataset_id: str, route: str | None, outcome: str | None, limit: int, offset: int) -> dict:
        q, args = "FROM requests WHERE dataset_id=?", [dataset_id]
        if route:
            q += " AND route=?"
            args.append(route)
        if outcome:
            q += " AND outcome=?"
            args.append(outcome)
        with self._conn() as c:
            total = c.execute("SELECT COUNT(*) " + q, args).fetchone()[0]
            rows = [dict(r) for r in c.execute("SELECT * " + q + " ORDER BY offset_s, id LIMIT ? OFFSET ?", args + [limit, offset])]
        return {"total": total, "rows": rows}


class StoreTelemetry:
    """Fixture-backed adapter for RequestQuery/MetricsQuery/LogQuery/TraceQuery/ChangeEventQuery.
    Reads the replayed fixture records the platform holds. A live adapter (Prometheus/Loki/Tempo)
    implements the same ports and is selected by `adapters.telemetry` in config/agent.yaml."""
    name = "fixture"

    def __init__(self, store: SqliteStore):
        self.store = store

    def requests(self, dataset_id: str) -> list[RequestObservation]:
        with self.store._conn() as c:
            rows = c.execute("SELECT * FROM requests WHERE dataset_id=? ORDER BY offset_s, id", (dataset_id,)).fetchall()
        return [RequestObservation(r["id"], parse_ts(r["ts"]), r["offset_s"], r["route"], r["service"], r["outcome"],
                                   r["attempt"], bool(r["is_canary"]), bool(r["mesh_rejected"]), r["latency_ms"]) for r in rows]

    def counters(self, dataset_id: str) -> list[CounterSeries]:
        with self.store._conn() as conn:
            rows = conn.execute('SELECT * FROM metric_samples WHERE dataset_id=? ORDER BY id', (dataset_id,)).fetchall()
        return [CounterSeries(r['id'], r['name'], _u(r['labels_json']), parse_ts(r['start']), r['step'],
                              _u(r['values_json']), r['kind']) for r in rows]

    def series(self, dataset_id: str, name: str | None = None) -> list[MetricSeries]:
        with self.store._conn() as c:
            rows = c.execute("SELECT * FROM metrics WHERE dataset_id=?" + (" AND name=?" if name else ""),
                             (dataset_id, name) if name else (dataset_id,)).fetchall()
        return [MetricSeries(r["id"], r["name"], _u(r["labels_json"]), parse_ts(r["window_start"]), parse_ts(r["window_end"]),
                             r["value"]) for r in rows]

    def logs(self, dataset_id: str, trace_id: str | None = None) -> list[LogLine]:
        with self.store._conn() as c:
            rows = c.execute("SELECT * FROM logs WHERE dataset_id=? ORDER BY ts, id", (dataset_id,)).fetchall()
        out = [LogLine(r["id"], parse_ts(r["ts"]), r["service"], r["level"], r["message"], r["trace_id"], _u(r["extra_json"]) or {})
               for r in rows]
        return [x for x in out if trace_id is None or x.trace_id == trace_id]

    def spans(self, dataset_id: str, trace_id: str | None = None) -> list[TraceSpan]:
        with self.store._conn() as c:
            rows = c.execute("SELECT * FROM spans WHERE dataset_id=? ORDER BY id", (dataset_id,)).fetchall()
        out = [TraceSpan(r["id"], r["trace_id"], r["span_id"], r["parent_span_id"], r["service"], r["span_kind"],
                         r["status_code"], _u(r["attributes_json"]) or {}) for r in rows]
        return [x for x in out if trace_id is None or x.trace_id == trace_id]

    def changes(self, dataset_id: str) -> list[ChangeEvent]:
        with self.store._conn() as c:
            rows = c.execute("SELECT * FROM changes WHERE dataset_id=? ORDER BY committed_at, id", (dataset_id,)).fetchall()
        return [ChangeEvent(r["id"], r["source"], r["repository"], r["path"], r["object_kind"], r["object_name"], r["field"],
                            r["previous_value"], r["current_value"], r["commit_sha"], r["author"], parse_ts(r["committed_at"]),
                            r["message"], bool(r["is_emergency"]), parse_ts(r["merged_at"]), parse_ts(r["synced_at"]))
                for r in rows]
