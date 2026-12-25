"""Session-scoped adapter for SDK step persistence and safe tool continuation."""

import json
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any
from uuid import uuid4

import asyncpg
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import ModelMessage, ModelMessagesTypeAdapter, ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart
from pydantic_ai.tools import RunContext, ToolDefinition
from pydantic_ai_harness import StepPersistence
from pydantic_ai_harness.step_persistence import ContinuableSnapshot, InMemoryStepStore, StepEvent, ToolEffectRecord, is_provider_valid

from ..harness.policy import ExecutionPaused, turn_suffix
from .store import SessionDeleted

UNKNOWN_RESULT = "没有确认的执行结果。请核对实际状态，不要重复执行此操作。"
MUTATING_TOOLS = {"run_command", "submit_command", "cancel_task", "write_file", "manage_file", "delete_memory_file"}


def may_change_state(tool: str) -> bool:
    """恢复时即使原 MCP 服务已移除，也不重放没有确定回执的调用。"""
    return tool in MUTATING_TOOLS or tool.startswith("mcp_")


def effect_key(tool: str, args: dict[str, Any]) -> tuple[str, str]:
    return tool, json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)


class RecoveryStore(InMemoryStepStore):
    """保存同一轮次的最新完整边界、执行前沿以及工具回执。

    Args:
        pool: Harness 的 PostgreSQL 连接池。
        session: 已接纳并鉴权的会话 ID。
        turn: 不随 SDK 物理执行尝试变化的网页轮次 ID。
        attempt: 当前用户选择的尝试次数。
    """

    def __init__(
        self,
        pool: asyncpg.Pool,
        session: str,
        turn: str,
        attempt: int,
    ) -> None:
        super().__init__(max_snapshots_per_run=1)
        self.pool, self.session, self.turn, self.attempt = pool, session, turn, attempt
        self.physical_id = turn
        self.uncertain_calls: set[tuple[str, str]] = set()

    def capabilities(self) -> list[AbstractCapability]:
        # SDK 执行尝试 ID 与网页轮次 ID 不同；同轮重试不能覆盖旧的 SDK effect 标识。
        return [StepPersistence(store=self, run_id=str(uuid4()), capture_frontier=True), RecoveryEffects(self)]

    async def append_event(self, event: StepEvent) -> None:
        # 详细的步骤事件已有 RunTrace 持久化；这里仅保存实际恢复所需的边界和回执。
        pass

    async def _ensure(self, db: asyncpg.Connection) -> None:
        await db.execute("""INSERT INTO moegal_run_checkpoints(session_id,turn_id,attempt)
            SELECT conversation_id,$2,$3 FROM moegal_conv_records
            WHERE conversation_id=$1 AND (metadata::jsonb->'moegal_turns'->$2->>'attempt')::integer=$3
            ON CONFLICT DO NOTHING""", self.session, self.turn, self.attempt)
        if not await db.fetchval("""SELECT 1 FROM moegal_run_checkpoints
            WHERE session_id=$1 AND turn_id=$2 AND attempt=$3""", self.session, self.turn, self.attempt):
            raise SessionDeleted(self.session)

    async def save_snapshot(self, snapshot: ContinuableSnapshot) -> None:
        # 已提交的旧会话保存在 ConversationStore；恢复只附加未提交轮次的原始消息。
        suffix = turn_suffix(snapshot.messages, self.turn, self.physical_id)
        if not suffix:
            return
        payload = ModelMessagesTypeAdapter.dump_json(suffix).decode()
        async with self.pool.acquire() as db, db.transaction():
            await self._ensure(db)
            await db.execute("""UPDATE moegal_run_checkpoints SET frontier=$4,
                settled=CASE WHEN $5 THEN $4 ELSE settled END
                WHERE session_id=$1 AND turn_id=$2 AND attempt=$3""",
                self.session, self.turn, self.attempt, payload, snapshot.state == "complete")
            await db.execute("""DELETE FROM moegal_run_checkpoints
                WHERE session_id=$1 AND turn_id=$2 AND attempt<$3""", self.session, self.turn, self.attempt)
        # 快照只保存在 PostgreSQL；进程内基类仅供 SDK 查询本次工具 effect 状态。

    async def _effect(self, call_id: str, value: dict[str, Any]) -> None:
        async with self.pool.acquire() as db, db.transaction():
            await self._ensure(db)
            await db.execute("""UPDATE moegal_run_checkpoints SET effects=jsonb_set(effects,ARRAY[$4],
                COALESCE(effects->$4,'{}'::jsonb)||$5::jsonb)
                WHERE session_id=$1 AND turn_id=$2 AND attempt=$3""",
                self.session, self.turn, self.attempt, call_id, json.dumps(value, ensure_ascii=False))

    async def record_tool_effect(self, record: ToolEffectRecord) -> None:
        value = {"status": record.status, "tool": record.tool_name}
        if record.status == "started":
            value["return"] = None
        await self._effect(record.tool_call_id, value)
        await super().record_tool_effect(record)

    async def tool_return(self, call: ToolCallPart, result: Any) -> None:
        part = ToolReturnPart(call.tool_name, result, tool_call_id=call.tool_call_id)
        payload = ModelMessagesTypeAdapter.dump_json([ModelRequest(parts=[part])]).decode()
        await self._effect(call.tool_call_id, {"return": payload})

    async def restore(self) -> list[ModelMessage]:
        """读取最后的可恢复边界，关闭未配对工具调用而不是自动重放。"""
        row = await self.pool.fetchrow("""SELECT frontier,settled,effects FROM moegal_run_checkpoints
            WHERE session_id=$1 AND turn_id=$2 AND attempt<=$3 AND frontier IS NOT NULL
            ORDER BY attempt DESC LIMIT 1""", self.session, self.turn, self.attempt)
        if not row:
            return []
        messages = ModelMessagesTypeAdapter.validate_json(row["frontier"])
        effects = json.loads(row["effects"])
        # 部分流式输出没有确定的工具调用，不能作为继续执行的前沿。
        while messages and isinstance(messages[-1], ModelResponse) and (
                messages[-1].state != "complete" or not messages[-1].tool_calls):
            messages.pop()
        pending = {}
        calls = {}
        for message in messages:
            if isinstance(message, ModelResponse):
                for call in message.tool_calls:
                    pending[call.tool_call_id] = calls[call.tool_call_id] = call
            else:
                for part in message.parts:
                    if isinstance(part, ToolReturnPart) or getattr(part, "part_kind", "") == "retry-prompt":
                        pending.pop(part.tool_call_id, None)
                    if (isinstance(part, ToolReturnPart) and isinstance(part.content, dict)
                            and part.content.get("error") == UNKNOWN_RESULT
                            and (prior := calls.get(part.tool_call_id)) and may_change_state(prior.tool_name)):
                        self.uncertain_calls.add(effect_key(prior.tool_name, prior.args_as_dict()))
        if pending:
            returns = []
            for cid, call in pending.items():
                if payload := effects.get(cid, {}).get("return"):
                    returns.extend(ModelMessagesTypeAdapter.validate_json(payload)[0].parts)
                else:
                    if may_change_state(call.tool_name):
                        self.uncertain_calls.add(effect_key(call.tool_name, call.args_as_dict()))
                    returns.append(ToolReturnPart(call.tool_name,
                        {"status": "interrupted", "error": UNKNOWN_RESULT},
                        tool_call_id=cid))
            if messages and isinstance(messages[-1], ModelRequest):
                messages[-1] = replace(messages[-1], parts=[*messages[-1].parts, *returns])
            else:
                messages.append(ModelRequest(parts=returns, run_id=self.turn))
        if not messages or not is_provider_valid(messages):
            settled = ModelMessagesTypeAdapter.validate_json(row["settled"]) if row["settled"] else []
            returned = {p.tool_call_id for m in settled if isinstance(m, ModelRequest) for p in m.parts
                        if isinstance(p, ToolReturnPart) or getattr(p, "part_kind", "") == "retry-prompt"}
            # 只有不遗漏任何已登记的副作用时才能回退到完整边界。
            if (settled and is_provider_valid(settled) and set(effects) <= returned
                    and all(effect.get("status") != "started" for effect in effects.values())):
                if isinstance(settled[-1], ModelResponse) and not settled[-1].tool_calls:
                    settled.pop()
                return settled
            raise ExecutionPaused("无法安全恢复已保存的工具边界，请先核对工作区。")
        return messages


class RecoveryEffects(AbstractCapability):
    def __init__(self, store: RecoveryStore) -> None:
        self.store = store

    async def wrap_tool_execute(
        self,
        ctx: RunContext[None],
        *,
        call: ToolCallPart,
        tool_def: ToolDefinition,
        args: dict[str, Any],
        handler: Callable[[dict[str, Any]], Awaitable[Any]],
    ) -> Any:
        if effect_key(call.tool_name, call.args_as_dict()) in self.store.uncertain_calls:
            result = {"status": "interrupted", "error": UNKNOWN_RESULT}
            await self.store.tool_return(call, result)
            return result
        result = await handler(args)
        await self.store.tool_return(call, result)
        return result
