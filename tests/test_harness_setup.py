"""Missing local executables have a separate outcome from catalog failures."""
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from cc_remote.protocol import GetModels, ListSessions
from cc_remote.wrapper import claude_models, claude_runtime, codex_models
from tests.test_multisession import _mk_machine


@pytest.mark.asyncio
async def test_claude_models_report_missing_wrapper_cli(tmp_path):
    machine, transport = _mk_machine()
    machine.cfg.claude_bin = str(tmp_path / "missing-claude")
    command = GetModels(engine="claude", cwd=str(tmp_path), client_id="browser", cmd_id="models")

    result = await machine._handle_get_models(command)

    assert (result.type, result.code, result.request_id, result.to) == (
        "error", "claude_cli_missing", "models", "browser",
    )
    assert transport.sent == [result]


@pytest.mark.asyncio
async def test_claude_discovery_honors_sdk_fallback_when_config_has_no_path(monkeypatch, tmp_path):
    machine, _transport = _mk_machine()
    machine.cfg.claude_bin = ""
    bundled = tmp_path / "bundled-claude"
    bundled.write_text("#!/bin/sh\nexit 0\n")
    bundled.chmod(0o700)
    monkeypatch.setattr(claude_runtime, "bundled_claude_path", lambda: str(bundled))
    read_catalog = AsyncMock(return_value=[{"id": "bundled-model"}])
    monkeypatch.setattr(claude_models, "_read_catalog", read_catalog)

    result = await machine._handle_get_models(GetModels(engine="claude", cwd=str(tmp_path)))

    assert result.type == "models"
    assert result.models[0]["id"] == "bundled-model"
    assert read_catalog.await_args.args[0] == str(bundled.resolve())


@pytest.mark.asyncio
@pytest.mark.parametrize("installed", [False, True])
async def test_codex_models_distinguish_missing_cli_from_startup_failure(monkeypatch, tmp_path, installed):
    machine, transport = _mk_machine()
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("CODEX_BIN", raising=False)
    monkeypatch.setattr(codex_models, "_profile_cache", {})
    monkeypatch.setattr(codex_models, "_inflight", {})
    monkeypatch.setattr(codex_models, "codex_current_provider", lambda **_: "openai")
    home = machine._codex_home(machine._codex_profile())
    catalog = codex_models._rpc_model_list
    monkeypatch.setattr(codex_models, "_rpc_model_list", AsyncMock(return_value=[{"id": "cached"}]))
    assert await codex_models.codex_catalog(codex_home=home)
    monkeypatch.setattr(codex_models, "_rpc_model_list", catalog)
    monkeypatch.setattr(codex_models, "_resolve_codex_bin", lambda: "codex")
    if installed:
        binary = tmp_path / "codex"
        binary.write_text(f"#!{tmp_path / 'missing-interpreter'}\n")
        binary.chmod(0o700)
    command = GetModels(engine="codex", client_id="browser", cmd_id="models")

    result = await machine._handle_get_models(command)

    if installed:
        assert result.type == "models"
        assert result.models[0]["id"] == "cached"
    else:
        assert (result.type, result.code, result.request_id, result.to) == (
            "error", "codex_cli_missing", "models", "browser",
        )
    assert transport.sent == [result]
    assert await codex_models.codex_catalog(codex_home=home)


@pytest.mark.asyncio
@pytest.mark.parametrize(("install", "code"), [
    (False, "gemini_cli_missing"),
    (True, "gemini_disabled"),
])
async def test_gemini_list_reports_installation_separately_from_opt_in(monkeypatch, tmp_path, install, code):
    machine, transport = _mk_machine()
    machine._gemini_controller = None
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path))
    for key in (
        "CC_REMOTE_ANTIGRAVITY", "CC_REMOTE_ANTIGRAVITY_BIN", "GEMINI_API_KEY",
        "AGY_LLM_GATEWAY_URL", "AGY_LLM_GATEWAY_API_KEY",
    ):
        monkeypatch.delenv(key, raising=False)
    if install:
        binary = tmp_path / "agy"
        binary.write_text("#!/bin/sh\nexit 0\n")
        binary.chmod(0o700)

    result = await machine._handle(ListSessions(engine="antigravity", client_id="browser", cmd_id="list"))

    assert [event.type for event in transport.sent] == ["session_list", "error"]
    assert transport.sent[0].sessions == []
    assert (result.code, result.request_id, result.to) == (code, "list", "browser")
