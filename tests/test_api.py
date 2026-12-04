def test_error_body_shape_and_no_substitution(client):
    r = client.get("/incidents/INC-9999")
    assert r.status_code == 404
    body = r.json()
    assert set(body) == {"error", "message", "detail"} and body["error"] == "NOT_FOUND"


def test_invalid_input_names_the_field(client):
    r = client.post("/datasets", json={"scenario": "A", "reading": "sideways"})
    assert r.status_code == 422 and "reading" in r.json()["detail"]


def test_replay_flow_and_evidence_links_resolve(client):
    r = client.post("/replays", json={"scenario": "A", "reading": "part1"}).json()
    assert r["detected"] and r["incident_id"]
    inc = client.get(f"/incidents/{r['incident_id']}").json()
    for ev in inc["attribution"]["evidence"]:
        rec = client.get(f"/observations/{inc['dataset_id']}/{ev['kind']}/{ev['id']}")
        assert rec.status_code == 200, ev
    assert client.get(f"/observations/{inc['dataset_id']}/log/LOG-ZZ9").status_code == 404


def test_confirm_on_wrong_status_is_a_named_409(client):
    r = client.post("/replays", json={"scenario": "D"}).json()          # NEEDS_REVIEW
    out = client.post(f"/incidents/{r['incident_id']}/attribution",
                      json={"decision": "confirm", "actor": "a", "role": "sre", "rationale": "ok"})
    assert out.status_code == 409 and out.json()["error"] == "INVALID_TRANSITION"
    assert "NEEDS_REVIEW" in out.json()["message"]


def test_health_and_readiness(client):
    assert client.get("/health").json()["status"] == "ok"
    rd = client.get("/ready").json()
    assert rd["dependencies"]["store"] == "up" and "reasoning" in rd["adapters"]
