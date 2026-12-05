"""Isolated process test: two APIs, killed API and worker, recovered lease, exactly one action effect.

Uses temporary ports and data/chaos/<id>; does not stop the user's running demo.
This tests shared-store/process recovery. nginx/container recovery needs the Docker stack.
"""
import json
import os
import site
import socket
import statistics
import subprocess
import sys
import time
import urllib.request
import uuid
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]


def request(port,path,body=None):
    data=json.dumps(body).encode() if body is not None else None
    req=urllib.request.Request(f'http://127.0.0.1:{port}'+path,data=data,headers={'Content-Type':'application/json'})
    with urllib.request.urlopen(req,timeout=3) as response:
        return json.load(response)


def until(fn,seconds=30):
    end=time.monotonic()+seconds
    while time.monotonic()<end:
        try:
            value=fn()
            if value:
                return value
        except (OSError,ValueError):
            pass
        time.sleep(.15)
    raise RuntimeError('Timed out waiting for process recovery')


def main():
    target=ROOT/'data/chaos'/uuid.uuid4().hex[:10]
    target.mkdir(parents=True)
    env=os.environ|{'REASONING_ADAPTER':'rules','WORKER_MODE':'external','DATABASE_PATH':str(target/'platform.db'),
                    'OTEL_EXPORTER_OTLP_ENDPOINT':'','PYTHONPATH':os.pathsep.join([str(ROOT),*site.getsitepackages()])}
    sockets=[socket.socket() for _ in range(2)]
    for sock in sockets:
        sock.bind(('127.0.0.1',0))
    ports=[sock.getsockname()[1] for sock in sockets]
    for sock in sockets:
        sock.close()
    processes=[]
    handles=[]
    def spawn(name,*args):
        log=(target/(name+'.log')).open('w',encoding='utf-8')
        handles.append(log)
        process=subprocess.Popen([getattr(sys,'_base_executable',sys.executable),*args],cwd=ROOT,
            env=env|{'INSTANCE_ID':name},stdout=log,stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        processes.append(process)
        return process
    try:
        api1=spawn('api-1','-m','uvicorn','chabagan.api.app:create_app','--factory','--port',str(ports[0]))
        spawn('api-2','-m','uvicorn','chabagan.api.app:create_app','--factory','--port',str(ports[1]))
        for port in ports:
            until(lambda p=port:request(p,'/health'))
        job=request(ports[0],'/jobs/replay',{'scenario':'E','actor':'chaos','role':'sre'})
        code="""import time
from chabagan.bootstrap import build
from chabagan.worker.service import Worker
from chabagan.adapters.jobs import JobQueue
ctx=build(); ctx.jobs=JobQueue(ctx.store,lease_seconds=2)
original=ctx.service.replay
def slow(*args,**kwargs):
 time.sleep(30)
 return original(*args,**kwargs)
ctx.service.replay=slow
Worker(ctx,'crash-me').run()
"""
        worker=spawn('crash-worker','-c',code)
        until(lambda:request(ports[1],'/jobs/'+job['id'])['state']=='running')
        worker.terminate()
        worker.wait(timeout=10)
        api1.terminate()
        api1.wait(timeout=10)
        assert request(ports[1],'/health')['status']=='ok'
        spawn('replacement-worker','-m','chabagan.worker.service')
        until(lambda:request(ports[1],'/jobs/'+job['id'])['state']=='completed',60)
        recovered=request(ports[1],'/jobs/'+job['id'])
        iid=recovered['result']['incident_id']
        request(ports[1],f'/incidents/{iid}/attribution',{'decision':'confirm','actor':'chaos','role':'sre','rationale':'Isolated fixture evidence verified'})
        inc=request(ports[1],f'/incidents/{iid}/plans',{'actor':'chaos','role':'sre'})
        action=inc['plan']['actions'][0]
        payload={'plan_id':inc['plan']['id'],'action_id':action['id'],'actor':'chaos','role':'sre','idempotency_key':action['idempotency_key']}
        for _ in range(2):
            dispatch=request(ports[1],f'/incidents/{iid}/jobs/actions',payload)
            until(lambda:request(ports[1],'/jobs/'+dispatch['id'])['state']=='completed')
        effects=request(ports[1],'/cluster/effects?idempotency_key='+action['idempotency_key'])
        assert len(effects)==1 and recovered['attempts']==2
        durations=[]
        for _ in range(50):
            start=time.perf_counter()
            request(ports[1],'/health')
            durations.append((time.perf_counter()-start)*1000)
        report={'passed':True,'worker_attempts':recovered['attempts'],'action_effects':len(effects),
                'api_survived':True,'health_p95_ms':round(sorted(durations)[47],2),
                'health_mean_ms':round(statistics.mean(durations),2),'measurement':'50 sequential GET /health requests, concurrency 1, after terminating API-1; nginx not exercised'}
        (target/'result.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
        print(json.dumps(report|{'evidence':str(target)},indent=2))
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)
        for handle in handles:
            handle.close()


if __name__=='__main__':
    main()
