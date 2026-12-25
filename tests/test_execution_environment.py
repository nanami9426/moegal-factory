"""通过两个聊天入口核对 Agent 感知的环境、实际进程和任务归属。"""

import asyncio
import json
import struct
import sys
import tempfile
import unittest
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
from pydantic_ai import Agent
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel

from moegal_factory.app import app
from moegal_factory.chat.jobs import wake_id
from moegal_factory.config import Filesystem
from moegal_factory.jobs.queue import TERMINAL
from moegal_factory.mcp.config import MCPConfig, MCPServerConfig
from moegal_factory.runtime.powershell import get_shell_path
from tests.services import test_services

PREFERENCES = "/auth/execution-environment"
COMMANDS = {
    "本机写入": (
        "run_command",
        "Set-Content -LiteralPath shared.txt -Encoding UTF8 -Value '本机验证'; "
        "Get-Content -LiteralPath shared.txt -Encoding UTF8",
    ),
    "本机后台读取": (
        "submit_command",
        "Get-Content -LiteralPath shared.txt -Encoding UTF8",
    ),
    "读取普通聊天模型": ("run_command", "(Get-Item -LiteralPath 'user_upload/模型.glb').Length"),
    "云端前台": ("run_command", "printf cloud"),
    "云端后台": ("submit_command", "printf background"),
}


class ExecutionEnvironmentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        settings = await self.enterAsyncContext(test_services())
        self.settings = settings
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        settings.native.workspace_root = self.root
        self.instructions: dict[str, str] = {}
        self.tools: dict[str, set[str]] = {}
        self.pending = asyncio.Event()
        self.release = asyncio.Event()
        self.requests: list[httpx.Request] = []
        if not get_shell_path():
            # 非 Windows 主机也能验证选择、路由和恢复，只跳过需要真实进程的用例。
            self.enterContext(patch("moegal_factory.app.get_shell_path", return_value="powershell.exe"))
        self.enterContext(patch("moegal_factory.app.create_provider"))
        # 显式控制任务状态同步，确保在切换环境后才消费旧任务回执。
        self.enterContext(patch("moegal_factory.app.monitor_jobs", return_value=None))
        agent = Agent(FunctionModel(self.reply, stream_function=self.stream))
        self.enterContext(patch("moegal_factory.app.create_agent", return_value=agent))
        title = Agent(FunctionModel(lambda *_: ModelResponse(parts=[TextPart("环境验证")])))
        self.enterContext(patch("moegal_factory.app.create_title_agent", return_value=title))
        self.harness = await self.enterAsyncContext(AsyncExitStack())
        await self.harness.enter_async_context(app.router.lifespan_context(app))
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test")
        )
        user = await self.client.post(
            "/auth/register", json={"username": "tester", "password": "test-password"},
        )
        self.owner = user.raise_for_status().json()["id"]

    def reply(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        for part in messages[-1].parts:
            if isinstance(part, ToolReturnPart) and part.tool_name.startswith("mcp_"):
                self.mcp_result = part.content
            if isinstance(part, ToolReturnPart) and part.tool_name == "write_file":
                return ModelResponse(parts=[ToolCallPart("run_command", {
                    "command": "$p = Get-Content -LiteralPath input.txt -Encoding UTF8 -Raw; "
                               "Copy-Item -LiteralPath $p -Destination result.glb; (Get-Item result.glb).Length",
                    "description": "核对上传模型与工作目录",
                })])
            if isinstance(part, UserPromptPart) and isinstance(part.content, str):
                text = part.content
                self.instructions[text] = info.instructions or ""
                self.tools[text] = {tool.name for tool in info.function_tools}
                if text == "直接调用":
                    return ModelResponse(parts=[ToolCallPart("mcp_demo__peek", {"text": "检查目录"})])
                if text == "提交报告":
                    self.definition = next(tool for tool in info.function_tools if tool.name == "mcp_demo__work")
                    return ModelResponse(parts=[ToolCallPart("mcp_demo__work", {
                        "inputs": [], "output_directory": "验证", "report": True,
                    })])
                if text == "处理本机项目模型":
                    return ModelResponse(parts=[ToolCallPart("write_file", {
                        "path": "input.txt", "content": "user_upload/模型.glb", "expected_version": None,
                    })])
                if text in COMMANDS:
                    name, command = COMMANDS[text]
                    call = ToolCallPart(name, {"command": command, "description": text})
                    return ModelResponse(parts=[call])
        return ModelResponse(parts=[TextPart("完成")])

    async def stream(
        self,
        messages: list[ModelMessage],
        info: AgentInfo,
    ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
        response = self.reply(messages, info)
        if any(isinstance(p, UserPromptPart) and p.content == "等待" for p in messages[-1].parts):
            self.pending.set()
            await self.release.wait()
        for part in response.parts:
            if isinstance(part, ToolCallPart):
                yield {
                    0: DeltaToolCall(
                        name=part.tool_name,
                        json_args=part.args_as_json_str(),
                        tool_call_id=part.tool_call_id,
                    )
                }
            elif isinstance(part, TextPart):
                yield part.content

    async def connect_sandbox(self) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            if request.method == "DELETE":
                return httpx.Response(204)
            self.requests.append(request)
            output = {
                "status": "completed",
                "exit_code": 0,
                "stdout": "来自沙箱",
                "stderr": "",
                "truncated": False,
            }
            if request.url.path.startswith("/jobs/"):
                return httpx.Response(200, json={"state": "completed", "result": output})
            return httpx.Response(200, json=output)

        app.state.sessions.sandbox = await self.enterAsyncContext(
            httpx.AsyncClient(base_url="http://sandbox.test", transport=httpx.MockTransport(respond))
        )

    async def choose(self, environment: str) -> None:
        response = await self.client.put(PREFERENCES, json={"environment": environment})
        self.assertEqual(response.raise_for_status().json()["environment"], environment)

    async def submit(self, session: str, message: str, *, create: bool = False) -> str:
        tid = str(uuid4())
        response = await self.client.put(
            f"{session}/turns/{tid}", json={"message": message, "create_session": create},
        )
        response.raise_for_status()
        return tid

    async def finished(self, session: str, tid: str) -> dict:
        async with asyncio.timeout(20):
            while True:
                detail = (await self.client.get(session)).raise_for_status().json()
                turn = next((turn for turn in detail["turns"] if turn["id"] == tid), None)
                if turn and turn["status"] != "streaming":
                    self.assertEqual(turn["status"], "completed", turn)
                    return turn
                await asyncio.sleep(0.05)

    async def test_mcp_discovery_direct_call_and_background_submission(self) -> None:
        await self.harness.aclose()
        fixture = Path(__file__).resolve().parent / "fixtures" / "mcp_server.py"
        server = MCPServerConfig(
            environment="windows", transport="stdio", command=sys.executable, args=("-I", "-B", str(fixture)),
            background_tools=("work",), workspace_tools={"work": {
                "inputs": "inputs", "output_directory": "output_directory",
            }},
        )
        self.settings.mcp = MCPConfig(servers={
            "offline": server.model_copy(update={"command": str(self.root / "missing.exe")}),
            "disabled": server.model_copy(update={"enabled": False}),
            "demo": server,
        })
        await self.harness.enter_async_context(app.router.lifespan_context(app))
        (await self.client.post("/chat", json={"message": "云端查看"})).raise_for_status()
        self.assertFalse(any(name.startswith("mcp_") for name in self.tools["云端查看"]))
        self.assertFalse(list(self.root.iterdir()))

        await self.choose("windows")
        direct = (await self.client.post("/chat", json={"message": "直接调用"})).raise_for_status().json()
        key = direct["session_id"]
        self.assertEqual({t for t in self.tools["直接调用"] if t.startswith("mcp_")}, {
            "mcp_demo__peek", "mcp_demo__work", "mcp_demo__echo", "mcp_demo__copy",
        })
        self.assertEqual(self.mcp_result, {"text": "检查目录", "workspace": key})
        self.assertFalse(await app.state.sessions.jobs.rows(self.owner, key))

        session = f"/sessions/{key}"
        tid = await self.submit(session, "提交报告")
        turn = await self.finished(session, tid)
        task, = turn["tasks"]
        self.assertEqual(self.mcp_result["id"], task["id"])
        self.assertNotIn("outputs", self.mcp_result)
        self.assertEqual(task["kind"], "mcp.demo.work")
        self.assertIn("后台任务", self.definition.description)
        self.assertIsNone(self.definition.return_schema)
        inputs = self.definition.parameters_json_schema["properties"]["inputs"]
        self.assertIn("upload_id", inputs["items"]["properties"])
        self.assertEqual([item["kind"] for item in turn["activity"]], ["task"])
        await self.choose("sandbox")
        async with asyncio.timeout(20):
            while (await app.state.sessions.jobs.sync(task["id"]))["state"] not in TERMINAL:
                await asyncio.sleep(0.05)
        completed, = (await self.finished(session, tid))["tasks"]
        self.assertEqual(completed["state"], "completed", completed)
        self.assertEqual(completed["execution_environment"], "windows")
        output, = completed["result"]["outputs"]
        self.assertEqual(output["path"], "验证/answer.txt")
        trajectory = (await self.client.get(session + "/trajectory")).raise_for_status().json()
        record, = [r for r in trajectory["items"] if r["label"] == "mcp_demo__work" and r["kind"] == "tool"]
        self.assertEqual(record["job"], task["id"])

    async def test_default_cloud_does_not_grant_local_execution(self) -> None:
        saved = (await self.client.get(PREFERENCES)).raise_for_status().json()
        self.assertEqual(saved, {"environment": "sandbox", "windows_available": True, "sandbox_available": False})
        (await self.client.post("/chat", json={"message": "默认环境"})).raise_for_status()
        self.assertIn("云端沙箱", self.instructions["默认环境"])
        self.assertFalse({"run_command", "submit_command"} & self.tools["默认环境"])
        self.assertFalse(list(self.root.iterdir()))

    async def test_recent_chat_filter_tracks_the_last_started_user_turn(self) -> None:
        async def recent() -> str:
            row, = (await self.client.get("/sessions")).raise_for_status().json()["sessions"]
            return row["last_execution_environment"]

        await self.choose("windows")
        result = (await self.client.post("/chat", json={"message": "普通会话"})).raise_for_status().json()
        session = "/sessions/" + result["session_id"]
        await self.choose("sandbox")
        self.assertEqual(await recent(), "windows")
        renamed = (await self.client.patch(session, json={"title": "改名保留归属"})).raise_for_status().json()
        self.assertEqual(renamed["last_execution_environment"], "windows")
        tid = await self.submit(session, "等待")
        try:
            await asyncio.wait_for(self.pending.wait(), 5)
            self.assertEqual(await recent(), "sandbox")
            detail = (await self.client.get(session)).raise_for_status().json()
            self.assertEqual(detail["last_execution_environment"], "sandbox")
        finally:
            self.release.set()
        await self.finished(session, tid)
        self.assertEqual(await recent(), "sandbox")
        await self.choose("windows")
        await self.finished(session, await self.submit(session, "再次使用本机"))
        self.assertEqual(await recent(), "windows")

    @unittest.skipUnless(get_shell_path(), "需要 Windows PowerShell 执行真实本机命令")
    async def test_local_model_draft_tools_and_commands_share_files_without_cloud(self) -> None:
        await self.harness.aclose()
        self.settings.filesystem = Filesystem()
        await self.harness.enter_async_context(app.router.lifespan_context(app))
        self.assertIsNone(app.state.workspaces.client)
        rejected = await self.client.post("/workspaces", json={"name": "未配置云端"})
        self.assertEqual(rejected.status_code, 503)
        self.assertEqual((await self.client.get("/workspaces")).json(), [])
        project = (await self.client.post("/workspaces", json={
            "name": "本机", "execution_environment": "windows",
        })).raise_for_status().json()
        key = project["id"]
        base = f"/workspaces/{key}"
        # 仅含 asset 元信息的最小二进制 glTF。实际 PowerShell 读取原件并写回同项目。
        scene = b'{"asset":{"version":"2.0"}} '
        raw = struct.pack("<4sIII4s", b"glTF", 2, 20 + len(scene), len(scene), b"JSON") + scene
        params = {"name": "模型.glb", "size": len(raw)}
        draft = await self.client.post("/uploads/drafts", params={**params, "workspace_id": key}, content=raw)
        chat = await self.client.post("/chat", json={
            "message": "处理本机项目模型", "workspace_id": key,
            "attachment_ids": [draft.raise_for_status().json()["id"]],
        })
        sid = chat.raise_for_status().json()["session_id"]
        first = (await self.client.get(f"/sessions/{sid}")).json()["turns"][0]
        self.assertEqual(first["executions"][0]["stdout"].strip(), str(len(raw)))
        folder = self.root / "projects" / self.owner / key
        self.assertEqual((folder / "result.glb").read_bytes(), raw)
        self.assertEqual((folder / "user_upload" / "模型.glb").read_bytes(), raw)
        entries = (await self.client.get(base + "/files")).raise_for_status().json()
        self.assertCountEqual([entry["name"] for entry in entries], ["user_upload", "input.txt", "result.glb"])
        (await self.client.delete(f"/sessions/{sid}")).raise_for_status()
        self.assertTrue((folder / "result.glb").is_file())
        (await self.client.delete(base)).raise_for_status()
        self.assertFalse(folder.exists())

        await self.choose("windows")
        draft = await self.client.post("/uploads/drafts", params=params, content=raw)
        chat = await self.client.post("/chat", json={
            "message": "读取普通聊天模型", "attachment_ids": [draft.raise_for_status().json()["id"]],
        })
        sid = chat.raise_for_status().json()["session_id"]
        turn = (await self.client.get(f"/sessions/{sid}")).json()["turns"][0]
        self.assertEqual(turn["executions"][0]["stdout"].strip(), str(len(raw)))
        folder = self.root / "sessions" / self.owner / sid
        self.assertEqual((folder / "user_upload" / "模型.glb").read_bytes(), raw)
        await self.choose("sandbox")
        (await self.client.delete(f"/sessions/{sid}")).raise_for_status()
        self.assertFalse(folder.exists())

    async def test_missing_powershell_does_not_fall_back_to_available_cloud(self) -> None:
        await self.choose("windows")
        await self.harness.aclose()
        with patch("moegal_factory.app.get_shell_path", return_value=None):
            await self.harness.enter_async_context(app.router.lifespan_context(app))
        await self.connect_sandbox()
        saved = (await self.client.get(PREFERENCES)).raise_for_status().json()
        self.assertEqual(saved, {"environment": "windows", "windows_available": False, "sandbox_available": True})
        (await self.client.post("/chat", json={"message": "本机不可用"})).raise_for_status()
        self.assertIn("本机 Windows", self.instructions["本机不可用"])
        self.assertFalse({"run_command", "submit_command"} & self.tools["本机不可用"])
        self.assertFalse(self.requests)

    async def test_create_retry_and_restart_keep_the_original_location(self) -> None:
        headers = {"Idempotency-Key": str(uuid4())}
        body = {"name": "位置测试"}
        await self.choose("windows")
        request = await self.client.post("/workspaces", json=body, headers=headers)
        project = request.raise_for_status().json()
        folder = self.root / "projects" / self.owner / project["id"]
        (folder / "local.txt").write_text("保留", encoding="utf-8")
        await self.choose("sandbox")
        await self.harness.aclose()
        await self.harness.enter_async_context(app.router.lifespan_context(app))
        retry = await self.client.post("/workspaces", json=body, headers=headers)
        self.assertEqual(retry.raise_for_status().json(), project)
        self.assertEqual((await self.client.get("/workspaces")).json(), [project])
        conflict = await self.client.post(
            "/workspaces", json={**body, "execution_environment": "sandbox"}, headers=headers,
        )
        self.assertEqual(conflict.status_code, 409)
        files = f"/workspaces/{project['id']}/files"
        self.assertEqual((await self.client.get(files)).json(), [{"name": "local.txt", "kind": "file"}])
        with patch.object(app.state.workspaces, "local_client", None):
            self.assertEqual((await self.client.get(files)).status_code, 503)
            self.assertEqual((await self.client.delete(f"/workspaces/{project['id']}")).status_code, 503)
        self.assertEqual((await self.client.get("/workspaces")).json(), [project])

    async def test_cleanup_retry_can_finish_after_recovery_removed_the_project_row(self) -> None:
        manager = app.state.workspaces
        for environment in ("sandbox", "windows"):
            with self.subTest(environment=environment):
                project = await manager.create(self.owner, "重试删除", execution_environment=environment)
                first = await manager.begin_removal(self.owner, project.id)
                retry = await manager.begin_removal(self.owner, project.id)
                self.assertEqual(first.execution_environment, environment)
                await manager.finish_removal(first)
                await manager.finish_removal(retry)
                self.assertIsNone(await manager.begin_removal(self.owner, project.id))

    async def test_task_wake_uses_submitted_environment_after_switch(self) -> None:
        await self.connect_sandbox()
        await self.choose("windows")
        manager = app.state.sessions
        session = f"/sessions/{uuid4()}"

        async def background(*args: object, **kwargs: object) -> dict:
            await self.release.wait()
            return {"status": "completed", "exit_code": 0, "stdout": "done", "stderr": ""}

        with patch.object(manager.windows, "execute", side_effect=background):
            tid = await self.submit(session, "本机后台读取", create=True)
            task, = (await self.finished(session, tid))["tasks"]
            await self.choose("sandbox")
            await self.finished(session, await self.submit(session, "云端普通提问"))
            self.release.set()
            async with asyncio.timeout(10):
                while (await manager.jobs.sync(task["id"]))["state"] not in TERMINAL:
                    await asyncio.sleep(0.05)
            await manager.poll_jobs(app.state.agent, app.state.catalog)
            wake = await self.finished(session, wake_id(task["id"]))
        self.assertTrue(wake["task_update"])
        self.assertEqual(wake["execution_environment"], "windows")
        recent, = (await self.client.get("/sessions")).raise_for_status().json()["sessions"]
        self.assertEqual(recent["last_execution_environment"], "sandbox")
        self.assertEqual((await self.client.get(session)).json()["last_execution_environment"], "sandbox")
        self.assertIn("本机 Windows", self.instructions[wake["user"]])
        self.assertEqual((await self.client.get(PREFERENCES)).json()["environment"], "sandbox")
        self.assertFalse(self.requests)

    @unittest.skipUnless(get_shell_path(), "需要 Windows PowerShell 执行真实本机命令")
    async def test_projects_use_their_own_storage_and_executor_after_switch(self) -> None:
        await self.connect_sandbox()
        cloud_project = (await self.client.post("/workspaces", json={"name": "云端项目"})).raise_for_status().json()
        self.assertEqual(cloud_project["execution_environment"], "sandbox")
        await self.choose("windows")
        project = (await self.client.post("/workspaces", json={"name": "本机项目"})).raise_for_status().json()
        self.assertEqual(project["execution_environment"], "windows")
        await self.choose("sandbox")
        chat = await self.client.post("/chat", json={"workspace_id": project["id"], "message": "本机写入"})
        session = "/sessions/" + chat.raise_for_status().json()["session_id"]
        first = (await self.client.get(session)).raise_for_status().json()["turns"][0]
        self.assertEqual(first["execution_environment"], "windows")
        self.assertIn("本机 Windows", self.instructions["本机写入"])
        execution, = first["executions"]
        self.assertEqual(execution["execution_environment"], "windows")
        self.assertEqual(execution["stdout"].strip(), "本机验证")
        self.assertEqual(len(list(self.root.rglob("shared.txt"))), 1)
        saved = await self.client.get(f"/workspaces/{project['id']}/file", params={"path": "shared.txt"})
        self.assertIn("本机验证", saved.raise_for_status().json()["content"])
        self.assertEqual((await self.client.get(f"/workspaces/{cloud_project['id']}/files")).json(), [])

        tid = await self.submit(session, "本机后台读取")
        turn = await self.finished(session, tid)
        self.assertIn("本机 Windows", self.instructions["本机后台读取"])
        task, = turn["tasks"]
        self.assertEqual((task["kind"], task["execution_environment"]), ("windows.shell", "windows"))
        await self.choose("windows")
        async with asyncio.timeout(15):
            while (row := await app.state.sessions.jobs.sync(task["id"]))["state"] not in TERMINAL:
                await asyncio.sleep(0.05)
        self.assertEqual((row["backend"], row["state"]), ("native", "completed"))
        completed, = (await self.finished(session, tid))["tasks"]
        self.assertEqual(completed["execution_environment"], "windows")
        self.assertEqual(completed["result"]["stdout"].strip(), "本机验证")
        logs = (await self.client.get(f"{session}/tasks/{task['id']}/logs")).raise_for_status().json()
        self.assertIn("本机验证", "".join(item["content"] for item in logs["entries"]))
        self.assertFalse(self.requests)

        session = f"/sessions/{uuid4()}"
        first_tid = str(uuid4())
        response = await self.client.put(f"{session}/turns/{first_tid}", json={
            "message": "云端前台", "create_session": True, "workspace_id": cloud_project["id"],
        })
        response.raise_for_status()
        cloud = await self.finished(session, first_tid)
        self.assertIn("云端沙箱", self.instructions["云端前台"])
        execution, = cloud["executions"]
        self.assertEqual((execution["execution_environment"], execution["stdout"]), ("sandbox", "来自沙箱"))
        cloud = await self.finished(session, await self.submit(session, "云端后台"))
        cloud_task, = cloud["tasks"]
        self.assertEqual((cloud_task["execution_environment"], cloud_task["kind"]), ("sandbox", "shell"))
        self.assertEqual(
            [json.loads(request.content)["command"] for request in self.requests],
            ["printf cloud", "printf background"],
        )

    @unittest.skipUnless(get_shell_path(), "需要 Windows PowerShell 执行真实本机命令")
    async def test_queued_turn_keeps_the_selection_at_submission(self) -> None:
        await self.connect_sandbox()
        session = f"/sessions/{uuid4()}"
        await self.submit(session, "等待", create=True)
        try:
            await asyncio.wait_for(self.pending.wait(), 5)
            await self.choose("windows")
            tid = await self.submit(session, "本机写入")
            await self.choose("sandbox")
        finally:
            self.release.set()
        queued = await self.finished(session, tid)
        self.assertEqual(queued["execution_environment"], "windows")
        self.assertIn("本机 Windows", self.instructions["本机写入"])
        self.assertEqual(queued["executions"][0]["stdout"].strip(), "本机验证")
        self.assertFalse(self.requests)
        folder = self.root / "sessions" / self.owner / session.split("/")[-1]
        self.assertTrue((folder / "shared.txt").is_file())
        self.assertEqual((await self.client.get(session + "/files")).json(), [])
        await self.choose("windows")
        saved = await self.client.get(session + "/file", params={"path": "shared.txt"})
        self.assertIn("本机验证", saved.raise_for_status().json()["content"])
        (await self.client.delete(session)).raise_for_status()
        self.assertFalse(folder.exists())
