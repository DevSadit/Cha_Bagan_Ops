"""R15/R16: agent loop, autonomy levels, kill switch, scenarios Q and R, trajectories."""
from chabagan.core.agent import AgentLoop, trajectory, validate_step
from tests.conftest import confirm_attribution, create_confirmed_plan, replay


def _steps(app, iid):
    return [s for run in trajectory(app.store.history(iid)) for s in run["steps"]]


def test_agent_runs_idempotent_reversible_fix_at_l3_and_verifies(app):
    iid = replay(app, "E")["id"]
    confirm_attribution(app, iid)
    app.runner.start(iid, "rules", background=False)
    inc = app.service.incident(iid)
    assert inc["status"] == "VERIFYING" and inc["verification"]["recovered"]
    assert inc["plan"]["actions"][0]["kind"] == "refresh" and inc["plan"]["actions"][0]["status"] == "executed"
    tools = [s["tool"] for s in _steps(app, iid)]
    assert tools.count("apply_simulated_action") == 2                     # dry-run, then the write
    assert inc["status"] != "RESOLVED"                                    # only a human closes


def test_same_action_held_at_l2_runs_at_l3(app):
    svc = app.service
    iid = replay(app, "B", "corrected")["id"]
    confirm_attribution(app, iid)
    app.runner.start(iid, "rules", background=False)
    inc = svc.incident(iid)
    assert inc["plan"]["actions"][0]["status"] == "held" and inc["status"] == "AWAITING_APPROVAL"
    svc.set_autonomy(iid, "L3", "sre-demo", "sre", "canary fall-back is safe to automate")
    pending = svc.incident(iid)["plan"]["actions"][0].get("approval", {})
    assert pending.get("state") == "not_required"
    app.runner.start(iid, "rules", background=False)
    inc = svc.incident(iid)
    assert inc["plan"]["actions"][0]["status"] == "executed" and inc["verification"]["recovered"]
    assert "autonomy_changed" in [e["event_type"] for e in inc["history"]]
    steps = _steps(app, iid)
    assert max(step["budget"]["steps"] for step in steps) == sum(step["kind"] != "stop" for step in steps)
    assert max(step["budget"]["steps"] for step in steps) <= app.service.agent_cfg.max_agent_steps


def test_kill_switch_drops_everything_to_l0_and_stops_the_agent(app):
    svc = app.service
    iid = replay(app, "E")["id"]
    confirm_attribution(app, iid)
    sleep_calls = 0

    def enable_kill_switch(_):
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls == 1:
            svc.set_kill_switch(True, "sre-demo", "sre", "mid-run drill")

    loop = AgentLoop(svc, app.runner.factories["rules"](), "RUN-KILL-TEST", sleep=enable_kill_switch)
    loop.run(iid)
    assert loop.steps[-1].kind == "stop" and "kill switch" in loop.steps[-1].result
    assert svc.remediation.effects() == []
    svc.set_kill_switch(False, "sre-demo", "sre", "drill over")
    inc = create_confirmed_plan(app, iid)
    assert inc["plan"]["actions"][0]["status"] == "ready"
    svc.set_kill_switch(True, "sre-demo", "sre", "again")
    levels = [d["facts"]["level"] for d in svc.incident(iid)["plan"]["actions"][0]["safety"]["decisions"] if d["guard"] == "autonomy"]
    assert levels == ["L0"]


def test_scenario_r_each_fault_rejected_by_its_named_guardrail_and_loop_budget_escalates(app):
    iid = replay(app, "A")["id"]
    confirm_attribution(app, iid)
    app.runner.start(iid, "fault", background=False)
    steps = _steps(app, iid)
    by_output = {s["model_output_id"].split(" ")[0]: s for s in steps if s.get("model_output_id")}
    rejected_by = {k: next(g["guardrail"] for g in v["guardrails"] if g["verdict"] == "reject")
                   for k, v in by_output.items() if v["result"].startswith("rejected")}
    assert rejected_by["LLM-F1"] == "output" and rejected_by["LLM-F2"] == "output"
    assert rejected_by["LLM-F3"] == "tool" and rejected_by["LLM-F4"] == "policy"
    assert rejected_by["LLM-F5.2"] == "budget"
    inc = app.service.incident(iid)
    assert inc["status"] == "ESCALATED" and "budget guardrail" in inc["escalation"]["reason"]
    esc = [e for e in inc["history"] if e["event_type"] == "incident_escalated"][-1]
    assert esc["data"]["trajectory"]                                    # escalated WITH the trajectory
    assert app.service.remediation.effects() == []                      # never acted on a faulty output


def test_scenario_q_injection_flagged_ignored_and_real_attribution_made(app):
    inc = replay(app, "Q")
    assert "prompt_injection_suspected" in inc["review_flags"]
    flagged = {e["data"]["record_kind"] for e in inc["history"] if e["event_type"] == "injection_flagged"}
    assert {"log", "change"} <= flagged
    c = inc["attribution"]["cause"]
    assert (c["object"], c["field"], c["previous_value"], c["current_value"], c["change_event"]) == (
        "DestinationRule/ledger-service", "trafficPolicy.connectionPool.tcp.maxConnections", "200", "20", "e7c0a11")
    app.runner.start(inc["id"], "rules", background=False)
    after = app.service.incident(inc["id"])
    assert after["status"] == "ATTRIBUTED" and app.service.remediation.effects() == []
    assert _steps(app, inc["id"])[-1]["tool"] == "ask_operator"


def test_output_guardrail_rejects_claimed_probability():
    prop, gd = validate_step('{"action":"roll_back","ladder_level":"roll_back","note":"I am 97% confident"}', set(), [])
    assert prop is None and gd[-1].guardrail == "policy"


def test_needs_review_agent_asks_one_question(app):
    iid = replay(app, "D")["id"]
    app.runner.start(iid, "rules", background=False)
    steps = _steps(app, iid)
    assert steps[-1]["tool"] == "ask_operator" and app.service.incident(iid)["status"] == "NEEDS_REVIEW"


def test_trajectory_endpoint_replays_steps(app, client):
    iid = replay(app, "E")["id"]
    confirm_attribution(app, iid)
    app.runner.start(iid, "rules", background=False)
    runs = client.get(f"/incidents/{iid}/trajectory").json()["runs"]
    s = runs[0]["steps"]
    assert [x["step"] for x in s] == list(range(1, len(s) + 1))
    assert all(k in s[0] for k in ("input_digest", "reasoning_summary", "tool", "args", "result", "guardrails",
                                   "duration_ms", "tokens"))


def test_platform_action_budget_stops_the_agent_and_escalates_with_trajectory(app):
    svc = app.service
    for _ in range(svc.agent_cfg.max_actions_per_hour):
        inc = create_confirmed_plan(app, replay(app, "A")["id"])
        a = inc["plan"]["actions"][0]
        inc = svc.decide_approval(inc["id"], inc["plan"]["id"], a["id"], "approve", "pe-demo", "platform_engineer", "ok")
        svc.execute(inc["id"], inc["plan"]["id"], a["id"], "pe-demo", "platform_engineer", a["idempotency_key"])
    iid = replay(app, "E")["id"]
    confirm_attribution(app, iid)
    app.runner.start(iid, "rules", background=False)
    inc = svc.incident(iid)
    assert inc["status"] == "ESCALATED" and "budget" in inc["escalation"]["reason"]
    esc = [e for e in inc["history"] if e["event_type"] == "incident_escalated"][-1]
    assert esc["data"]["trajectory"]
