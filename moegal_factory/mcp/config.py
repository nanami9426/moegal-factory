"""Harness 维护的 MCP 服务目录，模型只能看到所选环境中已发现的工具。"""

import re
import sys
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from ..environment import ExecutionEnvironment

_Argument = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]
_ServerName = Annotated[str, Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_-]{0,31}$")]


class WorkspaceMapping(BaseModel):
    """将工作区文件映射到工具本身的参数。空配置仅启用结果文件校验。

    Args:
        inputs: 工具接收文件引用列表的参数名。
        output_directory: 工具接收相对输出目录的参数名。
    """

    model_config = ConfigDict(extra="forbid")
    inputs: _Argument | None = None
    output_directory: _Argument | None = None

    @model_validator(mode="after")
    def distinct_names(self) -> "WorkspaceMapping":
        if self.inputs and self.inputs == self.output_directory:
            raise ValueError("输入文件和输出目录必须使用不同的工具参数。")
        return self


def supported_name(server: str, tool: str) -> bool:
    """只向模型公开带前缀后满足上游命名要求的工具，避免静默改名或截断。"""
    return len(f"mcp_{server}__{tool}") <= 64 and bool(re.fullmatch(r"[A-Za-z0-9_-]+", tool))


class MCPServerConfig(BaseModel):
    """一个独立的 MCP 服务，命令、地址和认证信息均来自部署配置。

    Args:
        enabled: 关闭时不连接、不登记工具。
        transport: 本机标准输入输出或 Streamable HTTP。
        environment: 服务所属的执行环境。
        command: 本机程序的绝对路径。
        args: 启动参数，不经过命令行解释器。
        url: 已部署的 MCP 端点。
        token: 可选 HTTP Bearer 令牌。
        background_tools: 交给任务队列的原始工具名。
        workspace_tools: 本机后台工具可选的工作区文件映射。
        connect_timeout_seconds: 连接和发现工具的时限。
        timeout_seconds: 单次调用的时限，后台任务不计算排队时间。
        max_concurrency: 当前服务可同时运行的后台任务数。
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, allow_inf_nan=False)
    enabled: bool = True
    transport: Literal["stdio", "streamable_http"]
    environment: ExecutionEnvironment
    command: str = ""
    args: tuple[str, ...] = ()
    url: str = ""
    token: SecretStr = SecretStr("")
    background_tools: tuple[str, ...] = ()
    workspace_tools: dict[str, WorkspaceMapping] = Field(default_factory=dict)
    connect_timeout_seconds: float = Field(default=10, gt=0)
    timeout_seconds: float = Field(default=600, gt=0)
    max_concurrency: int = Field(default=1, ge=1)

    @model_validator(mode="after")
    def check_transport(self) -> "MCPServerConfig":
        if len(set(self.background_tools)) != len(self.background_tools):
            raise ValueError("MCP 后台工具名称重复。")
        if self.workspace_tools.keys() - set(self.background_tools):
            raise ValueError("工作区映射只支持已登记的后台工具。")
        if self.transport == "stdio":
            if self.environment != "windows" or self.url or self.token.get_secret_value():
                raise ValueError("stdio 只能绑定本机 Windows，不能配置 HTTP 地址或令牌。")
            if not Path(self.command).is_absolute() or any("\x00" in s for s in (self.command, *self.args)):
                raise ValueError("请提供 MCP 程序的绝对路径和有效参数。")
            if sys.platform == "win32" and Path(self.command).suffix.lower() != ".exe":
                raise ValueError("Windows stdio 服务需要使用可直接运行的 .exe 程序。")
        else:
            if self.command or self.args or self.workspace_tools:
                raise ValueError("HTTP 服务不能启动本机程序或直接绑定工作区目录。")
            url = urlsplit(self.url)
            if (url.scheme not in {"http", "https"} or not url.hostname or url.username is not None
                    or url.query or url.fragment or any(c.isspace() for c in self.url)):
                raise ValueError("请配置不含凭据、查询参数或片段的 HTTP(S) MCP 地址。")
            _ = url.port
        return self


class MCPConfig(BaseModel):
    """以稳定的服务名区分工具、队列和历史任务。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    servers: dict[_ServerName, MCPServerConfig] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_names(self) -> "MCPConfig":
        for name, config in self.servers.items():
            if "__" in name or name.endswith("_"):
                raise ValueError("MCP 服务名不能包含双下划线或以下划线结尾。")
            if any(not supported_name(name, tool) for tool in config.background_tools):
                raise ValueError("MCP 后台工具名无效，或加上服务前缀后超过 64 个字符。")
        return self
