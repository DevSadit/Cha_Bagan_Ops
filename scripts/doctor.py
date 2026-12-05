"""Read-only setup checks. Never print credentials or reset stored incidents."""
import json
import shutil
import sys
import urllib.request
from pathlib import Path


def main():
    checks={'python':sys.version.split()[0],'git':bool(shutil.which('git')),'docker':bool(shutil.which('docker')),
            'environment_file':(Path(__file__).resolve().parents[1]/'.env').exists()}
    for name,url in [('platform','http://localhost:8000/ready'),('ollama','http://localhost:11434/api/tags'),
                     ('collector','http://localhost:13133'),('prometheus','http://localhost:9090/-/ready'),
                     ('loki','http://localhost:3100/ready'),('tempo','http://localhost:3200/ready')]:
        try:
            with urllib.request.urlopen(url,timeout=1) as response:
                checks[name]='reachable' if response.status==200 else response.status
        except Exception as exc:
            checks[name]='unavailable: '+str(exc)
    print(json.dumps(checks,indent=2))


if __name__=='__main__':
    main()
