import asyncpg


async def initialize(pool: asyncpg.Pool):
    async with pool.acquire() as conn, conn.transaction():
        if await conn.fetchval("SHOW server_encoding") != "UTF8":
            raise ValueError("Harness 需要 UTF-8 编码的 PostgreSQL 数据库")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id text PRIMARY KEY, username text NOT NULL, name_key text NOT NULL UNIQUE, password_hash text NOT NULL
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
            CREATE INDEX IF NOT EXISTS workspaces_owner ON workspaces(owner_id, created_at);
            CREATE TABLE IF NOT EXISTS moegal_deleted_workspaces (id text PRIMARY KEY, owner_id text NOT NULL);
            CREATE TABLE IF NOT EXISTS moegal_deleted_sessions (session_id text PRIMARY KEY, owner text NOT NULL);
        """)
