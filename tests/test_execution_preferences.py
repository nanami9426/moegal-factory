"""执行环境偏好与运行环境的可用性互不影响，不运行任何命令。"""

import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx

from moegal_factory.app import app
from moegal_factory.config import Model
from moegal_factory.environment import selected_environment
from tests.services import test_services


URL = "/auth/execution-environment"


class ExecutionPreferences(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await self.enterAsyncContext(test_services(model=Model()))
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ))
        self.credentials = {"username": "owner", "password": "test-password"}

    async def test_login_validation_and_same_origin_required(self) -> None:
        client = self.client
        choice = {"environment": "windows"}
        self.assertEqual((await client.get(URL)).status_code, 401)
        self.assertEqual((await client.put(URL, json=choice)).status_code, 401)
        account = (await client.post("/auth/register", json=self.credentials)).raise_for_status().json()
        self.assertNotIn("environment", account)
        with patch.object(app.state.sessions, "windows_available", return_value=True):
            self.assertEqual((await client.get(URL)).raise_for_status().json(), {
                "environment": "sandbox", "windows_available": True, "sandbox_available": False,
            })
            for headers, code in (
                ({"Origin": "https://other.test"}, 403),
                ({"Sec-Fetch-Site": "cross-site"}, 403),
                ({"X-Moegal-User": str(uuid4())}, 401),
            ):
                response = await client.put(URL, json=choice, headers=headers)
                self.assertEqual(response.status_code, code)
            for body in ({}, {"environment": "other"}, {**choice, "owner": account["id"]}):
                self.assertEqual((await client.put(URL, json=body)).status_code, 422)
        self.assertEqual(await selected_environment(app.state.auth.pool, account["id"]), "sandbox")

    async def test_account_isolation_relogin_and_unavailable_environments(self) -> None:
        client = self.client
        account = (await client.post("/auth/register", json=self.credentials)).raise_for_status().json()
        owner = account["id"]
        with patch.object(app.state.sessions, "windows_available", return_value=True):
            saved = await client.put(URL, json={"environment": "windows"}, headers={"Origin": "http://test"})
            self.assertEqual(saved.raise_for_status().json(), {
                "environment": "windows", "windows_available": True, "sandbox_available": False,
            })
            self.assertEqual((await client.get(URL)).json(), saved.json())
            self.assertEqual(await selected_environment(app.state.auth.pool, owner), "windows")
            other = await client.post("/auth/register", json={**self.credentials, "username": "other"})
            other.raise_for_status()
            self.assertEqual((await client.get(URL)).json()["environment"], "sandbox")
            second = await client.put(URL, json={"environment": "windows"})
            self.assertEqual(second.raise_for_status().json(), saved.json())
            (await client.put(URL, json={"environment": "sandbox"})).raise_for_status()
            self.assertEqual((await client.post("/auth/login", json=self.credentials)).json(), account)

        # 切换部署后即使只有沙箱可用，也保留原选择。两种环境均可在不可用时保存。
        with patch.object(app.state.sessions, "windows_available", return_value=False):
            with patch.object(app.state.sessions, "sandbox", client):
                current = (await client.get(URL)).raise_for_status().json()
                self.assertEqual(current, {
                    "environment": "windows", "windows_available": False, "sandbox_available": True,
                })
                self.assertEqual(await selected_environment(app.state.auth.pool, owner), "windows")
            reset = await client.put(URL, json={"environment": "sandbox"})
            self.assertEqual(reset.raise_for_status().json(), {
                "environment": "sandbox", "windows_available": False, "sandbox_available": False,
            })
            self.assertEqual(await selected_environment(app.state.auth.pool, owner), "sandbox")
            unavailable = await client.put(URL, json={"environment": "windows"})
            self.assertEqual(unavailable.raise_for_status().json(), {
                "environment": "windows", "windows_available": False, "sandbox_available": False,
            })
            self.assertEqual(await selected_environment(app.state.auth.pool, owner), "windows")
