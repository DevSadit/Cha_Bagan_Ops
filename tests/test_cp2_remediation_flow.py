"""R5/R6 and scenarios F, G, H: execution, idempotent replay, verification, closure, escalation."""
import threading
from datetime import timedelta

import pytest

from chabagan.core.commands import DomainError
from tests.conftest import create_confirmed_plan, replay


def _types(inc):
    return [e["event_type"] for e in inc["history"]]


def _approve_first(app, inc, role="platform_engineer"):
    a = inc["plan"]["actions"][0]
    return app.service.decide_approval(inc["id"], inc["plan"]["id"], a["id"], "approve", "pe-demo", role,
                                       "revert the pool cut"), a


def test_scenario_a_full_chain_to_verified_human_closure(app):
    svc = app.service
    inc = create_confirmed_plan(app, replay(app, "A")["id"])
    iid = inc["id"]
    inc, a = _approve_first(app, inc)
    first = svc.execute(iid, inc["plan"]["id"], a["id"], "pe-demo", "platform_engineer", a["idempotency_key"])
    again = svc.execute(iid, inc["plan"]["id"], a["id"], "pe-demo", "platform_engineer", a["idempotency_key"])
    assert first["replayed"] is False and again["replayed"] is True
    assert again["outcome"] == first["outcome"] and again["effects_applied"] == 1      # one effect, two records
    assert svc.incident(iid)["status"] == "VERIFYING"                                  # executed is not recovered
    inc = svc.verify(iid)
    assert inc["verification"]["recovered"] and inc["verification"]["after"]["errors"] == 0
    inc = svc.close(iid, "sre-demo", "sre", "pool restored, indicator back at objective")
    assert inc["status"] == "RESOLVED"
    assert inc["closure"]["error_budget_consumed"] == pytest.approx(inc["error_budget_consumed"])
    t = _types(inc)
    for needed in ("incident_detected", "cause_attributed", "plan_proposed", "approval_requested", "approval_decided",
                   "action_executed", "action_replayed", "recovery_verified", "incident_resolved"):
        assert needed in t, needed
    executed = next(e for e in inc["history"] if e["event_type"] == "action_executed")
    assert executed["actor"] == "pe-demo" and executed["data"]["evidence"] and executed["before"] and executed["after"]
    # a replay after the incident moved on to RESOLVED still answers with the original outcome
    late = svc.execute(iid, inc["plan"]["id"], a["id"], "pe-demo", "platform_engineer", a["idempotency_key"])
    assert late["replayed"] and late["effects_applied"] == 1


def test_closing_without_verification_is_refused_and_logged(app):
    iid = replay(app, "A")["id"]
    with pytest.raises(DomainError) as e:
        app.service.close(iid, "sre-demo", "sre", "looks fine")
    assert e.value.status == 409 and e.value.code == "CLOSURE_WITHOUT_VERIFICATION"
    assert "closure_refused" in _types(app.service.incident(iid))
    assert app.service.incident(iid)["status"] == "ATTRIBUTED"


def test_scenario_f_rollback_proposed_not_executed_with_principal_and_age(app):
    svc = app.service
    inc = create_confirmed_plan(app, replay(app, "F")["id"])
    rb = inc["plan"]["actions"][0]
    assert rb["kind"] == "roll_back" and rb["status"] == "held" and rb["requires_approval"]
    guards = {d["guard"]: d for d in rb["safety"]["decisions"]}
    assert guards["human_recency"]["verdict"] == "hold" and guards["human_recency"]["facts"]["age_minutes"] == 22.0
    assert guards["emergency_change"]["verdict"] == "hold"
    with pytest.raises(DomainError) as e:
        svc.execute(inc["id"], inc["plan"]["id"], rb["id"], "auto-agent", "agent", rb["idempotency_key"])
    assert e.value.code == "RECENT_HUMAN_CHANGE" and "tanvir.ahmed" in e.value.message and "22" in e.value.message
    after = svc.incident(inc["id"])
    assert after["status"] == "AWAITING_APPROVAL"                                     # prior state kept
    refused = [x for x in after["history"] if x["event_type"] == "action_refused"]
    assert refused and refused[-1]["data"]["guard"]["facts"]["author"] == "tanvir.ahmed@kolapata.example"
    assert app.service.remediation.effects() == []


def test_scenario_g_controller_fight_refused_and_escalated_with_evidence(app):
    inc = create_confirmed_plan(app, replay(app, "G")["id"])
    assert inc["status"] == "ESCALATED"
    conflict = inc["escalation"]["conflict"]
    assert conflict["guard"] == "self_heal_owner" and "argocd" in conflict["reason"]
    assert any("argocd_app_sync_total" in x for x in conflict["facts"]["evidence"])          # self-heal syncs
    assert any("out-of-band" in x for x in conflict["facts"]["evidence"])                   # our earlier live change
    assert app.service.remediation.effects() == []


def test_scenario_h_escalates_with_bundle_no_loop_and_stays_readable(app, client):
    inc = create_confirmed_plan(app, replay(app, "H")["id"])
    assert inc["status"] == "ESCALATED"
    bundle = inc["escalation"]["evidence_bundle"]
    assert bundle["attribution"]["cause"]["source"] == "platform_action" and bundle["monitored_service"]["state"] == "down"
    assert [a["kind"] for a in inc["plan"]["actions"]] == ["escalate"]                     # no retry of the failed fix
    h = client.get("/health").json()
    assert h["monitored_service"]["state"] == "down" and h["mode"].startswith("degraded")
    assert client.get(f"/incidents/{inc['id']}").status_code == 200
    assert client.get(f"/history/{inc['id']}").status_code == 200
    resumed = app.service.resume(inc["id"], "sre-demo", "sre", "taking ownership")
    assert resumed["status"] == "ESCALATED" and "ESCALATED" in [e["after"] for e in resumed["history"] if e["event_type"] == "status_changed"]


def test_failed_verification_returns_to_planning_then_escalates(app):
    svc = app.service
    inc = create_confirmed_plan(app, replay(app, "C")["id"])
    inc, a = _approve_first(app, inc)
    svc.execute(inc["id"], inc["plan"]["id"], a["id"], "pe-demo", "platform_engineer", a["idempotency_key"])
    inc = svc.verify(inc["id"])
    assert inc["status"] == "ESCALATED"
    assert "cause removed, symptom persists" in inc["verifications"][-1]["reason"]
    statuses = [(e["before"], e["after"]) for e in inc["history"] if e["event_type"] == "status_changed"]
    assert ("VERIFYING", "PLANNING") in statuses and ("PLANNING", "ESCALATED") in statuses


def test_three_distinct_409s_and_403_over_http(app, client):
    a_inc = create_confirmed_plan(app, replay(app, "A")["id"])
    b_inc = create_confirmed_plan(app, replay(app, "B")["id"])
    ra, rb = a_inc["plan"]["actions"][0], b_inc["plan"]["actions"][0]
    body = {"plan_id": a_inc["plan"]["id"], "action_id": ra["id"], "actor": "auto-agent", "role": "agent",
            "idempotency_key": ra["idempotency_key"]}
    r1 = client.post(f"/incidents/{a_inc['id']}/actions", json=body)
    r2 = client.post(f"/incidents/{b_inc['id']}/actions", json=body | {"plan_id": b_inc["plan"]["id"], "action_id": rb["id"],
                                                                      "idempotency_key": rb["idempotency_key"]})
    r3 = client.post(f"/incidents/{a_inc['id']}/verification", json={"actor": "sre-demo", "role": "sre"})
    codes = {r.json()["error"] for r in (r1, r2, r3)}
    assert {r.status_code for r in (r1, r2, r3)} == {409}
    assert codes == {"RECENT_HUMAN_CHANGE", "APPROVAL_REQUIRED", "INVALID_TRANSITION"}
    assert "sre" in r2.json()["detail"]                                 # names the approver role
    assert "AWAITING_APPROVAL" in r3.json()["message"]                  # names the current status
    r4 = client.post(f"/incidents/{a_inc['id']}/approvals", json={"plan_id": a_inc["plan"]["id"], "action_id": ra["id"],
                                                                  "decision": "approve", "actor": "m", "role": "engineering_manager",
                                                                  "rationale": "ok"})
    assert r4.status_code == 403 and "platform_engineer" in r4.json()["detail"]
    r5 = client.post(f"/incidents/{a_inc['id']}/actions", json={"plan_id": a_inc["plan"]["id"]})
    assert r5.status_code == 422 and "action_id" in r5.json()["detail"]          # validation order: fields first


def test_http_replay_returns_200_with_original_outcome(app, client):
    inc = create_confirmed_plan(app, replay(app, "A")["id"])
    inc, a = _approve_first(app, inc)
    body = {"plan_id": inc["plan"]["id"], "action_id": a["id"], "actor": "pe-demo", "role": "platform_engineer",
            "idempotency_key": a["idempotency_key"]}
    first = client.post(f"/incidents/{inc['id']}/actions", json=body)
    second = client.post(f"/incidents/{inc['id']}/actions", json=body)
    assert (first.status_code, second.status_code) == (201, 200)
    assert second.json()["replayed"] and second.json()["outcome"] == first.json()["outcome"]


def test_concurrent_identical_submissions_apply_once(app):
    svc = app.service
    inc = create_confirmed_plan(app, replay(app, "A")["id"])
    inc, a = _approve_first(app, inc)
    results, errors = [], []

    def go():
        try:
            results.append(svc.execute(inc["id"], inc["plan"]["id"], a["id"], "pe-demo", "platform_engineer",
                                       a["idempotency_key"]))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=go) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(svc.remediation.effects(a["idempotency_key"])) == 1
    assert not errors and len(results) == 4
    assert sum(result["replayed"] for result in results) == 3
    assert len([e for e in svc.incident(inc["id"])["history"] if e["event_type"] == "action_replayed"]) == 3


def test_platform_action_budget_counts_human_actions_but_not_dry_runs(app):
    svc = app.service
    for _ in range(svc.agent_cfg.max_actions_per_hour):
        inc = create_confirmed_plan(app, replay(app, "A")["id"])
        inc, action = _approve_first(app, inc)
        svc.execute(inc["id"], inc["plan"]["id"], action["id"], "pe-demo", "platform_engineer",
                    action["idempotency_key"])
    assert svc._actions_last_hour() == svc.agent_cfg.max_actions_per_hour

    inc = create_confirmed_plan(app, replay(app, "A")["id"])
    inc, action = _approve_first(app, inc)
    preview = svc.execute(inc["id"], inc["plan"]["id"], action["id"], "pe-demo", "platform_engineer",
                          action["idempotency_key"], dry_run=True)
    assert preview["dry_run"] and svc._actions_last_hour() == svc.agent_cfg.max_actions_per_hour
    with pytest.raises(DomainError) as exc:
        svc.execute(inc["id"], inc["plan"]["id"], action["id"], "pe-demo", "platform_engineer",
                    action["idempotency_key"])
    assert exc.value.code == "BUDGET_EXCEEDED"
    assert svc.remediation.effects(action["idempotency_key"]) == []


def test_approval_timeout_escalates_never_auto_approves(app):
    svc = app.service
    inc = create_confirmed_plan(app, replay(app, "A")["id"])
    assert svc.sweep_approvals(svc.audit_clock.now() + timedelta(minutes=5)) == []
    assert svc.sweep_approvals(svc.audit_clock.now() + timedelta(minutes=11)) == [inc["id"]]
    after = svc.incident(inc["id"])
    assert after["status"] == "ESCALATED" and "timed out" in after["escalation"]["reason"]
    assert after["plan"]["actions"][0]["approval"]["state"] == "timed_out"
    assert svc.remediation.effects() == []


def test_edited_plan_executes_with_the_edit_recorded(app):
    svc = app.service
    inc = create_confirmed_plan(app, replay(app, "A")["id"])
    a = inc["plan"]["actions"][0]
    inc = svc.decide_approval(inc["id"], inc["plan"]["id"], a["id"], "approve", "pe-demo", "platform_engineer",
                              "restore to 150 first, not the full 200", edits={"to_value": "150"})
    a = inc["plan"]["actions"][0]
    assert a["to_value"] == "150" and a["edited"]["before"] == "200"
    res = svc.execute(inc["id"], inc["plan"]["id"], a["id"], "pe-demo", "platform_engineer", a["idempotency_key"])
    assert res["outcome"]["after"] == "150"
    assert "plan_edited" in _types(svc.incident(inc["id"]))


def test_rejecting_a_plan_returns_to_review(app):
    svc = app.service
    inc = create_confirmed_plan(app, replay(app, "A")["id"])
    a = inc["plan"]["actions"][0]
    inc = svc.decide_approval(inc["id"], inc["plan"]["id"], a["id"], "reject", "pe-demo", "platform_engineer", "wrong object")
    assert inc["status"] == "NEEDS_REVIEW"


def test_edited_value_requires_evidence_of_sufficient_capacity(app):
    svc = app.service
    inc = create_confirmed_plan(app, replay(app, "A")["id"])
    a = inc["plan"]["actions"][0]
    inc = svc.decide_approval(inc["id"], inc["plan"]["id"], a["id"], "approve", "pe-demo", "platform_engineer",
                              "restore to 150 first", edits={"to_value": "150"})
    a = inc["plan"]["actions"][0]
    svc.execute(inc["id"], inc["plan"]["id"], a["id"], "pe-demo", "platform_engineer", a["idempotency_key"])
    inc = svc.verify(inc["id"])
    assert inc['status'] == 'ESCALATED'
    assert not inc['verifications'][-1]['recovered']
    assert inc['verifications'][-1]['after']['errors'] > 0


def test_edited_value_that_keeps_the_limit_binding_is_not_a_recovery(app):
    svc = app.service
    inc = create_confirmed_plan(app, replay(app, "A")["id"])
    a = inc["plan"]["actions"][0]
    inc = svc.decide_approval(inc["id"], inc["plan"]["id"], a["id"], "approve", "pe-demo", "platform_engineer",
                              "try an even lower cap", edits={"to_value": "10"})
    a = inc["plan"]["actions"][0]
    svc.execute(inc["id"], inc["plan"]["id"], a["id"], "pe-demo", "platform_engineer", a["idempotency_key"])
    assert svc.verify(inc["id"])["status"] == "ESCALATED"


def test_non_idempotent_action_is_held_with_requirement_and_reason(app):
    inc = create_confirmed_plan(app, replay(app, "E")["id"])
    restart = next(a for a in inc["plan"]["actions"] if a["idempotency_class"] == "non-idempotent")
    assert restart["status"] == "held" and restart["requires_approval"]
    idem = next(d for d in restart["safety"]["decisions"] if d["guard"] == "idempotency")
    assert idem["verdict"] == "hold" and "non-idempotent" in idem["reason"]
    assert restart["safety"]["approver_roles"]
    first = inc["plan"]["actions"][0]
    assert first["kind"] == "refresh" and first["target"].startswith("Pod/") and first["status"] == "ready"
