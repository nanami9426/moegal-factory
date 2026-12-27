"""会话表的初始化、元数据合并和旧版执行位置查询。"""

import json
from typing import Any

from pydantic_ai_harness.conversation_store import PostgresConversationStore

from . import Connection, Pool, Row
from .sql import SQLITE, sql

POSTGRES_CHAT = """
CREATE INDEX IF NOT EXISTS moegal_queued_sessions ON moegal_conv_records(conversation_id)
    WHERE metadata::jsonb ? 'moegal_queue';
CREATE INDEX IF NOT EXISTS moegal_compacting_sessions ON moegal_conv_records(conversation_id)
    WHERE metadata::jsonb ? 'moegal_compact_pending';
CREATE TABLE IF NOT EXISTS moegal_context_checkpoints (
    session_id text PRIMARY KEY REFERENCES moegal_conv_records(conversation_id) ON DELETE CASCADE,
    head_id text NOT NULL, messages text NOT NULL
);
CREATE TABLE IF NOT EXISTS moegal_run_checkpoints (
    session_id text REFERENCES moegal_conv_records(conversation_id) ON DELETE CASCADE,
    turn_id text, attempt integer, settled text, frontier text,
    effects jsonb NOT NULL DEFAULT '{}',
    PRIMARY KEY(session_id,turn_id,attempt)
);
CREATE TABLE IF NOT EXISTS moegal_image_snapshots (
    session_id text NOT NULL, owner text NOT NULL, id text NOT NULL,
    digest text NOT NULL, path text NOT NULL, media_type text NOT NULL,
    width integer NOT NULL, height integer NOT NULL, data bytea NOT NULL,
    created timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(session_id,id), UNIQUE(session_id,digest)
);
CREATE OR REPLACE FUNCTION moegal_check_new_chat() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE project text := NEW.metadata::jsonb ->> 'workspace_id';
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended(NEW.conversation_id, 1));
    IF EXISTS (SELECT 1 FROM moegal_deleted_sessions WHERE session_id=NEW.conversation_id) THEN
        RAISE EXCEPTION 'session_deleted' USING ERRCODE='P1001';
    END IF;
    IF project IS NOT NULL THEN
        PERFORM 1 FROM workspaces WHERE id=project AND owner_id=NEW.scope AND state='active' FOR SHARE;
        IF NOT FOUND THEN RAISE EXCEPTION 'workspace_removed' USING ERRCODE='P1002'; END IF;
    END IF;
    RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER moegal_check_new_chat BEFORE INSERT ON moegal_conv_records
FOR EACH ROW EXECUTE FUNCTION moegal_check_new_chat();
"""


async def install_chat(pool: Pool) -> None:
    """SQLite 在打开本机库时一次性建表，PostgreSQL 先通过 SDK 初始化历史表。"""
    if sql(pool) is SQLITE:
        return
    await PostgresConversationStore(pool, table="moegal").read_records(limit=0)
    await pool.execute(POSTGRES_CHAT)


async def merge_metadata(db: Connection, key: str, values: dict[str, Any]) -> None:
    """只更新压缩对应的键，不覆盖并发修改的其他会话字段。"""
    query = (
        "UPDATE conversation_records SET metadata=json_overlay(coalesce(metadata,'{}'),$2) WHERE conversation_id=$1"
        if sql(db) is SQLITE else
        """UPDATE moegal_conv_records SET metadata=(coalesce(metadata::jsonb,'{}')
           || $2::jsonb)::text WHERE conversation_id=$1"""
    )
    await db.execute(query, key, json.dumps(values))


async def latest_locations(pool: Pool, heads: list[str]) -> dict[str, Row]:
    """按 PostgreSQL 历史末端批量查找发起提问的位置，跳过自动续答和重试。"""
    if not heads:
        return {}
    rows = await pool.fetch("""
        WITH RECURSIVE history(head, parent, meta) AS (
            SELECT e.id, e.parent_id, m.message::json -> 'metadata'
            FROM moegal_conv_entries e JOIN moegal_conv_messages m USING (sha256)
            WHERE e.id = ANY($1::text[])
            UNION ALL
            SELECT h.head, e.parent_id, m.message::json -> 'metadata'
            FROM history h JOIN moegal_conv_entries e ON e.id = h.parent
            JOIN moegal_conv_messages m USING (sha256)
            WHERE h.meta ->> 'moegal_model' IS NULL OR h.meta ->> 'moegal_task_update' = 'true'
               OR h.meta ->> 'moegal_attempt' <> '1'
        )
        SELECT DISTINCT ON (head) head, meta ->> 'moegal_execution_environment' AS environment,
               coalesce(meta ->> 'moegal_sent_at', meta ->> 'moegal_prompted_at')::timestamptz AS sent_at
        FROM history WHERE meta ->> 'moegal_model' IS NOT NULL
            AND meta ->> 'moegal_task_update' IS DISTINCT FROM 'true'
        ORDER BY head, sent_at DESC NULLS LAST
    """, heads)
    return {row["head"]: row for row in rows}


async def stop_receipt(pool: Pool, key: str, operation: str) -> Row | None:
    """按中止请求或它的并发别名查找已登记的回执。"""
    match = "$2 IN (SELECT value FROM json_each(aliases))" if sql(pool) is SQLITE else "$2=ANY(aliases)"
    return await pool.fetchrow(
        f"SELECT id,outcome FROM moegal_chat_stops WHERE session_id=$1 AND (id=$2 OR {match})",
        key, operation,
    )


async def add_stop_alias(
    db: Connection, key: str, current: str, operation: str, cleared: bool,
) -> None:
    """把来自另一窗口的中止请求关联到同一份回执。

    Args:
        db: 当前中止操作的事务连接。
        key: 会话 ID。
        current: 已生效的中止操作。
        operation: 当前请求 ID。
        cleared: 本次是否还清除了待发消息。
    """
    append = "json_insert(aliases,'$[#]',$3)" if sql(db) is SQLITE else "array_append(aliases,$3)"
    await db.execute(
        f"UPDATE moegal_chat_stops SET aliases={append},cleared=cleared OR $4 WHERE session_id=$1 AND id=$2",
        key, current, operation, cleared,
    )


async def prepare_checkpoint(db: Connection, key: str, turn: str, attempt: int) -> None:
    """仅当执行尝试仍被当前会话引用时才允许创建检查点。"""
    match = (
        """EXISTS (SELECT 1 FROM json_each(metadata,'$.moegal_turns') AS t
                   WHERE t.key=$2 AND json_extract(t.value,'$.attempt')=$3)"""
        if sql(db) is SQLITE else "(metadata::jsonb->'moegal_turns'->$2->>'attempt')::integer=$3"
    )
    await db.execute(
        f"""INSERT INTO moegal_run_checkpoints(session_id,turn_id,attempt)
            SELECT conversation_id,$2,$3 FROM {sql(db).records}
            WHERE conversation_id=$1 AND {match} ON CONFLICT DO NOTHING""",
        key, turn, attempt,
    )


async def save_effect(
    db: Connection, key: str, turn: str, attempt: int, call_id: str, value: dict[str, Any],
) -> None:
    """增量持久化工具执行状态与回执，保留同轮其他工具的记录。

    Args:
        db: 当前检查点事务。
        key: 会话 ID。
        turn: 逻辑轮次 ID。
        attempt: 该轮的尝试序号。
        call_id: 模型给出的工具调用 ID，可能含有 JSON 路径特殊字符。
        value: 本次更新的字段，null 也须保留。
    """
    if sql(db) is SQLITE:
        # BEGIN IMMEDIATE 已串行化所有写入，直接按原始键合并，避免把调用 ID 拼进 JSON 路径。
        effects = json.loads(await db.fetchval(
            "SELECT effects FROM moegal_run_checkpoints WHERE session_id=$1 AND turn_id=$2 AND attempt=$3",
            key, turn, attempt,
        ))
        effects.setdefault(call_id, {}).update(value)
        await db.execute(
            "UPDATE moegal_run_checkpoints SET effects=$4 WHERE session_id=$1 AND turn_id=$2 AND attempt=$3",
            key, turn, attempt, json.dumps(effects, ensure_ascii=False),
        )
    else:
        await db.execute(
            """UPDATE moegal_run_checkpoints SET effects=jsonb_set(effects,ARRAY[$4],
               COALESCE(effects->$4,'{}'::jsonb)||$5::jsonb)
               WHERE session_id=$1 AND turn_id=$2 AND attempt=$3""",
            key, turn, attempt, call_id, json.dumps(value, ensure_ascii=False),
        )


async def pending_stops(pool: Pool) -> list[Row]:
    """列出本实例尚未完成清理的中止请求。"""
    return await pool.fetch("SELECT * FROM moegal_chat_stops WHERE outcome='stopping'")


async def write_metadata(db: Connection, session: str, metadata: dict[str, Any]) -> None:
    """在会话编辑事务内提交已核对的完整元数据。"""
    await db.execute(
        f"UPDATE {sql(db).records} SET metadata=$2 WHERE conversation_id=$1", session, json.dumps(metadata),
    )
