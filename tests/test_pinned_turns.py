"""Account-scoped pinned Q&A through the real Relay HTTP API."""
from __future__ import annotations

import json
import stat
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from cc_remote.config import RelayConfig
from cc_remote.relay import server
from cc_remote.relay.server import create_app


ORIGIN = "https://pins.example"
ENDPOINT = "/api/pinned-turns"
PASSWORD = "a long password for the pin tests"


@pytest.fixture(autouse=True)
def _reset_login_limiter():
    server._login_limiter.reset()
    yield
    server._login_limiter.reset()


def _config(tmp_path: Path, *, shared: bool = False) -> RelayConfig:
    users = {name: {"password": PASSWORD, "machines": ["desktop", "laptop"]}
             for name in ("alice", "bob", "legacy")}
    return RelayConfig(
        public_origin=ORIGIN, login_password=PASSWORD if shared else "",
        login_users_json="" if shared else json.dumps(users),
        session_secret="s" * 48, wrapper_token="w" * 48,
        device_db_path=str(tmp_path / "devices.sqlite3"),
    )


def _login(client: TestClient, username: str | None) -> dict[str, str]:
    credentials = {"password": PASSWORD}
    if username is not None:
        credentials["username"] = username
    assert client.post("/api/login", json=credentials, headers={"Origin": ORIGIN}).status_code == 200
    return {"Origin": ORIGIN, "X-CC-Remote-Pin-Account": quote(json.dumps(username), safe="")}


def _pin(turn: str = "turn", sid: str = "session-a", engine: str = "codex", *, done: bool = True,
         machine: str = "desktop", importing: bool = False) -> dict:
    return {
        "source": {"machine_id": machine, "space": "code", "engine": engine,
                   "session_id": sid, "title": f"Title {sid}"},
        "snapshot": {"key": turn, "ids": [turn], "prompt": f"Question {turn}",
                     "reply": f"Answer {turn}" if done else "", "done": done,
                     "promptTruncated": False, "answerTruncated": False},
        "importing": importing,
    }


def test_pins_survive_relay_restart_and_logout_and_are_private(tmp_path):
    cfg = _config(tmp_path)
    with TestClient(create_app(cfg), base_url=ORIGIN) as alice:
        assert alice.get(ENDPOINT).status_code == 401
        headers = _login(alice, "alice")
        item_a = alice.post(ENDPOINT, json=_pin(), headers=headers).json()["pin"]
        item_b = alice.post(ENDPOINT, json=_pin(sid="session-b", engine="claude", machine="laptop"),
                            headers=headers).json()["pin"]
        assert item_a["id"] != item_b["id"]
        assert alice.post(ENDPOINT, json=_pin(machine="unknown"), headers=headers).status_code == 403
        assert alice.post(ENDPOINT, json=_pin(), headers={**headers, "Origin": "https://wrong.example"}).status_code == 403
        assert alice.post("/api/logout", headers=headers).status_code == 200
        assert alice.get(ENDPOINT, headers=headers).status_code == 401

    relay = create_app(cfg)
    with TestClient(relay, base_url=ORIGIN) as other_browser:
        headers = _login(other_browser, "bob")
        assert other_browser.get(ENDPOINT, headers=headers).json() == {"pins": [], "next": None}
        assert other_browser.delete(f"{ENDPOINT}/{item_a['id']}", headers=headers).status_code == 204
        assert other_browser.post(ENDPOINT, json=_pin(importing=True), headers={
            **headers, "X-CC-Remote-Pin-Account": quote(json.dumps("alice"), safe=""),
        }).status_code == 409
        assert other_browser.get(ENDPOINT, headers=headers).json()["pins"] == []
        headers = _login(other_browser, "alice")
        response = other_browser.get(ENDPOINT, headers=headers)
        assert response.headers["Cache-Control"] == "no-store"
        assert {pin["id"] for pin in response.json()["pins"]} == {item_a["id"], item_b["id"]}
        assert {pin["source"]["session_id"] for pin in response.json()["pins"]} == {"session-a", "session-b"}
    assert stat.S_IMODE((tmp_path / "devices.pinned-turns.sqlite3").stat().st_mode) == 0o600


def test_legacy_import_and_live_refresh_cannot_restore_removed_pins(tmp_path):
    with TestClient(create_app(_config(tmp_path, shared=True)), base_url=ORIGIN) as browser:
        headers = _login(browser, None)
        legacy = _pin(done=False, importing=True)
        pin = browser.post(ENDPOINT, json=legacy, headers=headers).json()["pin"]
        again = browser.post(ENDPOINT, json=legacy, headers=headers).json()["pin"]
        assert again["id"] == pin["id"]
        url = f"{ENDPOINT}/{pin['id']}"
        final = _pin()["snapshot"]
        final["ids"] = ["turn", "native-turn"]
        assert browser.patch(url, json=final, headers=headers).json()["pin"]["reply"] == "Answer turn"
        assert browser.delete(url, headers=headers).status_code == 204
        assert browser.patch(url, json=final, headers=headers).json()["pin"] is None
        assert browser.post(ENDPOINT, json=_pin("native-turn", importing=True), headers=headers).json()["pin"] is None
        assert browser.get(ENDPOINT, headers=headers).json()["pins"] == []
        repinned = browser.post(ENDPOINT, json=_pin("native-turn"), headers=headers).json()["pin"]
        assert repinned["id"] != pin["id"]
        assert browser.delete(url, headers=headers).status_code == 204
        assert browser.get(ENDPOINT, headers=headers).json()["pins"] == [repinned]

    # A named user literally called "legacy" owns a different collection.
    with TestClient(create_app(_config(tmp_path)), base_url=ORIGIN) as browser:
        headers = _login(browser, "legacy")
        assert browser.get(ENDPOINT, headers=headers).json()["pins"] == []


def test_pin_list_pages_include_full_large_snapshots(tmp_path):
    answers = {f"turn-{index}": "原文内容。" * 48000 + str(index) for index in range(4)}
    with TestClient(create_app(_config(tmp_path, shared=True)), base_url=ORIGIN) as browser:
        headers = _login(browser, None)
        for turn, answer in answers.items():
            data = _pin(turn, importing=True)
            data["snapshot"]["reply"] = answer
            assert browser.post(ENDPOINT, json=data, headers=headers).status_code == 200
        page = browser.get(ENDPOINT, headers=headers).json()
        assert page["next"]
        first = page["pins"]
        rest = browser.get(ENDPOINT, headers=headers, params={"after": page["next"]}).json()
        assert rest["next"] is None
        assert {pin["key"]: pin["reply"] for pin in [*first, *rest["pins"]]} == answers
