import json
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime

from pydantic_ai import AgentRunResult, Conversation
from pydantic_ai.conversation_store import ConversationEntry, ConversationRecord
from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelResponse

from filesystem_service.contracts import WorkspaceError
from ..environment import ExecutionEnvironment
from ..storage import DATABASE_ERRORS, Connection, Row
from ..storage.conversations import StoredConversations, on_connection
from ..storage.sessions import install_chat, latest_locations, merge_metadata, write_metadata
from ..storage.sql import SQLITE, lock_resource, mark_cleanup, sql
from ..harness.compaction import ContextCompaction
from ..harness.policy import turn_suffix
from .history import first_title, user_text
from ..jobs.queue import TERMINAL
from .jobs import TaskEvent, terminal_tool_job_id
from .stops import UserStopEvent


class UnknownSession(Exception):
    pass


class SessionDeleted(Exception):
    pass


class ChatStore(StoredConversations):
    """会话与任务回执共享事务，底层历史和媒体由相应的 SDK 存储实现处理。"""

    async def install_guard(self) -> None:
        await install_chat(self._pool)

    def bind(self, db: Connection) -> "ChatStore":
        """把后续 SDK 操作绑定到调用方尚未提交的业务事务。"""
        return ChatStore(self._pool, db)

    async def queued_sessions(self) -> list[Row]:
        tables = sql(self._pool)
        return await self._pool.fetch(f"SELECT conversation_id,scope FROM {tables.records} WHERE {tables.queued}")

    async def compaction(self, key, choice):
        view = None
        tables = sql(self._pool)
        row = await self._pool.fetchrow(f"""SELECT c.messages FROM moegal_context_checkpoints c
            JOIN {tables.records} r ON r.conversation_id=c.session_id WHERE c.session_id=$1
            AND (r.head_id=c.head_id OR EXISTS (
                WITH RECURSIVE chain(id) AS (SELECT r.head_id UNION ALL
                    SELECT e.parent_id FROM {tables.entries} e JOIN chain ON e.id=chain.id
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
        if context.stats is None and not context.staged:
            return await self.save(conversation, scope=scope)
        async with self._pool.acquire() as db, db.transaction():
            store = self.bind(db)
            entries = await store.save(conversation, scope=scope)
            await self.write_checkpoint(db, context.session_id, entries[-1].id, context)
            return entries

    async def finish_compaction(
        self,
        record: ConversationRecord,
        operation: dict,
        status: str,
        context: ContextCompaction,
    ) -> bool:
        """在同一事务内核对历史末端、清除压缩请求并保存检查点。

        Args:
            record: 发起压缩时的会话快照。
            operation: 正在处理的手动压缩请求。
            status: 压缩完成、未变化或失败的状态。
            context: 本次压缩得到的视图及统计。
        """
        key = record.conversation_id
        async with self.writing() as db:
            row = await db.fetchrow(
                f"""SELECT head_id,metadata FROM {sql(db).records}
                    WHERE conversation_id=$1 AND scope=$2{sql(db).update}""", key, record.scope,
            )
            if not row or row["head_id"] != record.head_id:
                return False
            metadata = json.loads(row["metadata"] or "{}")
            if metadata.pop("moegal_compact_pending", None) != operation:
                return False
            metadata["moegal_compact_status"] = status
            await write_metadata(db, key, metadata)
            if status == "completed":
                await self.write_checkpoint(db, key, record.head_id, context)
            return True

    @staticmethod
    async def write_checkpoint(
        db: Connection, key: str, head_id: str, context: ContextCompaction,
    ) -> None:
        # 单独卸载图片只提交响应元数据与轨迹，不覆盖既有文字压缩检查点。
        if context.stats is not None:
            await db.execute("""INSERT INTO moegal_context_checkpoints(session_id,head_id,messages) VALUES($1,$2,$3)
                ON CONFLICT(session_id) DO UPDATE SET head_id=excluded.head_id,messages=excluded.messages""",
                             key, head_id, ModelMessagesTypeAdapter.dump_json(context.view).decode())
            await merge_metadata(db, key, {"moegal_last_compaction": context.stats.model_dump(mode="json")})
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
        if sql(self._pool) is SQLITE:
            # 本机库从建库时就只接纳 Windows 轮次，历史与待发项也不会改变归属。
            return {record.conversation_id: "windows" for record in records}
        completed = await latest_locations(self._pool, [r.head_id for r in records if r.head_id])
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
        tables = sql(self._pool)
        rows = await self._pool.fetch(f"""SELECT conversation_id FROM {tables.records}
            WHERE scope=$1 AND {tables.metadata} ->> 'workspace_id'=$2
            UNION SELECT session_id FROM moegal_jobs WHERE owner=$1 AND project=$2""", owner, str(workspace_id))
        return {row["conversation_id"] for row in rows}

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
            await lock_resource(db, key, "session")
            row = await db.fetchrow(
                f"SELECT revision,scope FROM {sql(db).records} WHERE conversation_id=$1{sql(db).update}", key,
            )
            marker = await db.fetchval("SELECT owner FROM moegal_deleted_sessions WHERE session_id=$1", key)
            if (row and row["scope"] != owner) or (marker and marker != owner):
                raise UnknownSession
            await db.execute("INSERT INTO moegal_deleted_sessions VALUES ($1,$2) ON CONFLICT DO NOTHING", key, owner)
            await db.execute("""UPDATE moegal_uploads SET state='deleting'
                WHERE kind='session' AND scope=$1 AND owner=$2""", key, owner)
            # 两端都可能只有命令或文件工具生成的文件，没有上传记录。
            await mark_cleanup(db, owner, key)
            await db.execute("DELETE FROM moegal_chat_stops WHERE session_id=$1 AND owner=$2", key, owner)
            await db.execute("DELETE FROM moegal_image_snapshots WHERE session_id=$1 AND owner=$2", key, owner)
            await db.execute("""UPDATE moegal_jobs SET discarded=true, cancel_requested=true
                                WHERE session_id=$1 AND owner=$2""", key, owner)
            if row:
                await self.bind(db).delete_record(key, expected_revision=row["revision"])

    @staticmethod
    async def _deliver(
        connection: Connection, record: ConversationRecord, new_entries: Sequence[ConversationEntry],
    ) -> None:
        """保存回复时同时标记已读通知并清除恢复检查点，防止重启后重复续答。"""
        tables = sql(connection)
        for entry in new_entries:
            for part in entry.message.parts:
                if isinstance(part, UserStopEvent):
                    await connection.execute(f"""UPDATE moegal_chat_stops SET delivered=true
                        WHERE session_id=$1 AND id {tables.contains(2)}""", record.conversation_id, part.stop_ids.split(","))
                if isinstance(part, TaskEvent):
                    await connection.execute(f"""UPDATE moegal_jobs SET delivered={tables.greatest}(delivered,$1)
                                                WHERE id=$2 AND session_id=$3""", part.stage, part.job_id, record.conversation_id)
                if job_id := terminal_tool_job_id(part):
                    await connection.execute(f"""UPDATE moegal_jobs SET delivered=2
                        WHERE id=$1 AND session_id=$2 AND state {tables.contains(3)}""",
                        job_id, record.conversation_id, list(TERMINAL))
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
            async with self.writing() as db:
                await lock_resource(db, record.conversation_id, "session")
                if expected_revision is None and sql(db) is SQLITE:
                    # 已在 BEGIN IMMEDIATE 内，检查与 SDK 创建之间没有其他写者。
                    if await db.fetchval(
                        "SELECT 1 FROM moegal_deleted_sessions WHERE session_id=$1", record.conversation_id,
                    ):
                        raise SessionDeleted(record.conversation_id)
                    project = (record.metadata or {}).get("workspace_id")
                    if project and not await db.fetchval(
                        "SELECT 1 FROM workspaces WHERE id=$1 AND owner_id=$2 AND state='active'",
                        project, record.scope,
                    ):
                        raise WorkspaceError(404, "项目不存在。")
                await on_connection(db, lambda store: store.write_record(
                    record, new_entries=new_entries, expected_revision=expected_revision,
                ))
                await self._deliver(db, record, new_entries)
        except DATABASE_ERRORS as exc:
            if getattr(exc, "sqlstate", None) == "P1002":
                raise WorkspaceError(404, "项目不存在。") from None
            if getattr(exc, "sqlstate", None) == "P1001":
                raise SessionDeleted(record.conversation_id) from None
            raise
