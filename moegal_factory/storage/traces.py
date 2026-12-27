"""轨迹存储的建表、恢复、图片归属、游标和旧版工具关联查询。"""

import json
from typing import Any

from . import Connection, Row
from .sql import SQLITE, sql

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


async def install(db: Connection) -> None:
    """业务实例持有调度锁后，清理上次中断的事件与未确认的压缩状态。"""
    if sql(db) is SQLITE:
        # 游标由本机表的事件触发器统一推进，包含重启时恢复的状态。
        await db.execute("""UPDATE moegal_trace_events
            SET header=json_set(header,'$.status','interrupted') WHERE header->>'status'='running'""")
        await db.execute("""UPDATE moegal_trace_events AS e SET header=json_set(header,'$.checkpoint',
            CASE WHEN EXISTS(SELECT 1 FROM moegal_trace_commits c WHERE c.session_id=e.session_id AND c.id=e.id)
            THEN 'saved' ELSE 'discarded' END) WHERE header->>'checkpoint'='pending'""")
        return
    await db.execute("SELECT pg_advisory_xact_lock(hashtext('moegal.trace.install'))")
    await db.execute(SCHEMA)
    # This service owns the session workers. Interrupted spans have no known end time.
    await db.execute("""UPDATE moegal_trace_events SET header=jsonb_set(header,'{status}','"interrupted"'),
        revision=nextval('moegal_trace_revision') WHERE header->>'status'='running'""")
    await db.execute("""UPDATE moegal_trace_events e SET header=jsonb_set(header,'{checkpoint}',
        CASE WHEN EXISTS(SELECT 1 FROM moegal_trace_commits c WHERE (c.session_id,c.id)=(e.session_id,e.id))
        THEN '"saved"'::jsonb ELSE '"discarded"'::jsonb END), revision=nextval('moegal_trace_revision')
        WHERE header->>'checkpoint'='pending'""")


async def lock_session(db: Connection, key: str) -> bool:
    """只为仍然存在的会话保存轨迹，避免与删除交错。"""
    tables = sql(db)
    lock = "" if tables is SQLITE else " FOR KEY SHARE"
    return bool(await db.fetchval(f"SELECT 1 FROM {tables.records} WHERE conversation_id=$1{lock}", key))


async def store_pixels(db: Connection, key: str, source: str, digest: str, pixels: bytes) -> None:
    """来源仍可见时保存图片，同会话相同内容只留一份。

    Args:
        db: 当前批次的写事务。
        key: 会话 ID。
        source: 上传原件或本机快照 ID。
        digest: 图片像素内容的指纹。
        pixels: 实际发送给上游的图片字节。
    """
    if sql(db) is SQLITE:
        visible = await db.fetchval("""
            SELECT 1 FROM moegal_uploads u JOIN conversation_records c
              ON c.conversation_id=$1 AND u.owner=c.scope
            WHERE u.id=$2 AND u.state IN ('publishing','ready') AND
              ((u.kind='session' AND u.scope=$1) OR (u.kind='project' AND u.scope=c.metadata->>'workspace_id'))
            UNION ALL SELECT 1 FROM moegal_image_snapshots s JOIN conversation_records c
              ON c.conversation_id=s.session_id AND c.scope=s.owner WHERE s.session_id=$1 AND s.id=$2
        """, key, source)
        if visible:
            await db.execute(
                """INSERT INTO moegal_trace_images(session_id,digest,origins,data)
                   VALUES($1,$2,json_array($3),$4) ON CONFLICT(session_id,digest) DO UPDATE
                   SET origins=json_insert(origins,'$[#]',$3) WHERE $3 NOT IN (SELECT value FROM json_each(origins))""",
                key, digest, source, pixels,
            )
        return
    upload = await db.fetchval("""SELECT 1 FROM moegal_uploads u JOIN moegal_conv_records c
        ON c.conversation_id=$1 AND u.owner=c.scope
        WHERE u.id=$2 AND u.state IN ('publishing','ready') AND
        ((u.kind='session' AND u.scope=$1) OR (u.kind='project' AND u.scope=c.metadata::jsonb->>'workspace_id'))
        FOR SHARE OF u""", key, source)
    if not upload and not await db.fetchval("""SELECT 1 FROM moegal_image_snapshots s
        JOIN moegal_conv_records c ON c.conversation_id=s.session_id AND c.scope=s.owner
        WHERE s.session_id=$1 AND s.id=$2 FOR SHARE OF s""", key, source):
        return
    await db.execute("""INSERT INTO moegal_trace_images AS i(session_id,digest,origins,data)
        VALUES($1,$2,ARRAY[$3::text],$4) ON CONFLICT(session_id,digest) DO UPDATE
        SET origins=array_append(i.origins,$3) WHERE NOT i.origins @> ARRAY[$3]""",
                     key, digest, source, pixels)


async def pixels(db: Connection, key: str, digest: str | None, source: str | None) -> bytes | None:
    """按图片指纹和原始来源一起校验，已移除的单个引用不能借同内容原件复活。"""
    match = "$3 IN (SELECT value FROM json_each(origins))" if sql(db) is SQLITE else "$3=ANY(origins)"
    return await db.fetchval(
        f"SELECT data FROM moegal_trace_images WHERE session_id=$1 AND digest=$2 AND {match}",
        key, digest, source,
    )


async def upsert_events(db: Connection, rows: list[tuple[str, str, str, str]]) -> None:
    """合并同一事件不同阶段的清单，同时保留图片撤销时记录的版本。"""
    query = """
        INSERT INTO moegal_trace_events(session_id,id,header,body) VALUES ($1,$2,$3,$4)
        ON CONFLICT(session_id,id) DO UPDATE SET
            header=CASE WHEN moegal_trace_events.header->>'media_revision' IS NULL THEN excluded.header
                ELSE json_set(excluded.header,'$.media_revision',moegal_trace_events.header->>'media_revision') END,
            body=json_overlay(moegal_trace_events.body,excluded.body)
    """ if sql(db) is SQLITE else """
        INSERT INTO moegal_trace_events VALUES ($1,$2,nextval('moegal_trace_revision'),$3::jsonb,$4::jsonb)
                ON CONFLICT(session_id,id) DO UPDATE SET revision=excluded.revision,
                header=excluded.header || jsonb_strip_nulls(jsonb_build_object('media_revision',moegal_trace_events.header->'media_revision')),
                body=moegal_trace_events.body || excluded.body
    """
    await db.executemany(query, rows)


async def link_rows(db: Connection, session: str, matching: str) -> list[Row]:
    """按事件先后匹配旧会话的工具调用和回执。

    Args:
        db: 当前详情页的一致性读取事务。
        session: 已鉴权的会话 ID。
        matching: 匹配轮次、尝试次数和运行目的的 JSON 对象。
    """
    if sql(db) is SQLITE:
        rows = await db.fetch("""
            SELECT e.id, e.header->>'kind' AS kind, e.header->>'label' AS label,
                   e.header->>'call_id' AS call_id, e.header->>'step' AS step,
                   (SELECT json_group_array(p.value->>'tool_call_id') FROM json_each(o.content,'$.parts') p
                    WHERE p.value->>'part_kind'='tool-call') AS calls,
                   (SELECT json_group_array(call_id) FROM (
                       SELECT b.content->>'tool_call_id' AS call_id, b.content->>'role' AS role, m.key AS n,
                              max(m.key) FILTER (WHERE b.content->>'role'='assistant') OVER () AS last_assistant
                       FROM json_each(e.body,'$.input.fields.messages') m
                       JOIN moegal_trace_blobs b ON b.session_id=e.session_id AND b.digest=m.value
                   ) tail WHERE role='tool' AND n>last_assistant) AS results
            FROM moegal_trace_events e LEFT JOIN moegal_trace_blobs o
              ON e.header->>'kind'='model' AND o.session_id=e.session_id AND o.digest=e.body->'output'->>'value'
            WHERE e.session_id=$1 AND e.header->>'kind' IN ('model','tool')
              AND e.header->>'turn' IS $2->>'turn' AND e.header->>'attempt' IS $2->>'attempt'
              AND e.header->>'purpose' IS $2->>'purpose'
            ORDER BY e.id
        """, session, matching)
        return [{**row, "calls": json.loads(row["calls"]), "results": json.loads(row["results"])} for row in rows]
    return await db.fetch("""
        SELECT e.id, e.header->>'kind' AS kind, e.header->>'label' AS label,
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
                ORDER BY e.id
    """, session, matching)
