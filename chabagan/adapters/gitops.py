"""Durable local Git PR stand-in: real Git commits, reviewed field patch, CI, sync, compensation.

PR review and the cluster/controller are local simulations, explicitly labelled in the result.
No remote repository is contacted. Every Git operation uses a separate repository under data/.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .simulated_cluster import SimulatedCluster


class GitOpsCluster(SimulatedCluster):
    name = 'local Git Saga + simulated cluster'

    def __init__(self, store):
        super().__init__(store.path)
        self.store = store
        self.root = Path(store.path).resolve().parent / 'gitops'
        with self._conn() as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS git_sagas (key TEXT PRIMARY KEY, data TEXT NOT NULL)')

    def saga(self, key):
        with self._conn() as conn:
            row = conn.execute('SELECT data FROM git_sagas WHERE key=?', (key,)).fetchone()
        return json.loads(row['data']) if row else None

    def _save(self, state, step, status='completed', detail=None):
        at = datetime.now(timezone.utc)
        state['steps'].append({'step':step, 'status':status, 'at':at.isoformat(), 'detail':detail})
        state['state'] = step if status == 'completed' else status
        # Saga state and audit append share a transaction, including process restart checkpoints.
        with self.store._conn() as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('INSERT INTO git_sagas VALUES(?,?) ON CONFLICT(key) DO UPDATE SET data=excluded.data',
                         (state['key'], json.dumps(state)))
            conn.execute('INSERT INTO events(id,entity_id,event_type,actor,role,timestamp,note,data_json) VALUES(?,?,?,?,?,?,?,?)',
                         ('EVT-'+uuid.uuid4().hex, state['incident_id'], 'saga_step', 'gitops', 'platform', at.isoformat(),
                          f'Local Git Saga {step}: {status}', json.dumps({'key':state['key'],'step':step,'status':status,'detail':detail})))

    @staticmethod
    def _git(repo, *args):
        return subprocess.run(['git','-c','user.name=Cha-Bagan Local','-c','user.email=local@chabagan.invalid',
                               '-c','commit.gpgsign=false','-C',str(repo),*args], check=True, capture_output=True,
                              text=True, timeout=15).stdout.strip()

    def apply(self, action, dry_run, idempotency_key):
        if action.get('tool') != 'open_revert_pr' or dry_run:
            return super().apply(action, dry_run, idempotency_key)
        approval = action.get('approval') or {}
        if approval.get('decision') != 'approve' or approval.get('role') != 'platform_engineer':
            raise ValueError('Git merge requires a recorded platform engineer approval of this exact action')
        state = self.saga(idempotency_key)
        if state and state['state'] in ('failed','compensation_failed'):
            raise ValueError('Saga failed; inspect compensations and create a reviewed replacement plan')
        digest = hashlib.sha256(idempotency_key.encode()).hexdigest()[:20]
        repo = self.root / digest
        state = state or {'key':idempotency_key,'incident_id':action.get('incident_id',action['id']),
                          'repository':str(repo),'pull_request':'LOCAL-PR-'+digest,'steps':[], 'state':'new',
                          'simulated_review_and_sync':True, 'approval':approval}
        done = {s['step'] for s in state['steps'] if s['status']=='completed'}
        if 'synced' in done:
            return super().apply(action, False, idempotency_key) | {'saga':state, 'replayed':True}
        def fail(step):
            if action.get('_fail_step') == step:
                raise ValueError('Injected local '+step+' failure')
        try:
            live = self.live_value(action['target'],action.get('field'),action.get('scope'))
            if live is not None and str(live) != str(action.get('from_value')) and not self.effects(idempotency_key):
                raise ValueError('Field-level revert conflict: live value changed since the approved plan')
            if 'pr_opened' not in done:
                repo.mkdir(parents=True, exist_ok=True)
                if not (repo/'.git').exists():
                    self._git(repo,'init','-b','main')
                before = {action['field']:action.get('from_value')}
                before.update({r['field']:r['current_value'] for r in action.get('related_changes') or []})
                manifest = repo/'fields.json'
                manifest.write_text(json.dumps({'object':action['target'],'fields':before},indent=2),encoding='utf-8')
                self._git(repo,'add','fields.json')
                if not (repo/'.git/refs/heads/main').exists():
                    self._git(repo,'commit','-m','Capture reviewed baseline')
                self._git(repo,'checkout','-B','revert-'+digest)
                after = before | {action['field']:action['to_value']}
                after.update({r['field']:r['previous_value'] for r in action.get('related_changes') or []})
                manifest.write_text(json.dumps({'object':action['target'],'fields':after},indent=2),encoding='utf-8')
                self._git(repo,'add','fields.json')
                self._git(repo,'commit','--allow-empty','-m','Propose approved field revert')
                state['revision']=self._git(repo,'rev-parse','HEAD')
                self._save(state,'pr_opened',detail={'revision':state['revision'],'patch':self._git(repo,'diff','main','HEAD','--','fields.json')})
            if 'ci_passed' not in done:
                fail('ci')
                fields=json.loads((repo/'fields.json').read_text(encoding='utf-8'))['fields']
                if fields.get(action['field']) != action['to_value']:
                    raise ValueError('Local CI: proposed field differs from reviewed action')
                self._save(state,'ci_passed',detail='Local JSON/field contract check; no external CI claimed')
            if 'reviewed' not in done:
                self._save(state,'reviewed',detail=approval)
            if 'merged' not in done:
                fail('merge')
                self._git(repo,'checkout','main')
                self._git(repo,'merge','--ff-only','revert-'+digest)
                self._save(state,'merged',detail=state['revision'])
            fail('sync')
            result = super().apply(action | {'enforce_expected_value':True},False,idempotency_key)
            self._save(state,'synced',detail={'controller':result.get('synced_by'),'revision':state['revision']})
            return result | {'saga':state,'note':'Real local Git commit; local PR/CI/controller simulation; recovery still requires verification'}
        except Exception as exc:
            completed = {s['step'] for s in state['steps'] if s['status']=='completed'}
            try:
                if 'merged' in completed:
                    self._git(repo,'revert','--no-edit',state['revision'])
                    self._save(state,'compensate_merge',detail='Reverted only this Saga commit in the isolated local repository')
                if 'pr_opened' in completed:
                    self._save(state,'compensate_pr',detail='Local PR closed without further sync')
                self._save(state,'failure','failed',str(exc))
            except Exception as compensation:
                self._save(state,'failure','compensation_failed',str(compensation))
            raise ValueError(f'Local Git Saga failed: {exc}; inspect its durable step history') from exc
