"""从文件面板上传到真实 MCP 工具，再经会话快照和文件接口复用结果。"""

import asyncio
import os
import sys
from collections.abc import AsyncIterator
from io import BytesIO
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch
from uuid import UUID

import httpx
from PIL import Image
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from moegal_factory.app import app
from moegal_factory.chat.jobs import RunJobs
from moegal_factory.jobs.queue import TERMINAL
from moegal_factory.mcp.config import MCPConfig, MCPServerConfig
from tests.services import TEST_MODEL_ID, test_services

KIND = "mcp.demo.copy"
PROGRAM = Path(__file__).resolve().parent / "fixtures" / "mcp_server.py"
DIRECTORY = "女主角/模型"
MODEL = b"glTF" + bytes(range(256))


class MCPAssetTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        settings = await self.enterAsyncContext(test_services())
        self.root = settings.native.workspace_root
        settings.mcp = MCPConfig(servers={
            "demo": MCPServerConfig(
                transport="stdio",
                environment="windows",
                command=sys.executable,
                args=("-I", "-B", str(PROGRAM)),
                background_tools=("copy",),
                workspace_tools={"copy": {"inputs": "inputs", "output_directory": "output_directory"}},
                max_concurrency=1,
                timeout_seconds=60,
            ),
        })
        self.enterContext(patch("moegal_factory.app.get_shell_path", return_value="pwsh.exe"))
        self.enterContext(patch("moegal_factory.app.monitor_jobs", return_value=None))
        self.enterContext(patch("moegal_factory.app.create_provider"))
        agent = Agent(FunctionModel(lambda *_: ModelResponse(parts=[TextPart("收到")])))
        self.enterContext(patch("moegal_factory.app.create_agent", return_value=agent))
        self.enterContext(patch("moegal_factory.app.create_title_agent", return_value=agent))
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test"),
        )
        registration = await self.client.post(
            "/auth/register", json={"username": "assets", "password": "test-password"},
        )
        self.owner = registration.raise_for_status().json()["id"]
        (await self.client.put("/auth/execution-environment", json={"environment": "windows"})).raise_for_status()

    async def chat(self, *, project: bool = False) -> tuple[RunJobs, str]:
        """创建真实会话，让面板、任务和文件查询共用账号与轮次。

        Args:
            project: 是否为这个会话新建项目。
        """
        body = {"message": "测试本机文件"}
        if project:
            created = await self.client.post("/workspaces", json={"name": "本机项目"})
            body["workspace_id"] = created.raise_for_status().json()["id"]
        chat = await self.client.post("/chat", json=body)
        key = chat.raise_for_status().json()["session_id"]
        detail = (await self.client.get(f"/sessions/{key}")).raise_for_status().json()
        files = await app.state.sessions.workspace_for_session(self.owner, UUID(key), "windows")
        jobs = RunJobs(
            app.state.sessions.jobs, self.owner, key, detail["turns"][0]["id"], files,
            TEST_MODEL_ID, body["message"], environment="windows",
        )
        base = f"/workspaces/{files.project_id}" if project else f"/sessions/{key}"
        return jobs, base

    async def upload(
        self,
        base: str,
        content: bytes | AsyncIterator[bytes] = MODEL,
        size: int = len(MODEL),
    ) -> dict:
        response = await self.client.post(
            base + "/uploads", params={"name": "原件.glb", "size": size}, content=content,
        )
        return {"upload_id": response.raise_for_status().json()["id"]}

    async def process(
        self,
        jobs: RunJobs,
        source: dict,
        directory: str = DIRECTORY,
        *,
        invalid: bool = False,
    ) -> dict:
        """提交给已登记的处理器，同步到终态，核对面板与 Agent 的结果。

        Args:
            jobs: 当前轮次绑定的任务入口。
            source: 原件 ID 或上次成功执行返回的工作区文件引用。
            directory: 希望写入的工作区相对目录。
            invalid: 是否预期输入在启动处理器前已失效。
        """
        receipt = await jobs.submit_task(
            KIND, {"title": "模型处理报告"}, "处理模型", inputs=[source], output_directory=directory,
        )
        self.assertNotIn("error", receipt)
        job = receipt["id"]
        async with asyncio.timeout(60):
            while (row := await jobs.queue.sync(job))["state"] not in TERMINAL:
                await asyncio.sleep(0.05)
        # 数据库只保存参数、日志和文件引用，模型大小不影响这两列的大小。
        self.assertLess(len(row["payload"]) + len(row["snapshot"]), 16 * 1024)
        task = await jobs.get_task_result(job)
        self.assertEqual(task["state"], "failed" if invalid else "completed", task)
        result = task["result"]
        if invalid:
            self.assertEqual(result["error_type"], "input")
            self.assertNotIn("outputs", result)
            return result
        detail = (await self.client.get(f"/sessions/{jobs.key}")).raise_for_status().json()
        panel = next(item for item in detail["turns"][0]["tasks"] if item["id"] == job)
        self.assertEqual(panel["result"], result)
        self.assertEqual(panel["progress"], 100)
        self.assertEqual(result["workspace"], jobs.project or jobs.key)
        self.assertEqual(result["warnings"], ["请检查预览"])
        self.assertTrue(result["needs_review"])
        logs = await jobs.queue.logs(jobs.owner, jobs.key, job)
        self.assertIn("复制模型", "".join(line["content"] for line in logs["entries"]))
        return result

    async def test_project_and_session_share_outputs_with_files_and_next_task(self) -> None:
        for project in (False, True):
            with self.subTest(project=project):
                jobs, base = await self.chat(project=project)
                source = await self.upload(base)
                result = await self.process(jobs, source)
                self.assertEqual(result["source"], "user_upload/原件.glb")
                model, image, report = result["outputs"]
                self.assertEqual(model["path"], DIRECTORY + "/out.glb")
                self.assertEqual(model["size"], len(MODEL))
                for ref, role in zip(result["outputs"], ("model", "preview", "report"), strict=True):
                    info = (await self.client.get(base + "/file-info", params={"path": ref["path"]})).json()
                    self.assertEqual(ref["role"], role)
                    for field in ("size", "version", "media_type"):
                        self.assertEqual(ref[field], info[field])
                preview = await self.client.get(
                    base + "/image", params={"path": image["path"], "version": image["version"]},
                )
                with Image.open(BytesIO(preview.raise_for_status().content)) as picture:
                    self.assertEqual(picture.size, (8, 4))
                text = await self.client.get(base + "/file", params={"path": report["path"]})
                self.assertEqual(text.raise_for_status().json()["content"], "模型处理报告")
                next_result = await self.process(jobs, model, "下一步")
                self.assertEqual(next_result["source"], model["path"])
                copied = next_result["outputs"][0]
                download = await self.client.get(
                    base + "/download", params={"path": copied["path"], "version": copied["version"]},
                )
                self.assertEqual(download.raise_for_status().content, MODEL)
                names = [item["name"] for item in (await self.client.get(base + "/files")).json()]
                self.assertNotIn("artifacts", names)

    async def test_changed_moved_and_deleted_files_invalidate_previous_references(self) -> None:
        jobs, base = await self.chat()
        result = await self.process(jobs, await self.upload(base))
        model, image, report = result["outputs"]
        # 模拟其他本机软件修改文件，另外两项通过面板移动和删除。
        path = self.root / "sessions" / self.owner / jobs.key / model["path"]
        # 大小保持不变，确认复用检查能识别同路径、同大小的新版本。
        previous = path.stat()
        path.write_bytes(b"x" * len(MODEL))
        os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns + 2_000_000_000))
        stale = await self.client.get(
            base + "/download", params={"path": model["path"], "version": model["version"]},
            headers={"Range": "bytes=0-3"},
        )
        self.assertEqual(stale.status_code, 409)
        for operation in (
            {"action": "move", "path": image["path"], "destination": "副本.png"},
            {"action": "delete", "path": report["path"]},
        ):
            (await self.client.post(base + "/file-operations", json=operation)).raise_for_status()
        for ref in result["outputs"]:
            with self.subTest(path=ref["path"]):
                await self.process(jobs, ref, "失效文件", invalid=True)

    async def test_task_preview_rejects_a_new_image_at_the_same_path(self) -> None:
        jobs, base = await self.chat(project=True)
        assert jobs.project is not None
        result = await self.process(jobs, await self.upload(base))
        image = result["outputs"][1]
        path = self.root / "projects" / self.owner / jobs.project / image["path"]
        Image.new("RGB", (32, 32), "red").save(path)
        stale = await self.client.get(
            base + "/image", params={"path": image["path"], "version": image["version"]},
        )
        self.assertEqual(stale.status_code, 409)
        current = await self.client.get(base + "/image", params={"path": image["path"]})
        with Image.open(BytesIO(current.raise_for_status().content)) as picture:
            self.assertEqual(picture.size, (32, 32))

    async def test_upload_id_is_scoped_and_does_not_follow_replacement(self) -> None:
        jobs, base = await self.chat()
        source = await self.upload(base)
        other, project = await self.chat(project=True)
        await self.upload(project)
        await self.process(other, source, invalid=True)
        (await self.client.delete(base + "/uploads/" + source["upload_id"])).raise_for_status()
        self.assertNotEqual(source, await self.upload(base))
        await self.process(jobs, source, invalid=True)

    @skipUnless(os.getenv("MOEGAL_TEST_LARGE_MCP") == "1", "需约 1 GiB 临时空间")
    async def test_large_model_stream(self) -> None:
        """分块上传 501 MiB 模拟模型，真实复制到指定目录，只下载开头和结尾。"""
        jobs, base = await self.chat(project=True)
        block = bytes(1024 * 1024)
        size = 501 * len(block)

        async def chunks() -> AsyncIterator[bytes]:
            yield b"glTF" + block[4:]
            for _ in range(499):
                yield block
            yield block[:-4] + b"tail"

        result = await self.process(jobs, await self.upload(base, chunks(), size))
        model = result["outputs"][0]
        self.assertEqual(model["size"], size)
        for offset, expected in ((0, b"glTF"), (size - 4, b"tail")):
            response = await self.client.get(
                base + "/download", params={"path": model["path"], "version": model["version"]},
                headers={"Range": f"bytes={offset}-{offset + 3}"},
            )
            self.assertEqual(response.status_code, 206)
            self.assertEqual(response.headers["content-range"], f"bytes {offset}-{offset + 3}/{size}")
            self.assertEqual(response.content, expected)
