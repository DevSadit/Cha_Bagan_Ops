import json
import os
import sys
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
os.environ['REASONING_ADAPTER'] = 'rules'
from chabagan.bootstrap import build

def fresh(label):
    return build(db_path=str(ROOT / 'tmp/cp2-review' / (label + uuid4().hex + '.db')))

a = fresh('duplicate')
s = a.service
ds = s.load_fixture('A')
first = s.replay(ds.id)
before = s.budget_overview()[0]
second = s.replay(ds.id)
after = s.budget_overview()[0]
out = [{'probe': 'same_dataset_replayed_twice', 'dataset': ds.id,
        'incidents': [first['incident_id'], second['incident_id']],
        'budget_before': before['consumed'], 'budget_after': after['consumed'],
        'charged_failures': sum(x['errors'] for x in after['by_incident'])}]

a = fresh('small-edit')
s = a.service
ds = s.load_fixture('A', 'corrected')
iid = s.replay(ds.id)['incident_id']
i = s.decide_attribution(iid, 'confirm', 'reviewer', 'sre', 'Review probe')
cause = i['attribution']['cause']
i = s.create_plan(iid, 'reviewer', 'sre')
x = i['plan']['actions'][0]
i = s.decide_approval(iid, i['plan']['id'], x['id'], 'approve', 'reviewer', 'platform_engineer',
                      'Increase from 20 to only 21', edits={'to_value': '21'})
x = i['plan']['actions'][0]
s.execute(iid, i['plan']['id'], x['id'], 'reviewer', 'platform_engineer', x['idempotency_key'])
i = s.verify(iid)
out.append({'probe': 'corrected_A_small_edit_verification', 'related_changes': cause['related_changes'],
            'executed_fields': [e['field'] for e in s.remediation.effects()], 'verification': i['verification']})
print(json.dumps(out, indent=2))
(ROOT / 'tmp/cp2-review/inherited-probe-results.json').write_text(json.dumps(out, indent=2), encoding='utf-8')
