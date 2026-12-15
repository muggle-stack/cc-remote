"""Persist only the exact ignored Codex question for its authenticated owner."""
from __future__ import annotations

import json
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from cc_remote.config import RelayConfig
from cc_remote.relay import server

ORIGIN = "https://questions.example"
ENDPOINT = "/api/async-question-dismissals"
ACCOUNT = "X-CC-Remote-Question-Account"
PASSWORD = "long password for asynchronous question tests"
SCOPE = {"machine_id": "desktop", "session_id": "session-a", "space": "code"}
QUESTION = {"message_id": "native-question-item", "index": 1}


@pytest.fixture
def config(tmp_path):
    server._login_limiter.reset()
    yield RelayConfig(
        public_origin=ORIGIN,
        login_users_json=json.dumps({
            name: {"password": PASSWORD, "machines": ["desktop", "laptop"]}
            for name in ("alice", "bob")
        }),
        session_secret="s" * 48, wrapper_token="w" * 48,
        device_db_path=str(tmp_path / "devices.sqlite3"),
    )
    server._login_limiter.reset()


def _login(browser: TestClient, username: str) -> dict[str, str]:
    response = browser.post("/api/login", headers={"Origin": ORIGIN},
                            json={"username": username, "password": PASSWORD})
    assert response.status_code == 200
    return {"Origin": ORIGIN, ACCOUNT: quote(json.dumps(username), safe="")}


def test_dismissal_survives_new_browser_and_relay_restart(config):
    with TestClient(server.create_app(config), base_url=ORIGIN) as mac:
        headers = _login(mac, "alice")
        for _ in range(2):
            assert mac.put(ENDPOINT, headers=headers, params=SCOPE, json=QUESTION).status_code == 204
        assert mac.post("/api/logout", headers=headers).status_code == 200
        assert mac.get(ENDPOINT, headers=headers, params=SCOPE).status_code == 401

    with TestClient(server.create_app(config), base_url=ORIGIN) as phone:
        headers = _login(phone, "alice")
        response = phone.get(ENDPOINT, headers=headers, params=SCOPE)
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert response.json() == {"dismissed": [["native-question-item", 1]]}
        for field, value in {"machine_id": "laptop", "session_id": "other", "space": "work"}.items():
            assert phone.get(ENDPOINT, headers=headers, params={
                **SCOPE, field: value,
            }).json() == {"dismissed": []}
        headers = _login(phone, "bob")
        assert phone.get(ENDPOINT, headers=headers, params=SCOPE).json() == {"dismissed": []}


def test_dismissals_reject_stale_account_cross_origin_and_other_devices(config):
    with TestClient(server.create_app(config), base_url=ORIGIN) as browser:
        assert browser.get(ENDPOINT, params=SCOPE).status_code == 401
        alice = _login(browser, "alice")
        bob = _login(browser, "bob")
        assert browser.get(ENDPOINT, params=SCOPE, headers=alice).status_code == 409
        assert browser.put(ENDPOINT, params=SCOPE, headers=alice, json=QUESTION).status_code == 409
        assert browser.put(ENDPOINT, params=SCOPE, headers={
            **bob, "Origin": "https://wrong.example",
        }, json=QUESTION).status_code == 403
        unavailable = {**SCOPE, "machine_id": "someone-elses-device"}
        assert browser.get(ENDPOINT, params=unavailable, headers=bob).status_code == 403
        assert browser.put(ENDPOINT, params=unavailable, headers=bob, json=QUESTION).status_code == 403
        for index in (True, -1, 16):
            assert browser.put(ENDPOINT, params=SCOPE, headers=bob,
                               json={**QUESTION, "index": index}).status_code == 400
        assert browser.get(ENDPOINT, params=SCOPE, headers=bob).json() == {"dismissed": []}
