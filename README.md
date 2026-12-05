# CHA-BAGAN OPS AI

Local incident investigation and guarded remediation for the Kolapata Pay service mesh.
The UI measures customer impact, explains evidence, asks for a human decision, builds a safe plan,
executes an approved action in a simulator, and checks recovery before human closure.

**Current scope:** CP1/CP2 workflows plus durable background work, advanced SLO history, a local Git Saga,
learning, live-query adapters, and a provisioned observability stack. Kubernetes/controller effects and
post-action traffic remain simulated. See [requirement evidence and remaining limitations](docs/requirements-status.md)
before claiming complete Part II compliance.

## Start on Windows

From this project directory:

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
# Only when .env does not already exist:
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
ollama pull qwen2.5:3b-instruct
ollama pull qwen2.5:7b-instruct
powershell -ExecutionPolicy Bypass -File scripts\run.ps1
```

Keep Ollama running. Open **http://localhost:8000/ui/**. The script starts the API and a separate worker.
If port 8000 is already occupied, stop your earlier launch first. Existing incidents are retained in `data/platform.db`.
Do not run the reset script unless you intentionally want to remove demo data.

For macOS/Linux, activate your virtual environment and run `sh scripts/run.sh`.
For a single-process development launch, use `WORKER_MODE=embedded` and
`python -m uvicorn chabagan.api.app:create_app --factory --host 127.0.0.1 --port 8000`.

Check setup without changing data:

```powershell
.venv\Scripts\python scripts\doctor.py
```

The telemetry backends are optional for fixture replays. Their absence does not prevent A-Q from running.

## A simple demonstration

1. Select **A**, **Original data**, then **Replay**. Customer impact appears before AI finishes.
   A durable job continues if you refresh. The page shows elapsed time and the incident appears in the left list.
2. Inspect customer failures, burn windows, exact changed object/field, proof, trace interpretation and history.
3. Enter a reason and **Confirm cause**. Create the plan. Read the hold reason for the recent human change.
4. Change your role to **Platform engineer**, add a reason and approve the exact rollback.
5. Execute it, then **Verify**. An executed action alone does not prove recovery. Close only after verification succeeds.
6. Send the same action again: it returns the original outcome, records the repeat and applies no second effect.
7. Open **History, evidence and learning**. Review the postmortem and record an operator lesson.

For the autonomous agent, confirm the cause first, approve any held action, then choose **Configured AI** and run it.
The 7B planner may take longer than the initial explanation on a CPU. Kill switch and Take over remain available.
A question, budget stop, or refused action is visible in the trajectory; it is not silently replaced with an unsafe action.

Useful follow-up demonstrations:

| Select | Show |
|---|---|
| F | Recent/emergency human change held with the named guard |
| G | Self-healing controller blocks live patch; reviewed local Git PR route and Saga history |
| H | Failed earlier remediation escalates; platform stays readable |
| I / O | Retained history and all four burn tiers |
| J | Incomplete supplied evidence; no invented pool diagnosis |
| K / L | Multiple change sources / database dependency evidence |
| M | Cause reverted, symptoms persist; held owner-reviewed load shedding, no rollback loop |
| N | Route latency SLI and limited severity |
| P | Scrape gaps, missing spans and declined attribution |
| Q | Prompt injection flagged and ignored |
| R | Replay A, select **Faulty AI** in the agent controls; inspect named guardrail refusals |

The **Platform health and alerts** panel shows worker availability, queue depth, observed API latency and alert conditions.
The scenario selector also exposes the ten supplied advanced variants (V1-V10).
The advanced panel shows counters, scrape gaps, resets, merchant impact, latency routes and candidate provenance.
**Settings > Capture live telemetry** queries configured Prometheus/Loki/Tempo; it reports backend gaps explicitly.

## AI response time

The initial investigation now uses two structured semantic calls instead of four. Responses have bounded schemas,
Ollama keeps analysis warm for five minutes and the larger planner for one minute to limit idle RAM use. Validated results are cached only for identical evidence, model, provider and code.
The cache never stores planner proposals, approvals or action decisions. The UI labels cache hits.

Measured locally on the existing CPU: uncached Scenario A analysis took roughly **41-69 seconds** in successful runs;
a repeated identical A took **0.88 seconds**; Q took **53.56 seconds** and retained its injection warning.
With both models resident and concurrent tests exhausting virtual memory, a later run took 102 seconds and a cached replay took 7 seconds including loading the fixture. Idle model retention was shortened after finding that memory pressure. These are individual local measurements, not a latency guarantee. New evidence and changed model/code invalidate the cache.
The incident is published before those semantic calls complete, and replay no longer holds an HTTP request open. On the final running API, job admission took **30-74 ms**, the first polled incident was visible at **1.91 seconds**, and cached Scenario A replays completed in **1.97-2.47 seconds**, including fixture loading. The localhost client measurements are in `data/final-runtime-smoke.json`.

Keep `LLM_MODEL=qwen2.5:3b-instruct` and `LLM_PLANNER_MODEL=qwen2.5:7b-instruct` for the tested setup.
The smaller planner asked a redundant approval question in the smoke test; the 7B planner completed the approved A recovery.
`REASONING_ADAPTER=rules` is a fast deterministic demonstration mode, clearly labelled; it does not demonstrate real AI.

## Two APIs, separate worker and monitoring

Docker Desktop with Linux containers is required for this path:

```powershell
docker compose up --build -d
# Full observability profile; this environment value addresses the collector inside Docker:
$env:OTEL_EXPORTER_OTLP_ENDPOINT = 'http://otel-collector:4318'
docker compose --profile telemetry up --build -d
```

Open UI `localhost:8000`, Grafana `localhost:3000`, Prometheus `localhost:9090`, Loki `localhost:3100`, Tempo `localhost:3200`.
Direct API instances are available at `localhost:8001` and `localhost:8002`; inspect `X-Instance` headers.
The local shared SQLite volume uses WAL, transactional dispatch, leased jobs, persistent idempotency and notification outboxes.
This is a single-host local HA stand-in. A multi-host deployment would need a transactional shared database such as PostgreSQL.

Replay advanced telemetry through the real Collector pipeline:

```powershell
.venv\Scripts\python scripts\replay_telemetry.py I --shift-to-now --endpoint http://localhost:4318
```

The replay script buffers OTLP on disk before sending it. If delivery fails, run it again without changing timestamps,
or start a local worker with `OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318` to drain that database's outbox.
The local Python database and Docker named-volume database are separate; do not expect a Docker worker to drain the local file.
Collector exporter queues persist for backend outages. There is one tail sampler so a trace is not split between samplers.

**Docker was not available in the implementation environment.** Compose configuration and adapters are supplied;
container startup, nginx failover, Grafana panels and the live 90-second Collector outage must still be exercised on a Docker host.
Do not describe the simulated-clock outbox test as a measured Collector outage.

## Verification

```powershell
.venv\Scripts\python -m pytest
.venv\Scripts\python -m ruff check chabagan tests scripts
.venv\Scripts\lint-imports
node --check chabagan/ui/app.js
.venv\Scripts\python scripts\acceptance.py
.venv\Scripts\python scripts\acceptance.py --reading corrected
.venv\Scripts\python scripts\chaos_smoke.py
.venv\Scripts\python scripts\live_ai_smoke.py --scenario A
```

Tests use isolated databases. `chaos_smoke.py` launches two APIs on temporary ports, kills one API and a worker,
recovers the leased job with a replacement worker, and checks one effect after duplicate action dispatch.
`live_ai_smoke.py` uses actual Ollama inference and only simulated remediation; reports go under ignored `data/`.
The OpenAPI reference is **http://localhost:8000/docs**. Export Prometheus SLO rules with **GET /slo/export**.
The exported rules assume canonical, non-overlapping edge request counters; scrape gaps have a separate alert.

## Design and evidence

- [Architecture, ports, data flow and consistency](docs/architecture.md)
- [Requirement-by-requirement status and fixture limitations](docs/requirements-status.md)
- [Measured validation results and remaining external checks](docs/validation.md)
- [Architecture decisions](docs/adr/README.md)
- [Earlier checkpoint-2 audit and measurements](docs/checkpoint2-history.md)
- Supplied problem statement and plans: `docs/statement/`; API/fixture definitions: `docs/organizers/`.

No real Kubernetes cluster or remote GitHub repository is modified. This repository is a local hackathon system;
roles are selected in the demo UI, not authenticated production identities. Keep the supplied stack on localhost.
