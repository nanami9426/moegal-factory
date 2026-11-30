import os

from pydantic_ai import Agent


def create_agent() -> Agent[None, str]:
    if not os.environ.get("DEEPSEEK_API_KEY", "").strip():
        raise RuntimeError("缺少环境变量 DEEPSEEK_API_KEY")

    return Agent(
        "deepseek:deepseek-flash",
        instructions="你是 Moegal Factory 的助手。结合当前对话的上下文回答问题，默认使用中文。",
    )
