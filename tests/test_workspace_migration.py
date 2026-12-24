"""验证升级保留旧文件位置，并允许同一普通聊天在两个环境各有一份同名原件。"""

from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import asyncpg

from deploy import http_status
from moegal_factory.database import initialize
from tests.services import test_services


class WorkspaceMigrationTests(IsolatedAsyncioTestCase):
    def test_status_identifies_old_workspace_nodes(self) -> None:
        with patch("deploy.http.client.HTTPConnection") as connection:
            response = connection.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = b'{"capabilities":["background_jobs"]}'
            for service in ("sandbox", "filesystem"):
                with self.subTest(service=service), self.assertRaisesRegex(ValueError, "普通聊天工作区"):
                    http_status("localhost", 5001, "/health", service=service)
            response.read.return_value = b'{"capabilities":["session_workspaces"]}'
            with self.assertRaisesRegex(ValueError, "分段下载"):
                http_status("localhost", 5001, "/health", service="filesystem")
            with self.assertRaisesRegex(ValueError, "后台任务"):
                http_status("localhost", 5002, "/health", service="sandbox")
            response.read.return_value = b'{"capabilities":["session_workspaces","workspace_files"]}'
            self.assertEqual(http_status("localhost", 5001, "/health", service="filesystem"), 200)
            response.read.return_value = b'{"capabilities":["session_workspaces","background_jobs"]}'
            with self.assertRaisesRegex(ValueError, "轮次文件接口"):
                http_status("localhost", 5002, "/health", service="sandbox")
            response.read.return_value = b'{"capabilities":["session_workspaces","background_jobs","turn_files"]}'
            self.assertEqual(http_status("localhost", 5002, "/health", service="sandbox"), 200)

    async def test_active_legacy_shell_jobs_register_session_for_cleanup(self) -> None:
        settings = await self.enterAsyncContext(test_services())
        pool = await self.enterAsyncContext(asyncpg.create_pool(
            settings.database.dsn.get_secret_value(), min_size=1, max_size=2,
        ))
        await initialize(pool)
        await pool.execute("""
            INSERT INTO moegal_jobs(id,owner,session_id,turn_id,project,model,prompt,command,description,state)
            VALUES ('1','user','pending','turn',NULL,'model','','pwd','','queued'),
                   ('2','user','finished','turn',NULL,'model','','pwd','','completed'),
                   ('3','user','shared','turn','project','model','','pwd','','running')
        """)
        await initialize(pool)
        await initialize(pool)
        rows = await pool.fetch("SELECT session_id,execution_environment FROM moegal_session_upload_dirs")
        self.assertEqual([tuple(row) for row in rows], [("pending", "sandbox")])

    async def test_upgrade_keeps_existing_projects_uploads_and_cleanup_in_cloud(self) -> None:
        settings = await self.enterAsyncContext(test_services())
        pool = await self.enterAsyncContext(asyncpg.create_pool(
            settings.database.dsn.get_secret_value(), min_size=1, max_size=2,
        ))
        # 只在独立测试 schema 中创建旧表，模拟用户已使用过项目、上传和删除。
        await pool.execute("""
            CREATE TABLE workspaces (
                id text PRIMARY KEY, owner_id text, name text, created_at timestamptz, state text
            );
            INSERT INTO workspaces VALUES ('project', 'owner', '已有项目', now(), 'active');
            CREATE TABLE moegal_uploads (
                id text PRIMARY KEY, owner text, request_key text, kind text, scope text, name text
            );
            CREATE UNIQUE INDEX moegal_upload_name ON moegal_uploads(owner,kind,scope,lower(name));
            INSERT INTO moegal_uploads VALUES ('old', 'owner', NULL, 'session', 'chat', '模型.glb');
            CREATE TABLE moegal_session_upload_dirs (owner text NOT NULL, session_id text PRIMARY KEY);
            CREATE TABLE moegal_upload_cleanup (owner text, session_id text, PRIMARY KEY(owner,session_id));
            INSERT INTO moegal_session_upload_dirs VALUES ('owner', 'chat');
            INSERT INTO moegal_upload_cleanup VALUES ('owner', 'deleted');
        """)
        await initialize(pool)
        for table in ("workspaces", "moegal_uploads", "moegal_session_upload_dirs", "moegal_upload_cleanup"):
            self.assertEqual(await pool.fetchval(f"SELECT execution_environment FROM {table}"), "sandbox")
        await pool.execute("""
            INSERT INTO moegal_session_upload_dirs VALUES ('owner', 'chat', 'windows');
            INSERT INTO moegal_upload_cleanup VALUES ('owner', 'deleted', 'windows');
            INSERT INTO moegal_uploads VALUES ('local', 'owner', NULL, 'session', 'chat', '模型.glb', NULL, 'windows');
        """)
        await initialize(pool)
        self.assertEqual(await pool.fetchval("SELECT count(*) FROM moegal_uploads"), 2)
        with self.assertRaises(asyncpg.UniqueViolationError):
            await pool.execute("""
                INSERT INTO moegal_uploads VALUES ('dup', 'owner', NULL, 'session', 'chat', '模型.GLB', NULL, 'windows')
            """)
