"""R3: blast radius, internal vs user-visible split, retry amplification, severity.

Severity comes from measured impact and burn rate, never from how loud a symptom is.
The blast radius is never widened to services that merely share a namespace, a team or a
reverse dependency: only services on the evidence chain of the edge request path appear.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass, field
from typing import Sequence

from .config import SloConfig
from .model import MetricSeries, RequestObservation, ServiceInfo
from .slo.burn import BurnResult
from .slo.exclusions import ExclusionRule
from .slo.indicator import Indicator


@dataclass
class BlastRadius:
    scope: str                                   # service | subset:canary | replica:<pod> | edge-limiter | none
    services: list[dict] = field(default_factory=list)
    routes: list[dict] = field(default_factory=list)
    user_visible: dict = field(default_factory=dict)
    internal: dict = field(default_factory=dict)
    excluded_traffic: list[dict] = field(default_factory=list)
    not_affected: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def compute_blast_radius(rows: Sequence[RequestObservation], rules: list[ExclusionRule], indicator: Indicator,
                         metrics: list[MetricSeries], services: list[ServiceInfo], attribution: dict | None,
                         measured_at: str) -> BlastRadius:
    enabled = [r for r in rules if r.enabled]
    per_route: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for r in rows:
        if any(rule.spec.is_satisfied_by(r) for rule in enabled):
            continue
        per_route[r.route][1] += 1
        per_route[r.route][0] += r.outcome != "success"
    routes = sorted(({"route": k, "user_visible_errors": e, "user_visible_total": t, "error_rate": e / t if t else 0.0}
                     for k, (e, t) in per_route.items()), key=lambda d: -d["user_visible_errors"])

    # internal (attempt-level) vs user-visible, from rows AND from counters. The attempt population
    # keeps retried attempts but drops traffic other rules exclude (canary, shed), so a failing canary
    # never masquerades as retry amplification.
    retry_rules = [r for r in enabled if "attempt_number" in r.explain()]
    other_rules = [r for r in enabled if r not in retry_rules]
    attempt_rows = [r for r in rows if not any(rule.spec.is_satisfied_by(r) for rule in other_rules)]
    attempts = len(attempt_rows)
    failed_attempts = sum(r.outcome != "success" for r in attempt_rows)
    retried = sum(r.attempt_number > 1 for r in attempt_rows)
    users = attempts - retried
    uv_err, uv_rate = indicator.errors, indicator.error_rate
    mm = {m.name: m for m in metrics}
    rq_total, rq_retry = mm.get("envoy_cluster_upstream_rq_total"), mm.get("envoy_cluster_upstream_rq_retry")
    internal = {
        "attempts": attempts, "failed_attempts": failed_attempts, "retried_attempts": retried, "user_requests": users,
        "failed_attempt_rate": failed_attempts / attempts if attempts else 0.0,                 # corrected: 11.1% in D
        "internal_error_rate_part1": failed_attempts / users if users else 0.0,                 # Part I: 12% in D
        "user_visible_error_rate": uv_rate,
        "amplification_factor_part1": ((failed_attempts / users) / uv_rate) if users and uv_rate else None,   # 12 / 4 = 3
        "attempts_per_failed_request": (failed_attempts / uv_err) if uv_err and retried else (1.0 if uv_err else None),
        "load_amplification": attempts / users if users else None,                              # 32,400 / 30,000 = 1.08
        "counters": {},
        "budget_charged_on": "user-visible failures (each user request counted once; retries never charged again)",
    }
    if rq_total and rq_retry:
        t, rt = rq_total.value, rq_retry.value
        internal["counters"] = {
            "envoy_cluster_upstream_rq_total": {"id": rq_total.id, "value": t},
            "envoy_cluster_upstream_rq_retry": {"id": rq_retry.id, "value": rt},
            "load_amplification_from_counters": t / (t - rt) if t > rt else None,
        }

    excluded = [{"rule": e.rule_id, "removed": e.removed, "removed_errors": e.removed_errors,
                 "failure_rate": (e.removed_errors / e.removed) if e.removed else 0.0}
                for e in indicator.effects if e.enabled and e.removed]

    br = BlastRadius(scope="service", routes=routes, internal=internal, excluded_traffic=excluded,
                     user_visible={"errors": uv_err, "total": indicator.total, "error_rate": uv_rate})

    svc = {s.id: s for s in services}
    mode = (attribution or {}).get("failure_mode")
    target = (attribution or {}).get("target")
    caller = (attribution or {}).get("caller")
    cause = (attribution or {}).get("cause") or {}
    if uv_err:
        br.services.append({"service": measured_at, "role": "edge: user-visible indicator measured here",
                            "user_visible_errors": uv_err, "error_rate": uv_rate})
    reporting = {r.service for r in rows if r.outcome != "success"}
    for s in sorted(reporting):
        if s != measured_at:
            br.services.append({"service": s, "role": "reports the failures (victim, not the cause)" if target and target != s
                                else "reports the failures", "user_visible_errors": uv_err})
    if mode == "pod_crash":
        br.scope = f"replica:{target}"
        br.services = [{"service": cause.get("workload", "?"), "role": f"one replica crash-looping: {target}",
                        "user_visible_errors": uv_err, "error_rate": uv_rate}]
        br.notes.append(f"blast radius limited to replica {target}; the other replicas serve normally")
    elif mode == "canary_failure":
        br.scope = "subset:canary"
        br.notes.append("the failing traffic is the canary subset, excluded from the user-visible indicator")
    elif mode == "rate_limited":
        br.scope = "edge-limiter"
        shed = next((e for e in excluded if e["rule"] == "mesh-local-rate-limit"), None)
        if shed and indicator.raw_total:
            br.notes.append(f"shed rate {shed['removed'] / indicator.raw_total:.1%} of edge requests (429 RL) - real users were refused; "
                            "excluded from the SLI by rule, reported here so it is not hidden (Section 17 item 9)")
    if target and target in svc and target != measured_at and mode not in ("pod_crash",):
        role = {"pool_overflow": "constrained upstream (healthy; offered fewer connections)",
                "host_ejection": "upstream down / ejected", "upstream_error": "upstream returning genuine errors",
                "canary_failure": "canary subset of this upstream failing"}.get(mode, "implicated upstream")
        br.services.append({"service": target, "role": role, "owner": svc[target].owner})
    for s in services:
        if not s.edge_path:
            br.not_affected.append({"service": s.id, "reason": "off the edge request path; reported on internal metrics only"})
    if not uv_err:
        br.notes.append("no user-visible failures in the window")
    _ = caller
    return br


# ------------------------------------------------------------------ severity

@dataclass
class Severity:
    level: str
    reason: str
    threshold: dict | None = None


def assess_severity(burn: BurnResult, blast: BlastRadius, attribution: dict | None, cfg: SloConfig) -> Severity:
    page = burn.pages(cfg.page_actions)
    pt = cfg.page_threshold
    threshold = {"tier": pt.tier, "factor": pt.factor, "long": pt.long, "short": pt.short}
    if page:
        return Severity("SEV-1", f"user-visible burn pages: tier {page.tier} {page.reason}", threshold)
    mode = (attribution or {}).get("failure_mode")
    single = burn.single_window.get("burn") or 0.0
    if blast.scope.startswith("replica:"):
        return Severity("SEV-2", f"degradation confined to one replica ({blast.scope.split(':', 1)[1]}); "
                                 f"user-visible burn {single:.1f}x is below the {pt.factor}x page threshold", threshold)
    if blast.scope == "subset:canary" or mode == "canary_failure":
        return Severity("SEV-2", f"degradation confined to the canary subset; user-visible burn {single:.1f}x "
                                 f"below the {pt.factor}x page threshold", threshold)
    firing = burn.firing
    if firing:
        t = min(firing, key=lambda x: x.tier)
        return Severity("SEV-2", f"tier {t.tier} ({t.action}) firing: {t.reason}; below the page threshold", threshold)
    if single >= cfg.detection.min_user_visible_burn:
        return Severity("SEV-2", f"user-visible burn {single:.1f}x consumes budget faster than sustainable but is below "
                                 f"the {pt.factor}x page threshold", threshold)
    return Severity("SEV-3", f"anomaly with no measured user-visible burn ({single:.2f}x)", threshold)
