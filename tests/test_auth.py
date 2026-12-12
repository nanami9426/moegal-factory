import asyncio
import unittest
from io import BytesIO
from uuid import uuid4

import httpx
from PIL import Image, PngImagePlugin

from moegal_factory.app import app
from moegal_factory.auth.avatar import MAX_AVATAR_BYTES
from moegal_factory.auth.routes import COOKIE
from moegal_factory.auth.store import token_digest
from moegal_factory.config import Model
from tests.services import test_services


def avatar_png(color: str = "purple", size: int = 256) -> bytes:
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text("Comment", "private metadata")
    data = BytesIO()
    Image.new("RGBA", (size, size), color).save(data, "PNG", pnginfo=metadata)
    return data.getvalue()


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

    async def test_avatar_persists_per_account_and_can_be_reset(self) -> None:
        client = self.client
        url = "/auth/avatar"
        headers = {"Content-Type": "image/png"}
        for method in ("GET", "PUT", "DELETE"):
            self.assertEqual((await client.request(method, url)).status_code, 401)
        user = (await client.post("/auth/register", json=self.credentials)).json()
        self.assertIsNone(user["avatar_version"])
        self.assertEqual((await client.get(url)).status_code, 404)

        uploaded = await client.put(url, headers=headers, content=avatar_png())
        uploaded.raise_for_status()
        version = uploaded.json()["avatar_version"]
        self.assertTrue(version)
        self.assertEqual((await client.get("/auth/me")).json(), uploaded.json())
        first = await client.get(url, params={"v": version})
        self.assertEqual(first.headers["content-type"], "image/png")
        self.assertIn("no-store", first.headers["cache-control"])
        with Image.open(BytesIO(first.content)) as image:
            self.assertEqual(image.size, (256, 256))
            self.assertEqual(image.getpixel((0, 0)), (128, 0, 128, 255))
            self.assertNotIn("Comment", image.info)

        other = {**self.credentials, "username": "Finch"}
        await client.post("/auth/register", json=other)
        self.assertEqual((await client.get(url, params={"v": version})).status_code, 404)
        await client.put(url, headers=headers, content=avatar_png("green"))
        self.assertEqual((await client.get(url, params={"v": version})).status_code, 404)
        self.assertIsNone((await client.delete(url)).json()["avatar_version"])
        self.assertEqual((await client.post("/auth/login", json=self.credentials)).json(), uploaded.json())
        self.assertEqual((await client.get(url)).content, first.content)

        changed = await client.put(url, headers=headers, content=avatar_png("blue"))
        self.assertNotEqual(changed.json()["avatar_version"], version)
        self.assertEqual((await client.get(url, params={"v": version})).status_code, 404)
        self.assertNotEqual((await client.get(url)).content, first.content)
        self.assertEqual((await client.delete(url)).json(), user)
        self.assertEqual((await client.get(url)).status_code, 404)
        self.assertEqual((await client.get("/auth/me")).json(), user)

    async def test_invalid_avatar_does_not_replace_current_image(self) -> None:
        client = self.client
        url = "/auth/avatar"
        await client.post("/auth/register", json=self.credentials)
        headers = {"Content-Type": "image/png"}
        valid = avatar_png()
        original = (await client.put(url, headers=headers, content=valid)).raise_for_status()
        animated = BytesIO()
        Image.new("RGB", (256, 256), "red").save(
            animated, "PNG", save_all=True, append_images=[Image.new("RGB", (256, 256), "blue")],
        )
        for body, extra, status in [
            (valid, {"Origin": "https://other.test"}, 403),
            (valid, {"X-Moegal-User": str(uuid4())}, 401),
            (valid, {"Content-Type": "image/jpeg"}, 415),
            (b"not a png", {}, 422),
            (valid[:64], {}, 422),
            (avatar_png(size=257), {}, 422),
            (animated.getvalue(), {}, 422),
            (bytes(MAX_AVATAR_BYTES + 1), {}, 413),
        ]:
            with self.subTest(size=len(body), extra=extra):
                result = await client.put(url, headers={**headers, **extra}, content=body)
                self.assertEqual(result.status_code, status)
        stale = await client.delete(url, headers={"X-Moegal-User": str(uuid4())})
        self.assertEqual(stale.status_code, 401)
        self.assertEqual((await client.get("/auth/me")).json(), original.json())
