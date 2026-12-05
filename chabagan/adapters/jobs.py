"""Transactional, leased work queue shared by API instances and the separate worker."""
from __future__ import annotations

import hashlib
import json
import time
import uuid
from datetime import datetime, timezone


SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
 id TEXT PRIMARY KEY, kind TEXT NOT NULL, entity_id TEXT NOT NULL, dedupe_key TEXT UNIQUE NOT NULL,
 payload TEXT NOT NULL, state TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
 owner TEXT, lease_until REAL, attempts INTEGER NOT NULL DEFAULT 0, result TEXT, error TEXT);
CREATE INDEX IF NOT EXISTS jobs_pending ON jobs(state, created);
CREATE TABLE IF NOT EXISTS worker_heartbeats (id TEXT PRIMARY KEY, at REAL NOT NULL, job_id TEXT);
CREATE TABLE IF NOT EXISTS notifications (
 id TEXT PRIMARY KEY, entity_id TEXT NOT NULL, payload TEXT NOT NULL, created REAL NOT NULL, delivered REAL);
"""


class JobQueue:
    def __init__(self, store, lease_seconds: float = 45):
        self.store, self.lease_seconds = store, lease_seconds
        with store._conn() as conn:
            conn.executescript(SCHEMA)

    @staticmethod
    def _decode(row):
        if row is None:
            return None
        value = dict(row)
        for key in ('payload', 'result', 'error'):
            value[key] = json.loads(value[key]) if value.get(key) else None
        return value

    def enqueue(self, kind: str, entity_id: str, payload: dict, key: str | None = None) -> dict:
        encoded = json.dumps(payload, sort_keys=True)
        key = key or f'{kind}:{entity_id}:{hashlib.sha256(encoded.encode()).hexdigest()}'
        now = time.time()
        with self.store._conn() as conn:
            conn.execute('BEGIN IMMEDIATE')
            old = conn.execute('SELECT * FROM jobs WHERE dedupe_key=?', (key,)).fetchone()
            if old:
                if old['payload'] != encoded or old['kind'] != kind or old['entity_id'] != entity_id:
                    raise ValueError('The job idempotency key already belongs to different arguments')
                return self._decode(old)
            jid = 'JOB-' + uuid.uuid4().hex[:16]
            conn.execute('INSERT INTO jobs(id,kind,entity_id,dedupe_key,payload,state,created,updated) VALUES(?,?,?,?,?,?,?,?)',
                         (jid, kind, entity_id, key, encoded, 'queued', now, now))
            # Dispatch request and its audit record cannot be committed independently.
            conn.execute('INSERT INTO events(id,entity_id,event_type,actor,role,timestamp,note,data_json) VALUES(?,?,?,?,?,?,?,?)',
                         ('EVT-' + uuid.uuid4().hex, entity_id, 'job_queued', payload.get('actor', 'platform'),
                          payload.get('role', 'platform'), datetime.now(timezone.utc).isoformat(),
                          f'{kind} queued as {jid}', json.dumps({'job_id': jid, 'kind': kind})))
            return self._decode(conn.execute('SELECT * FROM jobs WHERE id=?', (jid,)).fetchone())

    def get(self, jid):
        with self.store._conn() as conn:
            return self._decode(conn.execute('SELECT * FROM jobs WHERE id=?', (jid,)).fetchone())

    def latest(self, entity_id, kind):
        with self.store._conn() as conn:
            return self._decode(conn.execute('SELECT * FROM jobs WHERE entity_id=? AND kind=? ORDER BY created DESC LIMIT 1',
                                            (entity_id, kind)).fetchone())

    def claim(self, owner: str):
        now = time.time()
        with self.store._conn() as conn:
            conn.execute('BEGIN IMMEDIATE')
            # Exhausted leases become visible failures; no job silently disappears.
            conn.execute("UPDATE jobs SET state='failed', error=?, updated=? WHERE state='running' AND lease_until<? AND attempts>=3",
                         (json.dumps({'message': 'Worker interrupted three times; operator review required'}), now, now))
            row = conn.execute("SELECT j.* FROM jobs j WHERE (j.state='queued' OR (j.state='running' AND j.lease_until<? AND j.attempts<3)) "
                               "AND NOT EXISTS(SELECT 1 FROM jobs b WHERE b.entity_id=j.entity_id AND b.id<>j.id "
                               "AND b.state='running' AND b.lease_until>=?) ORDER BY j.created LIMIT 1", (now, now)).fetchone()
            if row is None:
                return None
            conn.execute("UPDATE jobs SET state='running',owner=?,lease_until=?,updated=?,attempts=attempts+1 WHERE id=?",
                         (owner, now + self.lease_seconds, now, row['id']))
            return self._decode(conn.execute('SELECT * FROM jobs WHERE id=?', (row['id'],)).fetchone())

    def heartbeat(self, owner: str, jid: str | None = None):
        now = time.time()
        with self.store._conn() as conn:
            conn.execute('INSERT INTO worker_heartbeats VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET at=excluded.at,job_id=excluded.job_id',
                         (owner, now, jid))
            if jid:
                return conn.execute("UPDATE jobs SET lease_until=?,updated=? WHERE id=? AND owner=? AND state='running'",
                                    (now + self.lease_seconds, now, jid, owner)).rowcount == 1
        return True

    def finish(self, jid, owner, result=None, error=None):
        with self.store._conn() as conn:
            return conn.execute("UPDATE jobs SET state=?,result=?,error=?,updated=?,lease_until=NULL WHERE id=? AND owner=? AND state='running'",
                                ('failed' if error else 'completed', json.dumps(result, default=str), json.dumps(error),
                                 time.time(), jid, owner)).rowcount == 1

    def status(self):
        now = time.time()
        with self.store._conn() as conn:
            counts = {r['state']: r['n'] for r in conn.execute('SELECT state,COUNT(*) n FROM jobs GROUP BY state')}
            oldest = conn.execute("SELECT MIN(created) FROM jobs WHERE state IN ('queued','running')").fetchone()[0]
            workers = [dict(r) | {'alive': now - r['at'] <= 20} for r in conn.execute('SELECT * FROM worker_heartbeats')]
        return {'counts': counts, 'depth': counts.get('queued', 0), 'running': counts.get('running', 0),
                'oldest_age_seconds': max(0, now - oldest) if oldest else 0,
                'workers': workers, 'worker_alive': any(w['alive'] for w in workers)}

    def deliver_notifications(self):
        # Local Notification adapter: the durable inbox is the delivery destination.
        with self.store._conn() as conn:
            conn.execute('UPDATE notifications SET delivered=? WHERE delivered IS NULL', (time.time(),))
