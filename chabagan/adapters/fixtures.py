"""Fixture ingest adapter (TelemetryIngest port) - the anti-corruption layer for the organisers'
compact fixture format (statement Appendix A.2). IDs are derived from row position, offsets become
UTC timestamps; nothing downstream depends on record IDs (judges may regenerate with another seed)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..core.model import ChangeEvent, Dataset, LogLine, MetricSeries, RequestObservation, ServiceInfo, TraceSpan, Window
from ..core.ports import FixtureBundle
from ..core.timeutil import parse_ts
from .advanced_fixtures import AdvancedIngest

ADVANCED_SCENARIOS = tuple('IJKLMNOPQ')

_LOG_CORE = {"id", "timestamp", "service", "level", "message", "trace_id"}


class FixtureIngest:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.advanced = AdvancedIngest(self.root)
        self.variants = {'V'+str(n):p.stem for n,p in enumerate(sorted((self.root/'advanced/variants').glob('*.json')),1)}

    def _path(self, scenario: str, reading: str) -> Path:
        folder = self.root / "corrected" if reading == "corrected" else self.root
        return folder / f"scenario-{scenario}.compact.json"

    def available(self) -> list[dict[str, Any]]:
        index = json.loads((self.root / "index.json").read_text(encoding="utf-8"))
        out = []
        for s in index.get("scenarios", []):
            out.append({"id": s["id"], "title": s["title"], "requirements": s.get("requirements", []),
                        "decisions": s.get("decisions", []), "counts": s.get("counts", {}),
                        "corrected_available": self._path(s["id"], "corrected").exists(), "part": "I"})
        for s in self.advanced.index():
            if s["id"] in ADVANCED_SCENARIOS:
                out.append({"id": s["id"], "title": s["title"], "requirements": ["R2", "R15", "R16"], "decisions": ["D2"],
                            "counts": s.get("counts", {}), "corrected_available": False, "part": "II",
                            "note": "Part II: full 72-hour counters plus the current 5-minute window, OTLP and change history"})
        out.extend({'id':key,'title':'Variant: '+name,'corrected_available':False,'part':'II'} for key,name in self.variants.items())
        return out

    def load(self, scenario: str, reading: str, dataset_id: str) -> FixtureBundle:
        if scenario in self.variants:
            return self.advanced.load(scenario,dataset_id,variant=self.variants[scenario])
        if scenario in ADVANCED_SCENARIOS:
            return self.advanced.load(scenario, dataset_id)
        path = self._path(scenario, reading)
        if not path.exists():
            raise FileNotFoundError(f"fixture not found: {path.name} ({reading})")
        d = json.loads(path.read_text(encoding="utf-8"))
        w = d["window"]
        start, end = parse_ts(w["start"]), parse_ts(w["end"])
        ctx = dict(d.get("context") or {})
        services = [ServiceInfo(s["id"], s.get("owner", "?"), bool(s.get("edge_path"))) for s in ctx.pop("services", [])]
        if d.get("errata"):
            ctx["errata"] = d["errata"]
        if d.get("corrections"):
            ctx["corrections"] = d["corrections"]
        ds = Dataset(id=dataset_id, scenario=d.get("scenario", scenario), title=d.get("title", scenario), reading=reading,
                     window=Window(start, end, w.get("requests_per_second")), services=services, context=ctx,
                     loaded_at=datetime.now(timezone.utc))

        ro = d["request_observations"]
        cols = ro["columns"]
        idx = {c: i for i, c in enumerate(cols)}
        req = []
        for n, row in enumerate(ro["rows"], start=1):
            off = int(row[idx["timestamp"]])
            req.append(RequestObservation(
                id=f"REQ-{n:05d}", timestamp=start + timedelta(seconds=off), offset_s=off,
                route=row[idx["route"]], service=row[idx["service"]], outcome=row[idx["outcome"]],
                attempt_number=int(row[idx["attempt_number"]]), is_canary=bool(row[idx["is_canary"]]),
                mesh_rejected=bool(row[idx["mesh_rejected"]]),
                latency_ms=int(row[idx["latency_ms"]]) if "latency_ms" in idx else 0))

        metrics = [MetricSeries(m["id"], m["name"], {k: str(v) for k, v in (m.get("labels") or {}).items()},
                                parse_ts(m.get("window_start") or w["start"]), parse_ts(m.get("window_end") or w["end"]),
                                float(m["value"]) if m.get("value") is not None else None)
                   for m in d.get("metric_series", [])]
        logs = [LogLine(lg["id"], parse_ts(lg["timestamp"]), lg["service"], lg.get("level", "info"), lg.get("message", ""),
                        lg.get("trace_id"), {k: v for k, v in lg.items() if k not in _LOG_CORE})
                for lg in d.get("log_lines", [])]
        spans = [TraceSpan(s["id"], s["trace_id"], s["span_id"], s.get("parent_span_id"), s["service"], s.get("span_kind", ""),
                           s.get("status_code", "UNSET"), dict(s.get("attributes") or {}))
                 for s in d.get("trace_spans", [])]
        changes = [ChangeEvent(
            id=c["id"], source=c.get("source", "git"), repository=c.get("repository"), path=c.get("path"),
            object_kind=c["object_kind"], object_name=c["object_name"], field=c["field"],
            previous_value=_s(c.get("previous_value")), current_value=_s(c.get("current_value")),
            commit_sha=c.get("commit_sha"), author=c.get("author"), committed_at=parse_ts(c.get("committed_at")),
            message=c.get("message", ""), is_emergency=bool(c.get("is_emergency")),
            merged_at=parse_ts(c.get("merged_at")), synced_at=parse_ts(c.get("synced_at")))
            for c in d.get("config_revisions", [])]
        return FixtureBundle(ds, req, metrics, logs, spans, changes)


def _s(v: Any) -> str | None:
    return None if v is None else str(v)
