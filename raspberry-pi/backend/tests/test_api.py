import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import main


@pytest.fixture()
def client(monkeypatch):
    sent = []
    monkeypatch.setattr(main.publish, "single", lambda topic, payload, **kw: sent.append((topic, json.loads(payload))))
    with TestClient(main.app) as c:
        c.sent = sent
        yield c


def message(data):
    return SimpleNamespace(payload=json.dumps(data).encode())


def test_health(client):
    assert client.get("/health").json()["status"] == "ok"


def test_telemetry_from_the_agv_is_saved_and_served(client):
    main.on_mqtt_message(None, None, message({"agv_id": "AGV_ESP32", "timestamp": 1234, "x": 1.5, "y": 2.0, "theta": 90, "speed": 0.4, "left_rpm": 30, "right_rpm": 32, "battery": 11.8, "obstacle": True}))
    latest = client.get("/telemetry/latest").json()
    assert latest["agv_id"] == "AGV_ESP32"
    assert latest["battery"] == 11.8
    assert latest["obstacle"] is True
    # The edge's clock is used, not the ESP32's milliseconds since boot.
    assert latest["timestamp"] > 1_000_000_000


def test_history_is_oldest_first(client):
    for x in (1.0, 2.0, 3.0):
        main.on_mqtt_message(None, None, message({"x": x}))
    xs = [r["x"] for r in client.get("/telemetry/history?limit=3").json()]
    assert xs == [1.0, 2.0, 3.0]


def test_bad_telemetry_is_ignored(client):
    main.on_mqtt_message(None, None, SimpleNamespace(payload=b"not json"))
    main.on_mqtt_message(None, None, SimpleNamespace(payload=b"[1, 2]"))


def test_a_drive_command_reaches_the_agv_topic(client):
    res = client.post("/command", json={"command": "FORWARD", "linear_velocity": 0.5})
    assert res.status_code == 200
    assert client.sent == [("agv/commands", {"command": "FORWARD", "linear_velocity": 0.5, "angular_velocity": 0.0})]


def test_stop_always_sends_zero_speed(client):
    client.post("/command", json={"command": "ESTOP", "linear_velocity": 0.9, "angular_velocity": 2})
    assert client.sent[-1][1] == {"command": "ESTOP", "linear_velocity": 0.0, "angular_velocity": 0.0}


@pytest.mark.parametrize("body", [
    {"command": "SELF_DESTRUCT"},
    {"command": "FORWARD", "linear_velocity": 25},
    {"command": "LEFT", "angular_velocity": -40},
])
def test_unknown_commands_and_unsafe_speeds_are_refused(client, body):
    assert client.post("/command", json=body).status_code == 422
    assert client.sent == []


def test_token_is_required_when_set(client, monkeypatch):
    monkeypatch.setattr(main, "API_TOKEN", "s3cret-token")
    assert client.post("/command", json={"command": "STOP"}).status_code == 401
    assert client.post("/command", json={"command": "STOP"}, headers={"X-API-Token": "wrong"}).status_code == 401
    assert client.post("/command", json={"command": "STOP"}, headers={"X-API-Token": "s3cret-token"}).status_code == 200


def test_other_websites_cannot_send_commands(client):
    pre = client.options("/command", headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type"})
    assert "access-control-allow-origin" not in {k.lower() for k in pre.headers}


def test_broker_down_is_reported(client, monkeypatch):
    def down(*a, **k):
        raise OSError("connection refused")
    monkeypatch.setattr(main.publish, "single", down)
    res = client.post("/command", json={"command": "STOP"})
    assert res.status_code == 503
