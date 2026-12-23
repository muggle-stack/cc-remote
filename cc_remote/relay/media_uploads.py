"""Authenticated chat media uploads forwarded in bounded chunks to a Wrapper."""
from __future__ import annotations

import asyncio

from fastapi.responses import JSONResponse

from cc_remote.config import valid_machine_id
from cc_remote.media_upload import MEDIA_UPLOAD_CHUNK_BYTES, BeginMediaUpload, MediaUploadChunk
from cc_remote.relay.media import PRIVATE_HEADERS, _authorized_peer
from cc_remote.relay.viewer import ViewerError
from cc_remote.viewer import REQUEST_ID_RE


async def _body(request, limit: int) -> bytearray:
    body = bytearray()
    async with asyncio.timeout(20):
        async for piece in request.stream():
            if len(body) + len(piece) > limit:
                raise ViewerError(413, "chunk_too_large")
            body.extend(piece)
    return body


async def upload_response(request, viewers, machine_id, owner_id, upload_id=None):
    try:
        if not valid_machine_id(machine_id) or (upload_id is not None and not REQUEST_ID_RE.fullmatch(upload_id)):
            raise ViewerError(400, "invalid_upload")
        claims, peer, authorize = await _authorized_peer(
            request, viewers, machine_id, require_origin=request.method != "GET")
        if not peer.media_uploads:
            raise ViewerError(501, "media_uploads_unavailable")
        if peer.upload_slots.locked() or viewers.upload_slots.locked():
            raise ViewerError(429, "upload_busy")
        owner = owner_id(claims)
        async with viewers.upload_slots, peer.upload_slots:
            if request.method == "PUT" and upload_id is not None:
                offset = request.query_params.get("offset", "")
                if not offset.isascii() or not offset.isdigit() or len(offset) > 10:
                    raise ValueError("invalid upload offset")
                chunk = MediaUploadChunk(upload_id=upload_id, owner=owner, offset=int(offset))
                data = await _body(request, MEDIA_UPLOAD_CHUNK_BYTES)
                await authorize()
                result = await peer.write_upload(chunk, bytes(data))
            else:
                if upload_id is None and request.method == "POST":
                    spec = BeginMediaUpload.model_validate_json(await _body(request, 4096))
                    if spec.filename.lower().endswith(".mov") and not peer.mov_uploads:
                        raise ViewerError(501, "mov_uploads_unavailable")
                    payload = {"action": "begin", "spec": spec.model_dump()}
                elif upload_id is not None and request.method in {"GET", "DELETE"}:
                    payload = {"action": "status" if request.method == "GET" else "cancel",
                               "upload_id": upload_id}
                else:
                    raise ViewerError(405, "invalid_upload_method")
                await authorize()
                result = await peer.metadata("media_upload", {**payload, "owner": owner})
            await authorize()
        if not isinstance(result, dict):
            raise ViewerError(502, "upload_unavailable")
        if error := result.get("error"):
            statuses = {"missing": 404, "capacity": 507, "invalid": 400, "busy": 429}
            raise ViewerError(statuses.get(error, 502), error if error in statuses else "upload_unavailable")
        return JSONResponse(result, headers=PRIVATE_HEADERS)
    except ViewerError as exc:
        return JSONResponse({"error": exc.code}, status_code=exc.status, headers=PRIVATE_HEADERS)
    except ValueError:
        return JSONResponse({"error": "invalid"}, status_code=400, headers=PRIVATE_HEADERS)
    except TimeoutError:
        return JSONResponse({"error": "upload_timeout"}, status_code=504, headers=PRIVATE_HEADERS)
