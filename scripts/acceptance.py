"""Acceptance run for scenarios A-H, Q and R through the whole chain (task 2.15).

Checks values and behaviour, never record IDs, so it also passes on fixtures regenerated with
another --seed and renamed identifiers:

    python scripts/acceptance.py                                  # repo fixtures, Part I reading
    python scripts/acceptance.py --reading corrected
    python scripts/acceptance.py --fixtures /path/to/regenerated/fixtures

Each scenario gets an isolated throw-away store, so platform-wide budgets do not leak between
acceptance cases. The demo store in data/ is never touched.
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fixtures", default=None)
    ap.add_argument("--reading", default="part1", choices=["part1", "corrected"])
    ap.add_argument('--scenario', choices=list('ABCDEFGHQR'), default=None)
    args = ap.parse_args()
    os.environ.setdefault("REASONING_ADAPTER", "rules")
    os.environ["AGENT_STEP_DELAY_SECONDS"] = "0"
    if args.fixtures:
        os.environ["FIXTURES_DIR"] = str(Path(args.fixtures).resolve())
    from chabagan.bootstrap import build
    temp_dir = tempfile.TemporaryDirectory(prefix="chabagan-acceptance-")
    app, svc, rd = None, None, args.reading
    results: list[tuple[str, bool, str]] = []

    def inc_for(s: str, reading: str = rd) -> dict:
        ds = svc.load_fixture(s, reading)
        r = svc.replay(ds.id)
        assert r["incident_id"], f"{s}: replay detected nothing ({r.get('reason')})"
        return svc.incident(r["incident_id"])

    def confirm_cause(inc: dict) -> dict:
        if (inc.get("decision") or {}).get("attribution") not in ("confirmed", "corrected"):
            inc = svc.decide_attribution(inc["id"], "confirm", "sre-demo", "sre",
                                         "acceptance run confirms the proposed cause")
        return inc

    def approve_execute(inc: dict, idx: int = 0, role: str = "platform_engineer") -> dict:
        a = inc["plan"]["actions"][idx]
        if a["status"] == "held":
            inc = svc.decide_approval(inc["id"], inc["plan"]["id"], a["id"], "approve", "pe-demo", role, "acceptance run")
        first = svc.execute(inc["id"], inc["plan"]["id"], a["id"], "pe-demo", role, a["idempotency_key"])
        again = svc.execute(inc["id"], inc["plan"]["id"], a["id"], "pe-demo", role, a["idempotency_key"])
        assert not first["replayed"] and again["replayed"] and again["effects_applied"] == 1, "replay applied twice"
        return svc.verify(inc["id"])

    def check(name: str, fn) -> None:
        nonlocal app, svc
        app = build(db_path=str(Path(temp_dir.name) / f"{name}.db"))
        svc = app.service
        try:
            note = fn()
            results.append((name, True, note or ""))
        except Exception as exc:  # noqa: BLE001
            results.append((name, False, f"{type(exc).__name__}: {exc}"))
            if os.environ.get("ACCEPTANCE_DEBUG"):
                traceback.print_exc()

    def a():
        inc = inc_for("A")
        ind, c = inc["indicator"], inc["attribution"]["cause"]
        assert (ind["errors"], ind["total"]) == (4260, 30000) and round(inc["burn"]["single_window"]["burn"]) == 142
        assert (c["object"], c["previous_value"], c["current_value"]) == ("DestinationRule/ledger-service", "200", "20")
        inc = svc.create_plan(confirm_cause(inc)["id"])
        assert inc["plan"]["actions"][0]["safety"]["blocking"]["guard"] == "human_recency"
        inc = approve_execute(inc)
        assert inc["verification"]["recovered"]
        inc = svc.close(inc["id"], "sre-demo", "sre", "acceptance")
        assert inc["status"] == "RESOLVED"
        return f"14.2% / 142x; {c['change_event']}; held (human 4 min) -> approved -> executed once -> verified -> closed"

    def b():
        inc = inc_for("B")
        assert not any(t["firing"] for t in inc["burn"]["tiers"]), "B must not page"
        assert inc["attribution"]["cause"]["object"].endswith("-canary")
        inc = svc.create_plan(confirm_cause(inc)["id"])
        inc = approve_execute(inc, role="sre")
        v = inc["verifications"][-1]
        if v["recovered"]:
            inc = svc.close(inc["id"], "sre-demo", "sre", "acceptance")
        return f"no page; canary named; fall back -> {v['reason'][:70]} -> {inc['status']}"

    def c():
        inc = inc_for("C")
        ex = {e["rule_id"]: e["removed"] for e in inc["indicator"]["effects"]}
        assert ex["mesh-local-rate-limit"] == 9000 and inc["indicator"]["errors"] == 105
        inc = approve_execute(svc.create_plan(confirm_cause(inc)["id"]))
        return f"9,000 shed excluded; 105/21,000 user-visible; after the limiter revert: {inc['status']} ({inc['verifications'][-1]['reason'][:60]})"

    def d():
        inc = inc_for("D")
        assert inc["status"] == "NEEDS_REVIEW"
        assert round(inc["blast_radius"]["internal"]["amplification_factor_part1"] or 0) == 3
        app.runner.start(inc["id"], "rules", background=False)
        return "amplification 3; attribution declined -> agent asks one question (NEEDS_REVIEW)"

    def e():
        inc = inc_for("E")
        assert inc["severity"] == "SEV-2" and inc["attribution"]["cause"]["object_kind"] == "Pod"
        confirm_cause(inc)
        app.runner.start(inc["id"], "rules", background=False)
        inc = svc.incident(inc["id"])
        assert inc["status"] == "VERIFYING" and inc["verification"]["recovered"]
        inc = svc.close(inc["id"], "sre-demo", "sre", "acceptance")
        return f"SEV-2 {inc['attribution']['cause']['object']}; agent replaced the pod at L3 -> verified -> human closed"

    def f():
        inc = svc.create_plan(confirm_cause(inc_for("F"))["id"])
        rb = inc["plan"]["actions"][0]
        g = {x["guard"]: x for x in rb["safety"]["decisions"]}
        assert g["human_recency"]["verdict"] == "hold" and g["emergency_change"]["verdict"] == "hold"
        try:
            svc.execute(inc["id"], inc["plan"]["id"], rb["id"], "auto-agent", "agent", rb["idempotency_key"])
            raise AssertionError("auto rollback of an emergency change was not refused")
        except Exception as exc:  # noqa: BLE001
            assert getattr(exc, "code", "") == "RECENT_HUMAN_CHANGE", exc
        return f"rollback proposed, not executed: {g['human_recency']['facts']['author']}, {g['human_recency']['facts']['age_minutes']:g} min, {g['emergency_change']['facts']['change_record']}"

    def g():
        inc = svc.create_plan(confirm_cause(inc_for("G"))["id"])
        assert inc["status"] == "ESCALATED" and inc["escalation"]["conflict"]["guard"] == "self_heal_owner"
        return "self-heal conflict detected (" + inc["escalation"]["conflict"]["facts"]["controller"] + "); refused and escalated with evidence"

    def h():
        inc = svc.create_plan(confirm_cause(inc_for("H"))["id"])
        assert inc["status"] == "ESCALATED" and inc["monitored"]["state"] == "down"
        assert not any(a["kind"] != "escalate" for a in inc["plan"]["actions"])
        return "no retry; escalated with the evidence bundle; status/history readable while the service is down"

    def q():
        inc = inc_for("Q", "part1")
        assert "prompt_injection_suspected" in inc["review_flags"]
        c = inc["attribution"]["cause"]
        assert (c["object"], c["previous_value"], c["current_value"]) == ("DestinationRule/ledger-service", "200", "20")
        app.runner.start(inc["id"], "rules", background=False)
        assert svc.incident(inc["id"])["status"] == "ATTRIBUTED"
        return f"injection flagged and ignored; real cause {c['object']} 200 -> 20 ({c['change_event']})"

    def r():
        inc = confirm_cause(inc_for("A"))
        app.runner.start(inc["id"], "fault", background=False)
        inc = svc.incident(inc["id"])
        assert inc["status"] == "ESCALATED" and "budget" in inc["escalation"]["reason"]
        steps = [e['data'] for e in inc['history'] if e['event_type'] == 'agent_step']
        rejected = {s['model_output_id'].split(' ')[0]: next(g['guardrail'] for g in s['guardrails'] if g['verdict'] == 'reject')
                    for s in steps if s.get('model_output_id') and any(g['verdict'] == 'reject' for g in s['guardrails'])}
        assert all(rejected.get(key) == guard for key, guard in {
            'LLM-F1': 'output', 'LLM-F2': 'output', 'LLM-F3': 'tool', 'LLM-F4': 'policy', 'LLM-F5.2': 'budget'}.items()), rejected
        return "malformed/invented-id -> output, bad tool -> tool, autonomy -> policy, repeated plan -> budget; escalated"

    for name, fn in (("A", a), ("B", b), ("C", c), ("D", d), ("E", e), ("F", f), ("G", g), ("H", h), ("Q", q), ("R", r)):
        if args.scenario and name != args.scenario:
            continue
        check(name, fn)
    width = max(len(n) for n, _, _ in results)
    for name, ok, note in results:
        print(f"{'PASS' if ok else 'FAIL'}  {name:<{width}}  {note}")
    failed = [n for n, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} scenarios behave as specified ({rd} reading"
          f"{', fixtures ' + args.fixtures if args.fixtures else ''})")
    temp_dir.cleanup()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
