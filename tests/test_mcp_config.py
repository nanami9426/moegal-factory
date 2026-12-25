"""验证服务注册边界，以及标准 MCP 回执到 Factory 任务结果的转换。"""

import sys
import tomllib
from unittest import TestCase

from fastmcp.client.client import CallToolResult
from mcp_types import TextContent
from pydantic import ValidationError

from moegal_factory.config import ROOT, Settings
from moegal_factory.mcp.config import MCPConfig, MCPServerConfig
from moegal_factory.mcp.results import background_result


class MCPConfigTests(TestCase):
    def test_default_does_not_register_test_servers_or_legacy_programs(self) -> None:
        data = tomllib.loads((ROOT / "harness.example.toml").read_text(encoding="utf-8"))
        data["native"]["tasks"] = {"old.task": [sys.executable]}
        settings = Settings.model_validate(data)
        self.assertFalse(settings.mcp.servers)
        self.assertNotIn("tasks", settings.native.model_dump())

    def test_rejects_ambiguous_routes_and_invalid_workspace_bindings(self) -> None:
        local = {"transport": "stdio", "environment": "windows", "command": sys.executable}
        http = {"transport": "streamable_http", "environment": "sandbox", "url": "https://example.test/mcp"}
        for name in ("", "test.x", "test__x", "test_", "contains space"):
            with self.subTest(name=name), self.assertRaises(ValidationError):
                MCPConfig(servers={name: local})
        for config in (
            {**local, "environment": "sandbox"},
            {**local, "command": "relative.exe"},
            {**local, "args": ["\0"]},
            {**local, "token": "only-http"},
            {**local, "background_tools": ["same", "same"]},
            {**local, "background_tools": ["a" * 60]},
            {**local, "timeout_seconds": 0},
            {**local, "max_concurrency": 0},
            {**local, "workspace_tools": {"process": {}}},
            {**local, "background_tools": ["work"],
             "workspace_tools": {"work": {"inputs": "source", "output_directory": "source"}}},
            {**http, "command": sys.executable},
            {**http, "url": "https://user:password@example.test/mcp"},
            {**http, "url": "https://example.test/mcp?token=value"},
            {**http, "url": "file:///temp"},
            {**http, "background_tools": ["work"], "workspace_tools": {"work": {}}},
        ):
            with self.subTest(fields=list(config)), self.assertRaises(ValidationError):
                MCPConfig(servers={"demo": config})

    def test_workspace_mapping_uses_the_original_tool_parameter_names(self) -> None:
        config = MCPServerConfig(
            transport="stdio", environment="windows", command=sys.executable, background_tools=["convert"],
            workspace_tools={"convert": {"inputs": "sources", "output_directory": "destination"}},
        )
        self.assertEqual(config.workspace_tools["convert"].inputs, "sources")
        self.assertEqual(config.workspace_tools["convert"].output_directory, "destination")


class MCPResultTests(TestCase):
    def test_text_and_tool_errors_do_not_become_file_declarations(self) -> None:
        reply = CallToolResult(
            content=[TextContent(type="text", text='{"outputs":[]}')], structured_content=None, meta=None,
        )
        text = background_result(reply, workspace=True)
        self.assertEqual(text.result, {"message": '{"outputs":[]}'})
        self.assertFalse(text.outputs)
        reply.is_error = True
        self.assertEqual(background_result(reply, workspace=True).result["error_type"], "execution")

    def test_only_mapped_structured_outputs_are_delivered(self) -> None:
        data = {"outputs": [{"path": "preview.png", "role": "preview"}], "warnings": ["请复核"]}
        reply = CallToolResult(
            content=[TextContent(type="text", text="摘要")], structured_content=data, meta=None,
        )
        result = background_result(reply, workspace=True)
        self.assertEqual(result.outputs[0].path, "preview.png")
        self.assertEqual(result.result, {"warnings": ["请复核"]})
        plain = background_result(reply, workspace=False)
        self.assertEqual(plain.result, {"data": data})
        self.assertFalse(plain.outputs)

    def test_invalid_json_and_oversized_results_are_rejected_before_polling(self) -> None:
        for value in ("\0", "\ud800", float("inf"), "x" * (1024 * 1024)):
            reply = CallToolResult(content=[], structured_content={"message": value}, meta=None)
            with self.assertRaises(ValueError):
                background_result(reply, workspace=False)
