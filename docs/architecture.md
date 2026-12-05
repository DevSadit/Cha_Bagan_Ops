# Architecture

## C4 context

```mermaid
flowchart LR
  Operator[On-call engineer] --> Platform[CHA-BAGAN OPS AI]
  Platform --> Operator
  Fixture[Supplied telemetry fixtures] --> Platform
  Mesh[Instrumented service mesh] --> Collector[OpenTelemetry Collector]
  Collector --> Backends[Prometheus / Loki / Tempo]
  Backends --> Platform
  Platform --> Ollama[Local Ollama reasoning]
  Platform --> LocalGit[Isolated local Git PR stand-in]
  Platform --> Simulator[Simulated cluster and post-action telemetry]
```

## C4 containers

```mermaid
flowchart TB
  Browser[Operator UI] --> Nginx[nginx :8000]
  Nginx --> API1[FastAPI instance 1]
  Nginx --> API2[FastAPI instance 2]
  API1 --> Store[(SQLite WAL shared local volume)]
  API2 --> Store
  Worker[Separate worker] --> Store
  Worker --> Core[Pure Python domain core]
  Core --> Ports[Driven port contracts]
  Ports --> AI[Ollama / validated cache / rules fallback]
  Ports --> Git[Local Git Saga]
  Ports --> Cluster[Simulated cluster]
  API1 --> Live[Bounded live-query snapshot adapter]
  API2 --> Live
  Live --> Telemetry[Prometheus / Loki / Tempo]
  Worker --> Collector[Collector]
  API1 --> Collector
  API2 --> Collector
  Collector --> Telemetry
  Grafana[Grafana dashboard] --> Telemetry
```

## Boundaries and contracts

`core/` owns records, state transitions, burn calculations, attribution, the recovery ladder,
safety policy, verification and the bounded agent. Import contracts prevent it importing FastAPI,
Pydantic, YAML, SDKs, drivers, adapters or the composition root. `bootstrap.build()` selects adapters.

| Port | Local adapter / contract |
|---|---|
| IncidentCommand | `IncidentService`; HTTP and worker drive the same commands |
| RequestQuery | Stored normalized observations; no borrowing another service's traffic |
| MetricsQuery | Stored aggregate metrics and aligned cumulative samples; resets/gaps retained |
| LogQuery / TraceQuery | Stored normalized records; stable IDs and trace-parent joins |
| ChangeEventQuery | Git, GitOps, Kubernetes audit and feature-flag records |
| TelemetryIngest | Part I / advanced fixture parsers; live capture produces the same bundle |
| Reasoning | Rules, fault or LLM; structured schema, exact evidence IDs, fenced untrusted content |
| Remediation | Simulated effects plus local Git Saga; persistent idempotency, no remote writes |
| AuditStore | SQLite events, projections, plans, approvals, budget ledger, settings and keys |
| Notification | In-app notifications; durable dispatch destination is the local inbox |
| Clock | Replay time for fixture policy; wall clock for audit and process liveness |
| Observer | Domain timing contract; OTel SDK and local measurements live in the adapter |

## Durable work and event replay

`POST /jobs/replay`, `/datasets/{id}/jobs/replay`, and incident `/jobs/actions` / `/jobs/agent`
return a job ID promptly. The UI polls that ID. A worker claims with `BEGIN IMMEDIATE`, renews its
lease, and finishes only if it still owns the job. Another worker can reclaim expired work.
Two active jobs for the same entity cannot be claimed concurrently. After three interruptions the
job becomes an explicit failure requiring review. Domain action idempotency survives job retries.

Every incident commit appends its domain events, a projection checkpoint and an in-app notification
in one transaction with the plan/action/budget records. `GET /incidents/{id}/event-projection`
reconstructs the latest incident solely from ordered checkpoints. The normal history omits bulky
checkpoint payloads; original payloads remain in the event table. Legacy incidents created before
checkpoints were introduced have no reconstructable baseline until a new state commit.
This implements incident replay, not a complete event-only reconstruction of raw telemetry or all database tables.

Cluster effects and command completion use separate transactions. The persistent effect key closes
the crash window: retrying after an applied effect returns that effect and can finish recording the command.
SQLite is a supported local single-host stand-in, not a multi-host filesystem database.

## Safety and recovery

The order is recent human change, declared emergency, controller ownership, sync window,
idempotency, blast radius, autonomy and exact human approval. Global budgets and a kill switch
also gate execution. A human correction preserves provenance and ownership information.
The AI proposes; the core checks tools, arguments, evidence, state and permissions.

Local Git work records PR open, local CI, existing human review, merge and simulated sync.
Sync checks field preconditions inside the cluster transaction. A failed merge/sync closes the PR
and reverses the local Git merge in reverse step order; failed compensation is explicitly recorded.
This is not GitHub integration or a live Argo/Flux controller. See ADR 003.

Verification uses persisted post-action observations and the same SLI evaluator. It distinguishes
cause removal from symptom resolution and requires a configured observation hold, default 300 seconds.
The fixture adapter simulates that window; this is not a 300-second live production observation.
M-like evidence of an already-synced revert with persistent errors produces a held load-shedding
recommendation. It never repeats the reverted rollback or invents an absent route/configuration.

## Telemetry and bounded queries

Live capture uses PromQL range queries, LogQL and TraceQL. Limits: 15-second overall dispatch
budget, 3-second request timeouts, 16 MB per response, 200 series/logs and 5 traces. A request already
in progress may finish after the dispatch budget; backend timeouts remain bounded. Circuit breakers
avoid repeated dead-backend waits. Raw metric/log/span evidence is persisted before investigation.
No live query silently falls back to a fixture. Missing logs/traces, absent parents and sample caps
appear as gaps; no metrics prevents an unsupported incident evaluation.

Collector exporters have persistent queues and retries. Fixture OTLP replay additionally has a
SQLite outbox for a Collector outage. Delivery is at least once, with original trace identities,
timestamps and cumulative counter values. Platform SDK queues are bounded in memory; they are not
a guaranteed durable export buffer during a platform-process crash.

## Platform SLO and measurements

The local dashboard measures HTTP request success ratio and observed p95 over a rolling five minutes,
queue depth and worker heartbeat. Success means HTTP status below 500; this measures platform serving
availability, not whether an operator's request was authorized or an incident recovered. The intended
availability objective is 99.9%. Report measured percentiles with route, count and concurrency.

Three durable alert transitions cover monitored-service burn, worker heartbeat/stalled queue and
controller-reverted actions. Recovery/acknowledgement clears them with history. These conditions are
local platform alerts, not a configured external paging integration.

Reference configuration follows the primary [Collector resilience guide](https://opentelemetry.io/docs/collector/resiliency/),
[Prometheus API](https://prometheus.io/docs/prometheus/latest/querying/api/),
[Tempo API](https://grafana.com/docs/tempo/latest/api_docs/) and
[Loki structured metadata requirements](https://grafana.com/docs/loki/latest/get-started/labels/structured-metadata/).

Flux fixture ownership follows the controller's documented [reconciliation interval and drift correction](https://fluxcd.io/flux/components/kustomize/kustomizations/). A later successful reconciliation can restore an earlier Git revision over a newer out-of-band patch.
