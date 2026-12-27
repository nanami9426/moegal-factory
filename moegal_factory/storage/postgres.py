"""云端与旧版单库部署的 PostgreSQL 表、调度权和连接池。"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager

import asyncpg

from ..profiles import Mode


@asynccontextmanager
async def claim_database(dsn: str, mode: Mode | None) -> AsyncIterator[asyncpg.Connection]:
    """在业务表初始化和任务恢复前核对库归属，确保同一套表只有一个调度进程。

    Args:
        dsn: 本实例的 PostgreSQL 连接串。测试环境可通过 search_path 隔离表。
        mode: 运行模式。无 runtime 的旧部署只能打开旧库或空库。
    """
    if mode == "local":
        raise ValueError("本机实例只能使用 SQLite。")
    # 必须使用独立的长连接。池连接归还时会释放会话级咨询锁。
    connection = await asyncpg.connect(dsn, timeout=5, command_timeout=10)
    try:
        locked = await connection.fetchval(
            "SELECT pg_try_advisory_lock(hashtext('moegal.harness'), hashtext(current_schema()))"
        )
        if not locked:
            raise ValueError("当前数据库已有 Harness 正在调度，请检查端口和数据库配置。")
        expected = mode or "legacy"
        async with connection.transaction():
            await connection.execute("""
                CREATE TABLE IF NOT EXISTS moegal_runtime (
                    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
                    mode text NOT NULL CHECK (mode IN ('local', 'cloud', 'legacy'))
                )
            """)
            owner = await connection.fetchval("SELECT mode FROM moegal_runtime WHERE singleton")
            if owner is None:
                existing = await connection.fetchval("""
                    SELECT to_regclass('users') IS NOT NULL OR to_regclass('moegal_conv_records') IS NOT NULL
                        OR to_regclass('moegal_jobs') IS NOT NULL OR to_regclass('workspaces') IS NOT NULL
                """)
                if mode and existing:
                    raise ValueError("检测到未标记归属的旧业务库，请为新实例配置独立空库。")
                await connection.execute("INSERT INTO moegal_runtime(mode) VALUES ($1)", expected)
            elif owner != expected:
                raise ValueError(f"数据库属于 {owner}，当前模式是 {expected}，已拒绝启动。")
        yield connection
    finally:
        await connection.close()


@asynccontextmanager
async def harness_pool(dsn: str, mode: Mode | None) -> AsyncIterator[asyncpg.Pool]:
    """让业务连接池的生命周期受调度锁约束。

    Args:
        dsn: 当前实例的业务库。
        mode: 本机、云端或未指定模式的旧部署。
    """
    async with AsyncExitStack() as claims:
        lease = await claims.enter_async_context(claim_database(dsn, mode))
        reconnect = asyncio.Lock()

        async def check_owner(_connection: asyncpg.Connection) -> None:
            nonlocal lease
            if not lease.is_closed():
                return
            # PostgreSQL 重启时会释放会话锁。连接池可自动重连，调度权也必须先重新确认。
            async with reconnect:
                if lease.is_closed():
                    try:
                        lease = await claims.enter_async_context(claim_database(dsn, mode))
                    except ValueError as exc:
                        raise ConnectionError("当前实例无法重新取得数据库调度权。") from exc

        async with asyncpg.create_pool(
            dsn, min_size=1, max_size=5, timeout=5, command_timeout=10, setup=check_owner,
        ) as pool:
            yield pool


async def initialize(pool: asyncpg.Pool) -> None:
    """按原有 PostgreSQL 表结构建表并完成旧版升级，不参与本机 SQLite 初始化。"""
    async with pool.acquire() as conn, conn.transaction():
        if await conn.fetchval("SHOW server_encoding") != "UTF8":
            raise ValueError("Harness 需要 UTF-8 编码的 PostgreSQL 数据库")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id text PRIMARY KEY, username text NOT NULL, name_key text NOT NULL UNIQUE, password_hash text NOT NULL
            );
            CREATE TABLE IF NOT EXISTS user_avatars (
                user_id text PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                version text NOT NULL, png bytea NOT NULL
            );
            CREATE TABLE IF NOT EXISTS user_model_preferences (
                user_id text PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                hidden_model_ids text[] NOT NULL
            );
            CREATE TABLE IF NOT EXISTS user_model_efforts (
                user_id text REFERENCES users(id) ON DELETE CASCADE,
                model_id text NOT NULL, effort text NOT NULL,
                PRIMARY KEY (user_id, model_id)
            );
            CREATE TABLE IF NOT EXISTS user_execution_preferences (
                user_id text PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                environment text NOT NULL CHECK (environment IN ('sandbox', 'windows'))
            );
            CREATE TABLE IF NOT EXISTS login_sessions (
                digest text PRIMARY KEY, user_id text NOT NULL REFERENCES users(id), expires bigint NOT NULL
            );
            CREATE INDEX IF NOT EXISTS login_expiry ON login_sessions(expires);
            CREATE TABLE IF NOT EXISTS login_attempts (
                source text PRIMARY KEY, attempts integer NOT NULL, expires bigint NOT NULL
            );
            CREATE TABLE IF NOT EXISTS workspaces (
                id text PRIMARY KEY, owner_id text NOT NULL REFERENCES users(id), name text NOT NULL,
                created_at timestamptz NOT NULL, state text NOT NULL CHECK (state IN ('creating','active','removing'))
            );
            -- 旧项目和上传原件始终存放在文件服务上，账号的当前偏好不参与迁移。
            ALTER TABLE workspaces ADD COLUMN IF NOT EXISTS execution_environment text NOT NULL
                DEFAULT 'sandbox' CHECK (execution_environment IN ('sandbox','windows'));
            CREATE INDEX IF NOT EXISTS workspaces_owner ON workspaces(owner_id, created_at);
            CREATE TABLE IF NOT EXISTS moegal_deleted_workspaces (id text PRIMARY KEY, owner_id text NOT NULL);
            CREATE TABLE IF NOT EXISTS moegal_deleted_sessions (session_id text PRIMARY KEY, owner text NOT NULL);
            CREATE TABLE IF NOT EXISTS moegal_uploads (
                id text PRIMARY KEY, owner text NOT NULL REFERENCES users(id), name text NOT NULL,
                size bigint NOT NULL, digest text, state text NOT NULL, kind text, scope text,
                request_key text, original_name text NOT NULL, intent text NOT NULL,
                created timestamptz NOT NULL DEFAULT now()
            );
            CREATE UNIQUE INDEX IF NOT EXISTS moegal_upload_request ON moegal_uploads(owner,request_key);
            ALTER TABLE moegal_uploads ADD COLUMN IF NOT EXISTS image_info jsonb;
            ALTER TABLE moegal_uploads ADD COLUMN IF NOT EXISTS execution_environment text NOT NULL
                DEFAULT 'sandbox' CHECK (execution_environment IN ('sandbox','windows'));
            CREATE INDEX IF NOT EXISTS moegal_upload_scope ON moegal_uploads(owner,kind,scope);
            CREATE UNIQUE INDEX IF NOT EXISTS moegal_upload_name_per_environment
                ON moegal_uploads(owner,kind,scope,execution_environment,lower(name));
            DROP INDEX IF EXISTS moegal_upload_name;
            CREATE TABLE IF NOT EXISTS moegal_session_upload_dirs (
                owner text NOT NULL, session_id text NOT NULL,
                execution_environment text NOT NULL DEFAULT 'sandbox' CHECK (execution_environment IN ('sandbox','windows')),
                PRIMARY KEY(owner,session_id,execution_environment)
            );
            CREATE TABLE IF NOT EXISTS moegal_upload_cleanup (
                owner text NOT NULL, session_id text NOT NULL,
                execution_environment text NOT NULL DEFAULT 'sandbox' CHECK (execution_environment IN ('sandbox','windows')),
                PRIMARY KEY(owner,session_id,execution_environment)
            );
            -- 普通聊天可在两处各有一个目录，升级时保留旧的待清理记录。
            DO $$
            BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid='moegal_session_upload_dirs'::regclass
                               AND attname='execution_environment' AND NOT attisdropped) THEN
                    ALTER TABLE moegal_session_upload_dirs
                        ADD COLUMN execution_environment text NOT NULL DEFAULT 'sandbox'
                            CHECK (execution_environment IN ('sandbox','windows')),
                        DROP CONSTRAINT moegal_session_upload_dirs_pkey,
                        ADD PRIMARY KEY(owner,session_id,execution_environment);
                END IF;
                IF NOT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid='moegal_upload_cleanup'::regclass
                               AND attname='execution_environment' AND NOT attisdropped) THEN
                    ALTER TABLE moegal_upload_cleanup
                        ADD COLUMN execution_environment text NOT NULL DEFAULT 'sandbox'
                            CHECK (execution_environment IN ('sandbox','windows')),
                        DROP CONSTRAINT moegal_upload_cleanup_pkey,
                        ADD PRIMARY KEY(owner,session_id,execution_environment);
                END IF;
            END $$;
            CREATE TABLE IF NOT EXISTS moegal_chat_stops (
                session_id text NOT NULL, id text NOT NULL, owner text NOT NULL,
                confirmed_at timestamptz NOT NULL,
                outcome text NOT NULL, interrupted_reply boolean NOT NULL, cleared boolean NOT NULL,
                jobs text[] NOT NULL, shells text[] NOT NULL, aliases text[] NOT NULL DEFAULT '{}',
                delivered boolean NOT NULL DEFAULT false,
                PRIMARY KEY(session_id,id)
            );
            CREATE INDEX IF NOT EXISTS moegal_stops_pending ON moegal_chat_stops(session_id) WHERE outcome='stopping';
            CREATE TABLE IF NOT EXISTS moegal_jobs (
                id text PRIMARY KEY, owner text NOT NULL, session_id text NOT NULL, turn_id text NOT NULL,
                project text, model text NOT NULL, prompt text NOT NULL, command text NOT NULL, description text NOT NULL,
                created timestamptz NOT NULL DEFAULT now(), state text NOT NULL DEFAULT 'submitting',
                snapshot jsonb NOT NULL DEFAULT '{}', delivered integer NOT NULL DEFAULT 0, wake_failed integer NOT NULL DEFAULT 0,
                cancel_requested boolean NOT NULL DEFAULT false, discarded boolean NOT NULL DEFAULT false,
                confirm_later boolean NOT NULL DEFAULT false
            );
            ALTER TABLE moegal_jobs ADD COLUMN IF NOT EXISTS backend text NOT NULL DEFAULT 'sandbox';
            ALTER TABLE moegal_jobs ADD COLUMN IF NOT EXISTS kind text NOT NULL DEFAULT 'shell';
            ALTER TABLE moegal_jobs ADD COLUMN IF NOT EXISTS payload jsonb NOT NULL DEFAULT '{}';
            -- 旧版只有 native 在本机执行。只回填一次，MCP 后续换位置不改变历史任务的归属。
            DO $$
            BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid='moegal_jobs'::regclass
                               AND attname='execution_environment' AND NOT attisdropped) THEN
                    ALTER TABLE moegal_jobs ADD COLUMN execution_environment text NOT NULL
                        DEFAULT 'sandbox' CHECK (execution_environment IN ('sandbox','windows'));
                    UPDATE moegal_jobs SET execution_environment='windows' WHERE backend='native';
                END IF;
            END $$;
            ALTER TABLE moegal_jobs ADD COLUMN IF NOT EXISTS notice jsonb;
            ALTER TABLE moegal_jobs ADD COLUMN IF NOT EXISTS list_hidden boolean NOT NULL DEFAULT false;
            ALTER TABLE moegal_jobs ADD COLUMN IF NOT EXISTS suppress_wake boolean NOT NULL DEFAULT false;
            UPDATE moegal_jobs SET notice=jsonb_build_object('at', now())
                WHERE notice IS NULL AND delivered < 2 AND NOT discarded
                  AND state IN ('completed','failed','timed_out','cancelled','interrupted');
            CREATE INDEX IF NOT EXISTS moegal_jobs_session ON moegal_jobs(owner,session_id,created);
            -- 升级前已提交的云端命令可能在新版节点上首次创建工作目录。
            INSERT INTO moegal_session_upload_dirs(owner,session_id,execution_environment)
                SELECT owner,session_id,'sandbox' FROM moegal_jobs
                WHERE project IS NULL AND backend='sandbox' AND kind='shell' AND NOT discarded
                    AND state IN ('submitting','queued','starting','running')
                ON CONFLICT DO NOTHING;
            CREATE INDEX IF NOT EXISTS moegal_jobs_pending ON moegal_jobs(created) WHERE delivered < 2;
            CREATE INDEX IF NOT EXISTS moegal_jobs_poll ON moegal_jobs(created)
                WHERE state IN ('submitting','queued','starting','running') OR cancel_requested;
        """)
