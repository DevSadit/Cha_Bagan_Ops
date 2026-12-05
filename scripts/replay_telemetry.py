"""Buffer advanced fixture OTLP locally, then deliver through the Collector. Safe to rerun.

python scripts/replay_telemetry.py I --shift-to-now --endpoint http://localhost:4318
The worker retries unsent batches after an outage; originals remain in the SQLite outbox.
"""
import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from chabagan.bootstrap import build  # noqa: E402
from chabagan.adapters.telemetry_outbox import TelemetryOutbox  # noqa: E402
from chabagan.core.timeutil import parse_ts  # noqa: E402


def shift(value, delta):
    if isinstance(value,dict):
        return {k:str(int(v)+delta) if k.endswith('UnixNano') else shift(v,delta) for k,v in value.items()}
    if isinstance(value,list):
        return [shift(v,delta) for v in value]
    return value


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('scenario',choices=list('IJKLMNOPQ'))
    parser.add_argument('--endpoint',default='http://localhost:4318')
    parser.add_argument('--shift-to-now',action='store_true')
    args=parser.parse_args()
    root=Path(__file__).resolve().parents[1]
    fixture=json.loads((root/'fixtures/advanced'/f'scenario-{args.scenario}.json').read_text(encoding='utf-8'))
    ctx=build()
    outbox=TelemetryOutbox(ctx.store,args.endpoint)
    start=parse_ts(fixture['window']['start']).timestamp()
    end=parse_ts(fixture['window']['end']).timestamp()
    delta=int((time.time()-end)*1e9) if args.shift_to_now else 0
    for signal,payload in fixture['otlp'].items():
        outbox.enqueue(signal,shift(payload,delta))
    # Send cumulative counters in bounded minute batches; Prometheus handles resets from start times.
    step=fixture['window'].get('step_seconds',60)
    starts={}
    for index in range(max(len(c['values']) for c in fixture['counters'])):
        metrics=[]
        for number,counter in enumerate(fixture['counters']):
            if index>=len(counter['values']) or counter['values'][index] is None:
                continue
            value=counter['values'][index]
            if number not in starts or (index and counter['values'][index-1] is not None and value<counter['values'][index-1]):
                starts[number]=int((start+index*step)*1e9)+delta
            point={'attributes':[{'key':k,'value':{'stringValue':str(v)}} for k,v in counter.get('labels',{}).items()],
                   'timeUnixNano':str(int((start+index*step)*1e9)+delta),'startTimeUnixNano':str(starts[number]),'asDouble':value}
            data={'dataPoints':[point]}
            kind='gauge' if counter.get('type')=='gauge' else 'sum'
            if kind=='sum':
                data.update(aggregationTemporality=2,isMonotonic=True)
            metrics.append({'name':counter['name'],kind:data})
        outbox.enqueue('metrics',{'resourceMetrics':[{'resource':{'attributes':[{'key':'service.name','value':{'stringValue':'fixture-replay'}}]},'scopeMetrics':[{'scope':{'name':'fixture-replay'},'metrics':metrics}]}]})
    sent=outbox.flush(5000)
    print(json.dumps({'sent':sent,'outbox':outbox.status()},indent=2))


if __name__=='__main__':
    main()
