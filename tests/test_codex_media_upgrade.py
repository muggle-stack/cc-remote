from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import shutil
import subprocess
from types import SimpleNamespace
import wave

import pytest

from cc_remote.wrapper.artifact_inspection import _codex_video_path, prepare_codex_scope
from cc_remote.media_upload import (
    MEDIA_PROMPT_MARKER, BeginMediaUpload, MediaUploadChunk, original_chat_images, split_chat_media_prompt,
)
from cc_remote.protocol import CancelQueuedQuery, GetTurnDetail, History, NewSession, Query, SetEffort
from cc_remote.wrapper.artifact_inspection import codex_mcp_config
from cc_remote.wrapper.codex_handle import CodexAppServerError, CodexHandle
from cc_remote.wrapper.codex_sessions import codex_thread_catalog_row
from cc_remote.wrapper.codex_video import _video_restriction, _video_tools
from cc_remote.wrapper.machine import WrapperMachine
from cc_remote.wrapper.media_uploads import MediaUploads
from cc_remote.wrapper.session_artifacts import SessionArtifactStore
from cc_remote.wrapper.video_inspection import inspect_video
from tests.test_multisession import _mk_ctx, _mk_machine


def test_codex_persistent_passes_create_and_effort_controls():
    assert NewSession(engine="codex", effort="persistent").model_dump()["effort"] == "persistent"
    assert SetEffort(effort="persistent").model_dump()["effort"] == "persistent"


@pytest.mark.parametrize("prompt", ["看看", ""])
def test_media_instructions_stay_out_of_native_previews_and_notification_titles(prompt):
    identifier = "b" * 32
    text = prompt + MEDIA_PROMPT_MARKER + identifier + "\noriginal-images:0\nMCP instructions"
    for preview in (text, " ".join(text.split()), text[:text.index(identifier) + 10]):
        row = codex_thread_catalog_row({"id": "test-thread", "preview": preview})
        assert row["first_prompt"] == (prompt or None)
        assert WrapperMachine._clean_notification_title(preview) == (prompt or None)


@pytest.mark.asyncio
@pytest.mark.parametrize("caption", ["看一下文件", ""])
@pytest.mark.parametrize("with_video", [False, True])
@pytest.mark.parametrize("persistent", [False, True])
async def test_codex_recovers_staged_files_in_live_and_history_messages(
    tmp_path, monkeypatch, caption, with_video, persistent,
):
    machine, _ = _mk_machine()
    ctx = _mk_ctx("native", "native")
    ctx.engine = "codex"
    names = ["notes.txt", "data.csv"]
    files = [{"filename": name, "data": "YWJj"} for name in names]
    if persistent:
        raw, _, directory = await machine._stage_code_attachments(ctx, "msg", caption, files, None)
        assert directory is None
        machine._artifacts.store.drop_session(machine.cfg.machine_id, "codex", ctx.key)
        marker = "session-artifacts/"
    else:
        directory = tmp_path / "cc-remote-turn-abcd"
        directory.mkdir()
        raw = machine._stash_files(caption, files, str(directory), "codex")
        shutil.rmtree(directory)
        marker = "cc-remote-turn-"
    # History must not need the original files on disk.
    expected = [{"filename": name} for name in names]
    identifier = "a" * 32
    video = {"filename": "recording.mp4", "media_type": "video/mp4", "media_id": identifier}
    if with_video:
        raw += MEDIA_PROMPT_MARKER + identifier + "\noriginal-images:0\nOpening sample"
        expected.append(video)

    def history_files(scope, identifiers):
        assert with_video and identifiers == [identifier]
        assert scope == machine._artifacts.scope("codex", "code", "native")
        return [video]

    monkeypatch.setattr(machine._artifacts.media, "history_files", history_files)
    history = History(session_id="native", revision="r", turns=[
        {"id": "input", "prompt": raw, "done": True, "files": [video] if with_video else None},
    ], events=[{"type": "user_msg", "msg_id": "input", "prompt": raw}])
    for _ in range(2):
        await machine._decorate_chat_media_history("native", history)
        assert history.turns[0].prompt == caption and history.turns[0].files == expected
        assert history.events[0]["prompt"] == caption and history.events[0]["files"] == expected
    assert await machine._live_codex_user_fields(ctx, raw) == {"prompt": caption, "files": expected}
    clipped = raw[:raw.index(marker) + len(marker)]
    for preview in (raw, " ".join(raw.split()), clipped):
        assert codex_thread_catalog_row({"id": "native", "preview": preview})["first_prompt"] == (caption or None)
        assert WrapperMachine._clean_notification_title(preview) == (caption or None)


@pytest.mark.asyncio
async def test_codex_keeps_user_text_and_existing_attachment_metadata():
    machine, _ = _mk_machine()
    raw = "Inspect\n\n[用户附件,请用工具读取以下文件]:\n/tmp/cc-remote-turn-test/00-sanitized.txt"
    original = [{"filename": "原文件.txt"}]
    example = raw + "\nKeep this example in the prompt."
    history = History(session_id="native", revision="r", turns=[
        {"id": "existing", "prompt": raw, "files": original, "done": True},
        {"id": "example", "prompt": example, "done": True},
    ])
    await machine._decorate_chat_media_history("native", history)
    assert history.turns[0].prompt == "Inspect" and history.turns[0].files == original
    assert history.turns[1].prompt == example and not history.turns[1].files


@pytest.mark.asyncio
async def test_turn_detail_projects_the_original_video_prompt(monkeypatch):
    machine, transport = _mk_machine()
    sid = "video-session"
    ctx = _mk_ctx(sid, sid)
    ctx.engine = "codex"
    machine.sessions[sid] = ctx
    identifier = "e" * 32
    file = {"filename": "recording.mp4", "media_id": identifier, "media_type": "video/mp4"}
    raw = "看一下录屏" + MEDIA_PROMPT_MARKER + identifier + "\noriginal-images:0\nOpening sample"
    native = [
        {"type": "user_msg", "sid": sid, "msg_id": "video-input", "prompt": raw},
        {"type": "assistant_msg_start", "sid": sid, "message_id": "answer", "channel": "final"},
    ]

    async def turn_events(thread_id, turn_id):
        assert (thread_id, turn_id) == (sid, "video-input")
        return native

    async def watch_session(_sid):
        pass

    async def supplement(_sid, _turn_id, events):
        return events

    def history_files(scope, identifiers):
        assert scope == machine._artifacts.scope("codex", "code", sid)
        assert identifiers == [identifier]
        return [file]

    monkeypatch.setattr(machine, "_watch_session", watch_session)
    monkeypatch.setattr(machine, "_codex_rollout_for_wire", lambda _sid: None)
    monkeypatch.setattr(machine, "_supplement_codex_history_image_views", supplement)
    monkeypatch.setattr(machine._artifacts.media, "history_files", history_files)
    machine._codex_history = SimpleNamespace(turn_events=turn_events)
    result = await machine._handle_get_turn_detail(GetTurnDetail(
        session_id=sid, turn_id="video-input", client_id="browser",
    ))
    assert result.authoritative and transport.sent[-1] is result
    user, = [event for event in result.events if event["type"] == "user_msg"]
    assert user["prompt"] == "看一下录屏" and user["files"] == [file]
    assert native[0]["prompt"] == raw


def _rollback_handle(version, request):
    async def settled():
        return None

    handle = object.__new__(CodexHandle)
    handle.thread_id = "native-thread"
    handle.turn_active = False
    handle.app_server_version = version
    handle._release_managed_compaction_continuation = settled
    handle._request = request
    return handle


def test_codex_revert_resolves_the_native_boundary_through_pagination():
    calls = []

    async def request(method, params):
        calls.append((method, params))
        if method == "thread/revert":
            return {"thread": {"id": "native-thread"}}
        if params["cursor"] is None:
            return {"data": [{"id": "latest", "status": "completed"}], "nextCursor": "older"}
        return {"data": [{"id": "selected", "status": "completed"}]}

    handle = _rollback_handle("0.177.3", request)
    assert asyncio.run(handle.rollback_thread(2)) == {"id": "native-thread"}
    assert [method for method, _ in calls] == ["thread/turns/list", "thread/turns/list", "thread/revert"]
    assert calls[-1][1] == {"threadId": "native-thread", "beforeTurnId": "selected"}


def test_codex_before_native_revert_keeps_count_based_rollback():
    async def request(method, params):
        assert method == "thread/rollback"
        assert params == {"threadId": "native-thread", "numTurns": 2}
        return {"thread": {"id": "native-thread"}}

    assert asyncio.run(_rollback_handle("0.144.1", request).rollback_thread(2)) == {"id": "native-thread"}


def test_codex_rejected_revert_never_retries_with_a_count():
    async def request(method, params):
        if method == "thread/turns/list":
            return {"data": [{"id": "latest", "status": "completed"}]}
        assert method == "thread/revert"
        raise CodexAppServerError({"code": -32603, "message": "native revert response failed"})

    with pytest.raises(CodexAppServerError, match="native revert response failed"):
        asyncio.run(_rollback_handle("0.177.3", request).rollback_thread(1))


@pytest.mark.parametrize("operation", ["begin", "status", "replay"])
def test_upload_recovers_a_final_chunk_written_before_mime_commit(tmp_path, operation):
    blob = io.BytesIO()
    with wave.open(blob, "wb") as wav:
        wav.setparams((1, 2, 24_000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\0" * 64)
    data = blob.getvalue()
    identifier = "a" * 32
    owner = "owner-" + "b" * 32
    artifact_store = SessionArtifactStore(tmp_path)
    uploads = MediaUploads(SimpleNamespace(store=artifact_store))
    spec = BeginMediaUpload(upload_id=identifier, filename="recording.wav", size=len(data))
    uploads.begin(owner, spec)
    (artifact_store.root / f"media-{identifier}.wav").write_bytes(data)

    if operation == "begin":
        result = uploads.begin(owner, spec)
    elif operation == "status":
        result = uploads.status(owner, identifier)
    else:
        result = uploads.append(MediaUploadChunk(upload_id=identifier, owner=owner, offset=0), data)

    assert result == {"upload_id": identifier, "offset": len(data), "media_type": "audio/wav"}
    assert uploads.status(owner, identifier) == result


def test_audio_upload_is_scope_bound_and_goes_to_native_codex(tmp_path):
    identifier = "a" * 32
    owner = "owner-" + "b" * 32
    other = "owner-" + "c" * 32
    blob = io.BytesIO()
    with wave.open(blob, "wb") as wav:
        wav.setparams((1, 2, 24_000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\0" * 4800)
    audio = blob.getvalue()
    artifacts = SessionArtifactStore(tmp_path)
    uploads = MediaUploads(SimpleNamespace(store=artifacts))
    uploads.begin(owner, BeginMediaUpload(upload_id=identifier, filename="录音.wav", size=len(audio), sid="s1"))
    uploads.append(MediaUploadChunk(upload_id=identifier, owner=owner, offset=0), audio)
    with pytest.raises(FileNotFoundError):
        uploads.open(identifier, other)
    ref = {"upload_id": identifier, "filename": "录音.wav"}
    scope = json.dumps(["device", "codex", "code", "s1"])
    with pytest.raises(ValueError):
        uploads.claim(owner, json.dumps(["device", "codex", "code", "s2"]), "user-1", [ref])
    files = uploads.claim(owner, scope, "user-1", [ref])
    assert artifacts.page(scope, None, 10)[0][0]["name"] == "录音.wav"
    assert uploads.history_files(scope, [identifier]) == [files[0][1]]
    assert uploads.claim(owner, scope, "user-1", [ref]) == files

    async def request(method, _params):
        assert method == "model/list"
        return {"data": [{"model": "gpt-6.3-astra", "inputModalities": ["text", "audio"]}]}

    handle = SimpleNamespace(app_server_version="0.177.3", model="gpt-6.3-astra", _request=request)
    inputs = asyncio.run(CodexHandle._media_input(handle, "请听这段录音", None, files))
    assert inputs[0]["text"].startswith("请听这段录音" + MEDIA_PROMPT_MARKER)
    assert inputs[1] == {"type": "localAudio", "path": files[0][0]}
    projection = History(session_id="s1", revision="h1", turns=[{
        "id": "user-1", "prompt": inputs[0]["text"], "done": True,
    }])
    fresh = MediaUploads(SimpleNamespace(store=SessionArtifactStore(tmp_path)))
    wrapper = object.__new__(WrapperMachine)
    wrapper._artifacts = SimpleNamespace(media=fresh, scope=lambda *_: scope)
    asyncio.run(wrapper._decorate_chat_media_history("s1", projection))
    assert projection.turns[0].prompt == "请听这段录音"
    assert projection.turns[0].files == [files[0][1]]
    # The live echo can come through after an uncertain steer, including an
    # attachment-only prompt that native Codex trimmed.
    ctx = SimpleNamespace(key="s1", session_id="s1")
    only_attach = inputs[0]["text"].removeprefix("请听这段录音").strip()
    assert asyncio.run(wrapper._live_codex_user_fields(ctx, only_attach)) == {
        "prompt": "", "files": [files[0][1]],
    }
    artifacts.history(scope, History(session_id="s1", revision="old", turns=[{
        "id": "outside-native-id", "prompt": "", "files": [files[0][1]], "done": True,
    }]), str(tmp_path))
    assert len(artifacts.page(scope)[0]) == 1


def test_queue_media_stays_private_until_submission_and_releases_discarded_reservations():
    async def run():
        machine, _ = _mk_machine()
        ctx = _mk_ctx("session-queue", "session-queue")
        ctx.engine = "codex"
        ctx.state = "running"
        active = asyncio.Event()
        ctx.turn_task = asyncio.create_task(active.wait())
        machine.sessions[ctx.key] = ctx
        owner = "owner-" + "b" * 32
        service = machine._artifacts
        scope = service.context_scope(ctx)

        def enqueue_spec(identifier, msg_id):
            audio = io.BytesIO()
            with wave.open(audio, "wb") as wav:
                wav.setparams((1, 2, 24_000, 0, "NONE", "not compressed"))
                wav.writeframes(bytes(512))
            body = audio.getvalue()
            service.media.begin(owner, BeginMediaUpload(upload_id=identifier, filename="a.wav", size=len(body), sid=ctx.key))
            service.media.append(MediaUploadChunk(upload_id=identifier, owner=owner, offset=0), body)
            return Query(sid=ctx.key, owner_id=owner, client_id="client", cmd_id=msg_id,
                msg_id=msg_id, delivery="replace", prompt="listen",
                files=[{"upload_id": identifier, "filename": "a.wav"}])

        try:
            first = enqueue_spec("1" * 32, "one")
            await machine._process_command(first)
            assert ctx.queued_queries == [first] and not service.store.page(scope)[0]
            second = enqueue_spec("2" * 32, "two")
            await machine._process_command(second)
            assert ctx.queued_queries == [second] and not service.store.page(scope)[0]
            with pytest.raises(FileNotFoundError):
                service.media.status(owner, "1" * 32)
            await machine._process_command(CancelQueuedQuery(
                sid=ctx.key, owner_id=owner, client_id="client", cmd_id="cancel-two", msg_id="two"))
            assert not ctx.queued_queries and not service.store.page(scope)[0]
            with pytest.raises(FileNotFoundError):
                service.media.status(owner, "2" * 32)

            third = enqueue_spec("3" * 32, "three")
            await machine._process_command(third)
            # Simulate crossing the native call's submission boundary. Later
            # queue cleanup must preserve the attached file.
            await machine._claim_chat_media(ctx, third)
            await machine._discard_query_queue(ctx)
            assert service.store.page(scope)[0][0]["identity"] == "media:" + "3" * 32
        finally:
            await machine._discard_query_queue(ctx)
            active.set()
            await ctx.turn_task
    asyncio.run(run())


@pytest.mark.parametrize("arguments", [
    {"start_seconds": True}, {"start_seconds": 0, "seconds": True},
    {"start_seconds": 10 ** 400}, {"start_seconds": float("inf")},
])
def test_invalid_sample_arguments_rejected_before_opening_the_file(tmp_path, arguments):
    with pytest.raises(ValueError, match="Invalid video sample range"):
        asyncio.run(inspect_video(tmp_path / "does-not-exist.mp4", **arguments))


def test_video_tool_passes_only_absolute_wrapper_binaries(tmp_path, monkeypatch):
    tools = tmp_path / "media tools"
    tools.mkdir()
    monkeypatch.chdir(tmp_path)
    for name in ("ffmpeg", "ffprobe"):
        monkeypatch.delenv(f"CC_REMOTE_VIDEO_{name.upper()}", raising=False)
        for folder in (tmp_path, tools):
            binary = folder / name
            binary.touch(mode=0o700)
    monkeypatch.setenv("PATH", os.pathsep.join((".", str(tools))))
    config = codex_mcp_config((tmp_path / "db", "fixture"))
    assert config["env"] == {
        "CC_REMOTE_VIDEO_FFPROBE": str(tools / "ffprobe"),
        "CC_REMOTE_VIDEO_FFMPEG": str(tools / "ffmpeg"),
    }
    monkeypatch.setenv("PATH", ".")
    assert not codex_mcp_config((tmp_path / "db", "fixture"))["env"]


def test_mov_upload_rejects_invalid_atoms_and_excess_size(tmp_path):
    uploads = MediaUploads(SimpleNamespace(store=SessionArtifactStore(tmp_path)))
    owner = "owner-" + "b" * 32
    args = dict(upload_id="a" * 32, filename="录屏.MOV", sid="s1")
    with pytest.raises(ValueError):
        BeginMediaUpload(**args, size=512 * 1024 * 1024 + 1)
    # The movie header claims to extend beyond the attachment.
    bad = b"\0\0\0\x09mdatx\0\0\0\x20moovshort"
    spec = BeginMediaUpload(**args, size=len(bad))
    uploads.begin(owner, spec)
    with pytest.raises(ValueError, match="QuickTime"):
        uploads.append(MediaUploadChunk(upload_id=spec.upload_id, owner=owner, offset=0), bad)
    assert uploads.status(owner, spec.upload_id)["offset"] == 0


@pytest.mark.parametrize("suffix,mime", [("mp4", "video/mp4"), ("mov", "video/quicktime")])
@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="FFmpeg is optional")
def test_video_inspection_produces_timestamped_frames_and_valid_wav(tmp_path, monkeypatch, suffix, mime):
    target = tmp_path / f"clip.{suffix}"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=blue:s=160x90:r=10:d=2",
        "-f", "lavfi", "-i", "sine=f=880:d=2", "-c:v", "mpeg4", "-c:a", "aac", "-y", str(target),
    ], check=True, timeout=10)
    target.chmod(0o600)
    uploads = MediaUploads(SimpleNamespace(store=SessionArtifactStore(tmp_path)))
    owner = "owner-" + "b" * 32
    spec = BeginMediaUpload(upload_id="f" * 32, filename=target.name, size=target.stat().st_size, sid="s1")
    uploads.begin(owner, spec)
    chunk = MediaUploadChunk(upload_id=spec.upload_id, owner=owner, offset=0)
    assert uploads.append(chunk, target.read_bytes())["media_type"] == mime
    # The native Codex daemon can launch the MCP child with a minimal PATH.
    config = codex_mcp_config((tmp_path / "db", "fixture"))
    with monkeypatch.context() as child:
        child.setenv("PATH", "")
        for name, path in config["env"].items():
            child.setenv(name, path)
        result = asyncio.run(inspect_video(target, start_seconds=0.25, seconds=1, frames=2))
    assert json.loads(result[0].text)["has_audio"]
    assert [item.type for item in result] == ["text", "text", "image", "text", "image", "text", "audio"]
    with wave.open(io.BytesIO(base64.b64decode(result[-1].data)), "rb") as wav:
        assert wav.getframerate() == 24_000 and wav.getnchannels() == 1
        assert wav.getnframes() == 24_000

    async def model_list(_method, _params):
        return {"data": [{"isDefault": True, "inputModalities": ["text", "image", "audio"]}]}

    handle = SimpleNamespace(app_server_version="0.177.3", model=None, _request=model_list,
                             _artifact_scope=None, thread_id=None)
    inputs = asyncio.run(CodexHandle._media_input(handle, "看看这段视频", ["user-photo.png"], [(
        str(target), {"media_id": spec.upload_id, "media_type": mime, "filename": target.name},
    )]))
    assert inputs[1] == {"type": "localImage", "path": "user-photo.png"}
    assert sum(item["type"] == "image" for item in inputs) == 2
    assert sum(item["type"] == "audio" for item in inputs) == 1
    assert original_chat_images(inputs[0]["text"], ["original", "sample1", "sample2"]) == ["original"]


@pytest.mark.asyncio
async def test_video_omits_only_silent_pcm_in_each_sample(tmp_path, monkeypatch):
    target = tmp_path / "recording.mp4"
    target.touch(mode=0o600)
    quiet = b"\x00" * 96_000
    audible = quiet[:-2] + b"\x01\x00"

    async def decode(program, args, limit):
        if program == "ffprobe":
            return b'{"streams":[{"codec_type":"video"},{"codec_type":"audio"}]}'
        if "image2pipe" in args:
            return b"frame"
        return quiet if args[args.index("-ss") + 1] == "0.000" else audible

    async def model_list(_method, _params):
        return {"data": [{"isDefault": True, "inputModalities": ["text", "image", "audio"]}]}

    monkeypatch.setattr("cc_remote.wrapper.video_inspection._run", decode)
    handle = SimpleNamespace(app_server_version="0.177.3", model=None, _request=model_list,
                             _artifact_scope=None, thread_id=None)
    inputs = await CodexHandle._media_input(handle, "看录屏", [], [(
        str(target), {"media_id": "f" * 32, "media_type": "video/mp4", "filename": "recording.mp4"},
    )])
    assert sum(item["type"] == "image" for item in inputs) == 2
    assert not any(item["type"] == "audio" or "Audio starting" in item.get("text", "") for item in inputs)
    silent = await inspect_video(target, start_seconds=0, seconds=2, frames=0)
    assert json.loads(silent[0].text)["has_audio"] is True
    assert all(item.type == "text" for item in silent)
    later = await inspect_video(target, start_seconds=2, seconds=2, frames=0)
    assert later[-1].type == "audio"
    with wave.open(io.BytesIO(base64.b64decode(later[-1].data)), "rb") as wav:
        assert wav.readframes(wav.getnframes()) == audible


def _video_file(tmp_path, digit="a", *, mov=False):
    identifier = digit * 32
    suffix, mime = ("mov", "video/quicktime") if mov else ("mp4", "video/mp4")
    path = tmp_path / "session-artifacts" / f"media-{identifier}.{suffix}"
    return str(path), {"media_id": identifier, "media_type": mime, "filename": f'录屏 "1".{suffix}'}


@pytest.mark.parametrize(("prompt", "restriction"), [
    ("看看第 3 秒", None),
    ("优先官方，不行用自研", None),
    ("优先官方，不行的话，用自研", None),
    ("请用自研分析前两秒", "local"),
    ("只用本地", "local"),
    ("这个别上传原片", "local"),
    ("请用 FFmpeg 看一下", "local"),
    ("只用官方的看看", "official"),
    ("Use only the official plugin", "official"),
    ("Use only the official tool, do not use FFmpeg", "official"),
    ("Don't use FFmpeg", None),
    ("Local only for seconds 3 to 5", "local"),
    ("分析一下，别用本地工具", None),
])
def test_video_restriction_before_model_choice(prompt, restriction):
    assert _video_restriction(prompt, multiple=False) == restriction


@pytest.mark.parametrize("prompt", [
    "不要上传。第一段看前两秒，第二段看最后一秒",
    "第一段看前两秒，第二段看最后一秒，两段都不要上传",
    "First video: inspect the opening. Second video: inspect the end. Don't upload either.",
])
def test_turn_wide_no_upload_survives_numbered_instructions(prompt):
    assert _video_tools(prompt, 2) == [{"local"}, {"local"}]


def test_numbered_rules_preserve_defaults_and_cannot_override_a_global_opt_out():
    assert _video_tools("第二段不要上传，第三段只用官方", 3) == [
        {"official", "local"}, {"local"}, {"official"},
    ]
    assert _video_tools("第一段只用官方，第二段只用本地，两段都别上传", 2) == [set(), {"local"}]
    assert _video_tools("第一段只用官方第二段别上传", 2) == [{"official"}, {"local"}]
    assert _video_tools("第一段只用官方，第三段别上传", 2) == [set(), {"local"}]
    assert _video_tools("First clip: official only. Second clip: don't upload any part of it.", 2) == [
        {"official"}, {"local"},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("audio", "prompt", "official_indices"), [
    (True, "看下两个视频的区别", {0, 1}),
    (False, "第一段用官方看 2 到 4 秒，第二段只用自研工具", {0}),
])
async def test_codex_video_prefers_official_and_keeps_scoped_local_tool(tmp_path, monkeypatch, audio, prompt, official_indices):
    scope = prepare_codex_scope(tmp_path, "account", "session-a")
    other = prepare_codex_scope(tmp_path, "account", "session-b")
    calls = []

    async def request(method, params):
        calls.append(method)
        if method == "model/list":
            modalities = ["text", "image"] + (["audio"] if audio else [])
            return {"data": [{"isDefault": True, "inputModalities": modalities}]}
        assert method == "mcpServerStatus/list"
        assert params == {"threadId": "session-a", "serverName": "codex_apps",
                          "connectorId": "connector_openai_video_tool", "detail": "toolsAndAuthOnly"}
        return {"data": [{"name": "codex_apps", "tools": {
            "video_understanding.get_metadata": {}, "video_understanding.video_view": {},
        }}]}

    async def unexpected_sample(*args, **kwargs):
        pytest.fail("Do not decode a duplicate preview before the user selects a tool")

    monkeypatch.setattr("cc_remote.wrapper.codex_handle.inspect_video", unexpected_sample)
    handle = SimpleNamespace(app_server_version="0.177.3", model=None, _request=request,
                             thread_id="session-a", _artifact_scope=scope)
    videos = [_video_file(tmp_path), _video_file(tmp_path, "b", mov=True)]
    inputs = await CodexHandle._media_input(handle, prompt, ["photo.png"], videos)
    assert calls == ["model/list", "mcpServerStatus/list"]
    assert [item["type"] for item in inputs] == ["text", "localImage"]
    text = inputs[0]["text"]
    assert split_chat_media_prompt(text) == (prompt, ["a" * 32, "b" * 32], 1)
    assert "Default to OpenAI Video Understanding" in text
    assert "mcp__codex_apps__video_understanding_get_metadata" in text
    assert "mcp__codex_apps__video_understanding_video_view" in text
    assert ('["frames","audio"]' if audio else '["frames"]') in text
    assert ("audio=false" in text) == (not audio)
    assert "mcp__cc_remote_artifact_preview__inspect_video" in text
    for i, (source, (path, meta)) in enumerate(zip(text.splitlines()[-2:], videos, strict=True)):
        identifier = meta["media_id"]
        expected = {"filename": meta["filename"], "video_id": identifier}
        if i in official_indices:
            expected["path"] = path
        assert json.loads(source) == expected
        assert str(_codex_video_path(scope, identifier)) == path
        with pytest.raises(ValueError):
            _codex_video_path(other, identifier)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["missing", "partial", "wrong-server", "timeout", "rpc", "malformed", "local"])
async def test_codex_video_keeps_local_fallback_without_exposing_source(tmp_path, monkeypatch, reason):
    scope = prepare_codex_scope(tmp_path, "account", "thread")
    path, meta = _video_file(tmp_path)
    prompt = "只用本地看，别上传" if reason == "local" else "帮我看下"
    samples = []

    async def request(method, params):
        if method == "model/list":
            return {"data": []}
        assert method == "mcpServerStatus/list" and reason != "local"
        if reason == "timeout":
            raise TimeoutError
        if reason == "rpc":
            raise RuntimeError("unsupported method")
        if reason == "malformed":
            return {"data": 1}
        if reason == "missing":
            return {"data": []}
        tools = {"video_understanding.get_metadata": {}}
        if reason == "wrong-server":
            tools["video_understanding.video_view"] = {}
        return {"data": [{"name": "other" if reason == "wrong-server" else "codex_apps", "tools": tools}]}

    async def sample(video, **kwargs):
        samples.append((str(video), kwargs["audio"]))
        return [SimpleNamespace(type="text", text="sample")]

    monkeypatch.setattr("cc_remote.wrapper.codex_handle.inspect_video", sample)
    handle = SimpleNamespace(app_server_version="0.177.3", model=None, _request=request,
                             thread_id="thread", _artifact_scope=scope)
    inputs = await CodexHandle._media_input(handle, prompt, [], [(path, meta)])
    text = inputs[0]["text"]
    assert path not in text and "mcp__codex_apps__" not in text
    assert "mcp__cc_remote_artifact_preview__inspect_video" in text
    assert split_chat_media_prompt(text) == (prompt, [meta["media_id"]], 0)
    assert str(_codex_video_path(scope, meta["media_id"])) == path
    assert samples == [(path, False)] and inputs[-1]["text"] == "sample"


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [False, True])
async def test_codex_official_only_never_bootstraps_local_video(tmp_path, monkeypatch, available):
    scope = prepare_codex_scope(tmp_path, "account", "thread")
    path, meta = _video_file(tmp_path)

    async def request(method, params):
        if method == "model/list" or not available:
            return {"data": []}
        return {"data": [{"name": "codex_apps", "tools": {
            "video_understanding.get_metadata": {}, "video_understanding.video_view": {},
        }}]}

    async def unexpected_sample(*args, **kwargs):
        pytest.fail("A request for the official tool only must skip local sampling")

    monkeypatch.setattr("cc_remote.wrapper.codex_handle.inspect_video", unexpected_sample)
    handle = SimpleNamespace(app_server_version="0.177.3", model=None, _request=request,
                             thread_id="thread", _artifact_scope=scope)
    inputs = await CodexHandle._media_input(handle, "这段只用官方的看", [], [(path, meta)])
    assert len(inputs) == 1
    text = inputs[0]["text"]
    assert "inspect_video" not in text and '"video_id"' not in text
    assert ("video_understanding_get_metadata" in text) == available
    assert (path in text) == available
    assert ("Do not fall back" if available else "without using another tool") in text


@pytest.mark.asyncio
@pytest.mark.parametrize(("prompt", "official_index"), [
    ("First video: use only the official tool. Second video: use local only, don't upload it", 0),
    ("第一段只用官方，第二段只用本地，别上传。", 0),
    ("视频 2 只用官方。视频 1 别上传，用自研。", 1),
    ("Clip #1: never upload it. Clip #2: official only.", 1),
])
@pytest.mark.parametrize("available", [False, True])
async def test_mixed_video_restrictions_apply_to_the_correct_source(tmp_path, monkeypatch, prompt, official_index, available):
    scope = prepare_codex_scope(tmp_path, "account", "thread")
    videos = [_video_file(tmp_path), _video_file(tmp_path, "b")]  # deliberately identical display names
    official, local = videos[official_index], videos[1 - official_index]
    discovery, samples = [], []

    async def request(method, params):
        if method == "model/list":
            return {"data": []}
        assert method == "mcpServerStatus/list"
        discovery.append(params["threadId"])
        return {"data": [{"name": "codex_apps", "tools": {
            "video_understanding.get_metadata": {}, "video_understanding.video_view": {},
        }}] if available else []}

    async def sample(video, **kwargs):
        samples.append(str(video))
        return []

    monkeypatch.setattr("cc_remote.wrapper.codex_handle.inspect_video", sample)
    handle = SimpleNamespace(app_server_version="0.177.3", model=None, _request=request,
                             thread_id="thread", _artifact_scope=scope)
    inputs = await CodexHandle._media_input(handle, prompt, [], videos)
    text = inputs[0]["text"]
    assert discovery == ["thread"]
    assert split_chat_media_prompt(text) == (prompt, ["a" * 32, "b" * 32], 0)
    assert local[0] not in text
    assert (official[0] in text) == available
    assert samples == ([] if available else [local[0]])
    assert str(_codex_video_path(scope, local[1]["media_id"])) == local[0]
    with pytest.raises(ValueError):
        _codex_video_path(scope, official[1]["media_id"])
    sources = [json.loads(line) for line in text.splitlines() if line.startswith('{"filename":')]
    local_source = {"filename": local[1]["filename"], "video_id": local[1]["media_id"]}
    if available:
        assert sources[1 - official_index] == local_source
        assert sources[official_index] == {"filename": official[1]["filename"], "path": official[0]}
        assert "Use local inspection only." not in text
    else:
        assert sources == [local_source]
        assert f"Video {official_index + 1}: official tool unavailable" in text
        assert f"Source rows in order correspond to videos {2 - official_index}." in text
