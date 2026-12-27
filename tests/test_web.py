import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from fastapi import FastAPI

from moegal_factory.web import WebUI


class WebRoutes(unittest.IsolatedAsyncioTestCase):
    async def test_page_navigation_and_static_files(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "index.html").write_text("<main>Moegal</main>", encoding="utf-8")
            (root / "assets").mkdir()
            (root / "assets" / "app.js").write_text("export {}", encoding="utf-8")
            app = FastAPI()
            app.mount("/", WebUI(root))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                         headers={"Accept": "text/html"}) as client:
                for path in ("/", "/profile", "/settings", "/settings/profile", "/settings/models",
                             "/settings/execution", "/c/chat", "/g/project", "/g/project/c/chat",
                             "/local", "/local/c/chat", "/cloud/g/project/c/chat", "/cloud/settings/models"):
                    with self.subTest(path=path):
                        response = await client.get(path)
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response.text, "<main>Moegal</main>")
                for path in ("/missing/page", "/profile/missing", "/settings/missing",
                             "/g/project/chat", "/g/project/other/chat"):
                    with self.subTest(path=path):
                        unknown = await client.get(path)
                        self.assertEqual(unknown.status_code, 404)
                        self.assertEqual(unknown.text, "<main>Moegal</main>")
                self.assertEqual((await client.get("/assets/app.js")).text, "export {}")
                for path in ("/sessions/missing", "/auth/missing", "/models/missing", "/workspaces/missing",
                             "/api/local/sessions/missing", "/api/cloud/tasks", "/tasks/missing",
                             "/assets/missing", "/fonts/missing.woff2", "/missing.svg"):
                    with self.subTest(path=path):
                        response = await client.get(path)
                        self.assertEqual(response.status_code, 404)
                        self.assertNotIn("text/html", response.headers["content-type"])
                self.assertEqual((await client.post("/g/project/c/chat")).status_code, 405)
                self.assertEqual((await client.post("/profile")).status_code, 405)
