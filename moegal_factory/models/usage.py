import json
import re

from pydantic import BaseModel
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import ModelRequest, ModelResponse, SystemPromptPart
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.models.openai import OpenAIResponsesModel
from pydantic_ai.tools import RunContext

from .catalog import ModelOption


class ContextUsage(BaseModel):
    model: ModelOption
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int | None
    system_tokens: int | None
    tool_tokens: int | None

    @classmethod
    def from_response(
        cls,
        response: ModelResponse,
        model: ModelOption,
    ) -> "ContextUsage | None":
        """从最后一次模型回复读取用量，区分缓存未命中与缺少统计。

        Args:
            response: 本轮的最终回复，可能来自持久化历史。
            model: 生成该回复时保存的模型信息。
        """
        usage = response.usage
        if usage.unmeasured_requests or not usage.total_tokens:
            return None
        metadata = response.metadata or {}
        cached = usage.details.get("prompt_cache_hit_tokens")
        if cached is None and "prompt_cache_miss_tokens" in usage.details:
            cached = usage.input_tokens - usage.details["prompt_cache_miss_tokens"]
        # 旧记录没有字段标记。OpenAI Responses 的标准用量包含 cached_tokens，零值也有效。
        reported = metadata.get("moegal_cache_read_reported", response.provider_name == "openai")
        if cached is None and (reported or usage.cache_read_tokens):
            cached = usage.cache_read_tokens
        estimates = metadata.get("moegal_context_estimates", {})
        return cls(
            model=model,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_read_tokens=cached,
            system_tokens=estimates.get("system"),
            tool_tokens=estimates.get("tools"),
        )


def _estimate(text: str) -> int:
    # 中英文按字符数粗略估算分类占比，并非某个供应商的分词器计数。
    chinese = len(re.findall(r"[\u3000-\u303f\u3400-\u9fff\uf900-\ufaff\uff01-\uff60]", text))
    return round(0.3 * (len(text) - chinese) + 0.6 * chinese)


class ContextBreakdown(AbstractCapability):
    async def after_model_request(
        self,
        ctx: RunContext[None],
        *,
        request_context: ModelRequestContext,
        response: ModelResponse,
    ) -> ModelResponse:
        """在保存回复前记录缓存读数是否可用，并估算输入构成。

        Args:
            ctx: 当前 Agent 运行上下文。
            request_context: 本次请求的指令、消息和工具定义。
            response: SDK 解析的模型回复。
        """
        if response.tool_calls or not response.usage.total_tokens:
            return response

        params = request_context.model_request_parameters
        instructions = [part.content for part in (params.instruction_parts or [])]
        for message in request_context.messages:
            if isinstance(message, ModelRequest):
                instructions.extend(part.content for part in message.parts if isinstance(part, SystemPromptPart))
        system = _estimate("\n".join(instructions))
        definitions = []
        for tool in params.declared_tool_defs.values():
            function = {"name": tool.name, "description": tool.description or "",
                        "parameters": tool.parameters_json_schema}
            if isinstance(request_context.model, OpenAIResponsesModel):
                definitions.append({"type": "function", **function, "strict": bool(tool.strict)})
            else:
                definitions.append({"type": "function", "function": function})
        tools = _estimate(json.dumps(definitions, ensure_ascii=False, separators=(",", ":"))) if definitions else 0
        # Keep both estimates within the measured input, even for tiny requests.
        if system + tools > response.usage.input_tokens:
            system = round(response.usage.input_tokens * system / (system + tools))
            tools = response.usage.input_tokens - system
        # RequestUsage 只在实例上设置上游报告的计数，序列化时才会把缺失的缓存读取量补成 0。
        response.metadata = {
            **(response.metadata or {}),
            "moegal_cache_read_reported": "cache_read_tokens" in vars(response.usage),
            "moegal_context_estimates": {"system": system, "tools": tools},
        }
        return response
