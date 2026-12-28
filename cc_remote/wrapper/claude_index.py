"""Structural Claude transcript facts. Neither prompts nor plan bodies go to SQLite."""
from __future__ import annotations

import hashlib
import json
import re
import tempfile
from typing import BinaryIO

from cc_remote.wrapper.claude_compaction import compact_metadata, manual_compact_prompt
from cc_remote.wrapper.claude_plans import PLAN_TOOLS

# Bound a scan by the size of the structure, independent of an inline image,
# tool output or file body. The full byte range remains addressable on disk.
_CHUNK = 128 * 1024
_MAX_STRUCTURE = 2 * 1024 * 1024
# Kept from each further inline blob once a record's view has grown this large.
_BLOB_PREFIX = 1024
_BLOB_BUDGET = _MAX_STRUCTURE // 4
_B64 = b"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+/="
_STRING = re.compile(rb'"|\\(?:u[0-9a-fA-F]{4}|["\\/bfnrt])|\\|[\x00-\x1f]')
# Tool schemas are open-ended. Keep identifiers and routing fields exact;
# other strings (including array elements) need only a prefix for indexing.
_IDENTITY_VALUE = re.compile(
    rb'"(?:uuid|parentUuid|logicalParentUuid|source_uuid|leafUuid|type|subtype|role|kind|'
    rb'id|name|tool_use_id|sourceToolAssistantUUID|parentToolUseID|parent_tool_use_id|'
    rb'teamName|agentId|trigger)"\s*:\s*$'
)


class IndexLimit(ValueError):
    """A partial projection must not be published as an authoritative page."""


class QueueContent:
    """Evidence for a top-level content string, independent of the shortened view."""

    _tag = "<task-notification>"

    def __init__(self):
        self._digest = None

    def start(self):
        # Like json.loads, retain only the last value if a key repeats.
        self._digest = hashlib.sha256()
        self._length = 0
        self._prefix = ""

    def update(self, text: str):
        if len(self._prefix) < len(self._tag):
            part = text if self._prefix else text.lstrip()
            self._prefix = (self._prefix + part)[:len(self._tag)]
        self._length += len(text)
        self._digest.update(text.encode("utf-8", "surrogatepass"))

    def fingerprint(self, content: object) -> tuple[int, str] | None:
        if not isinstance(content, str):
            return None
        if self._digest is None:
            # Small records bypass the chunk scanner.
            if not content.lstrip().startswith(self._tag):
                return None
            self.start()
            self.update(content)
        if self._prefix == self._tag:
            return self._length, self._digest.hexdigest()
        return None


def index_line(source: BinaryIO, limit: int, digest=None, queue: QueueContent | None = None,
               *, preview_chars: int | None = None) -> bytes:
    """Read one JSONL record, eliding only interiors of huge payload strings.

    The caller uses tell() for the actual byte count. Only metadata consumers
    may use this view, except for explicitly projected tool receipts.
    Split escapes and UTF-8 sequences stay in one piece.
    """
    part = source.readline(min(limit, _CHUNK))
    if digest is not None:
        digest.update(part)
    if part.endswith(b"\n") or len(part) < _CHUNK or len(part) == limit:
        return part
    out = bytearray()
    quoted = False
    payload_start = None
    depth = 0
    content_key_end = None
    capture = False
    start = 0

    remaining = None

    def append(data):
        nonlocal depth, remaining
        if not quoted and queue is not None:
            depth += data.count(b"{") + data.count(b"[") - data.count(b"}") - data.count(b"]")
        if capture and data and queue is not None:
            # Decode before eliding. An unterminated final string is left
            # for the caller's partial-record check.
            queue.update(json.loads(b'"' + data + b'"'))
        if remaining is not None and data:
            # A wire preview counts decoded characters. A byte-only cut can
            # hide the end of a Chinese prefix written with Unicode escapes.
            if not remaining:
                return
            text = json.loads(b'"' + data + b'"')
            if len(text) > remaining:
                data = json.dumps(text[:remaining], ensure_ascii=False)[1:-1].encode("utf-8")
            remaining = max(0, remaining - len(text))
            out.extend(data)
        elif payload_start is None:
            out.extend(data)
        else:
            # Nothing reads images from this view, and a message carrying a
            # dozen of them must not exceed the structure budget.
            keep = _CHUNK
            if len(out) > _BLOB_BUDGET and not data.translate(None, _B64):
                keep = _BLOB_PREFIX
                data = data[:keep]
            if len(out) - payload_start < keep:
                out.extend(data)

    while part:
        limit -= len(part)
        last = not limit or part.endswith(b"\n")
        end = len(part)
        if not last:
            # Keep an incomplete JSON escape or UTF-8 character for the next chunk.
            while end and part[end - 1] >= 128 and part[end - 1] < 192:
                end -= 1
            if end and part[end - 1] >= 192:
                end -= 1
        pos = 0
        # Inline base64 spans hundreds of chunks with no JSON delimiters.
        # Scan those chunks in native code instead of matching every byte.
        fast = quoted and payload_start is not None and not part.translate(None, _B64)
        for token in (() if fast else _STRING.finditer(part, 0, end)):
            at = token.start()
            # Keep both halves of an escaped surrogate pair together so
            # decoding pieces counts one character, exactly like json.loads.
            if not last and end - at < 12 and (
                (token[0] == b"\\" and end - at < 6)
                or re.fullmatch(rb"\\u[dD][89aAbB]..", token[0])
            ):
                end = at
                break
            if token[0] == b'"':
                append(part[pos:at])
                if quoted:
                    out.append(34)
                    capture = False
                    content_key_end = None
                    # Each key character can also be a six-byte Unicode escape.
                    if depth == 1 and len(out) - start <= 2 + 6 * len("content"):
                        key = out[start:]
                        if key == b'"content"' or (b"\\" in key and json.loads(key) == "content"):
                            content_key_end = len(out)
                    payload_start = None
                    remaining = None
                else:
                    # Key order is arbitrary. Only the root content can be
                    # enqueue evidence, even if a nested payload uses the same key.
                    capture = (depth == 1 and content_key_end is not None
                               and out[content_key_end:].strip() == b":")
                    if capture and queue is not None:
                        queue.start()
                    start = len(out)
                    if not _IDENTITY_VALUE.search(out, max(0, start - 96)):
                        payload_start = start
                        remaining = preview_chars
                    out.append(34)
                quoted = not quoted
                pos = token.end()
            elif quoted and (token[0] == b"\\" or token[0][0] < 32):
                raise ValueError("invalid string in Claude record")
        if last and quoted:
            capture = False
        append(part[pos:end])
        if len(out) > _MAX_STRUCTURE:
            raise IndexLimit("Claude record metadata exceeds the scan budget")
        if last:
            break
        rest = source.readline(min(limit, _CHUNK))
        if digest is not None:
            digest.update(rest)
        if not rest:
            out.extend(part[end:])
            break
        part = part[end:] + rest
        limit += len(part) - len(rest)
    return bytes(out)


# A transcript this large is verified in pieces: one append must not reread it all.
CHUNKED_PREFIX_ABOVE = 64 * 1024 * 1024
PREFIX_CHUNK = 8 * 1024 * 1024
_CHUNKED = "c1:"


class ChunkedDigest:
    """hashlib-shaped digest that keeps one SHA-256 per PREFIX_CHUNK."""
    def __init__(self, chunks: tuple[str, ...] = (), tail=None, filled: int = 0):
        self.chunks, self.filled = chunks, filled
        self.tail = tail if tail is not None else hashlib.sha256()

    def update(self, data) -> None:
        view = memoryview(data)
        while view:
            piece = view[:PREFIX_CHUNK - self.filled]
            self.tail.update(piece)
            self.filled += len(piece)
            view = view[len(piece):]
            if self.filled == PREFIX_CHUNK:
                self.chunks += (self.tail.hexdigest(),)
                self.tail, self.filled = hashlib.sha256(), 0

    def copy(self) -> "ChunkedDigest":
        return ChunkedDigest(self.chunks, self.tail.copy(), self.filled)

    def hexdigest(self) -> str:
        return _CHUNKED + "".join(self.chunks) + (self.tail.hexdigest() if self.filled else "")


def new_prefix_digest(size: int):
    return ChunkedDigest() if size > CHUNKED_PREFIX_ABOVE else hashlib.sha256()


def _feed(source: BinaryIO, offset: int, size: int, *digests) -> None:
    source.seek(offset)
    while size:
        chunk = source.read(min(size, 512 * 1024))
        if not chunk:
            raise OSError("Claude transcript shortened during index verification")
        for digest in digests:
            digest.update(chunk)
        size -= len(chunk)


def verify_prefix(source: BinaryIO, size: int, stored: str, turn: int):
    """Digest positioned at ``size`` if the indexed bytes still match, else None.

    A large prefix rereads only its partial tail, its last whole chunk (where
    the CLI rewrites) and one more chunk chosen by ``turn``, so an edit deep
    inside is found by a later refresh instead of costing a full read each time.
    """
    if not stored.startswith(_CHUNKED):
        if size <= CHUNKED_PREFIX_ABOVE:
            digest = prefix_digest(source, size)
            return digest if digest.hexdigest() == stored else None
        # Saved before chunking: check it whole once and convert on the way.
        whole, chunked = hashlib.sha256(), ChunkedDigest()
        _feed(source, 0, size, whole, chunked)
        return chunked if whole.hexdigest() == stored else None
    saved = tuple(stored[at:at + 64] for at in range(len(_CHUNKED), len(stored), 64))
    full, rest = divmod(size, PREFIX_CHUNK)
    if len(saved) != full + bool(rest):
        return None
    for index in {full - 1, turn % full} if full else ():
        digest = hashlib.sha256()
        _feed(source, index * PREFIX_CHUNK, PREFIX_CHUNK, digest)
        if digest.hexdigest() != saved[index]:
            return None
    tail = hashlib.sha256()
    _feed(source, full * PREFIX_CHUNK, rest, tail)
    if rest and tail.hexdigest() != saved[full]:
        return None
    return ChunkedDigest(saved[:full], tail, rest)


def whole_chunks(stored: str, size: int) -> int:
    """Whole chunks a rotation must cover to see all of a chunked prefix."""
    return size // PREFIX_CHUNK if stored.startswith(_CHUNKED) else 0


def unverified_chunks(stored: str, size: int) -> int:
    """Whole chunks still unchecked after one ``verify_prefix`` of ``stored``."""
    return max(whole_chunks(stored, size) - 1, 0)


def verify_chunk(source: BinaryIO, size: int, stored: str, turn: int) -> bool:
    """Check the one whole chunk of a chunked prefix that ``turn`` selects."""
    index = turn % (size // PREFIX_CHUNK)
    start = len(_CHUNKED) + 64 * index
    digest = hashlib.sha256()
    _feed(source, index * PREFIX_CHUNK, PREFIX_CHUNK, digest)
    return digest.hexdigest() == stored[start:start + 64]


def prefix_digest(source: BinaryIO, size: int):
    """Verify even a rewrite in the middle followed by a same-inode append."""
    digest = hashlib.sha256()
    source.seek(0)
    while size:
        chunk = source.read(min(size, 512 * 1024))
        if not chunk:
            raise OSError("Claude transcript shortened during index verification")
        digest.update(chunk)
        size -= len(chunk)
    return digest


class PendingRows:
    """Stage metadata outside the WAL write transaction, spilling only facts."""
    def __init__(self):
        self.file = tempfile.SpooledTemporaryFile(max_size=256 * 1024)

    def append(self, row):
        self.file.write(json.dumps(row, separators=(",", ":")).encode() + b"\n")

    def __bool__(self):
        return bool(self.file.tell())

    def __iter__(self):
        self.file.seek(0)
        decode = json.JSONDecoder().decode
        return (decode(line.decode()) for line in self.file)


TEAM = 1
META = 2
CHILD = 4
PLAN = 8
RECEIPT = 16
COMMAND = 32
MANUAL = 64
IMAGE_RECEIPT = 128
PLAN_ROWS = PLAN | RECEIPT
NEED_WALK = TEAM | CHILD | COMMAND | MANUAL


def row_facts(row):
    flags = TEAM if row.get("teamName") else 0
    if row.get("isMeta"):
        flags |= META
    if row.get("parentToolUseID") or row.get("parent_tool_use_id"):
        flags |= CHILD
    if (row.get("type") == "system" and row.get("subtype") == "compact_boundary"
            and compact_metadata(row).get("trigger") != "auto"):
        flags |= MANUAL
    msg = row.get("message")
    if not isinstance(msg, dict):
        return flags, None, None
    mid = msg.get("id")
    batch = None
    if row.get("type") == "assistant" and isinstance(mid, str) and mid:
        batch = hashlib.sha256(json.dumps([row.get("agentId"), mid]).encode()).digest()
    blocks = msg.get("content")
    if row.get("type") == "user" and manual_compact_prompt(blocks):
        flags |= COMMAND
    calls = []
    results = []
    plans = []
    if isinstance(blocks, list):
        for block in blocks:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind in ("tool_use", "server_tool_use") and isinstance(block.get("id"), str):
                calls.append(block["id"])
                if str(block.get("name")).lower() in PLAN_TOOLS:
                    flags |= PLAN
                    plans.append(block["id"])
            if isinstance(kind, str) and (kind == "tool_result" or kind.endswith("_tool_result")):
                key = block.get("tool_use_id")
                if isinstance(key, str):
                    flags |= RECEIPT
                    results.append(key)
                    payload = block.get("content")
                    if (row.get("type") == "user" and len(blocks) == 1
                            and not block.get("is_error") and isinstance(payload, list)
                            and len(payload) == 1 and isinstance(payload[0], dict)
                            and payload[0].get("type") == "image"):
                        flags |= IMAGE_RECEIPT
    links = None
    if calls or results:
        links = json.dumps([calls, results, row.get("sourceToolAssistantUUID"), plans],
                           separators=(",", ":"))
        if len(links) > 64 * 1024:
            raise IndexLimit("too many tool links in Claude record")
    return flags, batch.hex() if batch else None, links


_KEY = "source_path=? AND source_device=? AND source_inode=?"
_STEP = 8192
_MAX_WINDOW_ROWS = 4096
# index_line keeps up to two chunks of a long string for the UI prefix.
RESULT_PREVIEW_BYTES = 2 * _CHUNK


def needs_window(path: str, size: int, byte_limit: int) -> bool:
    """Gate whole-file readers by object count as well as source bytes.

    Only run on a cache miss. Check at most the direct-read budget and
    never allocate one Python object per line for this decision.
    """
    if size > byte_limit:
        return True
    if size < _MAX_WINDOW_ROWS:
        return False
    count = 0
    try:
        with open(path, "rb") as source:
            while size > 0:
                chunk = source.read(min(size, _CHUNK))
                if not chunk:
                    return True
                size -= len(chunk)
                count += chunk.count(b"\n")
                if count >= _MAX_WINDOW_ROWS:
                    return True
    except OSError:
        return True
    return False


class ClaudeWindow:
    """One snapshot, shared ordering for summary, cursor and plan projections.

    Keep only rowids and positions in SQLite's file-backed temp database.
    Negative positions increase towards the present. Gaps reserve space for
    verified siblings of split assistant messages. Never fetch the whole graph.
    """

    def __init__(self, db, source, key, size, linear):
        self.db = db
        self.source = source
        self.key = key
        self.size = size
        self.linear = linear
        self.gap = False
        if linear:
            # Every parent was the immediately preceding UUID, including
            # compaction edges. Physical offsets already ARE the order.
            if not self._last("1"):
                raise IndexLimit("missing Claude transcript head")
            db.execute("CREATE TEMP TABLE scope(path,dev,ino,lim)")
            db.execute("INSERT INTO scope VALUES (?,?,?,?)", (*key, size))
            db.execute("""
                CREATE TEMP VIEW active AS
                SELECT source_offset AS pos, rowid AS rid, * FROM claude_compact_records
                WHERE (source_path,source_device,source_inode)=(SELECT path,dev,ino FROM scope)
                  AND source_offset+record_bytes <= (SELECT lim FROM scope)
            """)
        else:
            self._build_order()

    def _last(self, predicate):
        return self.db.execute(f"""
            SELECT rowid FROM claude_compact_records
            WHERE {_KEY} AND source_offset+record_bytes<=?
              AND is_sidechain IS NOT 1 AND ({predicate})
            ORDER BY source_offset DESC LIMIT 1
        """, (*self.key, self.size)).fetchone()

    def _walk(self, tip):
        # A repeated rowid violates UNIQUE and aborts the read (cycle). Never
        # treat an arbitrary prefix of a broken walk as the whole session.
        self.db.execute(f"""
            WITH RECURSIVE parents(pos, rid) AS (
                SELECT 0, ?
                UNION ALL
                SELECT pos - {_STEP}, p.rowid
                FROM parents
                JOIN claude_compact_records r ON r.rowid=parents.rid
                JOIN claude_compact_records p
                  ON p.source_path=r.source_path AND p.source_device=r.source_device
                 AND p.source_inode=r.source_inode AND p.uuid=(
                    CASE WHEN r.row_type='system' AND r.subtype='compact_boundary'
                         THEN r.logical_parent_uuid ELSE r.parent_uuid END)
                 AND p.source_offset+p.record_bytes<=?
            )
            INSERT INTO spine SELECT pos, rid FROM parents
        """, (tip, self.size))

    def _build_order(self):
        db = self.db
        db.execute("CREATE TEMP TABLE spine(pos INTEGER PRIMARY KEY, rid INTEGER UNIQUE)")
        # A detached progress note, a teammate or an isMeta record can
        # arrive after the last main reply. Keep the internal tail only
        # when it actually descends from the current main conversation.
        tip = self._last("1")
        if tip is None:
            raise IndexLimit("missing Claude transcript head")
        main = self._last(f"""
            (flags & {TEAM | META | CHILD})=0 AND
            (row_type IN ('user','assistant') OR visible_user=1 OR
             (row_type='system' AND subtype IN ('compact_boundary','cc_remote_rewind_anchor')))
        """)
        self._walk(tip[0])
        if main and not db.execute("SELECT 1 FROM spine WHERE rid=?", (main[0],)).fetchone():
            db.execute("DELETE FROM spine")
            self._walk(main[0])
        db.execute(f"""
            CREATE TEMP VIEW active AS
              SELECT s.pos, s.rid, r.* FROM spine s
              CROSS JOIN claude_compact_records r ON r.rowid=s.rid
              WHERE r.is_sidechain IS NOT 1 AND (r.flags & {TEAM})=0
        """)
        oldest = db.execute("""
            SELECT CASE WHEN r.row_type='system' AND r.subtype='compact_boundary'
                        THEN r.logical_parent_uuid ELSE r.parent_uuid END
            FROM spine s JOIN claude_compact_records r ON r.rowid=s.rid
            ORDER BY s.pos LIMIT 1
        """).fetchone()
        self.gap = bool(oldest and oldest[0])
        self._restore_batches()

    def has_boundary(self):
        # Children of a native rewind attach to its *target*, not the
        # synthetic anchor. Keep the active ancestry even after /model
        # or a fresh prompt. The SDK can still select the abandoned leaf.
        if self._last("row_type='system' AND subtype='cc_remote_rewind_anchor'"):
            return True
        if self.linear:
            return self._last("row_type='system' AND subtype='compact_boundary'") is not None
        # Compaction is branch-local. An invisible team boundary can
        # redirect ancestry only if the conversation actually crossed it.
        return self.db.execute("""
            SELECT 1 FROM spine s JOIN claude_compact_records r ON r.rowid=s.rid
            WHERE r.row_type='system' AND r.subtype='compact_boundary' LIMIT 1
        """).fetchone() is not None

    def __contains__(self, notification):
        return self.db.execute(f"""
            SELECT 1 FROM claude_compact_queue WHERE {_KEY}
              AND content_length=? AND content_sha256=? AND source_end<=?
        """, (*self.key, *notification, self.size)).fetchone() is not None

    def next_cursor(self, current):
        row = self.db.execute("""
            SELECT public_user_id FROM active WHERE visible_user=1 AND
              pos > (SELECT pos FROM active WHERE public_user_id=? AND visible_user=1)
            ORDER BY pos LIMIT 1
        """, (current,)).fetchone()
        return row[0] if row else None

    def _independent_starts(self, edges):
        """Keep candidate starts outside all earlier spans, in input order.

        A late receipt extends the span of its call. An unanswered call
        alone has no open-ended lifetime. Store only structural facts.
        """
        self.db.execute("""
            CREATE TEMP TABLE IF NOT EXISTS turn_spans(
                key TEXT PRIMARY KEY, first_pos INTEGER, last_pos INTEGER, candidate INTEGER
            ) WITHOUT ROWID
        """)
        self.db.execute("DELETE FROM turn_spans")
        self.db.executemany("""
            INSERT INTO turn_spans VALUES(?1,?2,?2,?3)
            ON CONFLICT(key) DO UPDATE SET
                last_pos=excluded.last_pos, candidate=candidate OR excluded.candidate
        """, edges)
        through = None
        for pos, last, candidate in self.db.execute("""
            SELECT first_pos, MAX(last_pos), MAX(candidate) FROM turn_spans
            GROUP BY first_pos ORDER BY first_pos
        """):
            if candidate and (through is None or pos > through):
                yield pos
            through = last if through is None else max(through, last)

    def _turn_edges(self, start, end):
        # message.id can resume after a receipt or recur in a later reply.
        # Group only consecutive fragments, including any leading narration.
        # Tool IDs still span the entire turn, even across those boundaries.
        previous = reply = None
        for pos, batch, links in self.db.execute(
            "SELECT pos,batch,links FROM active WHERE pos>? AND pos<? "
            "AND (batch IS NOT NULL OR links IS NOT NULL) ORDER BY pos", (start, end)
        ):
            calls, results = json.loads(links)[:2] if links else ([], [])
            if batch:
                if batch != previous:
                    reply = f"reply:{pos}"
                yield reply, pos, bool(calls)
            previous = batch
            for key in calls:
                yield "tool:" + key, pos, not batch
            for key in results:
                yield "tool:" + key, pos, False

    def _turn_groups(self, start, end):
        # Keep introductory text with the first call and the final answer
        # with the last one. Only the prompt is repeated across parts.
        boundaries = self._independent_starts(self._turn_edges(start, end))
        next(boundaries, None)
        boundary = next(boundaries, end)
        first, count, fixed, previews = start, 0, 0, 0
        for pos, kind, size, flags in self.db.execute(
            "SELECT pos,row_type,record_bytes,flags FROM active "
            "WHERE pos>? AND pos<? ORDER BY pos", (start, end)
        ):
            if pos == boundary:
                yield first, count, fixed, previews
                first, count, fixed, previews = pos, 0, 0, 0
                boundary = next(boundaries, end)
            count += 1
            if flags & IMAGE_RECEIPT:
                size = min(size, 4096)
            elif kind == "user" and flags & RECEIPT and size > RESULT_PREVIEW_BYTES:
                # A scheduling estimate only. The reader charges actual bytes
                # for all the previews in each selected parallel receipt.
                previews += RESULT_PREVIEW_BYTES
                continue
            fixed += size
        yield first, count, fixed, previews

    def _turn_parts(self, start, end, budget, part):
        """Pack complete groups, never reading payloads to decide a cut."""
        cuts = [start]
        anchor_bytes = self.db.execute(
            "SELECT record_bytes FROM active WHERE pos=?", (start,)
        ).fetchone()[0]
        used, count = anchor_bytes, 1
        target = min(budget // 2, 4 << 20)
        for pos, rows, fixed, previews in self._turn_groups(start, end):
            if pos != start and (count >= 1024 or used >= target
                                 or count + rows > _MAX_WINDOW_ROWS
                                 or used + fixed + previews > budget):
                cuts.append(pos)
                used, count = anchor_bytes, 1
            count += rows
            if count > _MAX_WINDOW_ROWS or used + fixed > budget:
                raise IndexLimit("indivisible Claude process group exceeds read budget")
            used += fixed + previews
        self.parts = len(cuts)
        self.part = self.parts - 1 if part is None else part
        if not 0 <= self.part < self.parts:
            raise IndexLimit("unknown Claude detail part")
        cuts.append(end)
        return self.db.execute(
            "SELECT * FROM active WHERE pos=? OR (pos>=? AND pos<?) ORDER BY pos",
            (start, cuts[self.part], cuts[self.part + 1]),
        ).fetchall()

    def page(self, before, limit, budget, soft=None, lazy_images=False, *, project=False, part=None):
        """Return the newest whole turns that fit. Never skip the newest one."""
        self.parts = 1
        self.part = 0
        self.projected = False
        end = 1 << 62
        if before is not None:
            boundary = self.db.execute(
                "SELECT pos FROM active WHERE visible_user=1 AND public_user_id=?", (before,)
            ).fetchone()
            if not boundary:
                raise IndexLimit("unknown Claude history cursor")
            end = boundary[0]
        count = min(200, max(1, int(limit)))
        users = self.db.execute("""
            SELECT pos,public_user_id FROM active WHERE visible_user=1 AND pos<?
            ORDER BY pos DESC LIMIT ?
        """, (end, count + 1)).fetchall()
        if not users and before is not None:
            return [], False, None
        start = users[count - 1][0] if len(users) > count else -(1 << 62)
        selected = []
        used = retained = 0
        complete = 0
        oldest = None
        for row in self.db.execute(
            "SELECT * FROM active WHERE pos>=? AND pos<? ORDER BY pos DESC", (start, end)
        ):
            size = row["record_bytes"]
            used += size
            # Soft page limits still count original bytes. Within one giant
            # turn the reader can validate one image at a time, retaining a
            # small reference only. Never relax the bound for text or input.
            retained += (min(size, 4096) if lazy_images and row["flags"] & IMAGE_RECEIPT
                         and size <= 9 * 1024 * 1024 else size)
            if (len(selected) >= _MAX_WINDOW_ROWS or retained > budget
                    or used > 256 * 1024 * 1024
                    or (soft is not None and used > soft and complete)):
                if not complete:
                    if project and users:
                        self.projected = True
                        start, cursor = users[0]
                        selected.clear()
                        return self._turn_parts(start, end, budget, part), len(users) > 1, cursor
                    raise IndexLimit("single Claude turn exceeds read budget")
                return list(reversed(selected[:complete])), True, oldest
            selected.append(row)
            if row["visible_user"]:
                complete = len(selected)
                oldest = row["public_user_id"]
        if not users and not any(r["row_type"] == "assistant" or
                                 r["subtype"] == "cc_remote_rewind_anchor" for r in selected):
            if selected and all(r["flags"] & META for r in selected):
                return [], False, None
            raise IndexLimit("missing user and assistant records")
        return list(reversed(selected)), len(users) > count, oldest

    def team_plan_calls(self, candidates):
        """Identify obsolete plan calls from pre-v2 projections without reading bodies."""
        if not candidates:
            return frozenset()
        team, other = set(), set()
        for flags, links in self.db.execute(f"""
            SELECT flags, links FROM claude_compact_records
            WHERE {_KEY} AND source_offset+record_bytes<=? AND row_type='assistant'
              AND (flags & {PLAN})!=0
        """, (*self.key, self.size)):
            ids = candidates.intersection(json.loads(links)[3])
            (team if flags & TEAM else other).update(ids)
        return frozenset(team - other)

    def plan_rows(self):
        """Read only active root calls and matching receipts in transcript order."""
        pending = {}
        for row in self.db.execute(f"""
            SELECT * FROM active WHERE (flags & {PLAN_ROWS}) != 0
                AND (flags & {CHILD | META})=0 ORDER BY pos
        """):
            _, receipts, _, calls = json.loads(row["links"])
            needed = pending.keys() & set(receipts)
            if row["flags"] & PLAN:
                for call in calls:
                    pending[call] = None
                    if len(pending) > 256:
                        del pending[next(iter(pending))]
            elif not needed:
                continue
            for key in needed:
                pending.pop(key, None)
            yield row, needed

    def _restore_batches(self):
        # A split can leave the selected chain at an assistant block or
        # at a user receipt. A receipt has no batch ID of its own.
        candidates = self.db.execute(f"""
            WITH branched AS (
                SELECT DISTINCT CASE WHEN r.flags & {TEAM} THEN (
                    SELECT batch FROM active WHERE pos<=s.pos AND batch IS NOT NULL
                    ORDER BY pos DESC LIMIT 1
                ) ELSE coalesce(p.batch, r.batch) END AS batch
                FROM claude_compact_records r
                JOIN claude_compact_records p ON p.source_path=r.source_path
                    AND p.source_device=r.source_device AND p.source_inode=r.source_inode
                    AND p.uuid=r.parent_uuid
                JOIN spine s ON s.rid=p.rowid
                WHERE r.source_path=? AND r.source_device=? AND r.source_inode=?
                  AND r.source_offset+r.record_bytes<=?
                  AND ((p.batch IS NOT NULL AND (r.batch=p.batch OR (r.flags & {RECEIPT | TEAM})!=0))
                    OR ((p.flags & {RECEIPT})!=0 AND (r.batch IS NOT NULL OR (r.flags & {TEAM})!=0)))
                  AND NOT EXISTS (SELECT 1 FROM spine a WHERE a.rid=r.rowid)
            )
            SELECT p.batch, p.source_offset FROM spine s
            JOIN claude_compact_records p ON p.rowid=s.rid
            LEFT JOIN spine prev ON prev.pos=s.pos-{_STEP}
            LEFT JOIN claude_compact_records q ON q.rowid=prev.rid
            WHERE p.batch IN branched AND p.batch IS NOT q.batch
            ORDER BY p.source_offset
        """, (*self.key, self.size))
        covered = -1
        for batch, offset in candidates:
            if offset > covered:
                covered = self._restore_batch(batch, offset)

    def _batch_rows(self, batch, offset):
        for r in self.db.execute("""
            SELECT r.rowid AS rid, s.pos, r.* FROM claude_compact_records r
            LEFT JOIN spine s ON s.rid=r.rowid
            WHERE r.source_path=? AND r.source_device=? AND r.source_inode=?
              AND r.source_offset>=? AND r.source_offset+r.record_bytes<=?
            ORDER BY r.source_offset
        """, (*self.key, offset, self.size)):
            if (r["pos"] is not None and r["batch"] != batch
                    and not (r["row_type"] == "user" and r["flags"] & RECEIPT)
                    and not r["flags"] & TEAM):
                break
            yield r

    def _batch_edges(self, batch, offset):
        # A continuation on the selected spine may start a new group after
        # a receipt. All other parent edges and shared tool IDs must stay
        # together, including siblings whose results arrive out of order.
        receipt = None
        for row in self._batch_rows(batch, offset):
            pos, parent = row["source_offset"], row["parent_uuid"]
            yield "node:" + row["uuid"], pos, False
            if (row["pos"] is not None and row["batch"] == batch
                    and receipt is not None and parent == receipt):
                # A child can precede its parent after a transcript rewrite.
                # Mark this position, never the first mention of the UUID.
                yield f"cut:{pos}", pos, True
            elif parent:
                yield "node:" + parent, pos, False
            if row["links"]:
                calls, results = json.loads(row["links"])[:2]
                for key in calls + results:
                    yield "tool:" + key, pos, False
            if row["pos"] is not None:
                receipt = (row["uuid"] if row["row_type"] == "user"
                           and row["flags"] & RECEIPT else None)

    def _batch_groups(self, batch, offset):
        # Keep the single-pass path for ordinary batches. Only rescan if a
        # reused message ID would exhaust the bounded sibling verifier.
        for split in (False, True):
            group, total = [], 0
            cuts = self._independent_starts(self._batch_edges(batch, offset)) if split else iter(())
            boundary = next(cuts, None)
            for row in self._batch_rows(batch, offset):
                if row["source_offset"] == boundary:
                    yield group
                    group, total = [], 0
                    boundary = next(cuts, None)
                total += 384 + len(row["uuid"]) + len(row["parent_uuid"] or "") + len(row["links"] or "")
                if total > _MAX_STRUCTURE or len(group) >= _STEP - 1:
                    if split:
                        raise IndexLimit("Claude tool batch exceeds index budget")
                    break
                group.append(row)
            else:
                if group:
                    yield group
                return

    def _restore_batch(self, batch, offset):
        extra = None
        for group in self._batch_groups(batch, offset):
            offset = group[-1]["source_offset"]
            # Cutting a chain must not turn an ambiguous or foreign receipt
            # into a trusted parent for the next group.
            if extra is not None and group[0]["parent_uuid"] not in extra:
                extra = set()
                continue
            extra = _batch_siblings(group, batch)
            anchor = None
            for r in group:
                if r["pos"] is not None:
                    anchor = r["pos"]
                elif r["uuid"] in extra and anchor is not None:
                    anchor += 1
                    self.db.execute("INSERT INTO spine VALUES (?,?)", (anchor, r["rid"]))
        return offset


def _batch_siblings(rows, batch):
    """Prove ownership across an entire API message before adding any siblings.

    A tool may have multiple receipts and one receipt may cover multiple
    tools. A tool block and the receipts covering it are indivisible. Text
    between verified blocks belongs with them, a competing branch does not.
    """
    nodes = {}
    owners = {}
    mentions = {}
    children = {}
    bridges = {}
    for row in rows:
        uid, parent = row["uuid"], row["parent_uuid"]
        if row["is_sidechain"] or row["flags"] & CHILD:
            continue
        # A teammate can sit between two fragments of the same reply.
        # Preserve its edge only. It cannot own calls, prove receipts,
        # or connect an unrelated branch to this batch.
        parent = bridges.get(parent, parent)
        if row is not rows[0] and parent not in nodes:
            continue
        if row["flags"] & TEAM:
            # A different API message can interleave an unrelated team
            # note. A team-owned fragment of this very batch, or a tool
            # edge, must still exclude its dependent subtree.
            note = row["row_type"] == "user" or (row["batch"] and row["batch"] != batch)
            if note and not row["links"] and not row["flags"] & (META | COMMAND):
                bridges[uid] = parent
            continue
        if row["flags"] & META:
            continue
        calls, results, source, _ = json.loads(row["links"]) if row["links"] else ([], [], None, [])
        assistant = row["batch"] == batch
        if not assistant and (row["row_type"] != "user" or not results or calls):
            continue
        # Server tools can return in the same block as the call. Every
        # other result must point to a previously encountered owner.
        if any((key not in owners and key not in calls)
               or (source and source != owners.get(key, uid)) for key in results):
            continue
        nodes[uid] = (parent, calls, results)
        if assistant:
            children.setdefault(parent, []).append(uid)
        for key in calls:
            if key in owners:
                return set()
            owners[key] = uid
        for key in results:
            mentions.setdefault(key, []).append(uid)

    verified = {uid for uid, (_, calls, _) in nodes.items()
                if calls and all(len(mentions.get(key, ())) == 1 for key in calls)}
    # A receipt is an edge only if ALL of its owners have complete,
    # unambiguous coverage. Prune dependent blocks and shared receipts
    # together. The set can only shrink, within the bounded batch.
    while True:
        reachable = set()
        for uid, (parent, calls, results) in nodes.items():
            if parent in nodes and parent not in reachable:
                continue
            if results and ((calls and uid not in verified)
                            or any(owners[key] not in verified for key in results)):
                continue
            reachable.add(uid)
        remaining = {uid for uid in verified if uid in reachable and
                     all(mentions[key][0] in reachable for key in nodes[uid][1])}
        if remaining == verified:
            break
        verified = remaining

    keep = verified | {uid for uid in reachable if nodes[uid][2]}
    proven = set(keep)
    for uid in reversed(nodes):
        parent, calls, results = nodes[uid]
        if uid in proven:
            proven.add(parent)
            if not calls and not results:
                keep.add(uid)
    # Include only a genuine trailing continuation. A note leading
    # into an unverified call is not a terminal block.
    for uid, (_, calls, results) in nodes.items():
        if uid in children or calls or results or uid not in reachable:
            continue
        tail = []
        while uid in nodes and uid not in keep and not nodes[uid][1] and not nodes[uid][2]:
            parent = nodes[uid][0]
            if len(children.get(parent, ())) != 1:
                break
            tail.append(uid)
            uid = parent
        if uid in keep:
            keep.update(tail)
    return keep
