"""Requests for explicit file reads over a device's Viewer connection."""
from pydantic import BaseModel, ConfigDict, Field, field_validator

from cc_remote.protocol import FILE_PREVIEW_MAX_BYTES, MAX_ENCODED_ARTIFACT_PREVIEW_CHARS, PreviewPath

DEVICE_FILE_PREVIEW_SCOPE = "device-file-preview"

# Preserve the existing preview budgets, including base64 and JSON escaping.
MAX_DEVICE_PREVIEW_BYTES = MAX_ENCODED_ARTIFACT_PREVIEW_CHARS + 6 * FILE_PREVIEW_MAX_BYTES + 64 * 1024


class DevicePreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: PreviewPath
    document_media_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")

    @field_validator("path")
    @classmethod
    def absolute_path(cls, path: str) -> str:
        if (not path.startswith("/") or path.startswith("//")
                or any(ord(char) < 32 for char in path) or len(path.encode("utf-8")) > 4096):
            raise ValueError("文件必须使用目标设备上的绝对路径")
        return path
