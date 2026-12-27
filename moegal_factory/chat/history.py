from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from uuid import UUID

from pydantic_ai.conversation_store import ConversationEntry, ConversationRecord
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart

from ..models.context import switched_from
from ..models.usage import ContextUsage
from .jobs import TaskEvent
from .schemas import SessionDetail, SessionSummary, TaskNotice, ToolActivity, Turn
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
                          title_pending=not metadata.get("moegal_manual_title") and (waiting or key in titles))


def history_activity(turn: Turn, responses: Sequence[ModelResponse], task_ids: Mapping[str, str]) -> list[ToolActivity]:
    """Pair persisted calls with their actual cards, keeping the model's part order."""
    remaining = list(turn.executions)
    web_ids = {card.id for card in turn.web_cards}
    activity = []
    text = []
    for response in responses:
        for part in response.parts:
            if isinstance(part, TextPart):
                text.append(part.content)
            elif isinstance(part, ToolCallPart):
                if part.tool_name == "run_command":
                    command = part.args_as_dict().get("command")
                    card = next((c for c in remaining if c.command == command), None)
                    if card is None:
                        continue
                    remaining.remove(card)
                    kind, card_id = "command", card.id
                    if card.preamble is None:
                        card.preamble = "\n\n".join(text)
                elif part.tool_name == "submit_command" and part.tool_call_id in task_ids:
                    kind, card_id = "task", task_ids[part.tool_call_id]
                elif part.tool_name in {"web_search", "web_fetch"} and part.tool_call_id in web_ids:
                    kind, card_id = "web", part.tool_call_id
                else:
                    continue
                activity.append(ToolActivity(kind=kind, id=card_id, preamble="\n\n".join(text)))
                text.clear()
    return activity


def delivered_task_notices(entries: Sequence[ConversationEntry], turns: Mapping[str, Turn]) -> dict[str, TaskNotice]:
    """Recover the point where an older or non-streaming run received a result."""
    notices: dict[str, TaskNotice] = {}
    card_counts: dict[str, int] = {}
    for entry in entries:
        message = entry.message
        if not isinstance(message, ModelRequest) or not (turn := turns.get((message.metadata or {}).get("moegal_turn_id", message.run_id))):
            continue
        count = card_counts.get(turn.id, 0)
        for part in message.parts:
            if isinstance(part, ToolReturnPart) and part.tool_name in {"submit_command", "run_command", "web_search", "web_fetch"}:
                count += 1
        card_counts[turn.id] = count
        for part in message.parts:
            if isinstance(part, TaskEvent) and part.stage == 2:
                before_wake = turn.task_update and count == 0
                notices.setdefault(part.job_id, TaskNotice(
                    at=turn.created_at if before_wake else message.timestamp,
                    turn_id=None if before_wake else turn.id, attempt=turn.attempt,
                    activity_index=min(count, len(turn.activity))))
    return notices


def session_detail(
    record: ConversationRecord,
    entries: Sequence[ConversationEntry],
    summary: SessionSummary,
    live_turns: Mapping[tuple[str, str], Turn],
) -> SessionDetail:
    """按轮次合并已提交的模型消息与尚未完成的回复。

    Args:
        record: 包含待处理轮次和队列的会话记录。
        entries: 按对话顺序读取的历史消息。
        summary: 当前会话的标题、归属和更新时间等信息。
        live_turns: 以会话 ID 和轮次 ID 为键的实时回复。
    """
    prompts: dict[str, str] = {}
    started: dict[str, datetime] = {}
    responses: dict[str, list[ModelResponse]] = {}
    task_ids: dict[str, dict[str, str]] = {}
    turns: dict[str, Turn] = {}
    last_user_model = None
    last_completion = None
    for entry in entries:
        message = entry.message
        if not message.run_id:
            continue
        if isinstance(message, ModelRequest):
            tid = (message.metadata or {}).get("moegal_turn_id", message.run_id)
            if (prompt := user_text(message)) is not None:
                prompts.setdefault(tid, prompt)
                started.setdefault(tid, message.timestamp)
            for part in message.parts:
                if (isinstance(part, ToolReturnPart) and part.tool_name == "submit_command"
                        and isinstance(part.content, dict) and isinstance(part.content.get("id"), str)):
                    task_ids.setdefault(tid, {})[part.tool_call_id] = part.content["id"]
        elif isinstance(message, ModelResponse):
            metadata = message.metadata or {}
            tid = metadata.get("moegal_turn_id", message.run_id)
            if tid not in prompts:
                continue
            model = metadata.get("moegal_model")
            if model is None:
                responses.setdefault(tid, []).append(message)
            else:
                steps = responses.pop(tid, [])
                # 工具调用前后是不同的模型响应，按流式显示的顺序保留整轮思考。
                thinking = "\n\n".join(text for step in (*steps, message) if (text := step.thinking))
                turn = turns[tid] = Turn(
                    execution_environment=metadata.get("moegal_execution_environment", "sandbox"),
                    id=tid, user=prompts.pop(tid), attachments=metadata.get("moegal_uploads", []), task_update=metadata.get("moegal_task_update", False),
                    waiting_for_tasks=metadata.get("moegal_waiting_for_tasks", False),
                    waiting_task_ids=metadata.get("moegal_waiting_task_ids", []),
                    assistant=metadata.get("moegal_reply_prefix", "") + (message.text or ""),
                    thinking=thinking,
                    executions=metadata.get("moegal_executions", []), activity=metadata.get("moegal_activity", []),
                    web_cards=metadata.get("moegal_web_cards", []),
                    model=model, attempt=metadata.get("moegal_attempt", 1),
                    created_at=metadata.get("moegal_sent_at", started[tid]),
                    timezone=metadata.get("moegal_timezone", "UTC"), sent_at=metadata.get("moegal_prompted_at"),
                )
                # Retries keep their original date, so compare before sorting turns for display.
                last_completion = message, turn.model
                if not turn.task_update:
                    turn.switched_from = switched_from(last_user_model, turn.model)
                    last_user_model = turn.model
                ids = task_ids.pop(tid, {})
                if not turn.activity:
                    turn.activity = history_activity(turn, steps, ids)
    for tid, value in (record.metadata or {}).get("moegal_turns", {}).items():
        if tid in turns:
            continue  # The result was committed before its pending entry was cleaned up.
        live = live_turns.get((record.conversation_id, tid))
        turn = live.model_copy() if live else Turn.model_validate(value)
        if live is None and turn.status == "streaming":
            turn.status, turn.error = "failed", "interrupted"
            turn.interrupt_tools()
        turns[tid] = turn
    context_usage = ContextUsage.from_response(*last_completion) if last_completion else None
    return SessionDetail(**summary.model_dump(), context_usage=context_usage, last_reply_model=last_user_model,
                         last_compaction=(record.metadata or {}).get("moegal_last_compaction"),
                         compaction_status=(record.metadata or {}).get("moegal_compact_status"),
                         last_stop=(record.metadata or {}).get("moegal_stop"),
                         queued_messages=(record.metadata or {}).get("moegal_queue", []),
                         turns=sorted(turns.values(), key=lambda turn: turn.created_at))
