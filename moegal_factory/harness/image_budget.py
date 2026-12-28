"""按图片出现位置管理视觉预算。选择结果只改变模型请求，不改写附件和聊天记录。"""

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import TypedDict
from uuid import NAMESPACE_URL, uuid5

from pydantic_ai.messages import ImageUrl, ModelMessage, ModelResponse, ToolReturnPart

from filesystem_service.images import MAX_REQUEST_BYTES, MAX_REQUEST_IMAGES

TARGET_IMAGES = 18
TARGET_BYTES = 16 * 1024 * 1024
OFFLOAD_KEY = "moegal_image_offloads_v1"
VISIBLE_KEY = "moegal_visible_images_v1"
INDEX_KEY = "moegal_image_index_v1"
Position = tuple[int, int, int]


class ImageSource(TypedDict):
    source_id: str
    turn_id: str | None
    call_id: str | None


class ImagePlaceholder(ImageSource):
    state: str
    new: bool
    temporary: bool
    reasons: list[str]


class ImageBudget(TypedDict):
    """只放入模型事件的详情。sent 和 items 都按原消息位置排列。"""

    sent_count: int
    sent_bytes: int
    count_limit: int
    byte_limit: int
    new_count: int
    reasons: list[str]
    sent: list[ImageSource]
    items: list[ImagePlaceholder]


def saved_offloads(messages: Iterable[ModelMessage]) -> dict[str, str]:
    """只采纳当前历史链上的决定，重试回退后不沿用被丢弃步骤的选择。"""
    decisions: dict[str, str] = {}
    for message in messages:
        if delta := (message.metadata or {}).get(OFFLOAD_KEY):
            decisions.update(delta)
    return decisions


@dataclass(frozen=True)
class Occurrence:
    """同一张原图出现在两条消息里时，各自占用一个名额。

    Args:
        pos: 本次请求的消息、消息部分和内容块下标。
        ref: 原始图片引用。
        key: 跨请求稳定的出现 ID，无法识别的旧位置为空。
        turn: 来源逻辑轮次。
        call_id: 工具返回的调用 ID，用户附件为空。
        protected: 是否属于当前提问或尚未处理的工具图。
    """

    pos: Position
    ref: ImageUrl
    key: str | None
    turn: str | None
    call_id: str | None
    protected: bool

    @property
    def priority(self) -> tuple[bool, bool, Position]:
        # 保护组先送本轮用户图，再按原顺序接纳本步工具图。历史图同类保留最近的。
        m, p, i = self.pos
        return not self.protected, self.call_id is not None, self.pos if self.protected else (-m, -p, -i)


def occurrences(
    messages: Sequence[ModelMessage],
    items: Iterable[tuple[Position, ImageUrl]],
    current_turn: str | None,
) -> list[Occurrence]:
    """从未展开的引用取得来源和保留优先级。

    Args:
        messages: 当前选区的原始消息。
        items: 按消息顺序枚举的图片位置和引用。
        current_turn: 正在回答的逻辑轮次，历史摘要没有受保护的当前输入。
    """
    last_response = next(
        (i for i in reversed(range(len(messages))) if isinstance(messages[i], ModelResponse)), -1,
    )
    result = []
    for pos, ref in items:
        index, part_index, block_index = pos
        message = messages[index]
        part = message.parts[part_index]
        vendor = ref.vendor_metadata or {}
        turn = vendor.get("moegal_turn") or (message.metadata or {}).get("moegal_turn_id") or message.run_id
        call = part.tool_call_id if isinstance(part, ToolReturnPart) else None
        key = vendor.get("occurrence_id")
        if not key and turn:
            # 旧记录可能没有独立 ID。不能使用会随压缩改变的消息下标。
            key = str(uuid5(NAMESPACE_URL, repr((turn, call, ref.url, block_index))))
        protected = bool(current_turn and turn == current_turn and (call is None or index > last_response))
        result.append(Occurrence(pos, ref, key, turn, call, protected))
    return result


def ambiguous_keys(items: Iterable[Occurrence]) -> set[str]:
    """早期数据里重复使用调用 ID 的位置无法唯一定位，只做本次请求限流。"""
    return {key for key, count in Counter(item.key for item in items if item.key).items() if count > 1}


def select_images(
    items: Sequence[Occurrence],
    sizes: dict[Position, int],
    *,
    provider_limit: int | None = None,
) -> tuple[set[Position], list[str]]:
    """在两个硬限制内分批卸载，给后续请求留出余量。

    Args:
        items: 仍可读取、尚未卸载的图片，每次出现分别计费。
        sizes: 标准化后、Base64 编码前的字节数。
        provider_limit: 摘要模型明确拒绝图片容量后，本次重试允许保留的张数。

    Returns:
        本次可见的位置，以及触发卸载的限制。
    """
    reasons = []
    count_limit, byte_limit = MAX_REQUEST_IMAGES, MAX_REQUEST_BYTES
    if len(items) > MAX_REQUEST_IMAGES:
        count_limit = TARGET_IMAGES
        reasons.append("count")
    if sum(sizes[item.pos] for item in items) > MAX_REQUEST_BYTES:
        byte_limit = TARGET_BYTES
        reasons.append("bytes")
    if provider_limit is not None and len(items) > provider_limit:
        count_limit = min(count_limit, provider_limit)
        reasons.append("provider")

    selected: set[Position] = set()
    used = 0
    for item in sorted(items, key=lambda candidate: candidate.priority):
        limit = MAX_REQUEST_IMAGES if item.protected else count_limit
        capacity = MAX_REQUEST_BYTES if item.protected else byte_limit
        size = sizes[item.pos]
        if len(selected) >= limit or used + size > capacity:
            if item.protected:
                continue
            # 达到回落目标后不再用更早的小图填补空隙，避免回填已淘汰的前缀。
            break
        selected.add(item.pos)
        used += size
    return selected, reasons
