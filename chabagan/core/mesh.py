"""Mesh and GitOps semantics (statement Appendix B, corrected by Section 17).

Encodes what each Envoy/Istio signal *means*, so attribution reasons about mechanism.
"""
from __future__ import annotations

import re
from enum import Enum


class FailureMode(str, Enum):
    POOL_OVERFLOW = "pool_overflow"                  # upstream rejecting us because of a limit WE configured
    HOST_EJECTION = "host_ejection"                  # caller's outlier detection ejected hosts / no healthy upstream
    DEADLINE_EXCEEDED = "deadline_exceeded"          # 504 / UT
    UPSTREAM_ERROR = "upstream_error"                # the upstream genuinely returned an error
    RETRIES_EXHAUSTED = "retries_exhausted"          # URX
    CONNECTION_TERMINATION = "connection_termination"  # UC: the mesh speaking, not the upstream crashing
    RATE_LIMITED = "rate_limited"                    # 429 / RL: local limiter shed it, not an app failure
    CANARY_FAILURE = "canary_failure"                # failing canary subset
    POD_CRASH = "pod_crash"                          # one replica crash-looping
    UPSTREAM_DOWN = "upstream_down"                  # upstream has no ready replicas / process crashed
    UNKNOWN = "unknown"


MODE_TEXT = {
    FailureMode.POOL_OVERFLOW: "connection-pool overflow: the caller's sidecar refuses requests because a configured pool limit is reached; the upstream itself is not down",
    FailureMode.HOST_EJECTION: "host ejection: the caller's outlier detection ejected upstream hosts (503 UH, no healthy upstream)",
    FailureMode.DEADLINE_EXCEEDED: "deadline exceeded (504 UT)",
    FailureMode.UPSTREAM_ERROR: "genuine upstream error: the upstream's own SERVER span returned 5xx with no mesh flag",
    FailureMode.RETRIES_EXHAUSTED: "retry or connect attempts exhausted (URX)",
    FailureMode.CONNECTION_TERMINATION: "connection termination (UC): the mesh reporting a dropped connection, not an upstream application error",
    FailureMode.RATE_LIMITED: "mesh local rate-limit shedding (429, flag RL): not an application failure",
    FailureMode.CANARY_FAILURE: "a canary subset failing on its own route",
    FailureMode.POD_CRASH: "a single replica crash-looping",
    FailureMode.UPSTREAM_DOWN: "the upstream has no ready replicas",
    FailureMode.UNKNOWN: "unknown",
}

FLAG_MODE = {
    "UO": FailureMode.POOL_OVERFLOW, "UH": FailureMode.HOST_EJECTION, "UT": FailureMode.DEADLINE_EXCEEDED,
    "URX": FailureMode.RETRIES_EXHAUSTED, "UC": FailureMode.CONNECTION_TERMINATION, "RL": FailureMode.RATE_LIMITED,
}

# metric name -> (mode, role). role: cause-counter | leading | state | amplifier | symptom
METRIC_MODE = {
    "envoy_cluster_upstream_rq_pending_overflow": (FailureMode.POOL_OVERFLOW, "cause-counter"),
    "envoy_cluster_upstream_cx_overflow": (FailureMode.POOL_OVERFLOW, "leading"),
    "envoy_cluster_upstream_rq_active_overflow": (FailureMode.POOL_OVERFLOW, "cause-counter"),
    "envoy_cluster_upstream_cx_pool_overflow": (FailureMode.POOL_OVERFLOW, "symptom"),
    "envoy_cluster_outlier_detection_ejections_active": (FailureMode.HOST_EJECTION, "state"),
    "envoy_http_local_rate_limited": (FailureMode.RATE_LIMITED, "cause-counter"),
    "envoy_cluster_upstream_rq_retry": (FailureMode.RETRIES_EXHAUSTED, "amplifier"),
    "envoy_cluster_upstream_rq_retry_overflow": (FailureMode.RETRIES_EXHAUSTED, "amplifier"),
}

# Which configuration fields can produce which mechanism. Matching is by mechanism and exact
# object identity, never by name similarity (fx-rates-service vs fx-rates-cache).
MODE_FIELDS = {
    FailureMode.POOL_OVERFLOW: ("DestinationRule", ("connectionPool",)),
    FailureMode.HOST_EJECTION: ("DestinationRule", ("connectionPool", "outlierDetection")),
    FailureMode.UPSTREAM_DOWN: ("DestinationRule", ("connectionPool", "outlierDetection")),
    FailureMode.RATE_LIMITED: ("EnvoyFilter", ("token_bucket", "rate_limit", "ratelimit")),
    FailureMode.CANARY_FAILURE: ("DestinationRule", ("subsets",)),
    FailureMode.DEADLINE_EXCEEDED: ("VirtualService", ("timeout",)),
}

def pool_field_priority(metric_names: set[str]) -> list[str]:
    """Within one pool-overflow commit, which field is named first.

    HTTP/2 traffic overflows on http2MaxRequests (upstream_rq_active_overflow), which makes a
    maxConnections change in the same commit a red herring. For HTTP/1.1 the connection limit is
    the root and http1MaxPendingRequests is what turns queueing into fast 503 UO (Section 17)."""
    if "envoy_cluster_upstream_rq_active_overflow" in metric_names:
        return ["http2MaxRequests", "tcp.maxConnections", "http1MaxPendingRequests"]
    return ["tcp.maxConnections", "http1MaxPendingRequests", "http2MaxRequests"]

_CLUSTER = re.compile(r"^outbound\|\d+\|[^|]*\|([a-z0-9-]+)(?:\.|$)")


def service_from_cluster(cluster: str | None) -> str | None:
    """outbound|8080||ledger-service.payments.svc.cluster.local -> ledger-service (exact host label)."""
    if not cluster:
        return None
    m = _CLUSTER.match(cluster)
    return m.group(1) if m else None


def is_lower(new: str | None, old: str | None) -> bool | None:
    try:
        return float(new) < float(old)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def leaf(field: str) -> str:
    return field.split(".")[-1]
