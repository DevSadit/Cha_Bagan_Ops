import json
import os
import sys
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
os.environ['REASONING_ADAPTER'] = 'rules'
from chabagan.bootstrap import build

app = build(db_path=str(ROOT / 'tmp/cp2-review' / ('correction-' + uuid4().hex + '.db')))
s = app.service
ds = s.load_fixture('G')
iid = s.replay(ds.id)['incident_id']
i = s.incident(iid)
cause = i['attribution']['cause']
corr = {k: cause[k] for k in ('object_kind', 'object_name', 'field', 'previous_value', 'current_value', 'change_event')}
i = s.decide_attribution(iid, 'correct', 'reviewer', 'sre', 'Confirm same cause via correction form', corr)
i = s.create_plan(iid, 'reviewer', 'sre')
a = i['plan']['actions'][0]
guard = next(g for g in a['safety']['decisions'] if g['guard'] == 'self_heal_owner')
i = s.decide_approval(iid, i['plan']['id'], a['id'], 'approve', 'reviewer', 'platform_engineer', 'Review probe')
result = s.execute(iid, i['plan']['id'], a['id'], 'reviewer', 'platform_engineer', a['idempotency_key'])
out = {'probe': 'correct_G_same_cause', 'original_repository': cause.get('repository'),
       'corrected_repository': i['attribution']['cause'].get('repository'), 'self_heal_guard': guard,
       'execution': result['status_code'], 'effects': len(s.remediation.effects()), 'outcome': result['outcome']}
print(json.dumps(out), flush=True)
(ROOT / 'tmp/cp2-review/correction-probe-result.json').write_text(json.dumps(out, indent=2), encoding='utf-8')

# Only disposable regenerated fixtures are changed. Rename evidence record IDs, preserving their references.
src = ROOT / 'tmp/cp2-review/seed42'
dst = ROOT / 'tmp/cp2-review/seed42-renamed'
mapping = {}
docs = [(p.relative_to(src), json.loads(p.read_text(encoding='utf-8'))) for p in src.rglob('*.json')]
def collect(obj):
    if isinstance(obj, dict):
        value = obj.get('id')
        if isinstance(value, str) and value.startswith(('MET-', 'LOG-', 'SPN-', 'CFG-')):
            mapping.setdefault(value, 'REVIEW-' + uuid4().hex[:12])
        for v in obj.values(): collect(v)
    elif isinstance(obj, list):
        for v in obj: collect(v)
for _, d in docs: collect(d)
def rewrite(obj):
    if isinstance(obj, str):
        if obj in mapping: return mapping[obj]
        # Fault-fixture raw JSON refers to evidence IDs; keep those references internally consistent.
        if obj.startswith('{'):
            for old, new in mapping.items(): obj = obj.replace('"' + old + '"', '"' + new + '"')
        return obj
    if isinstance(obj, dict): return {k: rewrite(v) for k, v in obj.items()}
    if isinstance(obj, list): return [rewrite(v) for v in obj]
    return obj
for rel, d in docs:
    p = dst / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(rewrite(d), separators=(',', ':')), encoding='utf-8')
print(json.dumps({'renamed_evidence_ids': len(mapping), 'files': len(docs), 'destination': str(dst)}), flush=True)
