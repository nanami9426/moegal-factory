"""Session-scoped trajectory storage and resumable subscriptions."""
import asyncio
import hashlib
import json
import logging
import re
from contextlib import contextmanager
from uuid import uuid4
from weakref import WeakValueDictionary

import asyncpg

log = logging.getLogger(__name__)
SCHEMA = """
CREATE SEQUENCE IF NOT EXISTS moegal_trace_revision;
CREATE TABLE IF NOT EXISTS moegal_trace_events (
    session_id text REFERENCES moegal_conv_records(conversation_id) ON DELETE CASCADE,
    id text, revision bigint NOT NULL, header jsonb NOT NULL, body jsonb NOT NULL,
    PRIMARY KEY(session_id,id)
);
CREATE INDEX IF NOT EXISTS moegal_trace_updates ON moegal_trace_events(session_id,revision);
CREATE TABLE IF NOT EXISTS moegal_trace_commits (
    session_id text REFERENCES moegal_conv_records(conversation_id) ON DELETE CASCADE,
    id text, PRIMARY KEY(session_id,id)
);
CREATE TABLE IF NOT EXISTS moegal_trace_blobs (
    session_id text REFERENCES moegal_conv_records(conversation_id) ON DELETE CASCADE,
    digest text, content text NOT NULL, PRIMARY KEY(session_id,digest)
);
CREATE TABLE IF NOT EXISTS moegal_trace_chunks (
    session_id text, id text, seq bigserial, delivery uuid NOT NULL UNIQUE, content text NOT NULL, PRIMARY KEY(session_id,id,seq),
    FOREIGN KEY(session_id,id) REFERENCES moegal_trace_events(session_id,id) ON DELETE CASCADE
);
"""


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def pack(value, key, blobs):
    """Share repeated message bodies and tool definitions across requests in this session."""
    def ref(item):
        content = encode(item)
        digest = hashlib.sha256(content.encode()).hexdigest()
        blobs[key, digest] = content
        return digest
    if isinstance(value, dict):
        fields = {k: [ref(item) for item in v] for k, v in value.items() if k in ("messages", "tools") and isinstance(v, list)}
        return {"value": ref({k: v for k, v in value.items() if k not in fields}), "fields": fields}
    return {"value": ref(value)}


async def write_batch(db, changes, redact):
    blobs, rows, chunks = {}, [], []
    for key, header, data, delivery in changes:
        body = {k: pack(redact(v), key, blobs) for k, v in data.items() if k != "chunks"}
        safe_header = {k: redact(v) if k in ("label", "reason", "retry_reason", "call_id") else v for k, v in header.items()}
        rows.append((key, header["id"], encode(safe_header), encode(body)))
        if data.get("chunks"):
            chunks.append((key, header["id"], delivery, encode(redact(data["chunks"]))))
    await db.executemany("""INSERT INTO moegal_trace_blobs VALUES ($1,$2,$3) ON CONFLICT DO NOTHING""",
                         [(key, digest, content) for (key, digest), content in blobs.items()])
    await db.executemany("""INSERT INTO moegal_trace_events VALUES ($1,$2,nextval('moegal_trace_revision'),$3::jsonb,$4::jsonb)
        ON CONFLICT(session_id,id) DO UPDATE SET revision=excluded.revision,header=excluded.header,
        body=moegal_trace_events.body || excluded.body""", rows)
    await db.executemany("""INSERT INTO moegal_trace_chunks(session_id,id,delivery,content) VALUES ($1,$2,$3,$4)
                         ON CONFLICT(delivery) DO NOTHING""", chunks)


class Trajectories:
    def __init__(self, pool, secrets=()):
        self.pool = pool
        self.pending = []
        self.provisional = {}
        self.barriers = []
        self.writer = None
        self.signals = WeakValueDictionary()
        literals = sorted(set(filter(None, secrets)), key=len, reverse=True)
        self.secrets = re.compile("|".join(map(re.escape, literals))) if literals else None

    def redact(self, value):
        if self.secrets is None:
            return value
        if isinstance(value, str):
            return self.secrets.sub("[已隐藏]", value)
        if isinstance(value, list):
            return [self.redact(item) for item in value]
        if isinstance(value, dict):
            return {self.redact(k): self.redact(v) for k, v in value.items()}
        return value

    async def install(self):
        async with self.pool.acquire() as db, db.transaction():
            await db.execute("SELECT pg_advisory_xact_lock(hashtext('moegal.trace.install'))")
            await db.execute(SCHEMA)
            # This service owns the session workers. Interrupted spans have no known end time.
            await db.execute("""UPDATE moegal_trace_events SET header=jsonb_set(header,'{status}','"interrupted"'),
                revision=nextval('moegal_trace_revision') WHERE header->>'status'='running'""")
            await db.execute("""UPDATE moegal_trace_events e SET header=jsonb_set(header,'{checkpoint}',
                CASE WHEN EXISTS(SELECT 1 FROM moegal_trace_commits c WHERE (c.session_id,c.id)=(e.session_id,e.id))
                THEN '"saved"'::jsonb ELSE '"discarded"'::jsonb END), revision=nextval('moegal_trace_revision')
                WHERE header->>'checkpoint'='pending'""")

    @contextmanager
    def first_turn(self, key, new):
        # Synchronous /chat creates its session on successful save. Its tools and
        # the job monitor can both produce events before that transaction commits.
        if not new:
            yield
            return
        self.provisional[key] = []
        try:
            yield
        except BaseException:
            self.provisional.pop(key)
            raise
        for change in self.provisional.pop(key):
            self.emit(*change)

    def emit(self, key, header, data):
        if key in self.provisional:
            self.provisional[key].append((key, header, data))
            return
        self.pending.append((key, header, data, uuid4() if data.get("chunks") else None))
        if not self.writer or self.writer.done():
            self.writer = asyncio.create_task(self._drain())

    async def _drain(self):
        while self.pending or self.barriers:
            batch, self.pending = self.pending, []
            barriers, self.barriers = self.barriers, []
            grouped = {}
            for change in batch:
                grouped.setdefault(change[0], []).append(change)
            for key, changes in grouped.items():
                for attempt in range(3):
                    try:
                        async with self.pool.acquire() as db, db.transaction():
                            if await db.fetchval("SELECT 1 FROM moegal_conv_records WHERE conversation_id=$1 FOR KEY SHARE", key):
                                await write_batch(db, changes, self.redact)
                        break
                    except (asyncpg.PostgresConnectionError, OSError, TimeoutError) as exc:
                        if attempt == 2:
                            log.warning("Saving trajectory for %s failed (%s)", key, type(exc).__name__)
                        else:
                            await asyncio.sleep(.2 * (attempt + 1))
                    except Exception as exc:
                        log.warning("Saving trajectory for %s failed (%s)", key, type(exc).__name__)
                        break
                if signal := self.signals.pop(key, None):
                    signal.set()
            for waiter in barriers:
                if not waiter.done():
                    waiter.set_result(None)

    async def flush(self):
        if self.writer:
            await asyncio.shield(self.writer)

    @staticmethod
    def unpack(row):
        return {**json.loads(row["header"]), "revision": row["revision"]}

    async def page(self, key, before, limit):
        if self.writer and not self.writer.done():
            waiter = asyncio.get_running_loop().create_future()
            self.barriers.append(waiter)
            await waiter
        rows = await self.pool.fetch("""SELECT header,revision,
            (SELECT max(revision) FROM moegal_trace_events WHERE session_id=$1) AS cursor
            FROM moegal_trace_events WHERE session_id=$1
            AND ($2::text IS NULL OR id<$2) ORDER BY id DESC LIMIT $3""", key, before, limit + 1)
        items = [self.unpack(row) for row in reversed(rows[:limit])]
        return {"items": items, "before": items[0]["id"] if len(rows) > limit else None,
                "cursor": rows[0]["cursor"] if rows else 0}

    async def detail(self, key, event, after_chunk=0, include_input=True):
        async with self.pool.acquire() as db, db.transaction(isolation="repeatable_read", readonly=True):
            row = await db.fetchrow("SELECT header,revision,body FROM moegal_trace_events WHERE session_id=$1 AND id=$2", key, event)
            if not row:
                return None
            manifest = json.loads(row["body"])
            if not include_input:
                manifest.pop("input", None)
            refs = {v["value"] for v in manifest.values()}
            for v in manifest.values():
                for ids in v.get("fields", {}).values():
                    refs.update(ids)
            blobs = {r["digest"]: json.loads(r["content"]) for r in await db.fetch(
                "SELECT digest,content FROM moegal_trace_blobs WHERE session_id=$1 AND digest=ANY($2::text[])", key, list(refs))}
            body = {}
            for name, v in manifest.items():
                content = blobs[v["value"]]
                fields = {k: [blobs[i] for i in ids] for k, ids in v.get("fields", {}).items()}
                body[name] = {**content, **fields} if fields else content
            chunks = await db.fetch("""SELECT seq,content FROM moegal_trace_chunks
                WHERE session_id=$1 AND id=$2 AND seq>$3 ORDER BY seq""", key, event, after_chunk)
            if chunks:
                body["chunks"] = [part for chunk in chunks for part in json.loads(chunk["content"])]
            return {**self.unpack(row), "body": body, "chunk_cursor": chunks[-1]["seq"] if chunks else after_chunk}

    async def events(self, key, after):
        while True:
            signal = self.signals.setdefault(key, asyncio.Event())
            rows = await self.pool.fetch("""SELECT header,revision FROM moegal_trace_events WHERE session_id=$1
                AND revision>$2 ORDER BY revision LIMIT 100""", key, after)
            if rows:
                after = rows[-1]["revision"]
                yield f"id: {after}\ndata: " + encode({"items": [self.unpack(r) for r in rows], "cursor": after}) + "\n\n"
                continue
            if not await self.pool.fetchval("SELECT 1 FROM moegal_conv_records WHERE conversation_id=$1", key):
                yield 'data: {"deleted":true}\n\n'
                return
            try:
                await asyncio.wait_for(signal.wait(), 10)
            except TimeoutError:
                yield ": keep-alive\n\n"
