"""Zero-model tests for persistent multi-device enrollment."""
from __future__ import annotations

import asyncio
import json
import os
import time
from argparse import Namespace
from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from cc_remote.config import RelayConfig, WrapperConfig
from cc_remote import device as device_cli
from cc_remote.protocol import (
    ForkSession, GetAgentSettings, GetEngineCapabilities, GetModels, GetResourceProfile, SetResourceProfile,
    HISTORY_ARCHIVE_HEADER, PROTOCOL_VERSION, AnswerQuestion, AskUser, Delta, GetTurnNavigation, Hello, Interrupt, Query, SetEffort,
    TURN_NAVIGATION_HEADER, StopBackgroundAgent, TurnNavigation,
    NewSession, ReadDsh, deserialize, serialize,
)
from cc_remote.relay.auth import SESSION_COOKIE_NAME, session_token_claims
from cc_remote.relay import server
from cc_remote.relay.devices import DeviceStore
from cc_remote.relay.server import create_app


def _cfg(tmp_path, **overrides) -> RelayConfig:
    values = {
        "login_password": "correct horse battery staple",
        "session_secret": "s" * 48,
        "wrapper_token": "w" * 48,
        "public_origin": "https://remote.example",
        "session_ttl_seconds": 3600,
        "device_db_path": str(tmp_path / "devices.sqlite3"),
    }
    values.update(overrides)
    return RelayConfig(**values)


def _wait_for_device_online(
    client: TestClient,
    machine_id: str,
    *,
    ready: Callable[[dict], bool] | None = None,
    timeout: float = 1.0,
) -> None:
    """Wait for the wrapper route and any required device metadata.

    ``send_text`` only hands the frame to TestClient's in-memory transport; it
    does not acknowledge that ``serve_wrapper`` has registered the route yet.
    The version metadata is published later, after a credential recheck.
    """
    deadline = time.monotonic() + timeout
    while True:
        devices = client.get("/api/devices").json()["devices"]
        device = next(
            item for item in devices if item["machine_id"] == machine_id
        )
        if device["online"] and (ready is None or ready(device)):
            return
        if time.monotonic() >= deadline:
            pytest.fail(
                f"device {machine_id!r} did not reach the expected online state within {timeout}s"
            )
        time.sleep(0.01)


def test_pairing_code_is_single_use_and_plaintext_credential_is_not_stored(tmp_path):
    path = tmp_path / "devices.sqlite3"
    store = DeviceStore(str(path))

    async def scenario():
        grant = await store.create_pairing("legacy", ttl=600, now=100)
        enrolled = await store.redeem(
            grant.code,
            label="MacBook",
            platform="darwin",
            hostname="macbook.local",
            now=101,
        )
        assert enrolled is not None
        assert await store.redeem(
            grant.code,
            label="replay",
            platform="linux",
            hostname="replay",
            now=102,
        ) is None
        assert await store.machine_for_token(enrolled.token) == enrolled.machine_id
        assert await store.owned_by(enrolled.machine_id, "legacy") is True
        assert await store.revoke(enrolled.machine_id, "legacy") is True
        assert await store.machine_for_token(enrolled.token) is None
        return enrolled.token

    token = asyncio.run(scenario())
    assert os.stat(path).st_mode & 0o777 == 0o600
    assert token.encode() not in path.read_bytes()


def test_incompatible_device_is_visible_only_to_its_owner_and_clears_on_reconnect(tmp_path):
    cfg = _cfg(tmp_path)
    app = create_app(cfg)
    unsupported_version = 101
    with TestClient(app, base_url=cfg.public_origin) as client:
        client.post("/api/login", json={"password": cfg.login_password})
        code = client.post("/api/devices/pairing").json()["code"]
        paired = client.post("/api/devices/pair", json={
            "code": code, "label": "old device", "platform": "linux", "hostname": "device",
        }).json()
        machine_id = paired["machine_id"]
        headers = {"authorization": f"Bearer {paired['token']}", "x-cc-remote-version": "4.0.0"}
        for claimed in ("another-device", machine_id):
            with client.websocket_connect("/ws", headers=headers) as wrapper:
                wrapper.send_text(json.dumps({
                    "v": unsupported_version, "type": "hello", "role": "wrapper",
                    "machine_id": claimed,
                }))
                assert wrapper.receive_json()["code"] == "protocol"
                with pytest.raises(WebSocketDisconnect):
                    wrapper.receive_text()
            rows = client.get("/api/devices").json()["devices"]
            assert [item["machine_id"] for item in rows] == [machine_id]
            if claimed != machine_id:
                assert "compatibility" not in rows[0]
        assert rows[0]["online"] is False
        info = rows[0]["compatibility"]
        assert info["wrapper_protocol"] == unsupported_version
        assert info["relay_protocol"] == PROTOCOL_VERSION
        assert info["wrapper_version"] == "4.0.0"
        with TestClient(app, base_url=cfg.public_origin) as stranger:
            assert stranger.get("/api/devices").status_code == 401
        # v4.0.1 peers share the wire protocol but do not send a product header.
        # Expose the missing version instead of claiming their release matches.
        headers.pop("x-cc-remote-version")
        with client.websocket_connect("/ws", headers=headers) as wrapper:
            wrapper.send_text(serialize(Hello(role="wrapper", machine_id=machine_id)))
            _wait_for_device_online(client, machine_id)
            # The route is reserved before the asynchronous credential recheck;
            # online alone does not acknowledge the new hello's version data.
            deadline = time.monotonic() + 1
            while True:
                legacy = client.get("/api/devices").json()["devices"][0]["compatibility"]
                if legacy["wrapper_protocol"] == PROTOCOL_VERSION:
                    break
                assert time.monotonic() < deadline, "legacy hello version did not arrive"
                time.sleep(0.01)
            assert legacy["wrapper_version"] is None
            assert legacy["wrapper_protocol"] == PROTOCOL_VERSION
        deadline = time.monotonic() + 1
        while client.get("/api/devices").json()["devices"][0]["online"]:
            assert time.monotonic() < deadline, "old connection did not detach"
            time.sleep(0.01)
        from cc_remote import __version__

        headers["x-cc-remote-version"] = __version__
        with client.websocket_connect("/ws", headers=headers) as wrapper:
            wrapper.send_text(serialize(Hello(role="wrapper", machine_id=machine_id)))
            _wait_for_device_online(client, machine_id)
            deadline = time.monotonic() + 1
            while "compatibility" in client.get("/api/devices").json()["devices"][0]:
                assert time.monotonic() < deadline, "new hello version did not arrive"
                time.sleep(0.01)


@pytest.mark.parametrize("legacy_version", [100, 102, 103, 104, 105, 106, 107, 108])
def test_legacy_wrapper_keeps_live_chat_through_a_protocol_upgrade(tmp_path, monkeypatch, legacy_version):
    monkeypatch.setattr(server, "_login_limiter", server.LoginRateLimiter())
    server._pair_limiter.reset()
    cfg = _cfg(tmp_path)
    create_dsh = NewSession(engine="dsh", cwd="/demo", dsh_workspace_id="beta",
                            request_id="dsh-create", cmd_id="create-workspace", msg_id="first")
    read_dsh = ReadDsh(sid="dsh@a", kind="conversation", target_sid="dsh@b", query="needle",
                       search_match="response:" + "f" * 64, cmd_id="read-match")
    with TestClient(create_app(cfg), base_url=cfg.public_origin) as client:
        assert client.post("/api/login", json={"password": cfg.login_password}).status_code == 200
        code = client.post("/api/devices/pairing").json()["code"]
        paired = client.post("/api/devices/pair", json={
            "code": code, "label": "old device", "platform": "linux", "hostname": "legacy",
        }).json()
        machine_id = paired["machine_id"]
        headers = {"authorization": f"Bearer {paired['token']}", "x-cc-remote-version": "6.0.1"}
        browser_url = f"wss://remote.example/ws?machine={machine_id}"
        browser_headers = {"origin": cfg.public_origin}

        with client.websocket_connect("/ws", headers=headers) as wrong_device:
            wrong_device.send_text(serialize(Hello(v=legacy_version, role="wrapper", machine_id="other-device")))
            assert wrong_device.receive_json()["code"] == "protocol"
            with pytest.raises(WebSocketDisconnect) as closed:
                wrong_device.receive_text()
            assert closed.value.code == 1008

        with client.websocket_connect("/ws", headers=headers) as wrapper:
            wrapper.send_text(serialize(Hello(
                v=legacy_version, role="wrapper", machine_id=machine_id, wrapper_generation="old", state="running",
            )))
            _wait_for_device_online(
                client, machine_id,
                ready=lambda device: device.get("compatibility", {}).get("chat_compatible") is True,
            )
            with client.websocket_connect(browser_url, headers=browser_headers) as outdated_browser:
                outdated_browser.send_text(serialize(Hello(v=legacy_version, role="client")))
                assert outdated_browser.receive_json()["code"] == "protocol"
                with pytest.raises(WebSocketDisconnect) as closed:
                    outdated_browser.receive_text()
                assert closed.value.code == 4406

            with client.websocket_connect(browser_url, headers=browser_headers) as browser:
                browser.send_text(serialize(Hello(role="client", client_id="browser", cursors={"session": 5})))
                hello = wrapper.receive_json()
                assert (hello["v"], hello["type"], hello["cursors"]) == (legacy_version, "hello", {"session": 5})

                question = AskUser(v=legacy_version, sid="session", ask_id="question", question="Continue?",
                                   options=[{"label": "Yes"}, {"label": "No"}])
                wrapper.send_text(serialize(Delta(v=legacy_version, sid="session", message_id="message", text="working")))
                wrapper.send_text(serialize(question))
                received = []
                for _ in range(3):
                    frame = deserialize(browser.receive_text())
                    if frame.type != "wrapper_reconnected":
                        received.append(frame)
                    if len(received) == 2:
                        break
                assert (received[0].type, received[0].sid, received[0].text) == ("delta", "session", "working")
                assert received[1] == question.model_copy(update={"v": PROTOCOL_VERSION})

                browser.send_text(serialize(NewSession(
                    engine="antigravity", antigravity_profile_id="backup", cmd_id="create", request_id="new")))
                rejected = browser.receive_json()
                assert rejected["code"] == "gemini_profile" and rejected["request_id"] == "new"
                assert browser.receive_json()["cmd_id"] == "create"
                browser.send_text(serialize(ForkSession(
                    session_id="agy@old", cmd_id="fork", request_id="copy")))
                rejected = browser.receive_json()
                assert rejected["code"] == "gemini_fork_upgrade" and rejected["request_id"] == "copy"
                assert browser.receive_json()["cmd_id"] == "fork"
                for read in (
                    GetModels(engine="antigravity", antigravity_model="neon", cmd_id="models",
                              antigravity_profile_id="backup", cwd="/demo"),
                    GetEngineCapabilities(engine="antigravity", cmd_id="skills", skills_only=True,
                                          antigravity_profile_id="backup", cwd="/demo"),
                    GetEngineCapabilities(engine="antigravity", cmd_id="all", antigravity_profile_id="backup"),
                ):
                    browser.send_text(serialize(read))
                    reply = deserialize(browser.receive_text())
                    assert reply.antigravity_profile_id == "backup" and reply.engine == "antigravity"
                    assert reply.cwd == (read.cwd or "")
                    if read.type == "get_models":
                        assert reply.type == "models" and reply.antigravity_model == "neon"
                        assert not reply.models and "Wrapper" in reply.error
                    else:
                        assert reply.type == "engine_capabilities" and reply.skills_only == read.skills_only
                        assert reply.request_id == read.cmd_id and not reply.items and "Wrapper" in reply.errors[0]
                    assert browser.receive_json()["cmd_id"] == read.cmd_id
                browser.send_text(serialize(NewSession(engine="antigravity", request_id="regular")))
                single = wrapper.receive_json()
                assert single["request_id"] == "regular" and "antigravity_profile_id" not in single

                for request in (GetResourceProfile(request_id="get"),
                                SetResourceProfile(request_id="set", mode="balanced", cmd_id="change"),
                                SetResourceProfile(request_id="idle", mode="balanced",
                                                   claude_idle_reclaim=True, cmd_id="enable")):
                    browser.send_text(serialize(request))
                    if legacy_version >= 108 or (legacy_version == 107 and request.request_id != "idle"):
                        forwarded = wrapper.receive_json()
                        assert forwarded["v"] == legacy_version and forwarded["type"] == request.type
                        assert ("claude_idle_reclaim" in forwarded) == (request.request_id == "idle")
                        continue
                    unsupported = browser.receive_json()
                    assert unsupported["type"] == "resource_profile" and unsupported["error"]
                    assert unsupported["request_id"] == request.request_id
                    if request.cmd_id:
                        assert browser.receive_json()["cmd_id"] == request.cmd_id

                browser.send_text(serialize(create_dsh))
                rejected = deserialize(browser.receive_text())
                assert rejected.code == "dsh_workspace_upgrade" and rejected.request_id == create_dsh.request_id
                assert rejected.msg_id == create_dsh.msg_id and rejected.to == "browser"
                assert browser.receive_json()["cmd_id"] == create_dsh.cmd_id
                browser.send_text(serialize(read_dsh))
                unavailable = deserialize(browser.receive_text())
                assert unavailable.type == "dsh_read_result" and unavailable.request_id == read_dsh.cmd_id
                assert unavailable.sid == read_dsh.sid and unavailable.kind == read_dsh.kind
                assert not unavailable.available and unavailable.to == "browser" and "Wrapper" in unavailable.error
                assert browser.receive_json()["cmd_id"] == read_dsh.cmd_id
                for regular, field in ((create_dsh, "dsh_workspace_id"), (read_dsh, "search_match")):
                    browser.send_text(serialize(regular.model_copy(update={field: None, "cmd_id": "plain-" + field})))
                    forwarded = wrapper.receive_json()
                    assert forwarded["cmd_id"] == "plain-" + field and field not in forwarded

                browser.send_text(serialize(GetAgentSettings(
                    session_id="session", request_id="labels", run_ids=["agent"])))
                if legacy_version < 104:
                    settings = browser.receive_json()
                    assert settings["items"] == {} and settings["unsupported"] is True
                else:
                    settings = wrapper.receive_json()
                    assert settings["v"] == legacy_version and settings["type"] == "get_agent_settings"
                browser.send_text(serialize(GetTurnNavigation(
                    session_id="session", request_id="index", revision="rev", before="head")))
                unavailable = deserialize(browser.receive_text())
                assert isinstance(unavailable, TurnNavigation)
                assert unavailable.status == "unsupported" and unavailable.request_id == "index"
                browser.send_text(serialize(StopBackgroundAgent(
                    sid="session", run_id="agent", stop_id="binding", cmd_id="stop-child")))
                if legacy_version < 104:
                    assert browser.receive_json()["code"] == "wrapper_upgrade_required"
                    assert browser.receive_json()["cmd_id"] == "stop-child"
                else:
                    stop_child = wrapper.receive_json()
                    assert stop_child["v"] == legacy_version and stop_child["cmd_id"] == "stop-child"
                browser.send_text(serialize(SetEffort(sid="session", effort="persistent")))
                if legacy_version < 103:
                    assert browser.receive_json()["code"] == "wrapper_upgrade_required"
                else:
                    assert wrapper.receive_json()["effort"] == "persistent"
                browser.send_text(serialize(Query(
                    sid="session", msg_id="media-message", prompt="read clip", cmd_id="media-command",
                    files=[{"filename": "clip.mp4", "upload_id": "a" * 32}],
                )))
                if legacy_version < 103:
                    rejection = browser.receive_json()
                    assert (rejection["code"], rejection["msg_id"]) == ("wrapper_upgrade_required", "media-message")
                    assert browser.receive_json()["cmd_id"] == "media-command"
                else:
                    assert wrapper.receive_json()["cmd_id"] == "media-command"
                browser.send_text(serialize(Query(
                    sid="session", msg_id="mov-message", prompt="read MOV", cmd_id="mov-command",
                    files=[{"filename": "clip.MOV", "upload_id": "b" * 32, "media_type": "video/quicktime"}],
                )))
                if legacy_version < 106:
                    assert browser.receive_json()["code"] == "wrapper_upgrade_required"
                    assert browser.receive_json()["cmd_id"] == "mov-command"
                else:
                    assert wrapper.receive_json()["cmd_id"] == "mov-command"

                browser.send_text(serialize(AnswerQuestion(
                    sid="session", ask_id="question", answer="Yes", cmd_id="answer",
                )))
                browser.send_text(serialize(Interrupt(sid="session", cmd_id="stop")))
                answer, interrupt = wrapper.receive_json(), wrapper.receive_json()
                assert (answer["v"], answer["type"], answer["answer"], answer["client_id"]) == (
                    legacy_version, "answer_question", "Yes", "browser",
                )
                assert (interrupt["v"], interrupt["type"], interrupt["sid"]) == (legacy_version, "interrupt", "session")

            wrapper.send_text(serialize(Delta(sid="session", message_id="wrong-wire", text="drop")))
            error = wrapper.receive_json()
            assert (error["v"], error["code"]) == (legacy_version, "protocol")
            with pytest.raises(WebSocketDisconnect) as closed:
                wrapper.receive_text()
            assert closed.value.code == 4406

        from cc_remote import __version__

        headers["x-cc-remote-version"] = __version__
        with client.websocket_connect("/ws", headers=headers) as wrapper:
            wrapper.send_text(serialize(Hello(role="wrapper", machine_id=machine_id)))
            _wait_for_device_online(
                client, machine_id, ready=lambda device: "compatibility" not in device,
            )
            with client.websocket_connect(browser_url, headers=browser_headers) as browser:
                browser.send_text(serialize(Hello(role="client", client_id="browser")))
                assert wrapper.receive_json()["v"] == PROTOCOL_VERSION
                for command, field in ((create_dsh, "dsh_workspace_id"), (read_dsh, "search_match")):
                    browser.send_text(serialize(command))
                    assert wrapper.receive_json()[field] == getattr(command, field)


def test_resource_mode_is_confirmed_to_writer_and_synced_to_other_device_viewers(tmp_path, monkeypatch):
    from tests.test_multisession import _mk_machine

    monkeypatch.setattr(server, "_login_limiter", server.LoginRateLimiter())
    cfg = _cfg(tmp_path)
    machine, transport = _mk_machine()
    with TestClient(create_app(cfg), base_url=cfg.public_origin) as client:
        assert client.post("/api/login", json={"password": cfg.login_password}).status_code == 200
        with client.websocket_connect("/ws", headers={"authorization": f"Bearer {cfg.wrapper_token}"}) as wrapper:
            wrapper.send_text(serialize(Hello(role="wrapper", wrapper_generation="profile-test")))
            _wait_for_device_online(client, "default")
            url = "wss://remote.example/ws"
            headers = {"origin": cfg.public_origin}
            with (client.websocket_connect(url, headers=headers) as writer,
                  client.websocket_connect(url, headers=headers) as reader):
                for socket, cid in ((writer, "desktop"), (reader, "phone")):
                    socket.send_text(serialize(Hello(role="client", client_id=cid)))
                    assert wrapper.receive_json()["type"] == "hello"
                writer.send_text(serialize(SetResourceProfile(
                    client_id="phone", route_id="spoofed", mode="balanced", request_id="write")))
                command = deserialize(wrapper.receive_text())
                assert command.client_id == "desktop" and command.route_id not in (None, "spoofed")
                asyncio.run(machine._process_command(command))
                assert len(transport.sent) == 2
                for event in transport.sent:
                    wrapper.send_text(serialize(event))
                reply = deserialize(writer.receive_text())
                assert reply.request_id == "write" and reply.mode == "balanced"
                for socket in (writer, reader):
                    update = deserialize(socket.receive_text())
                    assert update.mode == "balanced" and update.request_id is None


@pytest.mark.parametrize("supported", [False, True])
def test_turn_navigation_capability_routes_only_to_supporting_wrapper(tmp_path, monkeypatch, supported):
    monkeypatch.setattr(server, "_login_limiter", server.LoginRateLimiter())
    cfg = _cfg(tmp_path)
    headers = {"authorization": f"Bearer {cfg.wrapper_token}"}
    if supported:
        headers[TURN_NAVIGATION_HEADER] = "1"
    with TestClient(create_app(cfg), base_url=cfg.public_origin) as client:
        assert client.post("/api/login", json={"password": cfg.login_password}).status_code == 200
        with client.websocket_connect("/ws", headers=headers) as wrapper:
            wrapper.send_text(serialize(Hello(role="wrapper", wrapper_generation="nav-gen")))
            _wait_for_device_online(client, "default")
            with client.websocket_connect("wss://remote.example/ws", headers={"origin": cfg.public_origin}) as browser:
                browser.send_text(serialize(Hello(role="client", client_id="reader")))
                assert wrapper.receive_json()["type"] == "hello"
                browser.send_text(serialize(GetTurnNavigation(
                    session_id="session", request_id="nav-id", revision="rev", before="head",
                    client_id="spoofed-reader",
                )))
                if supported:
                    received = deserialize(wrapper.receive_text())
                    assert isinstance(received, GetTurnNavigation) and received.client_id == "reader"
                    wrapper.send_text(serialize(TurnNavigation(
                        session_id="session", request_id="nav-id", revision="rev", to="reader",
                        status="complete", generation="nav-gen",
                    )))
                result = deserialize(browser.receive_text())
                assert isinstance(result, TurnNavigation)
                assert result.status == ("complete" if supported else "unsupported")
                assert result.request_id == "nav-id"


@pytest.mark.parametrize("supported", [False, True])
def test_history_archive_negotiation_and_connection_bound_ack(tmp_path, monkeypatch, supported):
    monkeypatch.setattr(server, "_login_limiter", server.LoginRateLimiter())
    cfg = _cfg(tmp_path)
    headers = {"authorization": f"Bearer {cfg.wrapper_token}", TURN_NAVIGATION_HEADER: "1"}
    if supported:
        headers[HISTORY_ARCHIVE_HEADER] = "1"
    with TestClient(create_app(cfg), base_url=cfg.public_origin) as client:
        assert client.post("/api/login", json={"password": cfg.login_password}).status_code == 200
        with client.websocket_connect("/ws", headers=headers) as wrapper:
            wrapper.send_text(serialize(Hello(role="wrapper", wrapper_generation="nav-gen")))
            _wait_for_device_online(client, "default", ready=lambda device:
                                    bool(device.get("history_archive")) == supported)
            with client.websocket_connect("wss://remote.example/ws", headers={"origin": cfg.public_origin}) as browser:
                browser.send_text(serialize(Hello(role="client", client_id="reader")))
                hello = deserialize(wrapper.receive_text())
                command = GetTurnNavigation(
                    session_id="session", request_id="all", revision="rev", before="head",
                    client_id="spoofed-reader", route_id="spoofed-route", archive=True,
                )
                browser.send_text(serialize(command))
                if not supported:
                    assert deserialize(browser.receive_text()).status == "unsupported"
                    return
                received = deserialize(wrapper.receive_text())
                assert (received.client_id, received.route_id, received.owner_id) == (
                    "reader", hello.route_id, hello.owner_id,
                )
                wrapper.send_text(serialize(TurnNavigation(
                    session_id="session", request_id="all", revision="rev", to="reader",
                    status="archive", archive_turns=[{"id": "first"}], archive_wait=True,
                    route_id=hello.route_id, owner_id=hello.owner_id,
                )))
                assert deserialize(browser.receive_text()).archive_wait
                browser.send_text(serialize(command.model_copy(update={"archive_ack": 1})))
                ack = deserialize(wrapper.receive_text())
                assert ack.route_id == received.route_id and ack.archive_ack == 1


def test_browser_pairs_lists_renames_and_revokes_dynamic_wrapper(tmp_path):
    server._pair_limiter.reset()
    cfg = _cfg(tmp_path)
    app = create_app(cfg)
    with TestClient(app, base_url=cfg.public_origin) as client:
        assert client.post(
            "/api/login", json={"password": cfg.login_password}
        ).status_code == 200
        pairing = client.post("/api/devices/pairing")
        assert pairing.status_code == 200
        code = pairing.json()["code"]

        paired = client.post("/api/devices/pair", json={
            "code": code,
            "label": "Linux 工作站",
            "platform": "linux",
            "hostname": "nono",
        })
        assert paired.status_code == 200
        credential = paired.json()
        machine_id = credential["machine_id"]
        assert credential["relay_url"] == "wss://remote.example/ws"

        listing = client.get("/api/devices").json()
        assert listing["devices"] == [{
            "machine_id": machine_id,
            "label": "Linux 工作站",
            "platform": "linux",
            "hostname": "nono",
            "created_at": listing["devices"][0]["created_at"],
            "last_seen": None,
            "online": False,
            "managed": True,
        }]
        assert client.get("/api/machines").json()["machines"] == [machine_id]

        headers = {"authorization": f"Bearer {credential['token']}"}
        with client.websocket_connect("/ws", headers=headers) as wrapper:
            wrapper.send_text(serialize(Hello(
                role="wrapper", machine_id=machine_id,
                wrapper_generation="test-generation", state="idle",
            )))
            _wait_for_device_online(client, machine_id)
            renamed = client.patch(
                f"/api/devices/{machine_id}", json={"label": "nono"})
            assert renamed.status_code == 200
            assert client.get("/api/devices").json()["devices"][0]["label"] == "nono"
            revoked = client.delete(f"/api/devices/{machine_id}")
            assert revoked.status_code == 200

        assert client.get("/api/devices").json()["devices"] == []
        assert client.get("/api/machines").json()["machines"] == []


@pytest.mark.parametrize("wire_protocol", [PROTOCOL_VERSION, 100])
def test_revoke_during_wrapper_hello_prevents_late_registration(tmp_path, monkeypatch, wire_protocol):
    monkeypatch.setattr(server, "_login_limiter", server.LoginRateLimiter())
    server._pair_limiter.reset()
    cfg = _cfg(tmp_path)
    with TestClient(create_app(cfg), base_url=cfg.public_origin) as client:
        assert client.post(
            "/api/login", json={"password": cfg.login_password}
        ).status_code == 200
        code = client.post("/api/devices/pairing").json()["code"]
        credential = client.post("/api/devices/pair", json={
            "code": code,
            "label": "Late wrapper",
            "platform": "linux",
            "hostname": "late",
        }).json()
        machine_id = credential["machine_id"]
        headers = {"authorization": f"Bearer {credential['token']}"}
        with client.websocket_connect("/ws", headers=headers) as wrapper:
            # Upgrade has authenticated the token, but the wrapper route does
            # not exist until its hello. Revoking in this gap must still win.
            assert client.delete(f"/api/devices/{machine_id}").status_code == 200
            wrapper.send_text(serialize(Hello(
                v=wire_protocol, role="wrapper", machine_id=machine_id,
                wrapper_generation="late-generation", state="idle",
            )))
            error = deserialize(wrapper.receive_text(), wire_protocol=wire_protocol)
            assert error.type == "error"
            assert error.message == "wrapper credential has been revoked"
            with pytest.raises(WebSocketDisconnect):
                wrapper.receive_text()
        assert client.app.state.hub.machine_ids == []


def test_paired_device_expands_multi_user_machine_authority(tmp_path):
    server._pair_limiter.reset()
    users = {
        "alice": {
            "password": "alice correct horse battery staple",
            "machines": ["office"],
        },
    }
    cfg = _cfg(tmp_path, login_users_json=json.dumps(users))
    with TestClient(create_app(cfg), base_url=cfg.public_origin) as client:
        login = client.post("/api/login", json={
            "username": "alice", "password": users["alice"]["password"],
        })
        assert login.status_code == 200
        code = client.post("/api/devices/pairing").json()["code"]
        paired = client.post("/api/devices/pair", json={
            "code": code,
            "label": "Alice Mac",
            "platform": "darwin",
            "hostname": "alice-mac",
        }).json()
        assert client.get("/api/machines").json()["machines"] == [
            paired["machine_id"], "office",
        ]
        # The signed session still contains the original static policy, but an
        # owner may immediately route to the device they just enrolled.
        claims = session_token_claims(
            client.cookies[SESSION_COOKIE_NAME].strip('"'), cfg.session_secret)
        assert claims is not None
        assert asyncio.run(server._claims_allow_machine(
            claims, paired["machine_id"], client.app.state.device_store)) is True


def test_wrapper_config_reads_private_paired_device_file(tmp_path, monkeypatch):
    path = tmp_path / "device.json"
    path.write_text(json.dumps({
        "relay_url": "wss://remote.example/ws",
        "wrapper_token": "t" * 64,
        "machine_id": "device-1234",
        "label": "Mac",
    }), encoding="utf-8")
    os.chmod(path, 0o600)
    monkeypatch.setenv("CC_REMOTE_DEVICE_CONFIG", str(path))
    monkeypatch.delenv("RELAY_URL", raising=False)
    monkeypatch.delenv("WRAPPER_TOKEN", raising=False)
    monkeypatch.delenv("CC_REMOTE_MACHINE_ID", raising=False)
    cfg = WrapperConfig()
    assert cfg.relay_url == "wss://remote.example/ws"
    assert cfg.wrapper_token == "t" * 64
    assert cfg.machine_id == "device-1234"


def test_wrapper_config_rejects_group_readable_device_credentials(
    tmp_path, monkeypatch,
):
    path = tmp_path / "device.json"
    path.write_text(json.dumps({
        "relay_url": "wss://remote.example/ws",
        "wrapper_token": "t" * 64,
        "machine_id": "device-1234",
    }), encoding="utf-8")
    os.chmod(path, 0o640)
    monkeypatch.setenv("CC_REMOTE_DEVICE_CONFIG", str(path))
    monkeypatch.delenv("RELAY_URL", raising=False)
    with pytest.raises(ValueError, match="must not be accessible"):
        WrapperConfig()


def test_pairing_cli_writes_private_config_without_printing_token(
    tmp_path, monkeypatch, capsys,
):
    token = "secret-device-token-" + "x" * 48

    class Response:
        status_code = 200

        @staticmethod
        def json():
            return {
                "ok": True,
                "relay_url": "wss://remote.example/ws",
                "token": token,
                "machine_id": "device-abcd1234",
                "label": "Test Mac",
            }

    monkeypatch.setattr(device_cli.httpx, "post", lambda *args, **kwargs: Response())
    target = tmp_path / "device.json"
    args = Namespace(
        relay="https://remote.example",
        code="AAAAA-BBBBB-CCCCC-DDDDD",
        name="Test Mac",
        env_file=None,
        config=str(target),
        replace=False,
    )
    assert device_cli.pair(args) == 0
    assert os.stat(target).st_mode & 0o777 == 0o600
    payload = json.loads(target.read_text(encoding="utf-8"))
    assert payload["wrapper_token"] == token
    assert token not in capsys.readouterr().out


@pytest.fixture
def isolated_pairing_limits():
    server._login_limiter.reset()
    server._pair_limiter.reset()
    yield
    server._login_limiter.reset()
    server._pair_limiter.reset()


def test_pair_interactively_against_relay_retries_expired_code_without_exposing_it(
    tmp_path, monkeypatch, capsys, isolated_pairing_limits,
):
    cfg = _cfg(tmp_path)
    target = tmp_path / "device.json"
    args = device_cli.parser().parse_args(["pair", cfg.public_origin, "--config", str(target)])
    with TestClient(create_app(cfg), base_url=cfg.public_origin) as client:
        assert client.post("/api/login", json={"password": cfg.login_password}).status_code == 200
        assert client.get("/api/devices").json()["public_origin"] == cfg.public_origin
        code = client.post("/api/devices/pairing").json()["code"]
        attempts = iter(["AAAAA-BBBBB-CCCCC-DDDDD", code])
        monkeypatch.setattr(device_cli.sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(device_cli.getpass, "getpass", lambda _: next(attempts))
        monkeypatch.setattr(device_cli.httpx, "post", lambda url, **kw: client.post(url, json=kw["json"]))
        assert device_cli.pair(args) == 0
        assert len(client.get("/api/devices").json()["devices"]) == 1
        captured = capsys.readouterr()
        assert "重新生成" in captured.err
        assert code not in captured.out + captured.err
        assert os.stat(target).st_mode & 0o777 == 0o600
        with pytest.raises(FileExistsError):
            device_cli.pair(args)


def test_local_preview_does_not_enroll_permanent_devices(tmp_path, isolated_pairing_limits):
    cfg = _cfg(tmp_path, local_preview=True)
    with TestClient(create_app(cfg), base_url=cfg.public_origin) as client:
        assert client.post("/api/login", json={"password": cfg.login_password}).status_code == 200
        assert client.get("/api/devices").json()["local_preview"] is True
        assert client.post("/api/devices/pairing").status_code == 403


def test_pair_without_code_requires_terminal_and_never_posts(tmp_path, monkeypatch):
    args = device_cli.parser().parse_args(["pair", "https://example.test", "--config", str(tmp_path / "d")])
    monkeypatch.setattr(device_cli.sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(device_cli.httpx, "post", lambda *_a, **_kw: pytest.fail("unexpected redemption"))
    with pytest.raises(ValueError, match="交互式终端"):
        device_cli.pair(args)
