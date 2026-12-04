# CHA-BAGAN OPS AI

Agentic AI incident commander for the fictional **Kolapata Pay** service mesh (AI Builders Hackathon 2026).
It decides whether users are really affected, names the exact configuration change that caused a failure,
and (from Checkpoint 2) proposes a safe fix, refusing when a human or another controller owns the outcome.

**Status: Checkpoint 1 (Observe and Attribute) complete.** Scenarios A–H replay, detect, compute the honest
SLI on two paths, run the multi-window burn ladder, attribute by mechanism with evidence, and assess blast
radius and severity. Decide/Remediate/Verify (CP2) and Part II (CP3) build on the same pipeline.

## Quick start (Windows, Python 3.11+)

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
copy .env.example .env            # optional: set LLM_MODEL for the local model
.venv\Scripts\python scripts\reset.py --seed     # empty store + replay A-H (optional)
.\scripts\run.ps1                  # http://localhost:8000  (UI at /ui/, API docs at /docs)
```

macOS/Linux: same steps with `.venv/bin/python` and `scripts/run.sh`.

Tests and checks: `.venv\Scripts\python -m pytest` · `.venv\Scripts\ruff check chabagan tests` · `.venv\Scripts\lint-imports`

### Demo path (CP1)
1. Pick **A · Connection pool collapsed**, press **Load & replay**. *Load only* stores telemetry and detects nothing.
2. D1 card: SLI 85.8% (14.2% failing), exclusion table, tier-1 burn **142× long AND 142× short** with the single-window rate beside it, budget.
3. D2 card: `DestinationRule/ledger-service` · `trafficPolicy.connectionPool.tcp.maxConnections` · **200 → 20** · commit **a41f9c2**;
   click the evidence chips (metric / log / span / change) to open the exact stored record; ruled-out alternatives include the older revision and "payments-api is broken".
4. Switch objective to 99% in *SLO configuration* → every incident recomputes from stored data (B drops from 7× to 0.7×).
5. Replay B (no page, canary named), C (9,000 shed), D (amplification 3, declined → review), E (SEV-2, pod named).

Deep link: `http://localhost:8000/ui/#INC-0001`.

## Demo roles
Role switching in the top bar (actor name + role): SRE on call, platform engineer, service owner, engineering manager.
Every human decision (confirm / decline / correct attribution, severity change) records actor, role, time and rationale.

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
- **Model:** any free local model via Ollama (e.g. `qwen2.5:3b`) or an OpenAI-compatible free tier, set in `.env`.
- **Where the model works:** (1) maps unstructured proxy log lines to mesh failure modes ("reset reason: overflow" = UO,
  "connection termination" = UC: the mesh speaking); (2) reads the diff + commit message + author + timing to judge intent
  (mistake / deliberate mitigation / automated rollout / unclear — "hotfix" is a hint, not proof); (3) writes the operator
  narrative stating what is still unknown.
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

## Data reset / seed
`python scripts/reset.py` (empty) or `--seed [--reading corrected]` (replay A–H). Data lives in `data/platform.db` and survives restarts.

## External dependencies and attribution
FastAPI, Uvicorn, Pydantic, PyYAML (runtime); pytest, httpx, ruff, import-linter (dev) — versions pinned in `requirements.txt`.
Fixtures, tools, stack and starter configs are copied from the organisers' repository `LotifurShabbir/pset_final`
(`fixtures/`, `vendor/`, `tests/acceptance/`, `docs/organizers/`). All companies, people and records are fictional.

## Known limitations (CP1)
- Planning, safety chain, approvals, execution, verification and closure are Checkpoint 2.
- Live Prometheus/Loki/Tempo adapters, Postgres, two API instances behind nginx and the separate worker process are Checkpoint 3.
- Docker files are provided but were not exercised on the development machine (no Docker installed).
