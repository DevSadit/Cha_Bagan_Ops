"""Exercise the configured real model against an isolated simulated incident; save auditable evidence."""
import json
import argparse
import os
from pathlib import Path
import sys
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from chabagan.bootstrap import build  # noqa: E402


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--scenario', choices=['A', 'E'], default='E')
    args = parser.parse_args()
    os.environ['REASONING_ADAPTER'] = 'llm'
    os.environ['AGENT_STEP_DELAY_SECONDS'] = '0'
    target = ROOT / 'data' / 'live-ai' / uuid.uuid4().hex[:10]
    target.mkdir(parents=True)
    app = build(db_path=str(target / 'smoke.db'))
    svc = app.service
    ds = svc.load_fixture(args.scenario)
    result = svc.replay(ds.id)
    inc = svc.incident(result['incident_id'])
    print(json.dumps({'stage': 'analysis', 'ai': inc.get('ai'), 'flags': inc['review_flags']}, indent=2), flush=True)
    if not inc['review_flags'] and inc['status'] == 'ATTRIBUTED':
        svc.decide_attribution(inc['id'], 'confirm', 'smoke-test-operator', 'sre',
                               'Controlled fixture: verify the attributed cause in an isolated simulated cluster.')
        if args.scenario == 'A':
            planned = svc.create_plan(inc['id'], 'smoke-test-operator', 'sre')
            action = planned['plan']['actions'][0]
            svc.decide_approval(inc['id'], planned['plan']['id'], action['id'], 'approve', 'smoke-test-operator',
                                'platform_engineer', 'Approve this exact restoration in the isolated simulator.')
        app.runner.start(inc['id'], 'configured', background=False)
    inc = svc.incident(inc['id'])
    report = {'adapters': app.adapters, 'incident': inc, 'effects': svc.remediation.effects()}
    output = target / 'evidence.json'
    output.write_text(json.dumps(report, indent=2, default=str), encoding='utf-8')
    success = bool(inc.get('verification', {}).get('recovered')) and all(
        m['adapter'] == 'llm' and m['ok'] and not m['fell_back'] for m in inc['ai'].values() if m)
    print(json.dumps({'success': success, 'status': inc['status'], 'evidence': str(output)}, indent=2))
    return 0 if success else 1


if __name__ == '__main__':
    raise SystemExit(main())
