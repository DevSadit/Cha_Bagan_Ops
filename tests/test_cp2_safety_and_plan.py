"""R4: recovery-ladder plan and the safety chain - one unit test per guard."""
from datetime import datetime, timedelta, timezone

import pytest

from chabagan.core.config import AgentConfig, SloConfig
from chabagan.core.commands import DomainError
from chabagan.core.remediation import LADDER, victim_restart
from chabagan.core.safety import GUARD_ORDER, SafetyContext, evaluate
from tests.conftest import confirm_attribution, create_confirmed_plan, replay

NOW = datetime(2026, 12, 2, 20, 5, tzinfo=timezone.utc)


def _slo(**safety) -> SloConfig:
    return SloConfig.from_dict({"services": {"payments-api": {"objective": 0.999}},
                                "safety": {"human_change_hold_minutes": 30, "emergency_pattern": "^EMERGENCY-",
                                           "automation_principals": ["(^|[^a-z])(bot|ci)([^a-z]|$)"], **safety}})


AGENT = AgentConfig.from_dict({"autonomy": {"default": "L1", "per_action": {"roll_back": "L2", "refresh": "L3"}},
                               "approvals": {"roles": {"default": ["sre"]}}})


def _ctx(level="L3", approval=None, controllers=(), slo=None) -> SafetyContext:
    return SafetyContext(NOW, slo or _slo(), AGENT, list(controllers), [], level, "test", approval)


def _action(kind="roll_back", minutes_ago=60, author="farhana.akter@kolapata.example", message="tune pool",
            idem="idempotent", reversible=True, scope="route", tool="apply_simulated_action", repo="infra/mesh"):
    return {"id": "P-A1", "kind": kind, "tool": tool, "target": "DestinationRule/ledger-service", "repository": repo,
            "idempotency_class": idem, "reversibility": {"reversible": reversible, "how": "re-apply"},
            "blast_radius": {"scope": scope, "detail": "x"},
            "change_ref": {"author": author, "committed_at": (NOW - timedelta(minutes=minutes_ago)).isoformat(),
                           "message": message, "change_event": "abc123", "object": "DestinationRule/ledger-service",
                           "repository": repo, "is_emergency": False}}


def _verdict(dec, guard):
    return next(d for d in dec.decisions if d.guard == guard)


def test_chain_order_is_the_statement_order():
    assert GUARD_ORDER == ["human_recency", "emergency_change", "self_heal_owner", "sync_window", "idempotency",
                           "blast_radius", "autonomy", "approval"]


def test_guard_human_recency_names_author_and_age():
    dec = evaluate(_action(minutes_ago=4), _ctx())
    g = _verdict(dec, "human_recency")
    assert g.verdict == "hold" and g.facts["author"] == "farhana.akter@kolapata.example" and g.facts["age_minutes"] == 4.0
    assert dec.code == "RECENT_HUMAN_CHANGE" and dec.verdict == "needs_approval"
    assert _verdict(evaluate(_action(minutes_ago=4, author="ci-bot@kolapata.example"), _ctx()), "human_recency").verdict == "pass"
    assert _verdict(evaluate(_action(minutes_ago=45), _ctx()), "human_recency").verdict == "pass"


def test_guard_holds_when_change_time_or_author_is_uncertain():
    missing_time = _action()
    missing_time["change_ref"]["committed_at"] = None
    assert _verdict(evaluate(missing_time, _ctx()), "human_recency").verdict == "hold"

    invalid_time = _action()
    invalid_time["change_ref"]["committed_at"] = "not-a-timestamp"
    assert _verdict(evaluate(invalid_time, _ctx()), "human_recency").verdict == "hold"

    future_time = _action()
    future_time["change_ref"]["committed_at"] = (NOW + timedelta(minutes=5)).isoformat()
    assert _verdict(evaluate(future_time, _ctx()), "human_recency").verdict == "hold"

    unknown_author = _action(minutes_ago=60, author=None)
    assert _verdict(evaluate(unknown_author, _ctx()), "human_recency").verdict == "hold"


def test_guard_emergency_pattern():
    g = _verdict(evaluate(_action(message="EMERGENCY-1142: cap ledger"), _ctx()), "emergency_change")
    assert g.verdict == "hold" and g.facts["change_record"] == "EMERGENCY-1142"


def test_guard_self_heal_refuses_live_change_but_not_git_route():
    ctrl = [{"name": "argocd", "app": "infra-mesh", "path": "infra/mesh", "self_heal": True, "revert_within_seconds": 30}]
    dec = evaluate(_action(), _ctx(controllers=ctrl, approval={"actor": "x", "role": "sre", "at": "t"}))
    assert dec.verdict == "refused" and dec.code == "SELF_HEAL_CONFLICT"
    assert "argocd" in dec.blocking.reason and _verdict(dec, "approval").verdict == "n/a"   # approval cannot override
    pr = evaluate(_action(kind="open_revert_pr", tool="open_revert_pr"), _ctx(controllers=ctrl))
    assert _verdict(pr, "self_heal_owner").verdict == "pass"


def test_guard_sync_window():
    slo = _slo(sync_windows=[{"kind": "deny", "start": "19:00", "end": "21:00", "repositories": ["infra/mesh"]}])
    assert _verdict(evaluate(_action(), _ctx(slo=slo)), "sync_window").verdict == "hold"
    assert _verdict(evaluate(_action(), _ctx()), "sync_window").verdict == "pass"


def test_guard_idempotency_and_reversibility():
    assert _verdict(evaluate(_action(idem="non-idempotent"), _ctx()), "idempotency").verdict == "hold"
    assert _verdict(evaluate(_action(reversible=False), _ctx()), "idempotency").verdict == "hold"
    no_rev = _action()
    no_rev["reversibility"] = {}
    assert evaluate(no_rev, _ctx()).verdict == "refused"          # no reversibility assessment -> never runs


def test_guard_blast_radius():
    assert _verdict(evaluate(_action(scope="service"), _ctx()), "blast_radius").verdict == "hold"
    assert _verdict(evaluate(_action(scope="replica"), _ctx()), "blast_radius").verdict == "pass"


def test_guard_autonomy_and_approval():
    held = evaluate(_action(), _ctx(level="L2"))
    assert held.verdict == "needs_approval" and _verdict(held, "autonomy").verdict == "hold"
    assert evaluate(_action(), _ctx(level="L3")).verdict == "auto"
    action = _action()
    approval = {'actor': 'pe', 'role': 'sre', 'at': 't', 'decision': 'approve',
                'args': {k: action.get(k) for k in ('kind', 'target', 'field', 'from_value', 'to_value', 'related_changes')}}
    ok = evaluate(action, _ctx(level='L2', approval=approval))
    assert ok.verdict == "approved" and _verdict(ok, "approval").verdict == "pass"
    assert evaluate(action | {'to_value': 'unapproved edit'}, _ctx(level='L2', approval=approval)).verdict == 'needs_approval'


@pytest.mark.parametrize("scenario", list("ABCEFGH"))
def test_plan_is_ordered_least_invasive_first_and_fully_classified(app, scenario):
    inc = replay(app, scenario)
    inc = create_confirmed_plan(app, inc["id"])
    actions = inc["plan"]["actions"]
    ranks = [a["ladder_rank"] for a in actions]
    assert ranks == sorted(ranks) and actions[-1]["ladder_level"] == "escalate"
    for a in actions:
        assert a["ladder_level"] in LADDER and a["idempotency_class"] in ("idempotent", "non-idempotent", "irreversible")
        assert "reversible" in a["reversibility"] and a["blast_radius"]["scope"]
        assert not victim_restart(a, inc["attribution"].get("caller"))
        assert a["safety"]["decisions"] and a["safety_summary"]
    assert any(c["ladder_level"] == "refresh" for c in inc["plan"]["considered"]) or actions[0]["kind"] == "refresh"


def test_a_plan_holds_rollback_for_recent_human_change(app):
    inc = create_confirmed_plan(app, replay(app, "A")["id"])
    rb = inc["plan"]["actions"][0]
    assert rb["kind"] == "roll_back" and rb["status"] == "held"
    assert (rb["field"], rb["from_value"], rb["to_value"]) == ("trafficPolicy.connectionPool.tcp.maxConnections", "20", "200")
    assert rb["safety"]["blocking"]["guard"] == "human_recency"
    assert inc["status"] == "AWAITING_APPROVAL"
    assert any(e["event_type"] == "approval_requested" for e in inc["history"])


def test_plan_cannot_be_created_before_human_confirms_cause(app):
    inc = replay(app, "A")
    with pytest.raises(DomainError) as exc:
        app.service.create_plan(inc["id"])
    assert getattr(exc.value, "code", None) == "ATTRIBUTION_NOT_CONFIRMED"
    confirm_attribution(app, inc["id"])
    assert app.service.create_plan(inc["id"])["plan"]
