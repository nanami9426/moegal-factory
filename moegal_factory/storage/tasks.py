"""任务检索、取消和自动续答的数据库操作。"""

from . import Pool, Row
from .sql import SQLITE, sql

_POSTGRES_SEARCH = """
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
LIMIT 6
"""

_SQLITE_SEARCH = """
WITH terms AS (SELECT casefold(value) AS term FROM json_each($3)),
scored AS (
    SELECT j.id, j.description, j.created, j.state,
           (SELECT count(*) FROM terms
            WHERE instr(casefold(j.description), term)>0 OR instr(casefold(j.command), term)>0) AS score
    FROM moegal_jobs j
    WHERE j.owner=$1 AND j.session_id=$2 AND NOT j.discarded
      AND NOT EXISTS (
          SELECT 1 FROM terms WHERE instr(casefold(j.description),term)=0
          AND instr(casefold(j.command),term)=0 AND instr(casefold(j.prompt),term)=0
      )
      AND ($4 IS NULL OR j.state=$4)
      AND ($5 IS NULL OR j.created >= $5)
      AND ($6 IS NULL OR j.created < $6)
)
SELECT * FROM scored WHERE $7 IS NULL OR (score,created,id)<($7,$8,$9)
ORDER BY score DESC,created DESC,id DESC LIMIT 6
"""


def search_sql(pool: Pool) -> str:
    """两端均要求所有关键词命中，描述和命令的命中数决定排序。"""
    return _SQLITE_SEARCH if sql(pool) is SQLITE else _POSTGRES_SEARCH


async def cancel_request(
    pool: Pool,
    job: str,
    owner: str,
    session: str,
    active: list[str],
    actor: str,
) -> bool:
    """只登记首次取消请求，在同一条更新中保留取消发起人。

    Args:
        pool: 当前实例的业务库。
        job: 任务编号。
        owner: 已验证的账号。
        session: 所属会话。
        active: 允许取消的任务状态。
        actor: 用户或 Agent。
    """
    update = (
        "json_set(snapshot,'$.cancel_requested_by',$5)" if sql(pool) is SQLITE
        else "snapshot || jsonb_build_object('cancel_requested_by', $5::text)"
    )
    return bool(await pool.fetchval(
        f"""UPDATE moegal_jobs SET cancel_requested=true, snapshot={update}
            WHERE id=$1 AND owner=$2 AND session_id=$3 AND NOT discarded AND NOT cancel_requested
              AND state {sql(pool).contains(4)} RETURNING id""",
        job, owner, session, active, actor,
    ))


async def wake_candidates(pool: Pool, terminal: list[str]) -> list[Row]:
    """返回尚待通知的排队转执行事件或终态结果。"""
    dialect = sql(pool)
    return await pool.fetch(
        f"""SELECT * FROM moegal_jobs WHERE NOT discarded AND NOT suppress_wake AND
            ((delivered<2 AND wake_failed<2 AND state {dialect.contains(1)}) OR
             (delivered=0 AND wake_failed=0 AND NOT cancel_requested AND (confirm_later OR {dialect.admitted})
              AND snapshot->>'admitted' IS NOT NULL))
            ORDER BY created""", terminal,
    )


async def historical_native_kinds(pool: Pool) -> frozenset[str]:
    """查询曾登记过的本机任务类型，供退出服务的旧执行器回收任务。"""
    rows = await pool.fetch("SELECT DISTINCT kind FROM moegal_jobs WHERE backend='native' AND kind <> 'shell'")
    return frozenset(row["kind"] for row in rows)


async def discarded_jobs(pool: Pool, owner: str, session: str) -> list[str]:
    """列出删除会话时还需通知执行器清理的任务。"""
    rows = await pool.fetch(
        "SELECT id FROM moegal_jobs WHERE session_id=$1 AND owner=$2 AND discarded", session, owner,
    )
    return [row["id"] for row in rows]


async def discard_project(pool: Pool, owner: str, project: str, active: list[str]) -> bool:
    """标记项目任务取消，返回是否需要请求沙箱节点回收挂载。

    Args:
        pool: 所属实例的业务库。
        owner: 已验证的项目所有者。
        project: 待删除项目的 ID。
        active: 尚未进入终态的任务状态。
    """
    async with pool.acquire() as db, db.transaction():
        if not await db.fetchval(
            f"SELECT 1 FROM moegal_jobs WHERE owner=$1 AND project=$2 AND state {sql(db).contains(3)} LIMIT 1",
            owner, project, active,
        ):
            return False
        await db.execute(
            "UPDATE moegal_jobs SET discarded=true,cancel_requested=true WHERE owner=$1 AND project=$2",
            owner, project,
        )
        return bool(await db.fetchval(
            "SELECT 1 FROM moegal_jobs WHERE owner=$1 AND project=$2 AND backend='sandbox' LIMIT 1",
            owner, project,
        ))


async def suppress_wake(pool: Pool, job: str) -> None:
    """执行位置不符时保留任务结果，不触发续答。"""
    await pool.execute("UPDATE moegal_jobs SET suppress_wake=true WHERE id=$1", job)


async def record_failed_wake(pool: Pool, job: str, stage: int) -> None:
    """只推进失败阶段，晚到的早期通知不能覆盖终态。"""
    await pool.execute("UPDATE moegal_jobs SET wake_failed=$1 WHERE id=$2 AND wake_failed<$1", stage, job)
