import json
import re

from pydantic import BaseModel
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import ModelRequest, ModelResponse, SystemPromptPart
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.models.openai import OpenAIResponsesModel

from .catalog import ModelOption


class ContextUsage(BaseModel):
    model: ModelOption
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int | None
    system_tokens: int | None
    tool_tokens: int | None

    @classmethod
    def from_response(cls, response: ModelResponse, model: ModelOption) -> "ContextUsage | None":
        usage = response.usage
        if usage.unmeasured_requests or not usage.total_tokens:
            return None
        cached = usage.details.get("prompt_cache_hit_tokens")
        if cached is None and "prompt_cache_miss_tokens" in usage.details:
            cached = usage.input_tokens - usage.details["prompt_cache_miss_tokens"]
        if cached is None and usage.cache_read_tokens:
            cached = usage.cache_read_tokens
        estimates = (response.metadata or {}).get("moegal_context_estimates", {})
        return cls(model=model, input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                   cache_read_tokens=cached, system_tokens=estimates.get("system"), tool_tokens=estimates.get("tools"))


def _estimate(text: str) -> int:
    # 中英文按字符数粗略估算分类占比，并非某个供应商的分词器计数。
    chinese = len(re.findall(r"[\u3000-\u303f\u3400-\u9fff\uf900-\ufaff\uff01-\uff60]", text))
    return round(0.3 * (len(text) - chinese) + 0.6 * chinese)


class ContextBreakdown(AbstractCapability):
    async def after_model_request(self, ctx, *, request_context: ModelRequestContext, response: ModelResponse) -> ModelResponse:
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
        response.metadata = {**(response.metadata or {}), "moegal_context_estimates": {"system": system, "tools": tools}}
        return response
