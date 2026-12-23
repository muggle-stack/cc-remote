"""Private, resumable media attachments owned by the target Wrapper."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import time

from cc_remote.audio_preview import AUDIO_PREVIEW_MEDIA_TYPES, validate_audio_preview, webm_media_type
from cc_remote.media_upload import (
    AUDIO_UPLOAD_MAX_BYTES, MEDIA_UPLOAD_CHUNK_BYTES, OWNER_RE, BeginMediaUpload, MediaUploadChunk,
    media_storage_name,
)
from cc_remote.wrapper.session_artifacts import (
    MAX_TOTAL_UPLOAD_BYTES, MAX_TOTAL_UPLOAD_FILES, MIN_FREE_UPLOAD_BYTES, ArtifactStorageFull,
)

_UPLOAD_ID = re.compile(r"[0-9a-f]{32}\Z")
_DRAFT_LIFETIME = 24 * 60 * 60


def _validate_mov(stream, size: int) -> None:
    # QuickTime recordings can put the movie index after hundreds of MiB of
    # media. Inspect bounded top-level atom headers and seek over the payload.
    offset = 0
    found = set()
    for _ in range(64):
        if offset + 8 > size:
            break
        stream.seek(offset)
        header = stream.read(16)
        length = int.from_bytes(header[:4], "big") or size - offset
        kind = header[4:8]
        prefix = 8
        if length == 1:
            length = int.from_bytes(header[8:16], "big")
            prefix = 16
        if length < prefix or length > size - offset:
            break
        if kind in (b"moov", b"mdat") and length > prefix:
            found.add(kind)
            if len(found) == 2:
                return
        offset += length
    raise ValueError("invalid QuickTime attachment")


class MediaUploads:
    def __init__(self, artifacts):
        self.artifacts = artifacts
        self.queue_instance = getattr(getattr(artifacts, "machine", None), "instance_id", "")

    @property
    def store(self):
        return self.artifacts.store

    def _path(self, entry) -> Path:
        return self.store.root / media_storage_name(entry["id"], entry["filename"])

    def _entry(self, db, identifier: str, owner: str):
        if (not isinstance(identifier, str) or not isinstance(owner, str)
                or not _UPLOAD_ID.fullmatch(identifier) or not OWNER_RE.fullmatch(owner)):
            raise ValueError("invalid attachment identity")
        row = db.execute("SELECT * FROM media_uploads WHERE id=? AND owner=?",
                         (identifier, owner)).fetchone()
        if row is None or (
            row["expires"] <= time.time()
            and (row["scope"] is None
                 or row["queued_by"] is not None and row["queued_by"] != self.queue_instance)
        ):
            raise FileNotFoundError("attachment unavailable")
        return row

    def _open(self, entry, flags=os.O_RDONLY):
        fd = os.open(self._path(entry), flags | os.O_NOFOLLOW | os.O_NONBLOCK)
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.geteuid() or info.st_size > entry["size"]):
            os.close(fd)
            raise ValueError("invalid attachment file")
        return fd, info

    def _describe(self, entry):
        fd, info = self._open(entry)
        os.close(fd)
        return {"upload_id": entry["id"], "offset": info.st_size, "media_type": entry["mime"]}

    def _complete(self, db, row, stream):
        mime = self._media_type(row, stream)
        os.fsync(stream.fileno())
        db.execute("UPDATE media_uploads SET mime=?,expires=? WHERE id=?",
                   (mime, time.time() + _DRAFT_LIFETIME, row["id"]))
        return mime

    def _current_status(self, db, row):
        description = self._describe(row)
        if description["offset"] == row["size"] and row["mime"] is None:
            # Recover a final block written before the MIME transaction committed.
            fd, _ = self._open(row, os.O_RDWR)
            with os.fdopen(fd, "r+b") as stream:
                description["media_type"] = self._complete(db, row, stream)
        return description

    def _prune(self, db, now):
        for row in db.execute("""SELECT * FROM media_uploads WHERE expires<=?
                AND (scope IS NULL OR (queued_by IS NOT NULL AND queued_by<>?))""",
                              (now, self.queue_instance)):
            self._path(row).unlink(missing_ok=True)
            db.execute("DELETE FROM media_uploads WHERE id=?", (row["id"],))
        # Removing an artifact also ends its stable media reference.
        db.execute("""DELETE FROM media_uploads WHERE scope IS NOT NULL AND queued_by IS NULL AND NOT EXISTS (
            SELECT 1 FROM artifacts WHERE identity='media:' || media_uploads.id
        )""")

    def begin(self, owner: str, spec: BeginMediaUpload):
        spec.validate_size()
        if not OWNER_RE.fullmatch(owner):
            raise ValueError("invalid attachment owner")
        now = time.time()
        with self.store.lock, self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._prune(db, now)
            row = db.execute("SELECT * FROM media_uploads WHERE id=?", (spec.upload_id,)).fetchone()
            if row is not None:
                if (row["owner"], row["filename"], row["size"], row["sid"]) != (
                    owner, spec.filename, spec.size, spec.sid,
                ):
                    raise ValueError("conflicting attachment identity")
                return self._current_status(db, row)
            drafts = db.execute("SELECT * FROM media_uploads WHERE scope IS NULL").fetchall()
            reservations = {self._path(draft): draft["size"] for draft in drafts}
            physical = {item: item.lstat().st_size for item in self.store.root.iterdir()
                        if not item.name.startswith("index.sqlite3")}
            projected = physical | reservations
            unwritten = sum(max(0, size - physical.get(path, 0)) for path, size in reservations.items())
            if (len(projected) >= MAX_TOTAL_UPLOAD_FILES
                    or sum(projected.values()) + spec.size > MAX_TOTAL_UPLOAD_BYTES
                    or shutil.disk_usage(self.store.root).free - unwritten - spec.size < MIN_FREE_UPLOAD_BYTES):
                raise ArtifactStorageFull("attachment storage limit")
            db.execute("""INSERT INTO media_uploads (id,owner,filename,size,sid,expires)
                VALUES (?,?,?,?,?,?)""",
                       (spec.upload_id, owner, spec.filename, spec.size, spec.sid, now + _DRAFT_LIFETIME))
            row = self._entry(db, spec.upload_id, owner)
            path = self._path(row)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            os.close(fd)
            try:
                db.commit()
            except BaseException:
                path.unlink(missing_ok=True)
                raise
            return self._describe(row)

    def status(self, owner: str, identifier: str):
        with self.store.lock, self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return self._current_status(db, self._entry(db, identifier, owner))

    def resume_status(self, owner: str, identifier: str):
        with self.store.lock, self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._entry(db, identifier, owner)
            if row["scope"] is not None:
                raise FileNotFoundError("the upload is already attached")
            status = self._current_status(db, row)
        # The upload can only append after the snapshot. Verify its existing
        # prefix using fixed-size block hashes without holding the writer lock.
        digest = hashlib.sha256()
        fd, _ = self._open(row)
        with os.fdopen(fd, "rb") as stream:
            remaining = status["offset"]
            while remaining:
                length = min(remaining, MEDIA_UPLOAD_CHUNK_BYTES)
                block = stream.read(length)
                if len(block) != length:
                    raise OSError("upload prefix changed during verification")
                digest.update(hashlib.sha256(block).digest())
                remaining -= length
        return {**status, "prefix_digest": digest.hexdigest()}

    def cancel(self, owner: str, identifier: str):
        with self.store.lock, self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._entry(db, identifier, owner)
            if row["scope"] is None:
                self._path(row).unlink(missing_ok=True)
                db.execute("DELETE FROM media_uploads WHERE id=?", (identifier,))
        return {}

    def append(self, chunk: MediaUploadChunk, data: bytes):
        if not 0 < len(data) <= MEDIA_UPLOAD_CHUNK_BYTES:
            raise ValueError("invalid upload chunk size")
        with self.store.lock, self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._entry(db, chunk.upload_id, chunk.owner)
            fd, info = self._open(row, os.O_RDWR)
            offset = info.st_size
            mime = row["mime"]
            with os.fdopen(fd, "r+b", buffering=0) as stream:
                if chunk.offset > offset or chunk.offset + len(data) > row["size"]:
                    raise ValueError("unexpected upload offset")
                overlap = min(offset - chunk.offset, len(data))
                if overlap:
                    stream.seek(chunk.offset)
                    if stream.read(overlap) != data[:overlap]:
                        raise ValueError("upload chunk disagrees with received bytes")
                unwritten = len(data) - overlap
                if not unwritten:
                    if offset == row["size"] and mime is None:
                        mime = self._complete(db, row, stream)
                else:
                    if mime is not None:
                        raise ValueError("upload is already complete")
                    try:
                        stream.seek(offset)
                        remaining = memoryview(data)[overlap:]
                        while remaining:
                            written = stream.write(remaining)
                            if not written:
                                raise OSError("attachment write incomplete")
                            remaining = remaining[written:]
                        if offset + unwritten == row["size"]:
                            mime = self._complete(db, row, stream)
                        else:
                            db.execute("UPDATE media_uploads SET expires=? WHERE id=?",
                                       (time.time() + _DRAFT_LIFETIME, chunk.upload_id))
                        db.commit()
                    except BaseException:
                        stream.truncate(offset)
                        raise
                    offset += unwritten
            return {"upload_id": chunk.upload_id, "offset": offset, "media_type": mime}

    def _media_type(self, row, stream):
        suffix = Path(row["filename"]).suffix.lower()
        if suffix == ".mov":
            _validate_mov(stream, row["size"])
            return "video/quicktime"
        stream.seek(0)
        header = stream.read(64)
        if suffix == ".mp4":
            if len(header) < 16 or header[4:8] != b"ftyp":
                raise ValueError("invalid MP4 attachment")
            return "video/mp4"
        if suffix == ".webm":
            media_type = webm_media_type(stream, row["size"])
            if media_type == "audio/webm" and row["size"] > AUDIO_UPLOAD_MAX_BYTES:
                raise ValueError("audio exceeds the 50 MiB upload limit")
            return media_type
        media_type = AUDIO_PREVIEW_MEDIA_TYPES[suffix]
        validate_audio_preview(media_type, header)
        return media_type

    def claim(self, owner: str, scope: str, msg_id: str, files, *, queued=False, replaces=None):
        identifiers = [item["upload_id"] for item in files]
        if len(identifiers) != len(set(identifiers)):
            raise ValueError("duplicate attachment reference")
        with self.store.lock, self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            scope = self.store.canonical_scope(db, scope)
            scope_parts = json.loads(scope)
            rows = []
            for file in files:
                row = self._entry(db, file["upload_id"], owner)
                bound = json.dumps([*scope_parts[:3], row["sid"]])
                if (row["sid"] is not None and self.store.canonical_scope(db, bound) != scope
                        or row["scope"] is not None and self.store.canonical_scope(db, row["scope"]) != scope
                        or file["filename"] != row["filename"] or row["mime"] is None):
                    raise ValueError("attachment belongs to a different or incomplete upload")
                if self._describe(row)["offset"] != row["size"]:
                    raise ValueError("attachment incomplete")
                if (row["queued_by"] == self.queue_instance
                        and row["msg_id"] not in (msg_id, replaces)):
                    raise ValueError("attachment is reserved by another queued message")
                rows.append(row)
            incoming = {self._path(row): row["size"] for row in rows}
            self.store._check_upload_budget(db, scope, incoming, {})
            for row in rows:
                if row["scope"] is not None and row["queued_by"] is None:
                    continue  # The already published artifact can be reused in this session.
                if not queued:
                    self.store._add(db, scope, "media:" + row["id"], row["filename"],
                                    str(self._path(row)), "upload", turn_id=msg_id)
                db.execute("""UPDATE media_uploads SET scope=?,msg_id=?,queued_by=?,expires=?
                    WHERE id=?""", (scope, msg_id, self.queue_instance if queued else None,
                                    time.time() + _DRAFT_LIFETIME, row["id"]))
            return [(str(self._path(row).resolve(strict=True)), self._file_meta(row)) for row in rows]

    def release_queued(self, owner: str, scope: str, msg_id: str, identifiers: list[str]):
        with self.store.lock, self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            scope = self.store.canonical_scope(db, scope)
            released = []
            for identifier in identifiers:
                row = db.execute("""SELECT * FROM media_uploads
                    WHERE id=? AND owner=? AND msg_id=? AND queued_by=?""",
                                 (identifier, owner, msg_id, self.queue_instance)).fetchone()
                if row is not None and self.store.canonical_scope(db, row["scope"]) == scope:
                    db.execute("""UPDATE media_uploads SET scope=NULL,msg_id=NULL,queued_by=NULL,
                        expires=0 WHERE id=?""", (identifier,))
                    released.append(identifier)
            if released:
                # Release the reservation before unlinking. A crash here leaves
                # an expired draft for the regular prune pass to finish.
                db.commit()
                db.execute("BEGIN IMMEDIATE")
                for identifier in released:
                    row = db.execute("""SELECT * FROM media_uploads
                        WHERE id=? AND owner=? AND scope IS NULL AND expires=0""",
                                     (identifier, owner)).fetchone()
                    if row is not None:
                        self._path(row).unlink(missing_ok=True)
                        db.execute("DELETE FROM media_uploads WHERE id=?", (identifier,))

    def prune(self):
        with self.store.lock, self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._prune(db, time.time())

    @staticmethod
    def _file_meta(row):
        return {"filename": row["filename"], "media_id": row["id"],
                "media_type": row["mime"], "size": row["size"]}

    def history_files(self, scope: str, identifiers: list[str]):
        with self.store.connect() as db:
            scope = self.store.canonical_scope(db, scope)
            results = []
            for identifier in identifiers:
                row = db.execute("""SELECT * FROM media_uploads WHERE id=? AND scope IS NOT NULL
                    AND queued_by IS NULL AND mime IS NOT NULL""",
                                 (identifier,)).fetchone()
                if row is not None and self.store.canonical_scope(db, row["scope"]) == scope:
                    results.append(self._file_meta(row))
            return results

    def open(self, identifier: str, owner: str):
        with self.store.connect() as db:
            row = self._entry(db, identifier, owner)
            if row["mime"] is None:
                raise FileNotFoundError("attachment incomplete")
            fd, info = self._open(row)
            if info.st_size != row["size"]:
                os.close(fd)
                raise FileNotFoundError("attachment incomplete")
            return os.fdopen(fd, "rb"), info, row["mime"]
