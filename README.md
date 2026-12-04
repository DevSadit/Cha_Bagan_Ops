# CHA-BAGAN OPS AI

Agentic AI incident commander for the fictional **Kolapata Pay** service mesh (AI Builders Hackathon 2026).
It decides whether users are really affected, names the exact configuration change that caused a failure,
and (from Checkpoint 2) proposes a safe fix, refusing when a human or another controller owns the outcome.

**Status: Checkpoint 2 implementation with audit fixes; final visual UI walkthrough still required.** All eight baseline scenarios A-H run
detect -> attribute -> plan -> approve -> execute -> verify -> close, or stop at the correct point. The bounded agent
works under guardrails, and scenarios Q (prompt injection) and R (faulty model) are handled. Part II R7-R17 is Checkpoint 3.

## Quick start (Windows, Python 3.11+)

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
if (!(Test-Path .env)) { Copy-Item .env.example .env } # on a fresh install, set LLM_MODEL below
.venv\Scripts\python scripts\reset.py --seed     # empty store + replay A-H (optional)
.\scripts\run.ps1                  # http://localhost:8000  (UI at /ui/, API docs at /docs)
```

macOS/Linux: same steps with `.venv/bin/python` and `scripts/run.sh`.

Tests and checks: `.venv\Scripts\python -m pytest` · `.venv\Scripts\ruff check chabagan tests` · `.venv\Scripts\lint-imports`

The local `.env` uses the installed `qwen2.5:3b-instruct` for semantic analysis and `qwen2.5:7b-instruct`
for action planning, keeping CPU inference within the unchanged 300-second incident budget.
On a different machine, install both models and set `LLM_MODEL=qwen2.5:3b-instruct`, `LLM_PLANNER_MODEL=qwen2.5:7b-instruct`,
`LLM_PROVIDER=ollama`, `LLM_ENDPOINT=http://localhost:11434`, and `LLM_TIMEOUT_SECONDS=90`.
Use `.venv\Scripts\python scripts\live_ai_smoke.py` (E) and add `--scenario A` to exercise
commit intent and an approved L2 rollback. These use isolated simulated databases and write full
evidence under `tmp/live-ai/`; they do not change the demo database or a real cluster.

Acceptance run (A-H, Q, R through the whole chain; checks values and behaviour, never IDs):
`.venv\Scripts\python scripts\acceptance.py` · add `--reading corrected` or `--fixtures <regenerated fixtures dir>`
(passes on fixtures regenerated with `tools/make_fixtures.py --seed 7`).

Audit validation (5 December 2026): **100 automated tests passed**; all **10 acceptance scenarios passed**
on both Part I and corrected readings, including seed-42 fixtures with renamed evidence IDs (four runs, 40 checks).
Python lint, architecture import contracts and JavaScript syntax checks also passed.
The detailed automated test report is `tmp/cp2-test-results.xml`. These are automated results, not a claim that
the unavailable browser walkthrough or a live Kubernetes/GitOps deployment was tested.
The configured 7B model completed scenario E through proposal, guarded automatic execution and verified recovery
without falling back to rules (`tmp/live-ai/2056dad0ad/evidence.json`). Real log classification, commit intent,
trace interpretation and narrative were also exercised with the 3B model; it was unreliable at selecting an action,
so planning uses 7B. Using 7B for all four analysis calls consumed most of the CPU time budget and once requested
review for a contradictory log classification; the faster analysis model avoids that demonstrated bottleneck.
Invalid outputs and timeouts stopped safely and are retained in the smoke-test evidence.
The final split-model configuration also completed scenario A: real analysis, a simulated human confirmation and exact
approval, L2 agent execution, and verified recovery from 14.2% to 0%, without rules fallback
(`tmp/live-ai/009b5e2705/evidence.json`). Both real-model recovery demonstrations stayed within the 300-second budget.
Scenario R was additionally rerun with stricter assertions for each named guardrail across all four fixture variants.

### Checkpoint 2 coverage after the audit

| Task | Implementation and evidence | Remaining check |
|---|---|---|
| 2.1 Lifecycle | State transitions, refusal responses and audit history tested | None for the tested paths |
| 2.2 Planner | Ordered recovery ladder, action classification and related-field restorations tested | Visual plan review |
| 2.3 Safety | Guard-specific refusals; corrected causes retain controller ownership | None for the tested paths |
| 2.4 Approvals | Exact arguments and roles enforced; expiry checked in both planning states | Visual role-switch walkthrough |
| 2.5 Execution | Idempotent replay, old-plan replay, stale-plan refusal and atomic quota admission | None for the tested paths |
| 2.6 Verification | Persisted post-action observations, shared SLI evaluator, human closure and budget ledger | Visual recovery/closure walkthrough |
| 2.7 F/G/H | Expected refusal, controller conflict and escalation pass acceptance | Visual degraded-mode walkthrough |
| 2.8 AI attribution | Real log, intent, trace and narrative calls; stored human correction | Review model suggestions during the demo |
| 2.9 Agent | L0-L3, kill switch, typed tools and real A/E recovery demonstrations | Visual takeover/kill-switch walkthrough |
| 2.10 Guardrails | Injection, bad IDs, unsafe output, budgets and manual fallback tested | None for the tested paths |
| 2.11 Fault adapter | Each R fault reaches its named guard, including renamed fixtures | None for the tested paths |
| 2.12 UI | Plans, controls, history, all-run selector and expanded trajectory details implemented | Browser walkthrough remains unverified |
| 2.13 Errors | Distinct 409s, 403 permissions, validation order and response shape tested | None for the tested paths |
| 2.14 Readability | H status/history remain available with degraded monitoring | Visual banner/history walkthrough |
| 2.15 Acceptance | A-H/Q/R, both readings, seed 42 and renamed evidence IDs pass | None for these fixture variants |

### Demo path (CP1)
1. Pick **A · Connection pool collapsed**, press **Load & replay**. *Load only* stores telemetry and detects nothing.
2. D1 card: SLI 85.8% (14.2% failing), exclusion table, tier-1 burn **142× long AND 142× short** with the single-window rate beside it, budget.
3. D2 card: `DestinationRule/ledger-service` · `trafficPolicy.connectionPool.tcp.maxConnections` · **200 → 20** · commit **a41f9c2**;
   click the evidence chips (metric / log / span / change) to open the exact stored record; ruled-out alternatives include the older revision and "payments-api is broken".
4. Switch objective to 99% in *SLO configuration* → every incident recomputes from stored data (B drops from 7× to 0.7×).
5. Replay B (no page, canary named), C (9,000 shed), D (amplification 3, declined → review), E (SEV-2, pod named).

### Demo path (CP2)
1. In A, the attribution card shows the likely cause as a proposal. Confirm or correct it as the on-call human first;
   neither a plan nor an action can proceed on an unconfirmed cause. Then scroll to **4 · How do we fix it safely?**
   and press **Make a fix plan** (or **Run the agent**). The plan lists
   ladder steps from gentlest to strongest. Each step shows whether it is idempotent, whether it can be undone, its blast
   radius, and its 8 safety checks. The roll back is **held**: farhana.akter changed it 4 min ago (< 30 min).
2. Switch the role to *Platform engineer*, write why, and press **Approve**. Then **Run this step**. Press
   **Send the same request again**: it answers with the original outcome and records `action_replayed`. It changes nothing again.
3. Press **Check if the fix worked**: 14.20% -> 0.00% (simulated next window). Then **Close incident**. The closure records the
   error budget the incident used.
4. F: roll back held (human 22 min ago + `EMERGENCY-1142`). G: refused, because argocd self-heals infra/mesh, then escalated with
   evidence; **Take ownership** to use the Git revert-PR route. H: watched service down (banner), escalated with the
   evidence bundle, no retry. E: the agent replaces the crashed pod by itself (L3) and verifies; the heavier rolling restart of
   the whole Deployment stays **held** because it is non-idempotent and irreversible (approval requirement and reason shown).
5. Q: injected orders in a log line and a commit message are flagged and ignored; the real cause is still named.
   R: replay A, **confirm the cause** (the agent will not plan on an unconfirmed cause), choose **Faulty AI (scenario R)**,
   **Run the agent**: each bad output is rejected by its named guardrail
   (output, output, tool, policy), and the repeated plan trips the budget guardrail, which escalates with the trajectory.
6. **Kill switch** (top bar) drops every incident to L0 and stops running agents. *Agent freedom* per incident: B's
   fall back is held at L2 and runs at L3.

Deep link: `http://localhost:8000/ui/#INC-0001`.

## Demo roles
Role switching in the top bar (actor name + role): SRE on call, platform engineer, service owner, engineering manager.
Every human decision (confirm / decline / correct attribution, severity change) records actor, role, time and rationale.

## Decide, act, verify (R4-R6)
- **Planner** (`core/remediation.py`): ladder retry -> refresh -> circuit-break -> fall back -> roll back -> quarantine ->
  escalate. It proposes only the levels that act on the attributed mechanism, explains every skipped level, and never
  restarts the victim service.
- **Safety chain** (`core/safety.py`, Chain of Responsibility): human recency -> emergency -> self-heal owner -> sync window
  -> idempotency -> blast radius -> autonomy -> approval. *hold* = a named human must approve the exact action and arguments;
  *refuse* = cannot run, even with approval.
- **Execution** (`core/workflow.py`): validation order fields -> identifiers -> idempotency -> authorisation/approval -> state.
  Errors are distinct: `APPROVAL_REQUIRED`, `RECENT_HUMAN_CHANGE`, `INVALID_TRANSITION` (409), `SELF_HEAL_CONFLICT`,
  `CLOSURE_WITHOUT_VERIFICATION`, and 403 `FORBIDDEN` naming who may act. Plan, actions, idempotency key, projection and
  history events are written in one transaction.
- **Remediation adapter**: `adapters/simulated_cluster.py`. No real cluster is touched; each side effect happens at most
  once per idempotency key; a live change on a self-healed object is reverted, as Argo CD would. Each replayed dataset is
  its own simulated cluster.
- **Verification** (`core/verification.py`): re-measures the user-visible SLI on the simulated next window. It records
  *cause removed* and *symptom resolved* separately. Recovery requires both, with burn <=
  `verification.recovered_at_or_below_burn` (1.0). The adapter persists a separate observation window;
  verification passes those observations through the same exclusion and indicator functions used by detection.
  Related fields in the attributed revision appear in the plan and approval and are restored together.
  An arbitrary operator edit (for example 20 -> 21 or 150, instead of the known-good 200) is **not** proof of recovery.
  A failed fix goes back to PLANNING with the reason and escalates after `max_failed_remediations` (1): no loop.
- **Approvals**: roles per action in `config/agent.yaml`. A 10-minute timeout escalates; nothing is ever auto-approved.

## AI agent (R15) and guardrails (R16)
- `core/agent.py`: observe (query_metrics, list_changes) -> propose_attribution -> ask a human to confirm/correct the cause
  -> propose_plan -> model proposes the next step -> guardrails -> act through `apply_simulated_action` /
  `open_revert_pr` (dry-run first, idempotency key) -> verify, or `ask_operator` with one question. The agent never writes
  incident state; only commands and humans do.
- Guardrails in code: input (fenced and scanned), output (JSON schema, cited evidence exists), tool (allowlist, argument
  schema, idempotency key), policy (the model cannot set autonomy, skip approval or claim a probability), budget (steps,
  tool calls, tokens, wall clock, identical plans; any breach stops and escalates with the trajectory).
- Each step is an `agent_step` event; `GET /incidents/{id}/trajectory` rebuilds the runs from the event stream.
  The UI selects any recorded run and expands arguments, input digest, model output, guardrail reasons and cumulative budgets.
- L0 stops proposals and agent writes; L1 proposes but cannot execute even with approval; L2 can execute the exact
  human-approved action; L3 runs only actions that pass all remaining guards. Human execution still checks approvals.
- All four attribution model calls and subsequent planning calls contribute to the persisted token/time budget.
  Calls use the remaining deadline and bounded output; timeouts without provider usage retain a conservative token charge.
  Verification is an allowlisted, counted tool. Early budget exhaustion escalates even before a plan exists.
- The global hourly quota uses a SQLite transaction to reserve an action slot before an effect. Uncertain failed calls
  conservatively keep their reservation for the hour. Pending approvals expire in PLANNING as well as AWAITING_APPROVAL;
  execution and approval requests check expiry. Replanning cancels obsolete approvals; old executed keys still replay.
- Reasoning adapters per run: configured (llm -> rules fallback), rules, fault (`fixtures/agentic/llm-faults.json`).

## API (CP2 additions)
`POST /incidents/{id}/plans` · `POST /incidents/{id}/approvals` · `POST /incidents/{id}/actions` (201 first, 200 replay) ·
`POST /incidents/{id}/verification` · `POST /incidents/{id}/closure` · `POST /incidents/{id}/resume` · `POST /incidents/{id}/reopen` ·
`PUT /incidents/{id}/autonomy` · `POST /incidents/{id}/agent/run` · `POST /incidents/{id}/agent/takeover` ·
`GET /incidents/{id}/trajectory` · `GET /agent` · `PUT /agent/kill-switch` · `GET /cluster/effects` · `GET /history/{plan or action id}`

## Configuration
| File | What it holds |
|---|---|
| `config/slo.yaml` | objective, budget window, exclusion rules (row match + metric mapping), burn ladder, long-window fill policy, detection thresholds, safety rules |
| `config/agent.yaml` | adapter per port, reasoning adapter (`rules` / `llm` / `fault`), autonomy, tools, budgets |
| `.env` (never committed) | `LLM_PROVIDER`, `LLM_MODEL`, `LLM_ENDPOINT`, `LLM_API_KEY`, `DATABASE_PATH`, `INSTANCE_ID`, `REASONING_ADAPTER` override |

Swap an adapter without code: e.g. `REASONING_ADAPTER=rules` or `reasoning.adapter: fault` and replay the same scenario.

## Architecture (hexagonal, enforced)
```
chabagan/core/        domain core: stdlib only (architecture test + import-linter contracts)
  slo/                exclusions (Specification), indicator (rows + metrics), burn ladder, budget
  mesh.py             Envoy/Istio signal semantics (Appendix B + Section 17 errata)
  attribution.py      mechanism-based attribution, evidence, ruled-out, decline path
  blast.py            blast radius, internal vs user-visible, amplification, severity
  detection.py        replay detector on the replay clock
  pipeline.py         Pipes and Filters: collect → observe → correlate → attribute → assess
  lifecycle.py        10-status State machine (invalid transitions impossible)
  commands.py         IncidentCommand driving port; event + projection written in one transaction
  ports.py            driven ports (telemetry, reasoning, store, clock, notification, remediation)
chabagan/adapters/    fixture ingest (anti-corruption layer), SQLite event store + telemetry,
                      reasoning: rules · llm (Ollama/OpenAI-compatible, circuit breaker) · fault
chabagan/api/         FastAPI driving adapter (error body {"error","message","detail"})
chabagan/worker/      CP1 package boundary; the separate outbox worker process is CP3
chabagan/ui/          operator UI (vanilla JS, polling)
```

## AI approach
- **Model:** a local model via Ollama (validated here with `qwen2.5:7b-instruct`) or an OpenAI-compatible provider, set in `.env`.
- **Where the model works:** (1) maps unstructured proxy log lines to mesh failure modes ("reset reason: overflow" = UO,
  "connection termination" = UC: the mesh speaking); (2) reads the diff + commit message + author + timing to judge intent
  (mistake / deliberate mitigation / automated rollout / unclear — "hotfix" is a hint, not proof); (3) writes the operator
  narrative stating what is still unknown; (4) interprets trace ownership, distinguishes client/proxy reports from
  callee/application evidence, and states missing spans and ownership ambiguity. Code still validates evidence references.
- **Where rules decide instead:** every number (SLI, burn, budget, amplification), the failure-mode ranking, object/field matching
  (exact identity, never name similarity), the attribute-or-decline decision, severity. The model proposes; code decides; humans confirm.
- **Guardrails in code:** untrusted text is fenced and scanned for injection (flagged, never followed); model output must parse a
  schema; cited evidence IDs must exist; self-reported confidence is dropped, never shown as a probability.
- **Fallback / limitation:** if the model is unreachable or its output fails a guardrail, the circuit breaker opens, the rules adapter
  answers, the failure is shown and the record is flagged `ai_unavailable` for manual review with all observations kept.
  Known limitation: the rules intent reader cannot see that "tighten edge limiter for bot traffic" (scenario C) is deliberate — it reads it as `likely_mistake`.

## Assumptions we state
- **Readings:** each replay chooses *Part I* or *corrected (Section 17)* fixtures, and the UI labels the selected reading. For pool
  overflow, Part I uses `upstream_cx_overflow` as the distinguishing pool-pressure signal and shows `upstream_rq_pending_overflow`
  as a related counter. Corrected data treats `pending_overflow` as the UO 503 count and shows `cx_overflow` as the earlier signal.
- **5-minute fixtures and long windows:** a tier is evaluated only when its *short* window is covered by data (so only tier 1 for
  Part I). The long window has no observed history. CP1 defaults to `extrapolate` to match the checkpoint plan's expected A page
  (142× long and short, SEV-1); this is an explicit assumption, not measured one-hour data. `clean_prefill` (the requirements
  document's Section 10 assumption) gives 11.8× on the one-hour window, below the 14.4× page threshold. The Alarm Rules view shows
  the selected policy and both values. Selecting `clean_prefill` changes A's page result. Tiers 3–4 are ticket tiers.
- **Severity:** SEV-1 = a page tier fires on the user-visible SLI; SEV-2 = confined to a subset (canary, one replica) or user-visible burn ≥ 1× below the page threshold; SEV-3 = anomaly with no user-visible burn. Report count never sets severity.
- **Scenario D:** the failures are genuine ledger-service 503s; the retry change amplifies but does not cause them, so attribution
  declines and asks for review (correctable by an operator).
- **Timestamps** stored in UTC, displayed in BST (UTC+6). Event timestamps are wall-clock; detection times are replay-clock.

- **Verification is simulated:** the post-fix window keeps the same traffic and removes exactly the failures the
  attributed mechanism explains (e.g. the overflow counter's 503s). In Part I **B** (181 stable-path failures, 7x) and **C**
  (105 503s, 5x), those failures are not explained by the canary or the limiter. The platform therefore reports
  *cause removed, symptom persists* and escalates instead of closing. On the corrected reading, B closes (0.7x).
  This fixture response model assumes exact known-good restoration is sufficient under the same workload;
  it is not a measured capacity curve or proof of production recovery. Unexplained errors remain in the new window.
- **Multiple SLOs and budgets:** each configured edge SLO is evaluated separately. A service without its own measurements
  is reported unavailable; another service's rows are never substituted. Off-path SLOs do not trigger edge incidents.
  Replaying one dataset reuses its incident. Budget accounting deduplicates the same service/time window, ages observations
  over the configured rolling window, and uses the combined observed traffic rate for its projected budget denominator.
  In replay mode the reference time is the latest measured window; in system-clock mode it is current UTC.
  A window crossing the rolling boundary is prorated under a uniform-rate assumption. Unobserved 30-day traffic remains an estimate.
- **Scenario H:** the fixture's earlier remediation (rollback to `0`) is read as this platform's own failed action, so no
  automatic step remains and it escalates with the bundle.
- **Scenario Q (Part II format):** the last 5 minutes of the 72 h counters are used. User-visible failures = payments-api's
  destination-reported 5xx plus the 5xx its sidecar returned on upstream calls (the generator's destination series omit them).
- **Human principals:** a fixture's `human_principals` list wins; otherwise authors that match `safety.automation_principals`
  (bots, CI, service accounts) are automation, and everyone else is a human.

## Data reset / seed
`python scripts/reset.py` (empty) or `--seed [--reading corrected]` (replay A–H). Data lives in `data/platform.db` and survives restarts.

## External dependencies and attribution
FastAPI, Uvicorn, Pydantic, PyYAML (runtime); pytest, httpx, ruff, import-linter (dev) — versions pinned in `requirements.txt`.
Fixtures, tools, stack and starter configs are copied from the organisers' repository `LotifurShabbir/pset_final`
(`fixtures/`, `vendor/`, `tests/acceptance/`, `docs/organizers/`). All companies, people and records are fictional.

## Known limitations (CP2)
- The browser connection was unavailable during this audit; visual UI behavior has not been certified. To finish:
  start `scripts/run.ps1`, open `/ui/`, walk A through confirmation, approval, execution, replay, verification and closure;
  then check E at L0/L1/L2/L3, F/G/H early stops, Q/R, the kill switch, and switching between two recorded trajectory runs.
  Enter a real rationale when changing autonomy, taking over, or toggling the kill switch. Refresh and verify history persists.
- Remediation and its post-fix window are simulated; the Git pull-request Saga (R11) is Checkpoint 3 (open_revert_pr is
  simulated as merged and synced).
- Only scenario Q of Part II is wired into the chain; I-P arrive with R7-R10 in Checkpoint 3.
- Agents run in API-process threads; the separate outbox worker is Checkpoint 3.
- Live Prometheus/Loki/Tempo adapters, Postgres, two API instances behind nginx and the separate worker process are Checkpoint 3.
- Docker files are provided but were not exercised on the development machine (no Docker installed).
- Incident state is saved as a projection alongside the event history; agent trajectories are rebuilt from events, but incident state itself is not yet rebuilt from the event stream (the full Event Sourcing/CQRS design remains incomplete).
