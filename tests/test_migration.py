import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import asyncpg
from pydantic_ai import Agent, Conversation
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai_harness.conversation_store import SqliteConversationStore

from moegal_factory.chat.store import ChatStore
from moegal_factory.migrate import import_snapshot
from tests.services import test_services


class MigrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_imports_history_media_project_binding_and_tombstones(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        owner, project, deleted = (str(uuid4()) for _ in range(3))
        path = folder / "snapshot.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript("""
                CREATE TABLE moegal_migrations(version INTEGER PRIMARY KEY);
                INSERT INTO moegal_migrations VALUES(1);
                CREATE TABLE users(id,username,name_key,password_hash);
                CREATE TABLE workspaces(id,owner_id,name,created_at);
                CREATE TABLE moegal_deleted_sessions(session_id,owner);
            """)
            db.execute("INSERT INTO users VALUES (?,?,?,?)", (owner, "旧账号", "旧账号", "sample-hash"))
            db.execute("INSERT INTO workspaces VALUES (?,?,?,?)", (project, owner, "项目", "2026-12-01T00:00:00+00:00"))
            db.execute("INSERT INTO moegal_deleted_sessions VALUES (?,?)", (deleted, owner))
        old = SqliteConversationStore(database=path, media_threshold_bytes=24)
        agent = Agent(FunctionModel(lambda *_: ModelResponse(parts=[TextPart("历史回复" * 80)])))
        conversation = Conversation(conversation_id=str(uuid4()))
        for prompt in ("第一轮", "第二轮"):
            result = await agent.run(prompt, conversation=conversation)
            await old.save(result, scope=owner)
            conversation = await old.load(conversation.conversation_id, scope=owner)
        await old.update(conversation.conversation_id, title="历史标题", metadata={"workspace_id": project})
        settings = await self.enterAsyncContext(test_services())
        async with asyncpg.create_pool(settings.database.dsn.get_secret_value(), min_size=1, max_size=3) as pool:
            counts = await import_snapshot(path, pool)
            self.assertGreater(counts["conversation_entries"], 1)
            self.assertGreater(counts["media"], 0)
            new = ChatStore(pool)
            restored = await new.load(conversation.conversation_id, scope=owner)
            self.assertEqual(restored.messages, conversation.messages)
            self.assertTrue(await new.was_deleted(deleted, owner))
            record = await new.read_record(conversation.conversation_id)
            self.assertEqual((record.metadata, record.title), ({"workspace_id": project}, "历史标题"))
            with self.assertRaisesRegex(ValueError, "目标表已有数据"):
                await import_snapshot(path, pool)
