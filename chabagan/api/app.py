"""HTTP driving adapter (FastAPI). Thin: validates input, calls the IncidentCommand port, maps
domain errors to the statement's error body {"error","message","detail"}."""
from __future__ import annotations

import os
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ..bootstrap import ROOT, App, build
from ..core.agent import trajectory
from ..core.commands import Conflict, DomainError, Invalid, NotFound
from ..core.config import ConfigError
from ..core.events import event as ev

UI_DIR = Path(__file__).resolve().parent.parent / "ui"


class LoadRequest(BaseModel):
    scenario: str = Field(min_length=1, max_length=8)
    reading: Literal["part1", "corrected"] = "part1"


class ReplayRequest(LoadRequest):
    actor: str = "sre-demo"
    role: str = "sre"


class Correction(BaseModel):
    object_kind: str
    object_name: str
    field: str
    previous_value: str
    current_value: str
    change_event: str


class AttributionDecision(BaseModel):
    decision: Literal["confirm", "decline", "correct"]
    actor: str = Field(min_length=1)
    role: str
    rationale: str = Field(min_length=1)
    correction: Correction | None = None


class SeverityPatch(BaseModel):
    severity: str
    reason: str = Field(min_length=1)
    actor: str = Field(min_length=1)
    role: str


class Actor(BaseModel):
    model_config = {'str_strip_whitespace': True}
    actor: str = Field(min_length=1)
    role: str


class Rationale(Actor):
    rationale: str = Field(min_length=1)


class ApprovalEdits(BaseModel):
    to_value: str


class ApprovalDecision(Rationale):
    plan_id: str
    action_id: str
    decision: Literal["approve", "reject", "escalate"]
    edits: ApprovalEdits | None = None


class ExecuteRequest(BaseModel):
    plan_id: str | None = None
    action_id: str | None = None
    actor: str | None = None
    role: str | None = None
    idempotency_key: str | None = None
    dry_run: bool = False


class AutonomyPatch(Rationale):
    level: Literal["L0", "L1", "L2", "L3"] | None = None


class KillSwitch(Rationale):
    on: bool


class AgentRun(BaseModel):
    adapter: Literal["configured", "rules", "fault"] = "configured"


class ObjectivePatch(BaseModel):
    service: str = "payments-api"
    objective: float = Field(gt=0, lt=1)
    actor: str = "platform-demo"
    role: str = "platform_engineer"


class Review(Rationale):
    label: Literal['correct', 'incorrect', 'insufficient']


class LiveCapture(Actor):
    service: str = 'payments-api'
    history_hours: float = Field(default=72, ge=1, le=72)
    changes: list[dict] = Field(default_factory=list, max_length=100)


def create_app(app_ctx: App | None = None) -> FastAPI:
    ctx = app_ctx or build()
    svc = ctx.service
    @asynccontextmanager
    async def lifespan(_: FastAPI):
        from ..worker.service import Worker
        worker = Worker(ctx)
        thread = None
        if os.environ.get('WORKER_MODE', 'embedded') == 'embedded':
            thread = threading.Thread(target=worker.run, name='embedded-worker', daemon=True)
            thread.start()
        yield
        worker.stop.set()
        if thread:
            thread.join(timeout=1)

    api = FastAPI(title="CHA-BAGAN OPS AI", version="0.3.0", lifespan=lifespan,
                  description="Agentic incident commander for the Kolapata Pay service mesh "
                              "(observe, attribute, decide, remediate, verify - durable worker and bounded agent under guardrails)")
    api.state.ctx = ctx
    instance = os.environ.get("INSTANCE_ID", "api-1")

    def err(status: int, code: str, message: str, detail: str = "") -> JSONResponse:
        return JSONResponse({"error": code, "message": message, "detail": detail}, status_code=status,
                            headers={"X-Instance": instance})

    @api.exception_handler(DomainError)
    async def _domain(_: Request, exc: DomainError):
        return err(exc.status, exc.code, exc.message, exc.detail)

    @api.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError):
        fields = "; ".join(f"{'.'.join(str(p) for p in e['loc'] if p != 'body')}: {e['msg']}" for e in exc.errors())
        return err(422, "INVALID_INPUT", "request body failed validation", fields)

    @api.exception_handler(ConfigError)
    async def _cfg(_: Request, exc: ConfigError):
        return err(422, "INVALID_CONFIG", str(exc), "fix config/slo.yaml; the previous configuration stays active")

    @api.middleware('http')
    async def measure_http(request: Request, call_next):
        started, ok = time.perf_counter(), False
        try:
            response = await call_next(request)
            ok = response.status_code < 500
            response.headers['X-Instance'] = instance
            return response
        finally:
            route = request.scope.get('route')
            ctx.observability.record('http.' + request.method + ' ' + getattr(route, 'path', 'unmatched'),
                                     (time.perf_counter()-started)*1000, ok)

    # ------------------------------------------------------------------ health
    @api.get("/health")
    def health():
        """Liveness of the platform itself - served from its own store even when the monitored service is down."""
        latest = ctx.store.list_incidents()[:1]
        monitored = svc.monitored_status(latest[0]["dataset_id"]) if latest else {"state": "unknown"}
        return {"status": "ok", "instance": instance, "kill_switch": svc.kill_switch(),
                "monitored_service": monitored | {"incident": latest[0]["id"] if latest else None},
                "mode": "degraded: monitored service down, platform status and history still served" if monitored.get("state") == "down"
                        else "normal"}

    @api.get('/metrics', response_class=PlainTextResponse)
    def metrics():
        q = ctx.jobs.status()
        p = ctx.observability.summary()
        return '\n'.join([f'chabagan_queue_depth {q["depth"]}', f'chabagan_worker_alive {int(q["worker_alive"])}',
                          f'chabagan_queue_oldest_seconds {q["oldest_age_seconds"]}',
                          f'chabagan_http_requests_window {p["requests"]}',
                          f'chabagan_http_success_ratio {p["success_ratio"] if p["success_ratio"] is not None else "NaN"}',
                          f'chabagan_http_p95_ms {p["p95_ms"] if p["p95_ms"] is not None else "NaN"}']) + '\n'

    @api.post('/operations/acknowledge-controller')
    def acknowledge_controller(body: Rationale):
        svc._check_actor(body.actor, body.role)
        if body.role != 'platform_engineer':
            raise svc.Forbidden('A platform engineer must resolve controller ownership')
        keys = [e['idempotency_key'] for e in svc.remediation.effects() if (e.get('result') or {}).get('reverted_by')]
        ctx.store.commit(None,[ev('alert_changed','controller-review',body.actor,body.role,svc.audit_clock.now(),body.rationale,data={'effects':keys})])
        ctx.store.set_setting('acknowledged_controller_effects', keys)
        return {'acknowledged':keys}

    @api.get("/ready")
    def ready():
        store_ok = ctx.store.ping()
        deps = {"store": "up" if store_ok else "down",
                "reasoning": ctx.breaker.status() if ctx.breaker else {"name": "rules", "state": "n/a"}}
        worker_ok = ctx.jobs.status()['worker_alive'] if store_ok else False
        deps['worker'] = 'up' if worker_ok else 'down; queued work waits for a worker'
        deps['telemetry'] = 'configured' if os.environ.get('OTEL_EXPORTER_OTLP_ENDPOINT') else 'local measurements only'
        mode = ('ready' if worker_ok else 'degraded: worker unavailable; API remains readable') if store_ok else "degraded: read-only (state store unreachable; remediation refused)"
        return JSONResponse({"status": mode, "instance": instance, "dependencies": deps, "adapters": ctx.adapters},
                            status_code=200 if store_ok else 503)

    @api.get("/", include_in_schema=False)
    def root():
        return RedirectResponse("/ui/")

    # ------------------------------------------------------------------ directory / config
    @api.get("/services")
    def services():
        dsets = ctx.store.list_datasets()
        directory = {s.id: {"id": s.id, "owner": s.owner, "edge_path": s.edge_path} for d in dsets for s in d.services}
        slo = ctx.config.slo()
        return {"services": sorted(directory.values(), key=lambda s: (not s["edge_path"], s["id"])),
                "slo_services": list(slo.services), "measured_at": {k: v.measured_at for k, v in slo.services.items()}}

    @api.get("/slo")
    def slo():
        c = ctx.config.slo()
        return {"services": {k: vars(v) | {"allowed_error_rate": v.allowed_error_rate} for k, v in c.services.items()},
                "exclusions": [vars(e) for e in c.exclusions], "ladder": [vars(t) for t in c.ladder],
                "page_threshold": vars(c.page_threshold), "long_window_fill": c.long_window_fill,
                "detection": vars(c.detection), "safety": {"human_change_hold_minutes": c.human_change_hold_minutes,
                                                           "emergency_pattern": c.emergency_pattern},
                "budgets": svc.budget_overview()}

    @api.get('/slo/export', response_class=PlainTextResponse)
    def export_slo():
        import yaml
        from ..core.slo.export import prometheus_rules
        return PlainTextResponse(yaml.safe_dump(prometheus_rules(ctx.config.slo()),sort_keys=False),media_type='application/yaml',
                                 headers={'Content-Disposition':'attachment; filename=slo-rules.yaml'})

    @api.post("/slo/reload")
    def reload_slo():
        ctx.config.reload()
        updated = svc.recompute_all()
        return {"reloaded": True, "recomputed": [{"id": i["id"], "severity": i["severity"],
                                                   "error_rate": i["indicator"]["error_rate"]} for i in updated]}

    @api.put("/slo/objective")
    def set_objective(body: ObjectivePatch):
        try:
            ctx.config.set_objective(body.service, body.objective)
        except KeyError:
            raise NotFound(f"no SLO for service {body.service!r}", "see GET /slo")
        except ValueError as exc:
            raise Invalid(str(exc), "field: objective")
        updated = svc.recompute_all(body.actor, body.role)
        return {"objective": body.objective, "recomputed": len(updated)}

    from ..adapters.live_queries import LiveQueries
    live_queries = LiveQueries(ctx.store)

    @api.post('/live/capture', status_code=201)
    def live_capture(body: LiveCapture):
        from datetime import datetime, timedelta, timezone
        svc._check_actor(body.actor, body.role)
        if body.service not in ctx.config.slo().services:
            raise Invalid('Configure an SLO for this service before capture')
        end = datetime.now(timezone.utc)
        try:
            captured = live_queries.capture(body.service, end-timedelta(hours=body.history_hours), end, body.changes)
        except (ValueError, KeyError, TypeError) as exc:
            raise Invalid(str(exc), 'Check backend URLs, collector health, metric labels and time range') from exc
        job = ctx.jobs.enqueue('replay',captured['dataset_id'],{'dataset_id':captured['dataset_id'],'actor':body.actor,'role':body.role})
        return captured | {'job':job}

    @api.get('/telemetry/health')
    def telemetry_health():
        return {'backends':{k:v.status() for k,v in live_queries.breakers.items()},
                'limits':{'max_seconds':15,'max_response_bytes':16000000,'max_series':200,'max_logs':200,'max_traces':5},
                'collector':os.environ.get('OTEL_EXPORTER_OTLP_ENDPOINT') or 'export disabled'}

    @api.get('/sagas/{key}')
    def saga(key: str):
        result = svc.remediation.saga(key)
        if result is None:
            raise NotFound('No Git Saga for this action key')
        return result

    # ------------------------------------------------------------------ fixtures / replay
    @api.get("/scenarios")
    def scenarios():
        return svc.scenarios()

    @api.get("/datasets")
    def datasets():
        return [{"id": d.id, "scenario": d.scenario, "title": d.title, "reading": d.reading, "status": d.status,
                 "loaded_at": d.loaded_at.isoformat(), "window": {"start": d.window.start.isoformat(), "end": d.window.end.isoformat()}}
                for d in ctx.store.list_datasets()]

    @api.post("/datasets", status_code=201)
    def load(body: LoadRequest):
        d = svc.load_fixture(body.scenario.upper(), body.reading)
        return {"dataset_id": d.id, "scenario": d.scenario, "reading": d.reading, "status": d.status,
                "note": "loaded only - nothing is detected until you replay it"}

    @api.post("/datasets/{dataset_id}/replay")
    def replay(dataset_id: str, actor: str = "sre-demo", role: str = "sre"):
        return svc.replay(dataset_id, actor, role)

    @api.post("/replays")
    def load_and_replay(body: ReplayRequest):
        d = svc.load_fixture(body.scenario.upper(), body.reading)
        return svc.replay(d.id, body.actor, body.role)

    # Durable asynchronous routes used by the operator screen. Synchronous routes remain for scripts.
    @api.post('/jobs/replay', status_code=202)
    def queue_replay(body: ReplayRequest):
        scenario = body.scenario.upper()
        if scenario not in {s['id'] for s in svc.scenarios()}:
            raise NotFound(f'Unknown scenario {scenario}')
        dataset_id = ctx.store.next_id('DS')
        return ctx.jobs.enqueue('scenario_replay', dataset_id,
                                {'dataset_id':dataset_id, **body.model_dump(), 'scenario':scenario})

    @api.post('/datasets/{dataset_id}/jobs/replay', status_code=202)
    def queue_dataset_replay(dataset_id: str, body: Actor):
        svc._dataset(dataset_id)
        return ctx.jobs.enqueue('replay', dataset_id, {'dataset_id': dataset_id, **body.model_dump()})

    @api.get('/jobs/{jid}')
    def job_status(jid: str):
        job = ctx.jobs.get(jid)
        if not job:
            raise NotFound(f'job {jid} not found')
        return job

    @api.get('/operations')
    def operations():
        state = ctx.jobs.status()
        effects = svc.remediation.effects()
        return state | {'telemetry_outbox':ctx.telemetry_outbox.status(), 'performance': ctx.observability.summary(),
                        'alerts': ctx.observability.alerts(ctx.jobs, [ctx.store.get_incident(i['id']) for i in ctx.store.list_incidents()], effects),
                        'adapters': ctx.adapters}

    @api.post('/incidents/{iid}/jobs/actions', status_code=202)
    def queue_action(iid: str, body: ExecuteRequest):
        svc.incident(iid)
        if not body.idempotency_key:
            raise Invalid('idempotency_key is required', 'field: idempotency_key')
        payload = {'iid': iid, **body.model_dump()}
        try:
            return ctx.jobs.enqueue('action', iid, payload, key='action:' + body.idempotency_key + ':' + ctx.store.next_id('ACTIONJOB'))
        except ValueError as exc:
            raise Invalid(str(exc))

    @api.post('/incidents/{iid}/jobs/agent', status_code=202)
    def queue_agent(iid: str, body: AgentRun):
        inc = svc.incident(iid)
        if inc.get('analysis_pending'):
            raise Conflict('Wait for the initial investigation to finish', code='ANALYSIS_IN_PROGRESS')
        existing = ctx.jobs.latest(iid, 'agent')
        if existing and existing['state'] in ('queued', 'running'):
            return existing
        return ctx.jobs.enqueue('agent', iid, {'iid': iid, 'adapter': body.adapter},
                                key='agent:' + iid + ':' + ctx.store.next_id('RUNJOB'))

    @api.get('/learning/calibration')
    def calibration():
        from ..core.learning import calibration
        return calibration(ctx.store)

    @api.post('/incidents/{iid}/learning')
    def learn(iid: str, body: Review):
        from ..core.learning import record
        return record(svc, iid, body.label, body.rationale, body.actor, body.role)

    @api.get('/incidents/{iid}/postmortem')
    def postmortem(iid: str):
        from ..core.learning import postmortem
        return postmortem(svc.incident(iid))

    @api.get('/incidents/{iid}/event-projection')
    def event_projection(iid: str):
        svc.incident(iid)
        return {'incident': ctx.store.replay_projection(iid), 'source': 'ordered event checkpoints only'}

    # ------------------------------------------------------------------ incidents
    @api.get("/incidents")
    def incidents(severity: str | None = None, status: str | None = None, service: str | None = None,
                  scenario: str | None = None):
        return svc.incidents(severity=severity, status=status, service=service, scenario=scenario)

    @api.get("/incidents/{iid}")
    def incident(iid: str):
        return svc.incident(iid)

    @api.post("/incidents/{iid}/attribution")
    def attribution(iid: str, body: AttributionDecision):
        return svc.decide_attribution(iid, body.decision, body.actor, body.role, body.rationale,
                                      body.correction.model_dump() if body.correction else None)

    @api.patch("/incidents/{iid}")
    def patch_incident(iid: str, body: SeverityPatch):
        return svc.change_severity(iid, body.severity, body.reason, body.actor, body.role)

    @api.post("/incidents/{iid}/recompute")
    def recompute(iid: str):
        return svc.recompute(iid)

    # ------------------------------------------------------------------ R4-R6 decide / remediate / verify
    @api.post("/incidents/{iid}/plans", status_code=201)
    def create_plan(iid: str, body: Actor):
        return svc.create_plan(iid, body.actor, body.role)

    @api.post("/incidents/{iid}/approvals")
    def approvals(iid: str, body: ApprovalDecision):
        return svc.decide_approval(iid, body.plan_id, body.action_id, body.decision, body.actor, body.role, body.rationale,
                                   body.edits.model_dump() if body.edits else None)

    @api.post("/incidents/{iid}/actions")
    def actions(iid: str, body: ExecuteRequest):
        res = svc.execute(iid, body.plan_id, body.action_id, body.actor or "", body.role or "", body.idempotency_key,
                          body.dry_run)
        return JSONResponse(json_safe(res), status_code=200 if res.get("replayed") or res.get("dry_run") else 201)

    @api.post("/incidents/{iid}/verification")
    def verification(iid: str, body: Actor):
        return svc.verify(iid, body.actor, body.role)

    @api.post("/incidents/{iid}/closure")
    def closure(iid: str, body: Rationale):
        return svc.close(iid, body.actor, body.role, body.rationale)

    @api.post("/incidents/{iid}/resume")
    def resume(iid: str, body: Rationale):
        return svc.resume(iid, body.actor, body.role, body.rationale)

    @api.post("/incidents/{iid}/reopen")
    def reopen(iid: str, body: Rationale):
        return svc.reopen(iid, body.actor, body.role, body.rationale)

    @api.put("/incidents/{iid}/autonomy")
    def autonomy(iid: str, body: AutonomyPatch):
        return svc.set_autonomy(iid, body.level, body.actor, body.role, body.rationale)

    # ------------------------------------------------------------------ R15 agent
    @api.get("/agent")
    def agent_info():
        a = ctx.config.agent_config()
        return {"kill_switch": svc.kill_switch(), "default_level": a.default_level, "per_action": a.per_action,
                "tools": a.tools, "budgets": {k: getattr(a, k) for k in ("max_agent_steps", "max_tool_calls", "max_tokens",
                                                                        "max_wall_clock_seconds", "max_identical_plans",
                                                                        "max_actions_per_hour")},
                "approval_timeout_minutes": a.approval_timeout_minutes, "approval_roles": a.approval_roles,
                "reasoning_adapters": ctx.runner.adapters(), "configured_reasoning": ctx.adapters.get("reasoning")}

    @api.put("/agent/kill-switch")
    def kill_switch(body: KillSwitch):
        out = svc.set_kill_switch(body.on, body.actor, body.role, body.rationale)
        out["agents_stopped"] = ctx.runner.stop_all() if body.on else 0
        return out

    @api.post("/incidents/{iid}/agent/run", status_code=202)
    def agent_run(iid: str, body: AgentRun):
        try:
            return ctx.runner.start(iid, body.adapter)
        except ValueError as exc:
            raise Invalid(str(exc), "field: adapter")

    @api.post("/incidents/{iid}/agent/takeover")
    def agent_takeover(iid: str, body: Rationale):
        svc._check_actor(body.actor, body.role)
        svc.incident(iid)
        stopped = ctx.runner.take_over(iid)
        svc.store.commit(None, [ev("agent_run_finished", iid, body.actor, body.role, svc.audit_clock.now(),
                                   f"{body.actor} took over the incident: {body.rationale}" + ("; running agent stopped" if stopped else ""))])
        return {"stopped": stopped}

    @api.get("/incidents/{iid}/trajectory")
    def get_trajectory(iid: str):
        svc.incident(iid)
        running = ctx.runner.status(iid)
        job = ctx.jobs.latest(iid, 'agent')
        if job and job['state'] in ('queued', 'running'):
            running = {'state': 'running', 'adapter': job['payload']['adapter'], 'job_id': job['id']}
        return {"incident_id": iid, "running": running, "runs": trajectory(ctx.store.history(iid))}

    @api.get("/cluster/effects")
    def cluster_effects(idempotency_key: str | None = None):
        return svc.remediation.effects(idempotency_key)

    @api.get("/history/{entity_id}")
    def history(entity_id: str):
        h = ctx.store.history(entity_id)
        if not h:
            raise NotFound(f"no history for {entity_id!r}", "use an incident or dataset id")
        return h

    @api.get("/events")
    def events(limit: int = Query(100, le=500)):
        return ctx.store.all_events(limit)

    @api.get("/notifications")
    def notifications():
        return list(ctx.notifier.items)

    # ------------------------------------------------------------------ observations (evidence links)
    @api.get("/observations")
    def observations(dataset_id: str, kind: Literal["request", "metric", "log", "span", "change"] = "metric",
                     route: str | None = None, outcome: str | None = None, limit: int = Query(50, le=500), offset: int = 0):
        if not ctx.store.get_dataset(dataset_id):
            raise NotFound(f"dataset {dataset_id} not found", "")
        tel = svc.ports
        if kind == "request":
            return ctx.store.request_page(dataset_id, route, outcome, limit, offset)
        rows = {"metric": lambda: [vars(m) for m in tel.metrics.series(dataset_id)],
                "log": lambda: [vars(x) for x in tel.logs.logs(dataset_id)],
                "span": lambda: [vars(x) for x in tel.traces.spans(dataset_id)],
                "change": lambda: [vars(x) for x in tel.changes.changes(dataset_id)]}[kind]()
        return {"total": len(rows), "rows": rows}

    @api.get("/observations/{dataset_id}/{kind}/{record_id}")
    def observation(dataset_id: str, kind: str, record_id: str):
        rec = ctx.store.observation(dataset_id, kind, record_id)
        if not rec:
            raise NotFound(f"{kind} {record_id!r} not found in dataset {dataset_id}",
                           "evidence IDs are never substituted; check the incident's evidence list")
        return rec

    @api.get("/revisions")
    def revisions(dataset_id: str, path: str | None = None):
        if not ctx.store.get_dataset(dataset_id):
            raise NotFound(f"dataset {dataset_id} not found", "")
        return [vars(c) for c in svc.ports.changes.changes(dataset_id) if path is None or c.path == path]

    api.mount("/ui", StaticFiles(directory=UI_DIR, html=True), name="ui")
    return api


def json_safe(obj):
    import json as _json
    return _json.loads(_json.dumps(obj, default=str))
# run with: uvicorn chabagan.api.app:create_app --factory   (ROOT=%s)
_ = ROOT
