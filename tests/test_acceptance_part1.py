"""Scenarios A-E against tests/acceptance/cases-part1.json (values and behaviour, never record IDs)."""
import pytest

from conftest import replay


def effects(inc, path="indicator"):
    return {e["rule_id"]: e["removed"] for e in inc[path]["effects"]}


@pytest.mark.parametrize("sid", ["A", "B", "C", "D", "E"])
def test_numbers_match_acceptance_on_both_paths(app, cases, sid):
    c = cases[sid]
    inc = replay(app, sid)
    ind = inc["indicator"]
    assert ind["raw_total"] == c["requests"] and ind["raw_errors"] == c["raw_errors"]
    for rule, removed in c.get("excluded", {}).items():
        assert effects(inc)[rule] == removed, rule
    uv = c["user_visible"]
    assert (ind["errors"], ind["total"]) == (uv["errors"], uv["total"])
    burn = inc["burn"]["single_window"]["burn"]
    assert burn == pytest.approx(uv["burn_rate"], rel=0.05)
    m = inc["indicator_metrics"]
    assert m and (m["errors"], m["total"]) == (uv["errors"], uv["total"]), "metric path must agree with rows"
    assert inc["paths_agree"] is True


def test_A_attribution_names_object_field_values_commit(app, cases):
    inc = replay(app, "A")
    exp = cases["A"]["attribution"]
    a = inc["attribution"]
    c = a["cause"]
    assert inc["status"] == "ATTRIBUTED" and a["status"] == "attributed"
    assert c["object"] == exp["object"] and c["field"] == exp["field"]
    assert (c["previous_value"], c["current_value"], c["change_event"]) == (exp["previous_value"], exp["current_value"], exp["change_event"])
    kinds = {e["kind"] for e in a["evidence"]}
    assert {"metric", "log", "span"} <= kinds
    assert a["failure_mode"] == "pool_overflow" and a["upstream_health"]["verdict"] == "healthy"
    assert a["distinguishing_metric"]["name"] == "envoy_cluster_upstream_cx_overflow"
    assert a["leading_indicator"]["name"] == "envoy_cluster_upstream_rq_pending_overflow"
    assert any("Part I reading selected" in note for note in a["notes"])
    assert any("older revision" in r["reason"] for r in a["ruled_out"]), "older revision on the same object is ruled out"
    assert any("payments-api is broken" in r["alternative"] for r in a["ruled_out"]), "never names the caller's service"
    assert inc["severity"] == "SEV-1" and inc["page_threshold"]["factor"] == 14.4
    tier1 = inc["burn"]["tiers"][0]
    assert inc["burn"]["long_window_fill"] == "extrapolate"
    assert tier1["firing"]
    assert tier1["long_burn"] == pytest.approx(142.0, rel=0.01)
    assert tier1["long_burn_clean_prefill"] == pytest.approx(11.83, abs=0.01)


def test_A_corrected_names_pending_requests_as_related(app):
    inc = replay(app, "A", "corrected")
    a = inc["attribution"]
    c = inc["attribution"]["cause"]
    assert c["field"].endswith("maxConnections")
    assert any("http1MaxPendingRequests" in r["field"] for r in c["related_changes"])
    assert a["distinguishing_metric"]["name"] == "envoy_cluster_upstream_rq_pending_overflow"
    assert a["leading_indicator"]["name"] == "envoy_cluster_upstream_cx_overflow"
    assert any("Corrected reading selected" in note for note in a["notes"])


def test_B_canary_does_not_page_and_is_named(app):
    inc = replay(app, "B")
    assert inc["severity"] == "SEV-2" and not any(t["firing"] and t["action"] == "page" for t in inc["burn"]["tiers"])
    assert inc["attribution"]["failure_mode"] == "canary_failure"
    assert inc["attribution"]["cause"]["object"] == "DestinationRule/ledger-service-canary"
    corr = replay(app, "B", "corrected")
    assert effects(corr)["canary-route"] == 4242
    assert (corr["indicator"]["errors"], corr["indicator"]["total"]) == (18, 25758)
    assert corr["burn"]["single_window"]["burn"] == pytest.approx(0.7, rel=0.01)


def test_C_shed_counted_per_rule_and_shown(app):
    inc = replay(app, "C")
    assert effects(inc)["mesh-local-rate-limit"] == 9000
    assert inc["attribution"]["failure_mode"] == "rate_limited"
    assert any("shed rate 30.0%" in n for n in inc["blast_radius"]["notes"])


def test_D_amplification_from_counters_and_budget_on_user_visible(app):
    inc = replay(app, "D")
    it = inc["blast_radius"]["internal"]
    assert it["amplification_factor_part1"] == pytest.approx(3.0)
    assert it["internal_error_rate_part1"] == pytest.approx(0.12)
    assert it["failed_attempt_rate"] == pytest.approx(0.111, abs=0.001)
    assert it["attempts_per_failed_request"] == pytest.approx(3.0)
    assert it["load_amplification"] == pytest.approx(1.08)
    assert it["counters"]["envoy_cluster_upstream_rq_total"]["value"] == 32400
    assert it["counters"]["envoy_cluster_upstream_rq_retry"]["value"] == 2400
    assert inc["budget"]["consumed_errors"] == 1200


def test_E_one_pod_is_sev2_with_pod_named_not_the_service(app):
    inc = replay(app, "E")
    assert inc["severity"] == "SEV-2"
    pod = "payments-api-7d9f8c6b5-x4k2p"
    assert pod in inc["severity_reason"] and inc["blast_radius"]["scope"] == f"replica:{pod}"
    assert inc["attribution"]["cause"]["object"] == f"Pod/{pod}"
    assert inc["burn"]["single_window"]["burn"] < 1


def test_F_emergency_commit_read_as_deliberate(app):
    inc = replay(app, "F")
    assert inc["attribution"]["cause"]["change_event"] == "f3e8d21"
    assert inc["intent"]["reading"] == "deliberate_mitigation"


def test_off_path_services_never_in_blast_radius(app):
    inc = replay(app, "A")
    names = {s["service"] for s in inc["blast_radius"]["services"]}
    assert not names & {"fx-rates-cache", "settlement-service", "notification-service"}
