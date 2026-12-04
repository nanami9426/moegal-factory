from uuid import UUID

from pydantic_ai.conversation_store import ConversationRecord

from filesystem_service.contracts import WorkspaceError
from ..workspaces.client import WorkspaceFiles
from ..workspaces.store import Workspaces


def bound_workspace(record: ConversationRecord) -> UUID | None:
    value = (record.metadata or {}).get("workspace_id")
    return UUID(value) if value else None


async def select_workspace(store: Workspaces, owner: str, record: ConversationRecord | None,
                           requested: UUID | None, explicit: bool) -> WorkspaceFiles | None:
    bound = bound_workspace(record) if record else None
    selected = requested if explicit else bound
    files = await store.open(owner, selected) if selected else None
    if record and explicit and selected != bound:
        raise WorkspaceError(409, "已有会话的项目绑定不可更改。")
    return files
