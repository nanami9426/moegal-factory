import asyncio
import unittest
from uuid import uuid4

import httpx

from tests.services import test_services
from moegal_factory.app import app
from moegal_factory.auth.routes import COOKIE
from moegal_factory.auth.store import token_digest
from moegal_factory.config import Model


class Accounts(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await self.enterAsyncContext(test_services(model=Model()))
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
        self.assertEqual((await client.post("/chat", json={"message": "你好"})).status_code, 503)
        invalid = await client.post("/auth/register", json={**self.credentials, "password": "short"})
        self.assertEqual(invalid.status_code, 422)
        self.assertNotIn("short", invalid.text)
        token = client.cookies[COOKIE]
        pool = app.state.auth.pool
        self.assertTrue((await pool.fetchval("SELECT password_hash FROM users")).startswith("$argon2id$"))
        self.assertEqual(await pool.fetchval("SELECT digest FROM login_sessions"), token_digest(token))
        self.assertEqual((await client.post("/auth/logout")).status_code, 204)
        self.assertEqual((await client.get("/auth/me", headers={"Cookie": f"{COOKIE}={token}"})).status_code, 401)
        login = await client.post("/auth/login", json={**self.credentials, "username": "lARK"})
        self.assertEqual(login.json(), response.json())
        await pool.execute("UPDATE login_sessions SET expires=0")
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
