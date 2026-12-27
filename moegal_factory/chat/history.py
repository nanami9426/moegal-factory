from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from uuid import UUID

from pydantic_ai.conversation_store import ConversationEntry, ConversationRecord
from pydantic_ai.messages import (
    ModelMessage, ModelRequest, ModelResponse, TextPart, ThinkingPart, ToolCallPart, ToolReturnPart, UserPromptPart,
)

from ..models.context import switched_from
from ..models.usage import ContextUsage
from .jobs import TaskEvent
from .schemas import (
    CardStep, SessionDetail, SessionSummary, TaskNotice, ThinkingStep, ToolActivity, ToolStep, Turn,
)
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


def _task_cards(
    messages: Sequence[ModelMessage],
    known_tasks: set[str],
) -> dict[tuple[int, str, str], str]:
    """按发起调用的响应位置、工具名和调用 ID 关联后台任务。

    Args:
        messages: 同一轮次内的模型消息，不同响应可能复用调用 ID。
        known_tasks: 已登记的任务 ID，用于排除普通 MCP 工具返回的业务 ID。
    """
    cards: dict[tuple[int, str, str], str] = {}
    response_index = -1
    for index, message in enumerate(messages):
        if isinstance(message, ModelResponse):
            response_index = index
            continue
        for part in message.parts:
            if not isinstance(part, ToolReturnPart) or not isinstance(part.content, dict):
                continue
            job = part.content.get("id")
            if isinstance(job, str) and (
                part.tool_name == "submit_command" or (part.tool_name.startswith("mcp_") and job in known_tasks)
            ):
                cards[response_index, part.tool_name, part.tool_call_id] = job
    return cards


def restore_timeline(turn: Turn, messages: Sequence[ModelMessage]) -> None:
    """按模型消息里的原始位置恢复思考、正文和工具，不从合并后的文本猜分段。

    Args:
        turn: 要填充的轮次，已有的活动记录和卡片仍用于显示详细状态。
        messages: 本轮已提交的消息，或继续回答时恢复出的执行检查点。
    """
    remaining = list(turn.executions)
    web_ids = {card.id for card in turn.web_cards}
    task_ids = _task_cards(messages, {item.id for item in turn.activity if item.kind == "task"})
    placed_tasks: set[str] = set()
    turn.timeline = []
    activity = []
    text = []
    for index, response in enumerate(messages):
        if not isinstance(response, ModelResponse):
            continue
        for part in response.parts:
            if isinstance(part, ThinkingPart) and part.content:
                turn.timeline.append(ThinkingStep(text=part.content))
            elif isinstance(part, TextPart) and part.content:
                text.append(part.content)
                turn.append_text_step(part.content)
            elif isinstance(part, ToolCallPart):
                card = None
                job = task_ids.get((index, part.tool_name, part.tool_call_id))
                if part.tool_name == "run_command":
                    command = part.args_as_dict().get("command")
                    card = next((c for c in remaining if c.command == command), None)
                if card is not None:
                    remaining.remove(card)
                    kind, card_id = "command", card.id
                    if card.preamble is None:
                        card.preamble = "\n\n".join(text)
                elif job and job not in placed_tasks:
                    # 继续回答时重新提交可能取回同一份回执，任务卡片只展示一次。
                    kind, card_id = "task", job
                    placed_tasks.add(job)
                elif part.tool_name in {"web_search", "web_fetch"} and part.tool_call_id in web_ids:
                    kind, card_id = "web", part.tool_call_id
                else:
                    turn.timeline.append(ToolStep(name=part.tool_name))
                    continue
                turn.timeline.append(CardStep(kind=kind, id=card_id))
                activity.append(ToolActivity(kind=kind, id=card_id, preamble="\n\n".join(text)))
                text.clear()
    if not turn.activity:
        turn.activity = activity
    # 旧客户端仍可读取纯文本，网页按 timeline 展示各段。
    turn.thinking = "\n\n".join(step.text for step in turn.timeline if isinstance(step, ThinkingStep))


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
    messages: dict[str, list[ModelMessage]] = {}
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
            messages.setdefault(tid, []).append(message)
        elif isinstance(message, ModelResponse):
            metadata = message.metadata or {}
            tid = metadata.get("moegal_turn_id", message.run_id)
            if tid not in prompts:
                continue
            messages[tid].append(message)
            if (model := metadata.get("moegal_model")) is not None:
                turn = turns[tid] = Turn(
                    execution_environment=metadata.get("moegal_execution_environment", "sandbox"),
                    id=tid, user=prompts.pop(tid), attachments=metadata.get("moegal_uploads", []), task_update=metadata.get("moegal_task_update", False),
                    waiting_for_tasks=metadata.get("moegal_waiting_for_tasks", False),
                    waiting_task_ids=metadata.get("moegal_waiting_task_ids", []),
                    assistant=metadata.get("moegal_reply_prefix", "") + (message.text or ""),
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
                restore_timeline(turn, messages.pop(tid))
    for tid, value in (record.metadata or {}).get("moegal_turns", {}).items():
        if tid in turns:
            continue  # The result was committed before its pending entry was cleaned up.
        live = live_turns.get((record.conversation_id, tid))
        # 读取任务状态期间可能有新增量，快照中的分段必须与当时的 SSE 偏移一致。
        turn = live.model_copy(update={"timeline": live.timeline.copy()}) if live else Turn.model_validate(value)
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
