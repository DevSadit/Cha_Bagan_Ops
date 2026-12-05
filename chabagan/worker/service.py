"""Restartable worker. Long reasoning and remediation do not occupy an API request."""
from __future__ import annotations

import os
import signal
import threading
import uuid


class Worker:
    def __init__(self, ctx, worker_id=None):
        self.ctx = ctx
        self.id = worker_id or f'worker-{os.getpid()}-{uuid.uuid4().hex[:6]}'
        self.stop = threading.Event()

    def tick(self):
        queue, svc = self.ctx.jobs, self.ctx.service
        queue.heartbeat(self.id)
        svc.sweep_approvals()
        queue.deliver_notifications()
        self.ctx.telemetry_outbox.flush(limit=2)
        job = queue.claim(self.id)
        if not job:
            return False
        finished = threading.Event()

        def renew():
            while not finished.wait(5):
                if not queue.heartbeat(self.id, job['id']):
                    self.ctx.runner.stop_all()
                    return

        queue.heartbeat(self.id, job['id'])
        thread = threading.Thread(target=renew, daemon=True)
        thread.start()
        try:
            with self.ctx.observability.span('worker.'+job['kind']):
                args = job['payload']
                if job['kind'] == 'scenario_replay':
                    dataset = self.ctx.store.get_dataset(args['dataset_id'])
                    if dataset is None:
                        dataset = svc.load_fixture(args['scenario'], args['reading'], dataset_id=args['dataset_id'])
                    result = svc.replay(dataset.id,args['actor'],args['role'])
                elif job['kind'] == 'replay':
                    result = svc.replay(**args)
                elif job['kind'] == 'action':
                    execution = dict(args)
                    execution['key'] = execution.pop('idempotency_key')
                    result = svc.execute(**execution)
                elif job['kind'] == 'agent':
                    result = self.ctx.runner.start(args['iid'], args.get('adapter', 'configured'), background=False)
                elif job['kind'] == 'verification':
                    result = svc.verify(**args)
                else:
                    raise ValueError(f"Unknown job kind {job['kind']}")
            queue.finish(job['id'], self.id, result=result)
        except Exception as exc:
            queue.finish(job['id'], self.id, error={'error': getattr(exc, 'code', 'PROCESSING_FAILED'),
                         'message': str(exc), 'detail': getattr(exc, 'detail', ''), 'status': getattr(exc, 'status', 500)})
        finally:
            finished.set()
            thread.join(timeout=1)
            queue.heartbeat(self.id)
        return True

    def run(self):
        while not self.stop.is_set():
            try:
                worked = self.tick()
            except Exception:
                # Unavailable store: never dispatch a write; heartbeat expires and dashboard alerts.
                worked = False
            if not worked:
                self.stop.wait(0.5)


def main():
    from ..bootstrap import build
    worker = Worker(build())
    signal.signal(signal.SIGINT, lambda *_: worker.stop.set())
    signal.signal(signal.SIGTERM, lambda *_: worker.stop.set())
    worker.run()


if __name__ == '__main__':
    main()
