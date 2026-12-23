"""Read small, timestamped samples from an authorized uploaded video."""
from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import os
from pathlib import Path
import shutil
import stat
from sys import float_info
import wave

from mcp import types

VIDEO_TOOL = "inspect_video"
VIDEO_TOOL_SPEC = types.Tool(
    name=VIDEO_TOOL,
    description=("Inspect a video attached to this Codex conversation. Call without start_seconds "
                 "for duration and audio availability. Ask for selected frames and audio around "
                 "the time mentioned by the user, then refine the time range as needed."),
    inputSchema={
        "type": "object",
        "properties": {
            "video_id": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
            "start_seconds": {"type": "number", "minimum": 0},
            "seconds": {"type": "number", "exclusiveMinimum": 0, "maximum": 10},
            "frames": {"type": "integer", "minimum": 0, "maximum": 4},
            "audio": {"type": "boolean"},
        },
        "required": ["video_id"],
        "additionalProperties": False,
    },
    annotations=types.ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False,
    ),
)


def _video_binary(program: str) -> str | None:
    # An artifact MCP process is started by Codex, whose PATH can differ
    # from the Wrapper's. Never resolve a command relative to a workspace.
    configured = os.environ.get(f"CC_REMOTE_VIDEO_{program.upper()}")
    if configured and os.path.isabs(configured) and shutil.which(configured):
        return configured
    search = os.pathsep.join(entry for entry in os.get_exec_path() if os.path.isabs(entry))
    return shutil.which(program, path=search)


def video_tool_env() -> dict[str, str]:
    """Pass just the resolved tools to Codex, not the Wrapper environment."""
    return {
        f"CC_REMOTE_VIDEO_{name.upper()}": path
        for name in ("ffprobe", "ffmpeg") if (path := _video_binary(name))
    }


async def _run(program: str, args: list[str], max_bytes: int) -> bytes:
    executable = _video_binary(program)
    if not executable:
        raise ValueError("Video analysis requires FFmpeg and ffprobe on the session device.")
    process = await asyncio.create_subprocess_exec(
        executable, *args, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        result = bytearray()
        while block := await process.stdout.read(64 * 1024):
            result.extend(block)
            if len(result) > max_bytes:
                raise ValueError("Video sample exceeds the output limit; select a shorter interval.")
        if await process.wait() != 0:
            raise ValueError("Could not decode the requested video segment.")
        return bytes(result)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


def _input_args(path: Path) -> list[str]:
    container = {".mp4": "mov", ".mov": "mov", ".webm": "matroska"}.get(path.suffix.lower())
    info = path.lstat()
    if (not container or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid != os.geteuid() or info.st_mode & 0o077):
        raise ValueError("The uploaded video is unavailable.")
    return ["-v", "error", "-protocol_whitelist", "file,pipe", "-f", container, "-i", str(path)]


async def inspect_video(path: Path, start_seconds=None, seconds=4, frames=3, audio=True):
    if (start_seconds is not None and (
            type(start_seconds) not in (int, float) or not 0 <= start_seconds <= float_info.max)
            or type(seconds) not in (int, float) or not 0 < seconds <= 10
            or type(frames) is not int or not 0 <= frames <= 4 or type(audio) is not bool):
        raise ValueError("Invalid video sample range.")
    args = _input_args(path)
    async with asyncio.timeout(28):
        probe = await _run("ffprobe", [*args, "-show_entries",
            "format=duration:stream=codec_type,width,height", "-of", "json"], 64 * 1024)
        metadata = json.loads(probe)
        video = next((item for item in metadata.get("streams", []) if item.get("codec_type") == "video"), None)
        has_audio = any(item.get("codec_type") == "audio" for item in metadata.get("streams", []))
        try:
            duration = float(metadata["format"]["duration"])
        except (KeyError, TypeError, ValueError):
            duration = None
        if duration is not None and not math.isfinite(duration):
            duration = None
        if video is None:
            raise ValueError("The file has no video track.")
        result = [types.TextContent(type="text", text=json.dumps({
            "duration_seconds": duration, "width": video.get("width"),
            "height": video.get("height"), "has_audio": has_audio,
        }))]
        if start_seconds is None:
            return result
        if duration is not None and start_seconds >= duration:
            raise ValueError("Invalid video sample range.")
        length = min(seconds, duration - start_seconds) if duration is not None else seconds
        for index in range(frames):
            at = start_seconds + length * index / frames
            data = await _run("ffmpeg", ["-nostdin", "-ss", f"{at:.3f}", *args,
                "-map", "0:v:0", "-frames:v", "1", "-vf",
                "scale=640:360:force_original_aspect_ratio=decrease", "-c:v", "mjpeg",
                "-f", "image2pipe", "pipe:1"], 512 * 1024)
            if data:
                result.extend([
                    types.TextContent(type="text", text=f"Frame at {at:.3f}s"),
                    types.ImageContent(type="image", mimeType="image/jpeg", data=base64.b64encode(data).decode("ascii")),
                ])
        if audio and has_audio:
            data = await _run("ffmpeg", ["-nostdin", "-ss", f"{start_seconds:.3f}", *args,
                "-map", "0:a:0", "-t", f"{length:.3f}", "-ac", "1", "-ar", "24000",
                "-f", "s16le", "pipe:1"], 520_000)
            # Screen recordings can have a real audio track but an entirely
            # silent opening. Only skip exact digital silence in THIS window.
            if data and not any(data):
                result.append(types.TextContent(
                    type="text", text=f"Silent audio segment at {start_seconds:.3f}s."))
                return result
            if data:
                stream = io.BytesIO()
                with wave.open(stream, "wb") as wav:
                    wav.setparams((1, 2, 24_000, 0, "NONE", "not compressed"))
                    wav.writeframes(data)
                result.extend([
                    types.TextContent(type="text", text=f"Audio starting at {start_seconds:.3f}s"),
                    types.AudioContent(type="audio", mimeType="audio/wav",
                        data=base64.b64encode(stream.getvalue()).decode("ascii")),
                ])
        return result
