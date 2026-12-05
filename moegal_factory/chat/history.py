from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from uuid import UUID

from pydantic_ai.conversation_store import ConversationEntry, ConversationRecord
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, UserPromptPart

from .schemas import SessionDetail, SessionSummary, Turn
from .workspace import bound_workspace


def user_text(message: ModelMessage) -> str | None:
    if isinstance(message, ModelRequest):
        for part in message.parts:
            if isinstance(part, UserPromptPart) and isinstance(part.content, str):
                return part.content
    return None


def first_title(prompt: str) -> str:
    text = " ".join(prompt.split())
    return text if len(text) <= 24 else text[:24] + "…"


def session_summary(record: ConversationRecord, live_turns: Mapping[tuple[str, str], Turn],
                    titles: Collection[str]) -> SessionSummary:
    key = record.conversation_id
    metadata = record.metadata or {}
    sent_at = metadata.get("moegal_sent_at")
    waiting = record.head_id is None and any((key, tid) in live_turns for tid in metadata.get("moegal_turns", {}))
    updated_at = max(record.updated_at, datetime.fromisoformat(sent_at)) if sent_at else record.updated_at
    return SessionSummary(session_id=UUID(key), workspace_id=bound_workspace(record), title=record.title or "新对话", updated_at=updated_at,
                          title_pending=waiting or key in titles)


def session_detail(record: ConversationRecord, entries: Sequence[ConversationEntry], summary: SessionSummary,
                   live_turns: Mapping[tuple[str, str], Turn]) -> SessionDetail:
    prompts: dict[str, str] = {}
    turns: dict[str, Turn] = {}
    for entry in entries:
        message = entry.message
        if not message.run_id:
            continue
        if prompt := user_text(message):
            prompts[message.run_id] = prompt
        elif isinstance(message, ModelResponse) and message.run_id in prompts:
            metadata = message.metadata or {}
            model = metadata.get("moegal_model")
            if model is not None:
                turns[message.run_id] = Turn(
                    id=message.run_id, user=prompts.pop(message.run_id),
                    assistant=message.text or "", thinking=message.thinking or "",
                    executions=metadata.get("moegal_executions", []),
                    model=model, attempt=metadata.get("moegal_attempt", 1),
                    created_at=metadata.get("moegal_sent_at", message.timestamp),
                )
    for tid, value in (record.metadata or {}).get("moegal_turns", {}).items():
        if tid in turns:
            continue  # The result was committed before its pending entry was cleaned up.
        live = live_turns.get((record.conversation_id, tid))
        turn = live.model_copy() if live else Turn.model_validate(value)
        if live is None and turn.status == "streaming":
            turn.status, turn.error = "failed", "interrupted"
            for card in turn.executions:
                if card.status == "running":
                    card.status = "interrupted"
        turns[tid] = turn
    return SessionDetail(**summary.model_dump(),
                         turns=sorted(turns.values(), key=lambda turn: turn.created_at))
