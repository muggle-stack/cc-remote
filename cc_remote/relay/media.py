"""Authenticated media and attachment responses over the Viewer binary channel."""
from __future__ import annotations

import asyncio
import json
import re
import time

from fastapi.responses import JSONResponse, Response, StreamingResponse

from cc_remote.audio_preview import AUDIO_PREVIEW_MEDIA_TYPES
from cc_remote.config import valid_machine_id
from cc_remote.device_preview import DevicePreviewRequest, MAX_DEVICE_PREVIEW_BYTES
from cc_remote.relay.viewer import ViewerError

MEDIA_ID_RE = re.compile(r"[a-f0-9]{32}\Z")
MEDIA_TYPES = {"video/mp4", "video/webm", "video/quicktime", "model/stl", "application/octet-stream",
               *AUDIO_PREVIEW_MEDIA_TYPES.values()}
PRIVATE_HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
                   "Cross-Origin-Resource-Policy": "same-origin"}


class MediaResponse(StreamingResponse):
    def __init__(self, peer, request_id, authorize, **kwargs):
        super().__init__(peer.stream(request_id, authorize), **kwargs)
        self.peer = peer
        self.request_id = request_id

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            # Also release when disconnected before the body iterator starts.
            await self.peer.cancel(self.request_id)


async def _authorized_peer(req, viewers, machine_id, *, require_origin=False):
    if ((require_origin and not req.headers.get("origin", "").strip())
            or not viewers.origin_allowed(req)
            or req.headers.get("sec-fetch-site", "same-origin") not in {"same-origin", "none"}):
        raise ViewerError(403, "origin_denied")
    claims = await viewers.active_claims(req)
    if claims is None:
        raise ViewerError(401, "login_required")
    peer = viewers.peers.get(machine_id)

    async def authorize():
        if claims.expires_at <= time.time() or not await viewers.session_active(claims):
            raise ViewerError(401, "login_required")
        if not await viewers.allow_machine(claims, machine_id):
            raise ViewerError(403, "device_denied")
        if peer is None or peer.closed or viewers.peers.get(machine_id) is not peer:
            raise ViewerError(503, "device_offline")

    await authorize()
    return claims, peer, authorize


async def media_response(req, viewers, machine_id, media_id, owner_id):
    peer = None
    request_id = None
    try:
        if (not valid_machine_id(machine_id) or not MEDIA_ID_RE.fullmatch(media_id)
                or req.method not in {"GET", "HEAD"}):
            raise ViewerError(404, "video_unavailable")
        claims, peer, authorize = await _authorized_peer(req, viewers, machine_id)
        headers = {name: req.headers[name] for name in ("range", "if-range", "if-none-match")
                   if name in req.headers}
        if any(len(value) > 256 for value in headers.values()):
            raise ViewerError(400, "invalid_range")
        request_id, status, response_headers = await peer.read_media(
            media_id, owner_id(claims), req.method, headers)
        await authorize()
        mime = response_headers.get("content-type", "application/octet-stream")
        if mime not in MEDIA_TYPES:
            raise ViewerError(502, "invalid_video_type")
        response_headers = {**response_headers, "content-type": mime, **PRIVATE_HEADERS}
        response_headers["content-disposition"] = (
            "attachment" if mime == "application/octet-stream" or req.query_params.get("download") == "1"
            else "inline")
        if req.method == "HEAD" or status in {304, 416}:
            await peer.cancel(request_id)
            request_id = None
            return Response(status_code=status, headers=response_headers)
        response = MediaResponse(peer, request_id, authorize,
                                 status_code=status, headers=response_headers)
        request_id = None  # The response owns cancellation from here on.
        return response
    except (ViewerError, ValueError, TimeoutError) as exc:
        status = exc.status if isinstance(exc, ViewerError) else 502
        code = exc.code if isinstance(exc, ViewerError) else "video_unavailable"
        return JSONResponse({"error": code}, status_code=status, headers=PRIVATE_HEADERS)
    finally:
        if request_id is not None and peer is not None:
            await asyncio.shield(peer.cancel(request_id))


async def device_preview_response(req, viewers, machine_id, owner_id):
    peer = None
    request_id = None
    try:
        if not valid_machine_id(machine_id):
            raise ViewerError(400, "invalid_request")
        claims, peer, authorize = await _authorized_peer(req, viewers, machine_id, require_origin=True)
        body = bytearray()
        async with asyncio.timeout(5):
            async for chunk in req.stream():
                if len(body) + len(chunk) > 32 * 1024:
                    raise ViewerError(413, "request_too_large")
                body.extend(chunk)
        try:
            payload = DevicePreviewRequest.model_validate(json.loads(body))
        except ValueError as exc:
            raise ViewerError(400, "invalid_preview_path") from exc
        await authorize()
        request_id, status, headers = await peer.read_file_preview(
            payload.model_dump(exclude_none=True), owner_id(claims))
        if (status != 200 or headers.get("content-type") != "application/json"
                or not 0 < int(headers.get("content-length", "0")) <= MAX_DEVICE_PREVIEW_BYTES):
            raise ViewerError(502, "file_preview_unavailable")
        await authorize()
        response = MediaResponse(peer, request_id, authorize, media_type="application/json",
                                 headers={**PRIVATE_HEADERS, "Content-Length": headers["content-length"]})
        request_id = None
        return response
    except (ViewerError, ValueError, TimeoutError) as exc:
        status = exc.status if isinstance(exc, ViewerError) else 502
        code = exc.code if isinstance(exc, ViewerError) else "file_preview_unavailable"
        return JSONResponse({"error": code}, status_code=status, headers=PRIVATE_HEADERS)
    finally:
        if request_id is not None and peer is not None:
            await asyncio.shield(peer.cancel(request_id))
