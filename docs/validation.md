# Validation record

Validated locally on 2026-12-05 (Asia/Dhaka). This records measured results, not a claim that every external integration is production-ready.

| Check | Result |
|---|---|
| Full Python test suite | 126 passed, zero failures/errors/skips; 166.25 seconds |
| Acceptance script | A-H, Q and R passed for original and corrected readings: 20 scenario runs |
| Ruff, import contracts, JavaScript syntax | Passed; both architecture import contracts kept |
| Git whitespace check | Passed |
| Deployment YAML parsing | Passed; containers were not started |
| Process recovery | Two APIs and a separate worker exercised; surviving API stayed available, expired job was claimed a second time, duplicate action produced one effect |
| Actual local AI | Approved Scenario A recovery completed using Ollama 3B analysis and 7B planning; Scenario Q retained its injection warning |
| Final running application | UI returned HTTP 200; worker heartbeat healthy; zero queued/running jobs at final check |

The final test command used an isolated temporary directory:

```powershell
.venv\Scripts\python -m pytest -q --basetemp=data/test-release-memory-free -p no:cacheprovider --junitxml=data/validation-tests.xml
```

## Measured response times

- Fresh Scenario A analysis took roughly 41-69 seconds in successful local runs. Scenario Q took 53.56 seconds.
- With both models resident and tests exhausting virtual memory, a later A run took 102 seconds. Idle model retention was subsequently reduced to five minutes for analysis and one minute for planning.
- On the final running API, cached A replay admission took 30-74 ms and completion, including fixture loading, took 1.97-2.47 seconds. The first polled incident was visible at 1.91 seconds in one run. These are two cached samples, not an uncached speed guarantee.
- The recovery test measured health endpoint p95 of 46.92 ms across 50 sequential requests, concurrency one, after killing one API. It did not measure nginx or production load. Separately, the running application's five-minute mixed-route p95 was approximately 307 ms at the final check; these measurements are not interchangeable.

Incidents are published before semantic analysis completes. Successful validated analysis is cached for identical inputs; planner proposals, approvals and action decisions are never reused from that cache.

## Local evidence files

These generated reports are under ignored `data/` and are not included in a Git commit:

- `data/validation-tests.xml`
- `data/chaos/7f3b6e794b/result.json`
- `data/live-ai/f055409e62/evidence.json`
- `data/benchmark-compact.json`
- `data/final-runtime-smoke.json`

Existing application data was preserved, with a pre-restart backup at `data/backups/platform-before-final-1796436982.db`.

## Checks still requiring an environment or evidence

Docker was unavailable. Collector/Prometheus/Loki/Tempo/Grafana startup, nginx failover, live backend queries, exemplar navigation and an actual 90-second Collector outage remain unverified. The outbox outage test uses a simulated clock.

Browser automation was unavailable, so no visual walkthrough is claimed. HTTP/UI delivery and JavaScript syntax were checked.

Kubernetes effects, controller reconciliation, PR service/CI and post-action traffic are simulated local stand-ins. Git commits and Saga compensation use real isolated local repositories. Missing or contradictory organizer evidence is surfaced rather than invented. See [requirement-by-requirement status](requirements-status.md) for the exact limits and steps to complete the external demonstrations.
