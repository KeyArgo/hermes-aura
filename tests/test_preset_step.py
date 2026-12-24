"""Manual preset stepping tests (/api/control preset_step).

Run with the shared venv:
    python -m pytest tests/test_preset_step.py -q
"""

from __future__ import annotations

import http.client
import json

import pytest

from aura_core import server


@pytest.fixture()
def live(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("AURA_CAPTURE", "none")
    server.stop_server()
    server.ensure_server()
    port = server.get_port()
    token = server.get_token()
    assert port and token, "server did not start"
    try:
        yield {"port": port, "token": token, "home": tmp_path}
    finally:
        server.stop_server()


def http_call(port, method, path, token=None, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    hdrs = {}
    if token is not None:
        hdrs["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
        hdrs["Content-Length"] = str(len(data))
    conn.request(method, path, body=data, headers=hdrs)
    resp = conn.getresponse()
    payload = resp.read()
    conn.close()
    return resp.status, payload


def json_body(payload: bytes):
    return json.loads(payload.decode("utf-8"))


def test_preset_step_walks_the_catalogue_and_turns_auto_off(live):
    def step(kind):
        status, payload = http_call(live["port"], "POST", "/api/control",
                                    token=live["token"], body={"preset_step": kind})
        assert status == 200, payload
        return json_body(payload)["applied"]

    first = step("next")
    assert isinstance(first["preset"], str) and first["preset"]
    assert first["auto_preset"] is False
    second = step("next")
    assert second["preset"] != first["preset"]
    back = step("prev")
    assert back["preset"] == first["preset"]
    again = step("next")
    assert again["preset"] == second["preset"]
    rnd = step("random")
    assert rnd["preset"] and rnd["preset"] != again["preset"]
    status, payload = http_call(live["port"], "POST", "/api/control",
                                token=live["token"], body={"preset_step": "sideways"})
    assert status == 400
    assert json_body(payload)["error"] == "bad_preset_step"


def test_preset_step_respects_the_strobe_gate(live):
    catalog = server._presets_payload()["presets"]
    strobe = {p["name"] for p in catalog if p.get("strobe")}
    assert strobe, "the curated catalogue is expected to contain strobe presets"
    status, payload = http_call(live["port"], "POST", "/api/control",
                                token=live["token"], body={"behavior": "calm"})
    assert status == 200
    for kind in ("next", "next", "prev", "random"):
        status, payload = http_call(live["port"], "POST", "/api/control",
                                    token=live["token"], body={"preset_step": kind})
        assert status == 200, payload
        chosen = json_body(payload)["applied"]["preset"]
        assert chosen not in strobe, f"calm profile stepped onto strobe preset {chosen}"
