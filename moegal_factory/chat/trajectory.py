"""Session-scoped trajectory storage and resumable subscriptions."""
import asyncio
import base64
import hashlib
import json
import logging
import re
from contextlib import contextmanager
from uuid import uuid4
from weakref import WeakValueDictionary

import asyncpg

from ..harness.trajectory import wire_image_slots

log = logging.getLogger(__name__)
SCHEMA = """
CREATE SEQUENCE IF NOT EXISTS moegal_trace_revision;
CREATE TABLE IF NOT EXISTS moegal_trace_events (
    session_id text REFERENCES moegal_conv_records(conversation_id) ON DELETE CASCADE,
    id text, revision bigint NOT NULL, header jsonb NOT NULL, body jsonb NOT NULL,
    PRIMARY KEY(session_id,id)
);
CREATE INDEX IF NOT EXISTS moegal_trace_updates ON moegal_trace_events(session_id,revision);
CREATE INDEX IF NOT EXISTS moegal_trace_sources ON moegal_trace_events USING gin((header->'image_source_ids'));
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
CREATE TABLE IF NOT EXISTS moegal_trace_images (
    session_id text REFERENCES moegal_conv_records(conversation_id) ON DELETE CASCADE,
    digest text NOT NULL, origins text[] NOT NULL, data bytea NOT NULL,
    PRIMARY KEY(session_id,digest)
);
CREATE INDEX IF NOT EXISTS moegal_trace_image_origins ON moegal_trace_images USING gin(origins);
CREATE OR REPLACE FUNCTION moegal_revoke_trace_image() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE snapshot_session text;
BEGIN
    IF TG_TABLE_NAME='moegal_image_snapshots' THEN
        snapshot_session := OLD.session_id;
    END IF;
    UPDATE moegal_trace_images SET origins=array_remove(origins, OLD.id)
        WHERE origins @> ARRAY[OLD.id] AND (snapshot_session IS NULL OR session_id=snapshot_session);
    IF NOT FOUND THEN RETURN NULL; END IF;
    DELETE FROM moegal_trace_images WHERE origins='{}' AND (snapshot_session IS NULL OR session_id=snapshot_session);
    UPDATE moegal_trace_events SET revision=nextval('moegal_trace_revision'),
        header=header || jsonb_build_object('media_revision',nextval('moegal_trace_revision'))
        WHERE header->'image_source_ids' ? OLD.id AND (snapshot_session IS NULL OR session_id=snapshot_session);
    RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER moegal_trace_upload_removal AFTER UPDATE OF state ON moegal_uploads
    FOR EACH ROW WHEN (NEW.state='deleting' AND OLD.state IS DISTINCT FROM NEW.state)
    EXECUTE FUNCTION moegal_revoke_trace_image();
CREATE OR REPLACE TRIGGER moegal_trace_upload_delete AFTER DELETE ON moegal_uploads
    FOR EACH ROW EXECUTE FUNCTION moegal_revoke_trace_image();
CREATE OR REPLACE TRIGGER moegal_trace_snapshot_delete AFTER DELETE ON moegal_image_snapshots
    FOR EACH ROW EXECUTE FUNCTION moegal_revoke_trace_image();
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
        fields = {k: [ref(item) for item in v] for k, v in value.items()
                  if k in ("messages", "input", "tools") and isinstance(v, list)}
        return {"value": ref({k: v for k, v in value.items() if k not in fields}), "fields": fields}
    return {"value": ref(value)}


async def read_fields(db: asyncpg.Connection, session: str, manifest: dict) -> dict:
    """按事件目录读取指定字段，复用同一会话内去重的消息和工具定义。

    Args:
        db: 当前只读事务。
        session: 已鉴权的会话。
        manifest: 要读取的字段及其内容指纹。
    """
    refs = {v["value"] for v in manifest.values()}
    for v in manifest.values():
        for ids in v.get("fields", {}).values():
            refs.update(ids)
    blobs = {r["digest"]: json.loads(r["content"]) for r in await db.fetch(
        "SELECT digest,content FROM moegal_trace_blobs WHERE session_id=$1 AND digest=ANY($2::text[])",
        session, list(refs))}
    body = {}
    for name, v in manifest.items():
        content = blobs[v["value"]]
        fields = {k: [blobs[i] for i in ids] for k, ids in v.get("fields", {}).items()}
        body[name] = {**content, **fields} if fields else content
    return body


async def archived_links(db: asyncpg.Connection, session: str, header: dict) -> dict:
    """根据旧轨迹保存的工具调用和实际请求恢复跳转，数据库只返回 ID。

    Args:
        db: 当前详情读取事务。
        session: 已鉴权的会话。
        header: 当前事件，用它限定轮次、尝试次数和运行目的。
    """
    rows = await db.fetch("""SELECT e.id, e.header->>'kind' AS kind, e.header->>'label' AS label,
        e.header->>'call_id' AS call_id, e.header->>'step' AS step,
        ARRAY(SELECT part->>'tool_call_id' FROM jsonb_array_elements(o.content::jsonb->'parts') part
              WHERE part->>'part_kind'='tool-call') AS calls,
        ARRAY(SELECT call_id FROM (
            SELECT b.content::jsonb->>'tool_call_id' AS call_id, b.content::jsonb->>'role' AS role, n,
                   max(n) FILTER (WHERE b.content::jsonb->>'role'='assistant') OVER () AS last_assistant
            FROM jsonb_array_elements_text(e.body->'input'->'fields'->'messages') WITH ORDINALITY m(digest,n)
            JOIN moegal_trace_blobs b ON b.session_id=e.session_id AND b.digest=m.digest
        ) tail WHERE role='tool' AND n>last_assistant) AS results
        FROM moegal_trace_events e LEFT JOIN moegal_trace_blobs o
            ON e.header->>'kind'='model' AND o.session_id=e.session_id AND o.digest=e.body->'output'->>'value'
        WHERE e.session_id=$1 AND e.header @> $2::jsonb AND e.header->>'kind' IN ('model','tool')
        ORDER BY e.id""", session, encode({k: header[k] for k in ("turn", "attempt", "purpose")}))
    links = {}
    producers, pending = {}, {}
    for row in rows:
        if row["kind"] == "model":
            for call in row["results"]:
                if tool := pending.pop(call, None):
                    links[tool]["consumed_by"] = row["id"]
            for call in row["calls"]:
                producers[row["step"], call] = row["id"]
        elif model := producers.pop((row["step"], row["call_id"]), None):
            links.setdefault(model, {}).setdefault("executions", []).append({"id": row["id"], "name": row["label"]})
            links[row["id"]] = {"requested_by": model}
            pending[row["call_id"]] = row["id"]
    return links.get(header["id"], {})


async def write_batch(db, changes, redact):
    blobs, rows, chunks = {}, [], []
    for key, header, data, delivery in changes:
        safe = {k: redact(v) for k, v in data.items() if k not in ("chunks", "_image_bytes")}
        if "redacted" in safe:
            safe["redacted"] |= safe.get("input") != data.get("input")
        body = {k: pack(v, key, blobs) for k, v in safe.items()}
        for (source, digest), pixels in sorted(data.get("_image_bytes", {}).items()):
            # 删除与异步写轨迹可能交错。先核对归属并持来源行锁，禁止复活已撤销的图片。
            upload = await db.fetchval("""SELECT 1 FROM moegal_uploads u JOIN moegal_conv_records c
                ON c.conversation_id=$1 AND u.owner=c.scope
                WHERE u.id=$2 AND u.state IN ('publishing','ready') AND
                ((u.kind='session' AND u.scope=$1) OR (u.kind='project' AND u.scope=c.metadata::jsonb->>'workspace_id'))
                FOR SHARE OF u""", key, source)
            if not upload and not await db.fetchval("""SELECT 1 FROM moegal_image_snapshots s
                JOIN moegal_conv_records c ON c.conversation_id=s.session_id AND c.scope=s.owner
                WHERE s.session_id=$1 AND s.id=$2 FOR SHARE OF s""", key, source):
                continue
            await db.execute("""INSERT INTO moegal_trace_images AS i(session_id,digest,origins,data)
                VALUES($1,$2,ARRAY[$3::text],$4) ON CONFLICT(session_id,digest) DO UPDATE
                SET origins=array_append(i.origins,$3) WHERE NOT i.origins @> ARRAY[$3]""",
                             key, digest, source, pixels)
        safe_header = {k: redact(v) if k in ("label", "reason", "retry_reason", "call_id", "output_calls", "executions") else v
                       for k, v in header.items()}
        # 列表和 SSE 只发送短错误摘要；先脱敏再截取，避免截断密钥导致无法匹配。
        for field in ("reason", "retry_reason"):
            if isinstance(reason := safe_header.get(field), dict):
                safe_header[field] = {k: v[:500] if isinstance(v, str) else v for k, v in reason.items()}
        rows.append((key, header["id"], encode(safe_header), encode(body)))
        if data.get("chunks"):
            chunks.append((key, header["id"], delivery, encode(redact(data["chunks"]))))
    await db.executemany("""INSERT INTO moegal_trace_blobs VALUES ($1,$2,$3) ON CONFLICT DO NOTHING""",
                         [(key, digest, content) for (key, digest), content in blobs.items()])
    await db.executemany("""INSERT INTO moegal_trace_events VALUES ($1,$2,nextval('moegal_trace_revision'),$3::jsonb,$4::jsonb)
        ON CONFLICT(session_id,id) DO UPDATE SET revision=excluded.revision,
        header=excluded.header || jsonb_strip_nulls(jsonb_build_object('media_revision',moegal_trace_events.header->'media_revision')),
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
                    except (asyncpg.PostgresConnectionError, asyncpg.DeadlockDetectedError,
                            asyncpg.SerializationError, OSError, TimeoutError) as exc:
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

    async def detail(self, key: str, event: str, after_chunk: int = 0, include_input: bool = True) -> dict | None:
        async with self.pool.acquire() as db, db.transaction(isolation="repeatable_read", readonly=True):
            row = await db.fetchrow("SELECT header,revision,body FROM moegal_trace_events WHERE session_id=$1 AND id=$2", key, event)
            if not row:
                return None
            manifest = json.loads(row["body"])
            header = self.unpack(row)
            if not include_input:
                manifest.pop("input", None)
            body = await read_fields(db, key, manifest)
            images = body.get("wire_images", [])
            if images:
                origins = {r["digest"]: r["origins"] for r in await db.fetch("""
                    SELECT digest,origins FROM moegal_trace_images WHERE session_id=$1 AND digest=ANY($2::text[])""",
                    key, [i["sha256"] for i in images if "sha256" in i])}
                for image in images:
                    source = image.get("source_id")
                    available = source in origins.get(image.get("sha256"), ())
                    image["state"] = "available" if available else ("deleted" if source else "unknown")
            if header["kind"] in ("model", "tool") and not header.get("links_version"):
                body["links"] = await archived_links(db, key, header)
            chunks = await db.fetch("""SELECT seq,content FROM moegal_trace_chunks
                WHERE session_id=$1 AND id=$2 AND seq>$3 ORDER BY seq""", key, event, after_chunk)
            if chunks:
                body["chunks"] = [part for chunk in chunks for part in json.loads(chunk["content"])]
            return {**header, "body": body, "chunk_cursor": chunks[-1]["seq"] if chunks else after_chunk}

    async def wire_fields(self, db: asyncpg.Connection, key: str, event: str, names: set[str]) -> dict:
        manifest = await db.fetchval("""SELECT body FROM moegal_trace_events WHERE session_id=$1 AND id=$2
            AND header->>'source'='上游' AND header->>'wire_version'='1'""", key, event)
        if not manifest:
            return {}
        return await read_fields(db, key, {k: v for k, v in json.loads(manifest).items() if k in names})

    async def request_image(self, key: str, event: str, slot: int) -> tuple[bytes, str] | None:
        async with self.pool.acquire() as db, db.transaction(isolation="repeatable_read", readonly=True):
            body = await self.wire_fields(db, key, event, {"wire_images"})
            images = body.get("wire_images", [])
            if not 0 <= slot < len(images):
                return None
            image = images[slot]
            data = await db.fetchval("""SELECT data FROM moegal_trace_images
                WHERE session_id=$1 AND digest=$2 AND $3=ANY(origins)""", key, image.get("sha256"), image.get("source_id"))
            return (data, image["media_type"]) if data is not None else None

    async def export_request(self, key: str, event: str) -> dict | None:
        """用同一事务中的图片字节还原请求。任何一张图片不可用时，整份导出不可用。

        Args:
            key: 已鉴权的会话。
            event: 模型调用事件 ID。
        """
        async with self.pool.acquire() as db, db.transaction(isolation="repeatable_read", readonly=True):
            body = await self.wire_fields(db, key, event, {"input", "wire_images"})
            if "wire_images" not in body or body.get("input") is None:
                return None
            images = body["wire_images"]
            slots = {(m, p): (parent, field) for m, p, parent, field in wire_image_slots(body["input"])}
            assets = {r["digest"]: r for r in await db.fetch("""SELECT digest,origins,data FROM moegal_trace_images
                WHERE session_id=$1 AND digest=ANY($2::text[])""", key, [i["sha256"] for i in images if "sha256" in i])}
            for image in images:
                asset = assets.get(image.get("sha256"))
                if not asset or image.get("source_id") not in asset["origins"]:
                    return None
                slot = slots.get((image["message"], image["part"]))
                if slot is None:
                    return None
                parent, field = slot
                encoded = base64.b64encode(asset["data"]).decode("ascii")
                parent[field] = f"data:{image['media_type']};base64,{encoded}"
            return body["input"]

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
