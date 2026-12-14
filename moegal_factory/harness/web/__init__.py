"""供所有聊天模型共用的网页搜索和阅读工具。"""

from .client import DeepSeekWeb, open_web
from .tools import WebCard, WebChanged, web_tools

__all__ = ["DeepSeekWeb", "WebCard", "WebChanged", "open_web", "web_tools"]
