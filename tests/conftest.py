import json
import os
from pathlib import Path

import pytest

os.environ["REASONING_ADAPTER"] = "rules"      # deterministic tests; the LLM path is tested separately
os.environ["AGENT_STEP_DELAY_SECONDS"] = "0"
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def app(tmp_path):
    from chabagan.bootstrap import build
    return build(db_path=str(tmp_path / "test.db"))


@pytest.fixture()
def client(app):
    from fastapi.testclient import TestClient
    from chabagan.api.app import create_app
    return TestClient(create_app(app))


@pytest.fixture(scope="session")
def cases():
    return {c["id"]: c for c in json.loads((ROOT / "tests/acceptance/cases-part1.json").read_text(encoding="utf-8"))["cases"]}


def replay(app, scenario, reading="part1"):
    ds = app.service.load_fixture(scenario, reading)
    r = app.service.replay(ds.id)
    return app.service.incident(r["incident_id"]) if r["incident_id"] else r


def confirm_attribution(app, incident_id):
    inc = app.service.incident(incident_id)
    if (inc.get("decision") or {}).get("attribution") not in ("confirmed", "corrected"):
        inc = app.service.decide_attribution(incident_id, "confirm", "sre-demo", "sre",
                                             "confirm the proposed cause for this test")
    return inc


def create_confirmed_plan(app, incident_id):
    confirm_attribution(app, incident_id)
    return app.service.create_plan(incident_id)
