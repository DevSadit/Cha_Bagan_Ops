"""Regression evidence for the Checkpoint 2 audit findings."""

import json
import threading
from dataclasses import replace
from datetime import timedelta

import pytest

from chabagan.adapters.reasoning.rules import RulesReasoning
from chabagan.adapters.sqlite_store import SqliteStore
from chabagan.bootstrap import build
from chabagan.core.agent import AgentLoop
from chabagan.core.commands import DomainError
from chabagan.core.ports import ReasoningMeta
from chabagan.core.timeutil import to_iso, parse_ts
from chabagan.core.verification import observation_indicator
from tests.conftest import replay, confirm_attribution, create_confirmed_plan


def approve(svc, inc, edit=None):
    action = inc["plan"]["actions"][0]
    inc = svc.decide_approval(
        inc["id"],
        inc["plan"]["id"],
        action["id"],
        "approve",
        "reviewer",
        "platform_engineer",
        "Reviewed exact fields against stored evidence",
        edits=edit,
    )
    return inc, inc["plan"]["actions"][0]


def execute(svc, inc, action, role="platform_engineer"):
    return svc.execute(
        inc["id"],
        action["plan_id"],
        action["id"],
        "reviewer",
        role,
        action["idempotency_key"],
    )


def test_corrected_cause_cannot_bypass_gitops_ownership(app):
    svc = app.service
    inc = replay(app, "G")
    cause = inc["attribution"]["cause"]
    correction = {
        k: cause[k]
        for k in (
            "object_kind",
            "object_name",
            "field",
            "previous_value",
            "current_value",
            "change_event",
        )
    }
    inc = svc.decide_attribution(
        inc["id"],
        "correct",
        "reviewer",
        "sre",
        "Verified the recorded change",
        correction,
    )
    assert inc["attribution"]["cause"]["repository"] == cause["repository"]
    inc = svc.create_plan(inc["id"])
    assert inc["status"] == "ESCALATED"
    assert inc["escalation"]["conflict"]["guard"] == "self_heal_owner"
    assert not svc.remediation.effects()


@pytest.mark.parametrize("value,recovered", [("21", False), ("200", True)])
def test_corrected_a_checks_all_fields_and_persists_measurements(app, value, recovered):
    svc = app.service
    inc = create_confirmed_plan(app, replay(app, "A", "corrected")["id"])
    inc, action = approve(svc, inc, {"to_value": value})
    assert action["related_changes"]
    execute(svc, inc, action)
    inc = svc.verify(inc["id"])
    verification = inc["verifications"][-1]
    assert verification["recovered"] is recovered
    obs = verification["observation"]
    assert parse_ts(obs["start"]) >= parse_ts(inc["window"]["end"])
    assert observation_indicator(obs, svc.cfg).errors == verification["after"]["errors"]
    restarted = build(db_path=app.store.path)
    assert (
        restarted.service.incident(inc["id"])["verifications"][-1]["observation"] == obs
    )
    for related in action["related_changes"]:
        assert (
            svc.remediation.live_value(
                action["target"], related["field"], inc["dataset_id"]
            )
            == related["previous_value"]
        )


def test_l0_observes_without_plan_and_l1_never_executes_even_approved(app):
    svc = app.service
    iid = replay(app, "E")["id"]
    confirm_attribution(app, iid)
    svc.set_autonomy(iid, "L0", "operator", "sre", "Observe only")
    app.runner.start(iid, "rules", background=False)
    assert not svc.incident(iid).get("plan")
    with pytest.raises(DomainError):
        svc.create_plan(iid)
    svc.set_autonomy(iid, "L1", "operator", "sre", "Proposals only")
    inc, action = approve(svc, svc.create_plan(iid))
    with pytest.raises(DomainError) as err:
        execute(svc, inc, action, "agent")
    assert err.value.code == "AUTONOMY_REQUIRED"
    assert not svc.remediation.effects()


def test_l2_agent_executes_exact_approved_action(app):
    svc = app.service
    iid = replay(app, "E")["id"]
    confirm_attribution(app, iid)
    svc.set_autonomy(iid, "L2", "operator", "sre", "Approve each exact action")
    inc, action = approve(svc, svc.create_plan(iid))
    app.runner.start(iid, "rules", background=False)
    assert svc.incident(iid)["verification"]["recovered"]
    assert len(svc.remediation.effects(action["idempotency_key"])) == 1


def test_wrong_incident_model_output_requires_review_without_effect(app):
    inc = create_confirmed_plan(app, replay(app, "E")["id"])

    class WrongIncident(RulesReasoning):
        def next_step(self, facts):
            return json.dumps(
                {
                    "action": "refresh",
                    "ladder_level": "refresh",
                    "incident_id": "INC-OTHER",
                }
            ), ReasoningMeta("test")

    AgentLoop(app.service, WrongIncident(), "wrong-id").run(inc["id"])
    inc = app.service.incident(inc["id"])
    assert inc["status"] == "NEEDS_REVIEW"
    assert any("wrong incident" in e["note"] for e in inc["history"])
    assert not app.service.remediation.effects()


def test_atomic_global_quota_across_store_connections(app):
    barrier = threading.Barrier(2)
    results = []

    def reserve(key):
        store = SqliteStore(app.store.path)
        barrier.wait()
        results.append(
            store.reserve_action(key, to_iso(app.service.audit_clock.now()), 1)
        )

    threads = [threading.Thread(target=reserve, args=(key,)) for key in ("one", "two")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == [False, True]


def test_edited_action_uses_one_quota_slot_and_expired_reservations_are_rechecked(app):
    svc = app.service
    inc, action = approve(
        svc, create_confirmed_plan(app, replay(app, "A")["id"]), {"to_value": "21"}
    )
    execute(svc, inc, action)
    at = to_iso(svc.audit_clock.now())
    assert app.store.reserve_action("second", at, 2)
    assert not app.store.reserve_action("third", at, 2)
    past = to_iso(svc.audit_clock.now() - timedelta(hours=2))
    with app.store._conn() as conn:
        conn.execute("INSERT INTO action_reservations VALUES (?,?)", ("old", past))
    assert not app.store.reserve_action("old", at, 2)


def test_early_budget_breach_escalates_and_prior_ai_usage_is_charged(app):
    svc = app.service
    iid = replay(app, "E")["id"]
    cfg = svc.agent_cfg
    svc._agent_config = lambda: replace(cfg, max_agent_steps=2)
    app.runner.start(iid, "rules", background=False)
    inc = svc.incident(iid)
    assert inc["status"] == "ESCALATED" and "step budget" in inc["escalation"]["reason"]
    assert not inc.get("plan")


def test_initial_reasoning_tokens_persist_across_agent_runs(app):
    svc = app.service
    inc = replay(app, "E")
    for meta in inc["ai"].values():
        if meta:
            meta["tokens"] = 100
    app.store.commit(svc._strip(inc), [])
    first = AgentLoop(svc, RulesReasoning(), "one")
    first.run(inc["id"])
    expected = sum(m["tokens"] for m in inc["ai"].values() if m)
    assert first.tokens == expected
    second = AgentLoop(svc, RulesReasoning(), "two")
    second.run(inc["id"])
    assert second.tokens == expected  # neither forgotten nor double charged


def test_planning_approval_expiry_enforced_on_execution(app):
    svc = app.service
    inc = create_confirmed_plan(app, replay(app, "E")["id"])
    assert inc["status"] == "PLANNING"
    action = inc["plan"]["actions"][0]
    future = svc.audit_clock.now() + timedelta(minutes=11)
    svc.audit_clock = type("Clock", (), {"now": lambda self: future})()
    with pytest.raises(DomainError):
        execute(svc, inc, action)
    assert svc.incident(inc["id"])["status"] == "ESCALATED"
    assert not svc.remediation.effects()


def test_historical_action_replay_after_replanning_returns_original(app):
    svc = app.service
    inc, action = approve(
        svc, create_confirmed_plan(app, replay(app, "A")["id"]), {"to_value": "21"}
    )
    original = execute(svc, inc, action)
    svc.verify(inc["id"])
    resumed = svc.resume(
        inc["id"], "reviewer", "sre", "Investigate failed partial restoration"
    )
    assert resumed["plan"]["id"] != action["plan_id"]
    again = execute(svc, resumed, action)
    assert again["replayed"] and again["outcome"] == original["outcome"]
    assert again["effects_applied"] == 1


def test_replaying_same_dataset_does_not_charge_twice(app):
    svc = app.service
    inc = replay(app, "A")
    before = svc.budget_overview()
    again = svc.replay(inc["dataset_id"])
    assert again["incident_id"] == inc["id"] and again["replayed"]
    assert svc.budget_overview() == before


def test_budget_ages_by_measurement_time_and_deduplicates_reloads(app):
    svc = app.service
    old = replay(app, "A")
    replay(app, "A")
    assert len(svc.budget_overview()[0]["by_incident"]) == 1
    new = replay(app, "E")
    shifted_start = parse_ts(old["window"]["start"]) + timedelta(days=31)
    shifted_end = parse_ts(old["window"]["end"]) + timedelta(days=31)
    with app.store._conn() as conn:
        conn.execute(
            "UPDATE datasets SET window_start=?, window_end=? WHERE id=?",
            (to_iso(shifted_start), to_iso(shifted_end), new["dataset_id"]),
        )
    rows = svc._budget_rows(new["service"])
    assert [r["incident_id"] for r in rows] == [new["id"]]


def test_all_edge_slos_are_evaluated_without_borrowing_data(app):
    svc = app.service
    cfg = svc.cfg
    base = cfg.services["payments-api"]
    svc._config = lambda: replace(
        cfg,
        services=cfg.services
        | {
            "second-edge": replace(base, service="second-edge"),
            "off-path": replace(base, service="off-path", edge_path=False),
        },
    )
    ds = svc.load_fixture("A")
    result = svc.replay(ds.id)
    assert {r["service"] for r in result["services"]} == {"payments-api", "second-edge"}
    missing = next(r for r in result["services"] if r["service"] == "second-edge")
    assert (
        not missing["detected"]
        and missing["indicator"] is None
        and "unavailable" in missing["reason"]
    )
    assert len(result["incident_ids"]) == 1


def test_second_edge_with_its_own_measurements_opens_a_separate_incident(app):
    svc = app.service
    cfg = svc.cfg
    base = cfg.services["payments-api"]
    svc._config = lambda: replace(
        cfg,
        services=cfg.services | {"second-edge": replace(base, service="second-edge")},
    )
    ds = svc.load_fixture("A")
    with app.store._conn() as conn:
        conn.execute(
            "INSERT INTO metrics VALUES (?,?,?,?,?,?,?)",
            (
                ds.id,
                "edge2-total",
                "http_requests_total",
                json.dumps({"service": "second-edge", "source": base.measured_at}),
                to_iso(ds.window.start),
                to_iso(ds.window.end),
                30000,
            ),
        )
        conn.execute(
            "INSERT INTO metrics VALUES (?,?,?,?,?,?,?)",
            (
                ds.id,
                "edge2-errors",
                "http_requests_errors_total",
                json.dumps({"service": "second-edge", "source": base.measured_at}),
                to_iso(ds.window.start),
                to_iso(ds.window.end),
                300,
            ),
        )
    result = svc.replay(ds.id)
    assert len(result["incident_ids"]) == 2
    counts = {
        svc.incident(iid)["service"]: svc.incident(iid)["indicator"]["errors"]
        for iid in result["incident_ids"]
    }
    assert counts == {"payments-api": 4260, "second-edge": 300}
    second = next(
        svc.incident(iid)
        for iid in result["incident_ids"]
        if svc.incident(iid)["service"] == "second-edge"
    )
    assert (
        second["status"] == "NEEDS_REVIEW"
    )  # no trace ties its failures to the other edge's configuration


def test_verification_uses_post_window_even_when_cause_is_restored(app):
    svc = app.service
    inc, action = approve(svc, create_confirmed_plan(app, replay(app, "A")["id"]))
    execute(svc, inc, action)
    inc = svc.incident(inc["id"])
    observation = svc.remediation.observe_after(
        inc,
        svc.ports.requests.requests(inc["dataset_id"]),
        svc.ports.metrics.series(inc["dataset_id"]),
        svc.cfg,
    )
    assert observation["cause_removed"]
    for bucket in observation["buckets"]:
        bucket["row"][
            "outcome"
        ] = "error"  # subsequent measurement reports an independent failure
    with svc.remediation._conn() as conn:
        conn.execute(
            "UPDATE cluster_observations SET data_json=? WHERE id=?",
            (json.dumps(observation), observation["id"]),
        )
    result = svc.verify(inc["id"])
    assert result["status"] == "ESCALATED"
    assert result["verifications"][-1]["cause_removed"]
    assert not result["verifications"][-1]["symptom_resolved"]


def test_takeover_requires_valid_role_and_real_rationale(app, client):
    iid = replay(app, "E")["id"]
    url = f"/incidents/{iid}/agent/takeover"
    assert (
        client.post(
            url, json={"actor": "human", "role": "sre", "rationale": "   "}
        ).status_code
        == 422
    )
    assert (
        client.post(
            url, json={"actor": "human", "role": "invented", "rationale": "Review"}
        ).status_code
        == 422
    )
    assert (
        client.post(
            url,
            json={
                "actor": "human",
                "role": "sre",
                "rationale": "Investigating pod health",
            },
        ).status_code
        == 200
    )
    assert any(
        "Investigating pod health" in event["note"] for event in app.store.history(iid)
    )
