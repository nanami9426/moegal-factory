"""记录会话中止结果，并在用户下一次提问时把中止事件交给模型。"""
import json
from dataclasses import dataclass
from datetime import UTC, datetime

from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import DataCapabilityPart, OperatorSource

from .jobs import ACTIVE
from .schemas import StopReceipt


@dataclass(kw_only=True)
class UserStopEvent(DataCapabilityPart[str], namespace="moegal", tag="user_stop", attributes=("stop_ids",)):
    stop_ids: str


class StopContext(AbstractCapability):
    def __init__(self, pool, session_id, prompted_at):
        self.pool, self.session_id = pool, session_id
        self.prompted_at = prompted_at
        self.checked = False

    async def before_model_request(self, ctx, request_context):
        if not self.checked:
            # 一轮可能多次调用模型，只注入一次。是否已送达由保存会话的事务确认。
            rows = await self.pool.fetch("""SELECT id FROM moegal_chat_stops
                WHERE session_id=$1 AND outcome='stopped' AND NOT delivered AND confirmed_at <= $2
                ORDER BY confirmed_at,id""", self.session_id, self.prompted_at)
            if rows:
                ctx.enqueue(UserStopEvent(stop_ids=",".join(row["id"] for row in rows), source=OperatorSource(),
                                          content="用户已中止上一轮工作。请根据用户本次的新消息继续。"))
            self.checked = True
        return request_context


def is_stopping(record) -> bool:
    return record is not None and ((record.metadata or {}).get("moegal_stop") or {}).get("outcome") == "stopping"


async def write_stop(db, key, metadata, receipt):
    metadata["moegal_stop"] = receipt.model_dump()
    await db.execute("UPDATE moegal_conv_records SET metadata=$2 WHERE conversation_id=$1", key, json.dumps(metadata))


def clear_waiting(metadata, selecting):
    compact = metadata.pop("moegal_compact_pending", None)
    if compact:
        metadata.pop("moegal_compact_status", None)
    queue = metadata.pop("moegal_queue", [])
    cleared = [item["id"] for item in queue] + selecting
    if cleared:
        # 保留取消过的消息 ID，浏览器丢失回执后重发原 PUT 时不会重新入队。
        metadata.setdefault("moegal_cancelled_messages", []).extend(dict.fromkeys(cleared))
    return bool(cleared or compact)


async def begin_stop(db, record, operation, turns, interrupted, shells, selecting):
    key = record.conversation_id
    # 与后台任务登记使用同一把事务锁，覆盖确认时刚提交到队列里的任务。
    await db.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 1))", key)
    metadata = dict(record.metadata or {})
    cleared = clear_waiting(metadata, selecting)
    for turn in turns:
        saved = turn.model_copy(deep=True)
        saved.status, saved.error = "failed", "user_stopped"
        for card in saved.executions:
            if card.status == "running":
                card.status = "interrupted"
        metadata.setdefault("moegal_turns", {})[turn.id] = saved.model_dump(mode="json")
    jobs = await db.fetch("""UPDATE moegal_jobs SET cancel_requested=true WHERE session_id=$1 AND owner=$2
        AND NOT discarded AND state=ANY($3::text[]) RETURNING id""", key, record.scope, list(ACTIVE))
    outcome = "queue_cleared" if cleared else "finished"
    if interrupted or jobs or shells:
        outcome = "stopping"
    receipt = StopReceipt(id=operation, outcome=outcome)
    await db.execute("""INSERT INTO moegal_chat_stops(session_id,id,owner,outcome,interrupted_reply,cleared,jobs,shells,confirmed_at)
        VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)""", key, operation, record.scope, receipt.outcome,
                     interrupted, cleared, [row["id"] for row in jobs], shells, datetime.now(UTC))
    await write_stop(db, key, metadata, receipt)
    return receipt


async def finish_stop(db, record, operation):
    key = record.conversation_id
    jobs = await db.fetch("SELECT state,snapshot FROM moegal_jobs WHERE session_id=$1 AND id=ANY($2::text[])",
                          key, operation["jobs"])
    if any(job["state"] in ACTIVE for job in jobs):
        return False
    # DELETE 也可能返回已自然完成的任务，以沙箱最终回执决定是否写入用户中止提示。
    stopped = operation["interrupted_reply"] or any(json.loads(job["snapshot"]).get("ended_by_user") for job in jobs)
    if stopped:
        # 保留工具结果供下次提问使用，同时阻止这些旧任务再次主动唤醒 Agent。
        await db.execute("UPDATE moegal_jobs SET suppress_wake=true WHERE session_id=$1 AND delivered<2", key)
    outcome = await db.fetchval("""UPDATE moegal_chat_stops SET outcome=
        CASE WHEN $3 THEN 'stopped' WHEN cleared THEN 'queue_cleared' ELSE 'finished' END
        WHERE session_id=$1 AND id=$2 RETURNING outcome""", key, operation["id"], stopped)
    await write_stop(db, key, dict(record.metadata or {}), StopReceipt(id=operation["id"], outcome=outcome))
    return True
