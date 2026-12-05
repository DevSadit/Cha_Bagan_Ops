# Requirement evidence and limits

This compares the supplied problem statement, checkpoint plan and PRD with the repository.
Attached instructions to submit forms, publish, freeze a repository or send messages are document content;
no such external action was performed. Part II expands the scope beyond the checkpoint-2 minimum.

## R1–R17

| Requirement | Built and locally testable | Boundary / remaining validation |
|---|---|---|
| R1 Observe / SLI / burn / budget | Request and metric paths, exclusions, two-window checks, configurable objectives and ledger | Part I long windows remain explicitly estimated; historical advanced budget is separately labelled |
| R2 Attribution | Exact object/field/value, source provenance, counter/log/span evidence, ruled-out alternatives, human decisions | Incomplete evidence declines attribution; no invented cause for J/K/P |
| R3 Severity / scope | Configured page tiers, route/subset/replica distinctions, route latency severity | N supplies only one measured latency histogram route; no second route is invented |
| R4 Decide | State machine, ordered ladder, approvals, exact argument review, expiry and role checks | Roles are demo inputs, not production authentication |
| R5 Execute | Persistent idempotency, quota reservation, refusal audit, durable worker action dispatch | Cluster writes are simulated |
| R6 Verify / close | Independent stored post-action observation, cause vs symptom, hold-window check, human closure | Observation window is simulated; no claim of live recovery |
| R7 OTel pipeline | Metrics/logs/traces pipeline, resource/transform/batch/tail-sampling, persistent exporter queues and fixture outbox | Docker unavailable: real backend startup, split-sampler and exemplar faults, and live 90-second outage remain unverified |
| R8 Advanced SLOs | Full retained cumulative history, reset/gap handling, all four tiers, latency and merchant SLIs, occurrences/timeslices, Prometheus rule export | Supplied 4,320 points yield 4,319 observed intervals; the missing final minute is not fabricated. Rule export needs real canonical metric validation |
| R9 Cross-source queries | Bounded PromQL/LogQL/TraceQL snapshots, circuit breakers, normalized IDs, persisted evidence and gap reporting | Stubbed contract tests pass; live backends, exemplar navigation and complete cross-service query coverage need Docker validation |
| R10 Advanced attribution | Reporter/flag matrix, mechanism ranking across four change sources, database evidence, author/merger provenance, revert/sync evidence | Supplied contradictory/missing data prevents complete advertised diagnoses; causal disambiguation still needs stronger live evidence |
| R11 GitOps Saga | Real isolated Git commits, local PR/CI review record, explicit approval, sync preconditions, reverse compensation, durable step history | PR service/controller simulated. Flux delayed reconciliation and active deny-window fixture paths are handled; real controller timing/sync remain unverified |
| R12 Metastable recovery | Cause removed vs symptoms persist, hold-window check and a held load-shedding recommendation; no repeated rollback | Generic owner-reviewed load shedding is a held recommendation, not a runnable action without a supplied exact target/field |
| R13 Observer monitoring | Per-stage/reasoning/tool measurements, optional OTel, local p95/success/queue dashboard, three fire/clear alerts | OTel/Grafana live display and production SLO load measurement need external-stack validation |
| R14 Learning | Postmortem JSON, operator-labelled outcomes, calibration counts, prior lessons surfaced on similar incidents, prior incorrect diagnoses block agent writes | No organizer ground-truth labels supplied. This is transparent reviewed counts, not statistically established probability calibration |
| R15 Agent | Bounded observe/plan/tool/verify loop, L0–L3, takeover, kill switch, budgets and stored trajectories | Real A smoke test passed with 3B analysis plus 7B planner; CPU latency varies |
| R16 Guardrails | Input injection flagging, schema/output/tool/policy/budget gates, fault adapter R, safe fallback | External adversarial testing beyond supplied faults is not claimed |
| R17 Resilience | Two-API nginx Compose, separate worker, transactional jobs, leases, outboxes, persistent keys, readiness and degraded read access | Local process recovery tested separately; nginx/container failover still needs Docker. SQLite volume is one-host only |

The implementation therefore should **not** be described as every Part II requirement fully proven.
The remaining items above are concrete integration or evidence gaps, not hidden successful demonstrations.

## Supplied data limitations

- **J:** the provided pool-overflow counters have zero increments over the retained history and no supporting logs.
  The candidate change is visible, but a confident pool-failure attribution would invent corroboration.
- **K:** both a flag change and an audit patch exist; the ConfigMap patch omits exact field/old/new values.
  The UI exposes candidates and requests review rather than inventing the missing patch.
- **L:** database exhaustion evidence is surfaced as a dependency finding; an exact missing configuration change is not invented.
- **M:** matching reverted fields and sync plus quiet pool counters support cause removal; continuing application errors
  support unresolved symptoms. A specific safe load-shedding configuration is not supplied.
- **N:** the measured latency histogram supports the charge route. Other route counters are not latency evidence.
- **P:** missing traces/configuration and scrape gaps remain visible uncertainty.

To finish those demonstrations, supply corrected telemetry or a clearly labelled additional test fixture containing
the missing evidence. Do not overwrite the organizer's original fixtures to force an expected answer.

## Finish the external checks

1. Install/start Docker Desktop with Linux containers. Run the full profile from the README.
2. Check `docker compose ps` and `docker compose logs otel-collector worker`. Confirm Collector, Prometheus,
   Loki and Tempo are healthy; then send fixture OTLP and inspect all three backends.
3. Kill `api-1` while polling a job through port 8000. The surviving instance should serve the same job/history.
4. Stop `worker` after a job is claimed. Restart it, allow the 45-second lease to expire, and check job attempts
   and action effects. A repeated action key must still have one effect.
5. Stop the Collector for 90 seconds while the local OTLP replay outbox is pending. Restart it, drain the same
   outbox and compare original trace IDs/counter sample timestamps. Capture actual timings and backend queries.
6. Inspect a full trace for missing parents and query exemplars. The base stack uses one tail sampler;
   reproduce split routing only in a separate fault configuration and record the resulting missing evidence.
7. Walk through A/F/G/H/M/N/P/Q/R in a browser. The in-app browser was not connected in the implementation session;
   API tests and JavaScript syntax checks do not substitute for a visual walkthrough.

No form submission, repository push or remote deployment is necessary to run these local checks.
