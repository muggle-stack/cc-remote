"""Bounded resource-channel messages for chat media uploads."""
from __future__ import annotations

import json
from pathlib import PurePath
import re
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from cc_remote.attachments import MAX_ATTACHMENT_COUNT, MAX_FILENAME_BYTES

MEDIA_UPLOAD_MAX_BYTES = 512 * 1024 * 1024
AUDIO_UPLOAD_MAX_BYTES = 50 * 1024 * 1024
MEDIA_UPLOAD_CHUNK_BYTES = 1024 * 1024
UPLOAD_HEADER_MAX_BYTES = 1024
MEDIA_UPLOAD_FRAME_BYTES = MEDIA_UPLOAD_CHUNK_BYTES + UPLOAD_HEADER_MAX_BYTES + 18
MEDIA_AUDIO_SUFFIXES = frozenset({".wav", ".mp3", ".m4a", ".ogg", ".webm"})
MEDIA_VIDEO_SUFFIXES = frozenset({".mp4", ".webm", ".mov"})
_MEDIA_PROMPT_LABEL = "[cc-remote 上传的媒体附件]"
MEDIA_PROMPT_MARKER = "\n\n" + _MEDIA_PROMPT_LABEL + "\n"
_MEDIA_PROMPT_HEADER = re.compile(
    r"((?:[0-9a-f]{32},){0,7}[0-9a-f]{32})\noriginal-images:([0-8])(?:\n|$)"
)
_CODEX_FILE_LABEL = "[用户附件,请用工具读取以下文件]:"
CODEX_FILE_MARKER = _CODEX_FILE_LABEL + "\n"
_ATTACHMENT_PREVIEW_MARKER = re.compile(
    re.escape(_MEDIA_PROMPT_LABEL) + r"(?=\s+[0-9a-f]{1,32}(?:\s|,|$)|\s*$)"
    + "|" + re.escape(_CODEX_FILE_LABEL)
    + r"(?=\s+/(?:[^\r\n]*/)?(?:cc-remote-turn-|cc-remote/work/chats/work-|session-artifacts/))"
)
_STAGED_FILE = re.compile(
    r"(?P<directory>/(?:[^\r\n]*/)?(?:cc-remote-turn-[A-Za-z0-9_-]+|"
    r"cc-remote/work/chats/work-[0-9a-f]+/(?:workspace/)?uploads/[A-Za-z0-9._:@-]+))"
    rf"/(?P<index>[0-9]{{2}})-(?P<name>[A-Za-z0-9._-]{{1,{MAX_FILENAME_BYTES}}})"
)
_SESSION_FILE = re.compile(
    r"(?P<directory>/(?:[^\r\n]*/)?session-artifacts)/[0-9a-f]{64}-"
    rf"(?P<index>[0-9]{{2}})-(?P<name>[A-Za-z0-9._-]{{1,{MAX_FILENAME_BYTES}}})"
)
MEDIA_ID = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$", min_length=32, max_length=32)]
UPLOAD_OWNER = Annotated[str, StringConstraints(pattern=r"^owner-[0-9a-f]{32}$", min_length=38, max_length=38)]
OWNER_RE = re.compile(r"owner-[0-9a-f]{32}\Z")


def media_storage_name(upload_id: str, filename: str) -> str:
    return "media-" + upload_id + PurePath(filename).suffix.lower()


def split_chat_media_prompt(prompt: str) -> tuple[str, list[str], int | None]:
    original, marker, suffix = prompt.rpartition(MEDIA_PROMPT_MARKER)
    if marker and (match := _MEDIA_PROMPT_HEADER.match(suffix)):
        return original, match.group(1).split(","), int(match.group(2))
    # Native user-message text can be trimmed when the attachment is the only input.
    if prompt.startswith(_MEDIA_PROMPT_LABEL + "\n"):
        suffix = prompt[len(_MEDIA_PROMPT_LABEL) + 1:]
        if match := _MEDIA_PROMPT_HEADER.match(suffix):
            return "", match.group(1).split(","), int(match.group(2))
    return prompt, [], None


def split_codex_file_prompt(prompt: str) -> tuple[str, list[dict[str, str]]]:
    """Reverse _stash_files without opening paths copied from a transcript."""
    prefix, marker, block = prompt.rpartition(CODEX_FILE_MARKER)
    if not marker or (prefix and not prefix.endswith("\n\n")):
        return prompt, []
    # A quoted example or user text after a path is not an attachment block.
    paths = block.split("\n", MAX_ATTACHMENT_COUNT)
    if len(paths) > MAX_ATTACHMENT_COUNT:
        return prompt, []
    files = []
    directory = None
    for index, path in enumerate(paths):
        match = _SESSION_FILE.fullmatch(path) or _STAGED_FILE.fullmatch(path)
        if not match or int(match["index"]) != index:
            return prompt, []
        if directory is not None and directory != match["directory"]:
            return prompt, []
        directory = match["directory"]
        files.append({"filename": match["name"]})
    return prefix.removesuffix("\n\n"), files


def chat_media_title(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    # Preview text may have been cut mid-header or had newlines collapsed.
    marker = _ATTACHMENT_PREVIEW_MARKER.search(value)
    return value[:marker.start()].rstrip() if marker else value


def original_chat_images(prompt: str, images: list) -> list:
    """Keep the user's images when Codex history also carries video samples."""
    _, _, count = split_chat_media_prompt(prompt)
    return images[:count] if count is not None else images


class BeginMediaUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    upload_id: MEDIA_ID
    filename: str = Field(min_length=1, max_length=MAX_FILENAME_BYTES)
    size: int = Field(strict=True, gt=0, le=MEDIA_UPLOAD_MAX_BYTES)
    sid: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:@-]*$", max_length=128)

    @field_validator("filename")
    @classmethod
    def validate_name(cls, filename: str) -> str:
        if (len(filename.encode("utf-8")) > MAX_FILENAME_BYTES
                or any(character in "/\\" or ord(character) < 32 for character in filename)):
            raise ValueError("invalid attachment filename")
        suffix = PurePath(filename).suffix.lower()
        if suffix not in MEDIA_AUDIO_SUFFIXES | MEDIA_VIDEO_SUFFIXES:
            raise ValueError("unsupported audio or video format")
        return filename

    def validate_size(self) -> None:
        suffix = PurePath(self.filename).suffix.lower()
        if suffix not in MEDIA_VIDEO_SUFFIXES and self.size > AUDIO_UPLOAD_MAX_BYTES:
            raise ValueError("audio exceeds the 50 MiB upload limit")


class MediaUploadChunk(BaseModel):
    model_config = ConfigDict(extra="forbid")
    upload_id: MEDIA_ID
    owner: UPLOAD_OWNER
    offset: int = Field(strict=True, ge=0, lt=MEDIA_UPLOAD_MAX_BYTES)


def pack_upload_chunk(request_id: str, chunk: MediaUploadChunk, data: bytes) -> bytes:
    header = chunk.model_dump_json().encode("utf-8")
    if not 0 < len(data) <= MEDIA_UPLOAD_CHUNK_BYTES or len(header) > UPLOAD_HEADER_MAX_BYTES:
        raise ValueError("invalid upload chunk size")
    return bytes.fromhex(request_id) + len(header).to_bytes(2, "big") + header + data


def unpack_upload_chunk(packet: bytes) -> tuple[str, MediaUploadChunk, bytes]:
    header_size = int.from_bytes(packet[16:18], "big")
    body_start = 18 + header_size
    if (not 0 < header_size <= UPLOAD_HEADER_MAX_BYTES
            or not 0 < len(packet) - body_start <= MEDIA_UPLOAD_CHUNK_BYTES):
        raise ValueError("invalid upload chunk size")
    header = MediaUploadChunk.model_validate(json.loads(packet[18:body_start]))
    return packet[:16].hex(), header, packet[body_start:]
