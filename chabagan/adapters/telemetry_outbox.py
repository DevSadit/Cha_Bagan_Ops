"""Persistent OTLP/HTTP replay buffer. At-least-once delivery keeps original event identities."""
import hashlib
import json
import time
import urllib.request


class TelemetryOutbox:
    def __init__(self, store, endpoint):
        self.store, self.endpoint = store, endpoint.rstrip('/') if endpoint else None
        with store._conn() as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS telemetry_outbox '
                         '(id TEXT PRIMARY KEY, signal TEXT, body BLOB, created REAL, delivered REAL, attempts INTEGER DEFAULT 0, error TEXT)')

    def enqueue(self, signal, payload):
        root={'traces':'resourceSpans','logs':'resourceLogs','metrics':'resourceMetrics'}
        if signal not in root or root[signal] not in payload:
            raise ValueError('OTLP payload must match its signal')
        body=json.dumps(payload,sort_keys=True,separators=(',',':')).encode()
        if len(body)>16_000_000:
            raise ValueError('OTLP batch exceeds 16 MB')
        key=hashlib.sha256(signal.encode()+body).hexdigest()
        with self.store._conn() as conn:
            conn.execute('INSERT OR IGNORE INTO telemetry_outbox(id,signal,body,created) VALUES(?,?,?,?)',
                         (key,signal,body,time.time()))
        return key

    def flush(self, limit=2):
        if not self.endpoint:
            return 0
        with self.store._conn() as conn:
            rows=conn.execute('SELECT * FROM telemetry_outbox WHERE delivered IS NULL ORDER BY created LIMIT ?', (limit,)).fetchall()
        sent=0
        for row in rows:
            error=None
            try:
                request=urllib.request.Request(self.endpoint+'/v1/'+row['signal'],data=row['body'],
                                               headers={'Content-Type':'application/json'},method='POST')
                with urllib.request.urlopen(request,timeout=2) as response:
                    result=json.loads(response.read() or b'{}')
                partial=result.get('partialSuccess',{})
                if any(int(v) for k,v in partial.items() if k.startswith('rejected')):
                    raise ValueError('Collector rejected part of the batch: '+str(partial))
            except Exception as exc:
                error=str(exc)
            with self.store._conn() as conn:
                conn.execute('UPDATE telemetry_outbox SET delivered=?,attempts=attempts+1,error=? WHERE id=?',
                             (None if error else time.time(),error,row['id']))
            if error:
                break
            sent+=1
        return sent

    def status(self):
        with self.store._conn() as conn:
            row=conn.execute('SELECT COUNT(*) depth, MIN(created) oldest, MAX(error) last_error '
                             'FROM telemetry_outbox WHERE delivered IS NULL').fetchone()
        return {'depth':row['depth'],'oldest_age_seconds':time.time()-row['oldest'] if row['oldest'] else 0,
                'last_error':row['last_error'],'endpoint_configured':bool(self.endpoint),
                'delivery':'at least once; original timestamps, span IDs and cumulative counters retained'}
