import sqlite3
from collections.abc import Sequence
from dataclasses import replace
from uuid import UUID

from pydantic_ai.conversation_store import ConversationEntry, ConversationRecord
from pydantic_ai.messages import ModelResponse
from pydantic_ai_harness.conversation_store import SqliteConversationStore

from ..workspaces.files import WorkspaceError
from .history import first_title, user_text


class UnknownSession(Exception):
    """The requested session is unavailable to the caller."""


class SessionDeleted(Exception):
    """A client retried a submission to a permanently deleted session."""


class ChatStore(SqliteConversationStore):
    def install_workspace_guard(self) -> None:
        # The same transaction that saves a late first reply must observe the deletion marker.
        with self._connected() as conn:
            conn.execute("""
                CREATE TRIGGER IF NOT EXISTS moegal_block_removed_workspace
                BEFORE INSERT ON conversation_records
                WHEN EXISTS (SELECT 1 FROM moegal_deleted_workspaces
                             WHERE id=json_extract(NEW.metadata, '$.workspace_id'))
                BEGIN
                    SELECT RAISE(ABORT, 'workspace_removed');
                END
            """)

    def workspace_session_ids(self, owner: str, workspace_id: UUID) -> set[str]:
        with self._connected() as conn:
            return {row[0] for row in conn.execute(
                "SELECT conversation_id FROM conversation_records WHERE scope=? AND json_extract(metadata, '$.workspace_id')=?",
                (owner, str(workspace_id)))}

    async def owned_record(self, key: str, owner: str) -> ConversationRecord | None:
        record = await self.read_record(key)
        if record and record.scope != owner:
            raise UnknownSession
        return record

    def was_deleted(self, key: str, owner: str) -> bool:
        with self._connected() as conn:
            row = conn.execute("SELECT owner FROM moegal_deleted_sessions WHERE session_id = ?", (key,)).fetchone()
            if row and row[0] != owner:
                raise UnknownSession
            return row is not None

    def delete_session(self, key: str, owner: str) -> None:
        # The store cleans up shared history through a savepoint on this same connection.
        with self._connected() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT revision, scope FROM conversation_records WHERE conversation_id=?", (key,)).fetchone()
            tombstone = conn.execute("SELECT owner FROM moegal_deleted_sessions WHERE session_id=?", (key,)).fetchone()
            if (row and row[1] != owner) or (tombstone and tombstone[0] != owner):
                raise UnknownSession
            conn.execute("INSERT OR IGNORE INTO moegal_deleted_sessions VALUES (?, ?)", (key, owner))
            if row:
                SqliteConversationStore(connection=conn)._sync_delete_record(key, row[0])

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
        except sqlite3.IntegrityError as exc:
            if str(exc) == "workspace_removed":
                raise WorkspaceError(404, "项目不存在。") from None
            raise
