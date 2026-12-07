"""Filters and keyset pagination for the session's saved background tasks."""
from datetime import UTC, date, datetime, time
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, Field, ValidationError


JobState = Literal["submitting", "queued", "starting", "running", "completed", "failed", "interrupted", "timed_out", "cancelled"]


class TaskFilters(BaseModel):
    keywords: list[str]
    state: JobState | None
    created_from: AwareDatetime | None
    created_before: AwareDatetime | None


class TaskCursor(BaseModel):
    filters: TaskFilters
    score: int = Field(ge=0, le=2**63 - 1)
    created: AwareDatetime
    id: UUID


def _boundary(value: date | datetime | None, zone: ZoneInfo) -> datetime | None:
    if value is None:
        return None
    stamp = value if isinstance(value, datetime) else datetime.combine(value, time.min, zone)
    return stamp.astimezone(UTC)


async def search_tasks(pool, owner, session, zone: ZoneInfo, keywords=None, state=None,
                       created_from=None, created_before=None, cursor=None) -> dict:
    terms = sorted({word.strip().lower() for word in keywords or [] if word.strip()})
    filters = TaskFilters(keywords=terms, state=state, created_from=_boundary(created_from, zone),
                          created_before=_boundary(created_before, zone))
    after = None
    if cursor is not None:
        try:
            after = TaskCursor.model_validate_json(cursor)
        except ValidationError:
            return {"error": "无效的分页游标，请重新搜索。"}
        if any((terms, state, created_from, created_before)) and filters != after.filters:
            return {"error": "分页时请只传上页的 next_cursor，或使用相同的筛选条件。"}
        filters = after.filters
    if any("\x00" in word for word in filters.keywords):
        return {"error": "关键词中含有无效字符。"}
    if filters.created_from and filters.created_before and filters.created_from >= filters.created_before:
        return {"error": "起始时间须早于结束时间。"}

    rows = await pool.fetch("""
        SELECT j.id, j.description, j.created, j.state, hits.score
        FROM moegal_jobs AS j
        CROSS JOIN LATERAL (
            SELECT count(*) FILTER (WHERE in_task) AS score,
                   count(*) FILTER (WHERE NOT in_task AND strpos(lower(j.prompt), term) = 0) AS missing
            FROM (SELECT term, strpos(lower(j.description), term) > 0 OR strpos(lower(j.command), term) > 0 AS in_task
                  FROM unnest($3::text[]) AS terms(term)) AS matches
        ) AS hits
        WHERE j.owner=$1 AND j.session_id=$2 AND NOT j.discarded AND hits.missing=0
          AND ($4::text IS NULL OR j.state=$4)
          AND ($5::timestamptz IS NULL OR j.created >= $5)
          AND ($6::timestamptz IS NULL OR j.created < $6)
          AND ($7::bigint IS NULL OR (hits.score, j.created, j.id) < ($7, $8::timestamptz, $9::text))
        ORDER BY hits.score DESC, j.created DESC, j.id DESC
        LIMIT 6""", owner, session, filters.keywords, filters.state, filters.created_from, filters.created_before,
        after.score if after else None, after.created if after else None, str(after.id) if after else None)
    items = [{"id": row["id"], "description": row["description"], "created": row["created"].astimezone(zone).isoformat(),
              "state": row["state"]} for row in rows[:5]]
    next_cursor = None
    if len(rows) > 5:
        last = rows[4]
        next_cursor = TaskCursor(filters=filters, score=last["score"], created=last["created"], id=last["id"]).model_dump_json()
    return {"items": items, "next_cursor": next_cursor}
