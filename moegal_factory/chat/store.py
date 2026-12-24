import json
from collections.abc import Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime

import asyncpg
from pydantic_ai import AgentRunResult, Conversation
from pydantic_ai.conversation_store import ConversationEntry, ConversationRecord
from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelResponse, ToolReturnPart
from pydantic_ai_harness.conversation_store import PostgresConversationStore

from filesystem_service.contracts import WorkspaceError
from ..environment import ExecutionEnvironment
from ..harness.compaction import ContextCompaction
from ..harness.policy import turn_suffix
from .history import first_title, user_text
from ..jobs.queue import TERMINAL
from .jobs import TaskEvent
from .stops import UserStopEvent


class UnknownSession(Exception):
    pass


class SessionDeleted(Exception):
    pass


class TransactionPool:
    """Let the conversation store use the transaction that also writes the deletion marker."""

    def __init__(self, connection):
        self.connection = connection

    @asynccontextmanager
    async def acquire(self):
        yield self.connection


class ChatStore(PostgresConversationStore):
    def __init__(self, pool):
        super().__init__(pool, table="moegal")

    async def install_guard(self):
        await self._ensure_schema()
        async with self._pool.acquire() as db:
            await db.execute("""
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
            """)

    async def queued_sessions(self):
        return await self._pool.fetch("""SELECT conversation_id, scope FROM moegal_conv_records
                                         WHERE metadata::jsonb ? 'moegal_queue'
                                            OR metadata::jsonb ? 'moegal_compact_pending'""")

    async def compaction(self, key, choice):
        view = None
        row = await self._pool.fetchrow("""SELECT c.messages FROM moegal_context_checkpoints c
            JOIN moegal_conv_records r ON r.conversation_id=c.session_id WHERE c.session_id=$1
            AND (r.head_id=c.head_id OR EXISTS (
                WITH RECURSIVE chain(id) AS (SELECT r.head_id UNION ALL
                    SELECT e.parent_id FROM moegal_conv_entries e JOIN chain ON e.id=chain.id
                    WHERE chain.id<>c.head_id AND e.parent_id IS NOT NULL)
                SELECT 1 FROM chain WHERE id=c.head_id))""", key)
        if row:
            view = ModelMessagesTypeAdapter.validate_json(row["messages"])
        return ContextCompaction(choice, key, view)

    async def save_reply(
        self,
        result: AgentRunResult[str],
        context: ContextCompaction,
        *,
        base: Conversation,
        scope: str | None = None,
    ) -> list[ConversationEntry]:
        """提交新轮次，保持数据库中已提交的历史和逻辑轮次 ID 不变。

        Args:
            result: 本次 SDK 执行的结果。
            context: 当前轮次的压缩视图。
            base: 开始本轮之前从数据库取得的原始会话。
            scope: 首次同步请求所属账号。
        """
        produced = result.conversation
        physical = result.response.run_id
        logical = (result.response.metadata or {}).get("moegal_turn_id", physical)
        # SDK 规范化相邻的 ModelRequest 时会丢掉它们的应用元数据与 run_id。
        # 这只应该影响发给模型的视图，不应该覆盖已正式提交的历史。
        if not physical or not logical:
            raise ValueError("The completed run has no identity")
        suffix = turn_suffix(produced.messages, logical, physical)
        if not suffix:
            raise ValueError("No messages for the completed turn")
        if not any(user_text(message) is not None for message in suffix):
            raise ValueError("The completed turn has no saved user prompt")
        conversation = replace(
            base, messages=[*base.messages, *suffix], usage=produced.usage,
            deferred_tool_requests=produced.deferred_tool_requests,
            new_message_index=len(base.messages),
        )
        if context.stats is None:
            return await self.save(conversation, scope=scope)
        async with self._pool.acquire() as db, db.transaction():
            store = ChatStore(TransactionPool(db))
            entries = await store.save(conversation, scope=scope)
            await self.write_checkpoint(db, context.session_id, entries[-1].id, context)
            return entries

    @staticmethod
    async def write_checkpoint(db, key, head_id, context):
        await db.execute("""INSERT INTO moegal_context_checkpoints(session_id,head_id,messages) VALUES($1,$2,$3)
            ON CONFLICT(session_id) DO UPDATE SET head_id=excluded.head_id,messages=excluded.messages""",
                         key, head_id, ModelMessagesTypeAdapter.dump_json(context.view).decode())
        await db.execute("""UPDATE moegal_conv_records SET metadata=(coalesce(metadata::jsonb,'{}')
            || $2::jsonb)::text WHERE conversation_id=$1""", key,
                         json.dumps({"moegal_last_compaction": context.stats.model_dump(mode="json")}))
        if context.staged:
            await db.executemany("INSERT INTO moegal_trace_commits VALUES($1,$2) ON CONFLICT DO NOTHING",
                                 [(key, event.header["id"]) for event in context.staged])

    async def last_user_environments(
        self,
        records: Sequence[ConversationRecord],
    ) -> dict[str, ExecutionEnvironment]:
        """批量读取会话最近一次用户提问的位置，避免逐条加载完整历史。

        Args:
            records: 已按账号筛选的会话记录，包含当时的历史末端和未完成轮次。

        Returns:
            会话 ID 到执行位置的映射。没有位置标记的早期轮次沿用云端。
        """
        heads = [record.head_id for record in records if record.head_id]
        completed = {}
        if heads:
            # 通常只需读取末端。自动续答不算新提问，重试旧轮次还要比较原提问时间。
            rows = await self._pool.fetch("""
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
            completed = {row["head"]: row for row in rows}
        locations: dict[str, ExecutionEnvironment] = {}
        for record in records:
            last = completed.get(record.head_id)
            location = last["environment"] if last else None
            since = last["sent_at"] if last else None
            for turn in (record.metadata or {}).get("moegal_turns", {}).values():
                if turn.get("task_update"):
                    continue
                started = datetime.fromisoformat(turn["created_at"])
                if since is None or started > since:
                    location, since = turn.get("execution_environment"), started
            locations[record.conversation_id] = "windows" if location == "windows" else "sandbox"
        return locations

    async def workspace_session_ids(self, owner: str, workspace_id) -> set[str]:
        rows = await self._pool.fetch("""SELECT conversation_id FROM moegal_conv_records
            WHERE scope=$1 AND metadata::jsonb ->> 'workspace_id'=$2
            UNION SELECT session_id FROM moegal_jobs WHERE owner=$1 AND project=$2""", owner, str(workspace_id))
        return {row[0] for row in rows}

    async def owned_record(self, key: str, owner: str) -> ConversationRecord | None:
        record = await self.read_record(key)
        if record and record.scope != owner:
            raise UnknownSession
        return record

    async def was_deleted(self, key: str, owner: str) -> bool:
        account = await self._pool.fetchval("SELECT owner FROM moegal_deleted_sessions WHERE session_id=$1", key)
        if account is not None and account != owner:
            raise UnknownSession
        return account is not None

    async def delete_session(self, key: str, owner: str) -> None:
        async with self._pool.acquire() as db, db.transaction():
            await db.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 1))", key)
            row = await db.fetchrow("SELECT revision,scope FROM moegal_conv_records WHERE conversation_id=$1 FOR UPDATE", key)
            marker = await db.fetchval("SELECT owner FROM moegal_deleted_sessions WHERE session_id=$1", key)
            if (row and row["scope"] != owner) or (marker and marker != owner):
                raise UnknownSession
            await db.execute("INSERT INTO moegal_deleted_sessions VALUES ($1,$2) ON CONFLICT DO NOTHING", key, owner)
            await db.execute("""UPDATE moegal_uploads SET state='deleting'
                WHERE kind='session' AND scope=$1 AND owner=$2""", key, owner)
            # 同一普通聊天可能在两个位置都有附件。本机还可能只运行过命令、没有上传过文件。
            await db.execute("""
                WITH dirs AS (
                    DELETE FROM moegal_session_upload_dirs WHERE owner=$1 AND session_id=$2
                    RETURNING owner,session_id,execution_environment
                )
                INSERT INTO moegal_upload_cleanup(owner,session_id,execution_environment)
                    SELECT * FROM dirs
                ON CONFLICT DO NOTHING
            """, owner, key)
            await db.execute("DELETE FROM moegal_chat_stops WHERE session_id=$1 AND owner=$2", key, owner)
            await db.execute("DELETE FROM moegal_image_snapshots WHERE session_id=$1 AND owner=$2", key, owner)
            await db.execute("""UPDATE moegal_jobs SET discarded=true, cancel_requested=true
                                WHERE session_id=$1 AND owner=$2""", key, owner)
            if row:
                store = PostgresConversationStore(TransactionPool(db), table="moegal")
                await store.delete_record(key, expected_revision=row["revision"])

    async def _write_record(self, connection, record, new_entries, messages, expected_revision):
        # Serialize with deletion before the store acquires locks on shared history.
        await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 1))", record.conversation_id)
        await super()._write_record(connection, record, new_entries, messages, expected_revision)
        for entry in new_entries:
            for part in entry.message.parts:
                if isinstance(part, UserStopEvent):
                    await connection.execute("""UPDATE moegal_chat_stops SET delivered=true
                        WHERE session_id=$1 AND id=ANY($2::text[])""", record.conversation_id, part.stop_ids.split(","))
                if isinstance(part, TaskEvent):
                    await connection.execute("""UPDATE moegal_jobs SET delivered=GREATEST(delivered,$1)
                                                WHERE id=$2 AND session_id=$3""", part.stage, part.job_id, record.conversation_id)
                if (isinstance(part, ToolReturnPart) and part.tool_name == "get_task_result"
                        and isinstance(part.content, dict) and part.content.get("state") in TERMINAL
                        and isinstance(part.content.get("id"), str)):
                    await connection.execute("""UPDATE moegal_jobs SET delivered=2
                        WHERE id=$1 AND session_id=$2 AND state=ANY($3::text[])""",
                        part.content["id"], record.conversation_id, list(TERMINAL))
            if isinstance(entry.message, ModelResponse):
                tid = (entry.message.metadata or {}).get("moegal_turn_id")
                if tid:
                    await connection.execute("DELETE FROM moegal_run_checkpoints WHERE session_id=$1 AND turn_id=$2",
                                             record.conversation_id, tid)

    async def write_record(
        self, record: ConversationRecord, *, new_entries: Sequence[ConversationEntry] = (),
        expected_revision: str | None,
    ) -> None:
        # Commit the fallback title with the first turn, even if the process stops immediately.
        if expected_revision is None:
            for entry in new_entries:
                if prompt := user_text(entry.message):
                    record = replace(record, title=first_title(prompt))
                    break
            for entry in reversed(new_entries):
                if isinstance(entry.message, ModelResponse):
                    workspace = (entry.message.metadata or {}).get("moegal_workspace_id")
                    if workspace:
                        record = replace(record, metadata={**(record.metadata or {}), "workspace_id": workspace})
                    break
        try:
            await super().write_record(record, new_entries=new_entries, expected_revision=expected_revision)
        except asyncpg.PostgresError as exc:
            if exc.sqlstate == "P1002":
                raise WorkspaceError(404, "项目不存在。") from None
            if exc.sqlstate == "P1001":
                raise SessionDeleted(record.conversation_id) from None
            raise
