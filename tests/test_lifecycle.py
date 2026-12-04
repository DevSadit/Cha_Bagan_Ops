import pytest

from chabagan.core.lifecycle import IncidentState, InvalidTransition, Status
from conftest import replay


def test_invalid_transitions_are_impossible():
    s = IncidentState(Status.DETECTED)
    with pytest.raises(InvalidTransition):
        s.transition(Status.RESOLVED)
    s = IncidentState(Status.VERIFYING)
    with pytest.raises(InvalidTransition):
        s.transition(Status.RESOLVED)                         # no verification / closure recorded
    assert s.transition(Status.RESOLVED, verification_recorded=True, closure_recorded=True) == Status.RESOLVED


def test_replay_writes_transition_history_in_order(app):
    inc = replay(app, "A")
    types = [h["event_type"] for h in inc["history"]]
    assert types[:2] == ["incident_detected", "indicator_computed"]
    moves = [(h["before"], h["after"]) for h in inc["history"] if h["event_type"] == "status_changed"]
    assert moves == [("DETECTED", "ATTRIBUTING"), ("ATTRIBUTING", "ATTRIBUTED")]
    assert "cause_attributed" in types and "severity_changed" in types


def test_loading_alone_creates_nothing(app):
    ds = app.service.load_fixture("A")
    assert app.service.incidents() == []
    app.service.replay(ds.id)
    assert len(app.service.incidents()) == 1


def test_human_decline_moves_to_review_and_is_recorded(app):
    inc = replay(app, "A")
    out = app.service.decide_attribution(inc["id"], "decline", "dana", "service_owner", "want ledger DB evidence first")
    assert out["status"] == "NEEDS_REVIEW"
    last = [h for h in out["history"] if h["event_type"] == "cause_declined"][-1]
    assert last["actor"] == "dana" and last["role"] == "service_owner"


def test_correction_rejects_unknown_change_ids(app):
    from chabagan.core.commands import Invalid, NotFound
    inc = replay(app, "D")      # D declines (genuine upstream error) -> NEEDS_REVIEW
    assert inc["status"] == "NEEDS_REVIEW"
    with pytest.raises(NotFound):
        app.service.decide_attribution(inc["id"], "correct", "sam", "platform_engineer", "x", {
            "object_kind": "VirtualService", "object_name": "payments-to-ledger", "field": "http[0].retries.attempts",
            "previous_value": "0", "current_value": "2", "change_event": "deadbeef"})
    with pytest.raises(Invalid):
        app.service.decide_attribution(inc["id"], "correct", "sam", "platform_engineer", "wrong field", {
            "object_kind": "VirtualService", "object_name": "payments-to-ledger", "field": "http[0].retries.timeout",
            "previous_value": "0", "current_value": "2", "change_event": "5d8e1aa"})
    assert app.service.incident(inc["id"])["status"] == "NEEDS_REVIEW"
    out = app.service.decide_attribution(inc["id"], "correct", "sam", "platform_engineer", "retries amplify the ledger errors", {
        "object_kind": "VirtualService", "object_name": "payments-to-ledger", "field": "http[0].retries.attempts",
        "previous_value": "0", "current_value": "2", "change_event": "5d8e1aa"})
    assert out["status"] == "ATTRIBUTED" and out["decision"]["attribution"] == "corrected"
    assert [h for h in out["history"] if h["event_type"] == "attribution_corrected"]


def test_objective_change_recomputes_from_stored_data(app, tmp_path):
    inc = replay(app, "B")
    assert inc["burn"]["single_window"]["burn"] == pytest.approx(7.0, rel=0.01)
    import shutil
    cfg = tmp_path / "slo.yaml"
    shutil.copy(app.config.slo_path, cfg)
    app.config.slo_path = cfg
    app.config.set_objective("payments-api", 0.99)
    out = app.service.recompute(inc["id"])
    assert out["objective"] == 0.99
    assert out["burn"]["single_window"]["burn"] == pytest.approx(0.7, rel=0.01)
    assert out["indicator"]["errors"] == inc["indicator"]["errors"]      # same stored data, no re-ingest
    assert [h for h in out["history"] if h["event_type"] == "indicator_computed"][-1]["before"]["objective"] == 0.999


def test_clean_prefill_recomputes_the_long_window_page_decision(app, tmp_path):
    import shutil

    inc = replay(app, "A")
    cfg = tmp_path / "slo.yaml"
    shutil.copy(app.config.slo_path, cfg)
    cfg.write_text(cfg.read_text(encoding="utf-8").replace(
        "long_window_fill: extrapolate", "long_window_fill: clean_prefill"
    ), encoding="utf-8")
    app.config.slo_path = cfg
    app.config.reload()

    out = app.service.recompute(inc["id"])
    tier1 = out["burn"]["tiers"][0]
    assert out["burn"]["long_window_fill"] == "clean_prefill"
    assert tier1["long_burn"] == pytest.approx(11.83, abs=0.01)
    assert tier1["short_burn"] == pytest.approx(142.0, rel=0.01)
    assert not tier1["firing"]
    assert out["severity"] == "SEV-2"


def test_budget_persists_across_restart(tmp_path):
    from chabagan.bootstrap import build
    db = str(tmp_path / "p.db")
    a1 = build(db_path=db)
    inc = replay(a1, "A")
    a2 = build(db_path=db)                                                # "restart"
    again = a2.service.incident(inc["id"])
    assert again["error_budget_consumed"] == pytest.approx(4260 / 259200, rel=1e-3)
    assert a2.service.budget_overview()[0]["by_incident"][0]["errors"] == 4260
