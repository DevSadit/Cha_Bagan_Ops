"""HTTP driving adapter (FastAPI). Thin: validates input, calls the IncidentCommand port, maps
domain errors to the statement's error body {"error","message","detail"}."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ..bootstrap import ROOT, App, build
from ..core.commands import DomainError, Invalid, NotFound
from ..core.config import ConfigError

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


class ObjectivePatch(BaseModel):
    service: str = "payments-api"
    objective: float = Field(gt=0, lt=1)
    actor: str = "platform-demo"
    role: str = "platform_engineer"


def create_app(app_ctx: App | None = None) -> FastAPI:
    ctx = app_ctx or build()
    svc = ctx.service
    api = FastAPI(title="CHA-BAGAN OPS AI", version="0.1.0-cp1",
                  description="Agentic incident commander for the Kolapata Pay service mesh (Checkpoint 1: Observe and Attribute)")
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

    # ------------------------------------------------------------------ health
    @api.get("/health")
    def health():
        return {"status": "ok", "instance": instance}

    @api.get("/ready")
    def ready():
        store_ok = ctx.store.ping()
        deps = {"store": "up" if store_ok else "down",
                "reasoning": ctx.breaker.status() if ctx.breaker else {"name": "rules", "state": "n/a"}}
        mode = "ready" if store_ok else "degraded: read-only (state store unreachable; remediation refused)"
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
# run with: uvicorn chabagan.api.app:create_app --factory   (ROOT=%s)
_ = ROOT
