import asyncio
import os
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import httpx

from moegal_factory.app import app
from moegal_factory.auth.routes import COOKIE
from moegal_factory.auth.store import token_digest
from moegal_factory.database import migrate_chat_ownership


class Accounts(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "history.db"
        self.enterContext(patch.dict(os.environ, {"MOEGAL_DB_PATH": str(self.path), "DEEPSEEK_API_KEY": ""}))
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"))
        self.credentials = {"username": " Lark ", "password": "good-password"}

    async def test_session_lifecycle_without_provider(self):
        client = self.client
        for path in ("/auth/me", "/models", "/sessions", f"/sessions/{uuid4()}/events"):
            self.assertEqual((await client.get(path)).status_code, 401)
        response = await client.post("/auth/register", json=self.credentials)
        self.assertEqual(response.status_code, 201)
        self.assertIn("HttpOnly", response.headers["set-cookie"])
        self.assertEqual(response.json()["username"], "Lark")
        self.assertEqual((await client.get("/auth/me")).json(), response.json())
        self.assertEqual((await client.get("/models")).status_code, 503)
        invalid = await client.post("/auth/register", json={**self.credentials, "password": "short"})
        self.assertEqual(invalid.status_code, 422)
        self.assertNotIn("short", invalid.text)
        token = client.cookies[COOKIE]
        with closing(sqlite3.connect(self.path)) as db:
            self.assertTrue(db.execute("SELECT password_hash FROM users").fetchone()[0].startswith("$argon2id$"))
            self.assertEqual(db.execute("SELECT digest FROM login_sessions").fetchone()[0], token_digest(token))
        self.assertEqual((await client.post("/auth/logout")).status_code, 204)
        self.assertEqual((await client.get("/auth/me", headers={"Cookie": f"{COOKIE}={token}"})).status_code, 401)
        login = await client.post("/auth/login", json={**self.credentials, "username": "lARK"})
        self.assertEqual(login.json(), response.json())
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE login_sessions SET expires=0")
        self.assertEqual((await client.get("/auth/me")).status_code, 401)

    async def test_parallel_registration_and_throttle(self):
        results = await asyncio.gather(*(self.client.post("/auth/register", json={**self.credentials, "username": name})
                                         for name in ("lark", " LARK ")))
        self.assertEqual(sorted(r.status_code for r in results), [201, 409])
        for _ in range(10):
            response = await self.client.post("/auth/login", json={**self.credentials, "password": "incorrect"})
            self.assertEqual(response.status_code, 401)
        self.assertEqual((await self.client.post("/auth/login", json=self.credentials)).status_code, 429)

    async def test_cross_origin_and_stale_browser_identity(self):
        response = await self.client.post("/auth/register", json=self.credentials, headers={"Origin": "https://other.test"})
        self.assertEqual(response.status_code, 403)
        (await self.client.post("/auth/register", json=self.credentials)).raise_for_status()
        self.assertEqual((await self.client.post("/chat", json={"message": "old draft"},
                                                 headers={"X-Moegal-User": str(uuid4())})).status_code, 401)


class MigrationTests(unittest.TestCase):
    def test_only_legacy_history_is_cleared(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.db"
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("CREATE TABLE conversation_messages (sha256 TEXT PRIMARY KEY, message TEXT NOT NULL)")
                db.execute("INSERT INTO conversation_messages VALUES ('old', 'old prompt')")
                db.execute("CREATE TABLE moegal_turns (partial TEXT)")
                db.execute("INSERT INTO moegal_turns VALUES ('old partial reply')")
                db.execute("CREATE TABLE moegal_deleted_sessions (session_id TEXT PRIMARY KEY)")
                db.execute("INSERT INTO moegal_deleted_sessions VALUES ('legacy')")
            migrate_chat_ownership(path)
            with closing(sqlite3.connect(path)) as db, db:
                self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='moegal_turns'").fetchone())
                self.assertEqual(db.execute("SELECT * FROM conversation_messages").fetchall(), [])
                self.assertEqual(db.execute("SELECT * FROM moegal_deleted_sessions").fetchall(), [])
                db.execute("INSERT INTO conversation_messages VALUES ('new', 'new prompt')")
            migrate_chat_ownership(path)
            migrate_chat_ownership(path)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT message FROM conversation_messages").fetchone(), ("new prompt",))
