"""Keep ignored questions and reviewed task outcomes private to their owner."""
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
REVIEWS = "/api/task-alert-reviews"
TASK_ACCOUNT = "X-CC-Remote-Task-Account"
WARNING = {"item_id": "async-task:build", "status": "succeeded", "started_ms": 100000, "turn_id": None}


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


def _reviews(browser, headers, *items, scope=SCOPE):
    return browser.post(REVIEWS, headers=headers, params=scope, json={"reviewed": list(items)})


def test_task_reviews_union_survives_relay_restart_and_is_scoped(config):
    failed = {**WARNING, "status": "failed", "turn_id": "retry"}
    with TestClient(server.create_app(config), base_url=ORIGIN) as mac:
        alice = _login(mac, "alice")
        headers = {"Origin": ORIGIN, TASK_ACCOUNT: alice[ACCOUNT]}
        for _ in range(2):
            response = _reviews(mac, headers, WARNING)
            assert response.status_code == 200
            assert response.headers["Cache-Control"] == "no-store"
            assert response.json() == {"reviewed": [WARNING]}
        assert mac.get(ENDPOINT, params=SCOPE, headers=alice).json() == {"dismissed": []}
        assert mac.post("/api/logout", headers=alice).status_code == 200
        assert _reviews(mac, headers).status_code == 401

    with TestClient(server.create_app(config), base_url=ORIGIN) as phone:
        _login(phone, "alice")
        assert _reviews(phone, headers).json() == {"reviewed": [WARNING]}
        assert _reviews(phone, headers, failed).json() == {"reviewed": [WARNING, failed]}
        for field, value in {"machine_id": "laptop", "session_id": "other", "space": "work"}.items():
            assert _reviews(phone, headers, scope={**SCOPE, field: value}).json() == {"reviewed": []}
        bob = _login(phone, "bob")
        assert _reviews(phone, headers, WARNING).status_code == 409
        assert _reviews(phone, {**headers, TASK_ACCOUNT: bob[ACCOUNT]}).json() == {"reviewed": []}


def test_task_reviews_only_accept_authorized_bounded_terminal_references(config):
    with TestClient(server.create_app(config), base_url=ORIGIN) as browser:
        alice = _login(browser, "alice")
        headers = {"Origin": ORIGIN, TASK_ACCOUNT: alice[ACCOUNT]}
        assert _reviews(browser, {**headers, "Origin": "https://other.example"}, WARNING).status_code == 403
        assert _reviews(browser, headers, WARNING, scope={**SCOPE, "machine_id": "other"}).status_code == 403
        for patch in ({"status": "running"}, {"status": "pending"}, {"item_id": "agent:123"},
                      {"started_ms": True}, {"started_ms": -1}, {"command": "private"}):
            assert _reviews(browser, headers, WARNING, {**WARNING, **patch}).status_code == 400
        assert _reviews(browser, headers, *([WARNING] * 65)).status_code == 400
        assert _reviews(browser, headers).json() == {"reviewed": []}
        for start in range(0, 320, 64):
            items = [{**WARNING, "started_ms": n} for n in range(start, start + 64)]
            rows = _reviews(browser, headers, *items).json()["reviewed"]
        assert [row["started_ms"] for row in rows] == list(range(64, 320))
