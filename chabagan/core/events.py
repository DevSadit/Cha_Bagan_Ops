"""History events (Section 9). The event stream is the source of truth; incident rows are projections."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from .timeutil import to_iso

EVENT_TYPES = {
    "incident_detected", "indicator_computed", "cause_attributed", "cause_declined", "severity_changed",
    "plan_proposed", "approval_requested", "action_executed", "action_replayed", "action_refused",
    "recovery_verified", "incident_resolved", "incident_escalated",
    # supporting types
    "status_changed", "attribution_confirmed", "attribution_corrected", "ai_processing", "injection_flagged",
    "blast_radius_computed", "fixture_loaded", "replay_completed", "config_reloaded",
    "approval_decided", "approval_refused", "plan_edited", "plan_superseded", "closure_refused", "autonomy_changed", "kill_switch_changed",
    "incident_resumed", "incident_reopened", "agent_step", "agent_run_started", "agent_run_finished",
    "job_queued", "projection_checkpoint", "saga_step", "learning_recorded", "alert_changed",
}


def event(event_type: str, entity_id: str, actor: str, role: str, at: datetime, note: str = "",
          before: Any = None, after: Any = None, data: Any = None) -> dict:
    if event_type not in EVENT_TYPES:
        raise ValueError(f"unknown event type {event_type}")
    return {"event_type": event_type, "entity_id": entity_id, "actor": actor, "role": role,
            "timestamp": to_iso(at), "note": note, "before": before, "after": after, "data": data}
