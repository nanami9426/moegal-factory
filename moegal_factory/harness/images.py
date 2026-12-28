"""持久化图片引用在最后一步才展开成模型可见的视觉内容。"""

import asyncio
import hashlib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field, replace
from typing import TypeGuard
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import BinaryContent, ImageUrl, ModelMessage, ModelRequest, ModelResponse, ToolReturnPart, UserPromptPart
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.tools import RunContext

from filesystem_service.contracts import WorkspaceError
from filesystem_service.images import MAX_REQUEST_BYTES, MAX_REQUEST_IMAGES, normalize_image
from ..storage.sql import lock_resource
from ..workspaces.uploads import UploadRef, UploadScope, Uploads
from .image_budget import (
    OFFLOAD_KEY, VISIBLE_KEY, ImageBudget, ImagePlaceholder, ImageSource, Occurrence, Position,
    ambiguous_keys, occurrences, saved_offloads, select_images,
)

PREFIX = "moegal-image://"
SNAPSHOT_LIMIT = 64 * 1024 * 1024


def image_reference(
    kind: str,
    item: str,
    mime: str,
    *,
    turn: str | None = None,
    image_index: int | None = None,
) -> ImageUrl:
    """同一提问重送时复用图号，工具重读同一文件时创建新的出现位置。

    Args:
        kind: 上传原件 upload 或工作区快照 snapshot。
        item: 鉴权和重读时使用的来源 ID。
        mime: 图片格式。
        turn: 当前逻辑轮次，不随 SDK 重试变化。
        image_index: 用户消息中的图号，仅工具读图时省略。
    """
    key = uuid5(NAMESPACE_URL, repr((turn, item, image_index))) if turn and image_index else uuid4()
    return ImageUrl(
        PREFIX + kind + "/" + item, media_type=mime, identifier=item,
        vendor_metadata={"moegal_turn": turn, "occurrence_id": str(key)},
    )


def is_image_ref(item: object) -> TypeGuard[ImageUrl]:
    return isinstance(item, ImageUrl) and item.url.startswith(PREFIX)


def image_items(messages: Sequence[ModelMessage]) -> Iterator[tuple[Position, ImageUrl]]:
    """按消息顺序枚举应用自己的图片引用，不处理外部 URL。"""
    for m, message in enumerate(messages):
        if not isinstance(message, ModelRequest):
            continue
        for p, part in enumerate(message.parts):
            if isinstance(part, (UserPromptPart, ToolReturnPart)):
                content = part.content
                if isinstance(content, (list, tuple)):
                    for i, item in enumerate(content):
                        if is_image_ref(item):
                            yield (m, p, i), item
                elif is_image_ref(content):
                    yield (m, p, 0), content


def replace_images(messages: list[ModelMessage], replacements: dict[Position, str | BinaryContent]) -> list[ModelMessage]:
    result = list(messages)
    for m, message in enumerate(messages):
        if not isinstance(message, ModelRequest):
            continue
        parts = list(message.parts)
        for p, part in enumerate(parts):
            if not isinstance(part, (UserPromptPart, ToolReturnPart)):
                continue
            content = part.content
            if isinstance(content, (list, tuple)):
                updated = [replacements.get((m, p, i), item) for i, item in enumerate(content)]
                if updated != list(content):
                    parts[p] = replace(part, content=updated)
            elif (m, p, 0) in replacements:
                parts[p] = replace(part, content=replacements[m, p, 0])
        if parts != list(message.parts):
            result[m] = replace(message, parts=parts)
    return result


def image_prompt(attachments: tuple[UploadRef, ...], turn: str | None) -> list[str | ImageUrl]:
    content = []
    for ref in attachments:
        if ref.image_index is None or not ref.media_type:
            continue
        content.append(f"图{ref.image_index}（本条消息{f' {turn}' if turn else ''}，附件 ID {ref.id}，路径 user_upload/{ref.name}，"
                       f"{ref.width}×{ref.height}）：")
        content.append(image_reference("upload", ref.id, ref.media_type, turn=turn, image_index=ref.image_index))
    return content


def image_count(messages: Sequence[ModelMessage]) -> int:
    return min(MAX_REQUEST_IMAGES, sum(1 for _ in image_items(messages)))


@dataclass
class ImageProjection:
    """单次请求的临时投影。只将决定和计量信息随响应保存。

    Args:
        messages: 展开图片后的临时请求副本。
        budget: 此次请求的轨迹详情。
        delta: 新增的出现 ID 到卸载原因的映射。
        visible: 实际选用位置的有序 ID，用于判断旧 token 用量是否仍适用。
        placeholders: 估算使用的临时占位文本，按消息部分对象和块内下标定位。
    """

    messages: list[ModelMessage]
    budget: ImageBudget | None = None
    delta: dict[str, str] = field(default_factory=dict)
    visible: list[str] = field(default_factory=list)
    placeholders: dict[tuple[int, int], str] = field(default_factory=dict)

    def priced(self, messages: list[ModelMessage]) -> list[ModelMessage]:
        """估算时只替换不可见图片。裁剪消息会改变下标，但保留原引用对象。"""
        if not self.placeholders:
            return messages
        replacements = {}
        for pos, _ in image_items(messages):
            index, part, block = pos
            key = id(messages[index].parts[part]), block
            if key in self.placeholders:
                replacements[pos] = self.placeholders[key]
        return replace_images(messages, replacements)

    def annotate(self, response: ModelResponse) -> None:
        """只在收到完整响应后记录本步变更，随 SDK 原始消息进入可恢复边界。"""
        if response.state != "complete" or self.budget is None:
            return
        meta = {**(response.metadata or {}), VISIBLE_KEY: self.visible}
        if self.delta:
            meta[OFFLOAD_KEY] = self.delta
        response.metadata = meta


@dataclass
class ImageSelection:
    """一次主请求及其摘要尝试共享的输入。持久化只使用卸载决定。

    Args:
        previous: 已确认的历史选择。
        ambiguous: 不能持久化的旧位置。
        pixels: 仅本次构造请求复用的标准化图片，不能跨用户或跨步骤。
    """

    previous: dict[str, str]
    ambiguous: set[str]
    pixels: dict[str, BinaryContent] = field(default_factory=dict)

    @classmethod
    def from_history(
        cls, messages: list[ModelMessage], transcript: list[ModelMessage] | None = None,
    ) -> "ImageSelection":
        raw = transcript if transcript is not None else messages
        # 同一个旧调用 ID 可能在已压缩部分也出现过，要在完整历史上消歧。
        uncertain = ambiguous_keys(occurrences(raw, image_items(raw), None))
        previous = saved_offloads(raw)
        if raw is not messages:
            previous.update(saved_offloads(messages))
        return cls(previous, uncertain)


def _placeholder(item: Occurrence, state: str) -> str:
    """占位只依赖原件和原因，避免把会变化的预算、时间等写入历史。"""
    source = item.ref.identifier
    if state == "deleted":
        return f"[图片 {source} 已删除或不可读取]"
    if state == "unsupported":
        return f"[图片 {source}：当前模型不支持视觉输入]"
    if state == "unsent":
        return f"[图片 {source} 因容量限制未送达，请分批用 read_image 读取]"
    return f"[历史图片 {source} 已卸载，可用 read_image 重新读取]"


@dataclass
class ImageContext(AbstractCapability):
    """单轮视觉消息的鉴权、快照、预算和请求投影。

    Args:
        uploads: 当前账号的上传服务。
        scope: 已鉴权的项目或会话上传范围。
        session: 逻辑会话 ID，用于隔离工具图片快照。
        supports_images: 当前模型能否接收视觉内容。
        turn: 当前逻辑用户轮次，用于优先保护本轮图片。
    """
    uploads: Uploads
    scope: UploadScope
    session: str
    supports_images: bool
    turn: str | None = None
    _pending: ImageProjection | None = field(default=None, init=False, repr=False)

    async def resolve(self, ref: ImageUrl) -> tuple[bytes, str, int, int]:
        kind, item = ref.url.removeprefix(PREFIX).split("/", 1)
        uid = UUID(item)
        if kind == "upload":
            _, data = await self.uploads.image_bytes(self.scope, uid)
        elif kind == "snapshot":
            row = await self.uploads.pool.fetchrow("""SELECT data,media_type,width,height FROM moegal_image_snapshots
                WHERE session_id=$1 AND owner=$2 AND id=$3""", self.session, self.scope.owner, str(uid))
            if not row:
                raise WorkspaceError(404, "图片快照已删除。")
            return row["data"], row["media_type"], row["width"], row["height"]
        else:
            raise WorkspaceError(404, "图片引用无效。")
        return await asyncio.to_thread(normalize_image, data)

    async def snapshot(self, path: str, data: bytes) -> tuple[str, ImageUrl]:
        """固定本次工作区观察结果，保存标准化字节而不是可变文件路径。

        Args:
            path: Agent 读取的工作区路径。
            data: 已经由授权文件接口读取的原件。
        """
        data, mime, width, height = await asyncio.to_thread(normalize_image, data)
        digest = hashlib.sha256(data).hexdigest()
        async with self.uploads.pool.acquire() as db, db.transaction():
            await lock_resource(db, self.session, "session")
            if await db.fetchval("SELECT 1 FROM moegal_deleted_sessions WHERE session_id=$1", self.session):
                raise WorkspaceError(410, "聊天已删除。")
            item = await db.fetchval("""SELECT id FROM moegal_image_snapshots
                WHERE session_id=$1 AND owner=$2 AND digest=$3""", self.session, self.scope.owner, digest)
            if not item:
                used = await db.fetchval("""SELECT coalesce(sum(length(data)),0) FROM moegal_image_snapshots
                    WHERE session_id=$1 AND owner=$2""", self.session, self.scope.owner)
                if used + len(data) > SNAPSHOT_LIMIT:
                    raise WorkspaceError(413, "本会话的图片快照空间已满（64 MiB）。")
                item = str(uuid4())
                await db.execute("""INSERT INTO moegal_image_snapshots
                    (session_id,owner,id,digest,path,media_type,width,height,data)
                    VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)""",
                    self.session, self.scope.owner, item, digest, path, mime, width, height, data)
        return f"工作区图片 {path}，{width}×{height}，快照 ID {item}：", image_reference("snapshot", item, mime, turn=self.turn)

    async def list_images(self, offset: int) -> dict[str, object]:
        """按时间倒序列出本会话的图片引用和快照。

        Args:
            offset: 上页返回的起始位置。
        """
        from ..chat.store import ChatStore

        store = ChatStore(self.uploads.pool)
        record = await store.owned_record(self.session, self.scope.owner)
        items = []
        available = {f.id: f for f in await self.uploads.list(self.scope, include_history=True)}
        if record:
            entries = await store.read_history(record.head_id)
            prompts = {}
            for entry in entries:
                message = entry.message
                if isinstance(message, ModelRequest):
                    tid = (message.metadata or {}).get("moegal_turn_id", message.run_id)
                    prompt = next((part.content for part in message.parts if isinstance(part, UserPromptPart)
                                   and isinstance(part.content, str)), None)
                    if tid and prompt is not None:
                        prompts.setdefault(tid, (prompt[:160], message.timestamp.isoformat()))
            turns = [
                ((entry.message.metadata or {}).get("moegal_turn_id", entry.message.run_id),
                 (entry.message.metadata or {}).get("moegal_uploads", []),
                 *prompts.get((entry.message.metadata or {}).get("moegal_turn_id", entry.message.run_id),
                              ("", entry.message.timestamp.isoformat())))
                for entry in entries if isinstance(entry.message, ModelResponse)
                and (entry.message.metadata or {}).get("moegal_model")
            ]
            turns.extend((tid, info.get("attachments", []), info.get("user", "")[:160], info.get("created_at", ""))
                         for tid, info in (record.metadata or {}).get("moegal_turns", {}).items())
            seen = set()
            for tid, refs, prompt, timestamp in turns:
                for value in refs:
                    ref = UploadRef.model_validate(value)
                    if ref.image_index is not None and (tid, ref.id) not in seen:
                        items.append({**ref.model_dump(), "turn_id": tid, "user_excerpt": prompt, "created": timestamp,
                                      "deleted": ref.id not in available})
                        seen.add((tid, ref.id))
        rows = await self.uploads.pool.fetch("""SELECT id,path,media_type,width,height,created
            FROM moegal_image_snapshots WHERE session_id=$1 AND owner=$2 ORDER BY created,id""",
            self.session, self.scope.owner)
        items.extend({**dict(row), "created": row["created"].isoformat(), "kind": "snapshot"} for row in rows)
        items.sort(key=lambda item: item.get("created", ""), reverse=True)
        return {"images": items[offset:offset + 20], "next_offset": offset + 20 if offset + 20 < len(items) else None}

    async def attachment(self, item: UUID) -> list[str | ImageUrl]:
        """读取上传原件或已保存的同会话快照，返回可重放的引用。"""
        try:
            name, data = await self.uploads.image_bytes(self.scope, item)
        except WorkspaceError as exc:
            if exc.status != 404:
                raise
            row = await self.uploads.pool.fetchrow("""SELECT path,media_type,width,height FROM moegal_image_snapshots
                WHERE session_id=$1 AND owner=$2 AND id=$3""", self.session, self.scope.owner, str(item))
            if not row:
                raise exc
            return [f"图片快照 {row['path']}，{row['width']}×{row['height']}，ID {item}：",
                    image_reference("snapshot", str(item), row["media_type"], turn=self.turn)]
        _, mime, width, height = await asyncio.to_thread(normalize_image, data)
        return [f"附件 {name}，{width}×{height}，ID {item}：", image_reference("upload", str(item), mime, turn=self.turn)]

    async def project(
        self,
        messages: list[ModelMessage],
        *,
        selection: ImageSelection | None = None,
        summary: bool = False,
        provider_limit: int | None = None,
    ) -> ImageProjection:
        """生成一份模型可读的副本，原始历史和压缩视图始终只保留引用。

        Args:
            messages: 本次请求实际需要的消息范围。
            selection: 当前历史的卸载决定和本次可复用的图片。
            summary: 是否为摘要请求，其选区没有本轮需要优先保护的图片。
            provider_limit: 摘要被上游拒绝后缩小的图片数量上限。
        """
        items = occurrences(messages, image_items(messages), None if summary else self.turn)
        projection = ImageProjection(messages)
        if not items:
            return projection
        selection = selection or ImageSelection.from_history(messages)
        prior = selection.previous
        uncertain = ambiguous_keys(items) | selection.ambiguous
        marked = {
            item.pos: prior[item.key] for item in items
            if item.key and item.key not in uncertain and item.key in prior
        }
        # 卸载后不重复下载附件。删除或撤权的状态优先，不能再提示可重读。
        hidden = [
            i.ref for i in items
            if i.pos in marked or not self.supports_images or i.ref.url in selection.pixels
        ]
        missing = await self.uploads.missing_images(
            self.scope, self.session,
            {ref.identifier for ref in hidden if ref.url.startswith(PREFIX + "upload/")},
            {ref.identifier for ref in hidden if ref.url.startswith(PREFIX + "snapshot/")},
        ) if hidden else set()
        states: dict[Position, str] = {}
        sizes: dict[Position, int] = {}
        resolved: dict[str, BinaryContent] = {}
        candidates = []
        # 旧会话可能积累大量图片。按保留优先级处理，内存中只保留硬上限内的像素。
        held_bytes = held_count = 0
        full = False
        for item in sorted(items, key=lambda entry: entry.priority):
            ref, pos = item.ref, item.pos
            if ref.identifier in missing:
                states[pos] = "deleted"
            elif pos in marked:
                states[pos] = "unsent" if marked[pos] == "unsent" else "offloaded"
            elif not self.supports_images:
                states[pos] = "unsupported"
            else:
                try:
                    binary = resolved.get(ref.url) or selection.pixels.get(ref.url)
                    if binary is None:
                        data, mime, _, _ = await self.resolve(ref)
                        binary = BinaryContent(data=data, media_type=mime, identifier=ref.identifier)
                except WorkspaceError as exc:
                    if exc.status not in (404, 410, 413, 415):
                        raise
                    states[pos] = "deleted"
                    continue
                sizes[pos] = len(binary.data)
                candidates.append(item)
                if not full and held_count < MAX_REQUEST_IMAGES and held_bytes + sizes[pos] <= MAX_REQUEST_BYTES:
                    resolved[ref.url] = binary
                    held_count += 1
                    held_bytes += sizes[pos]
                elif not item.protected:
                    full = True

        selected, reasons = select_images(candidates, sizes, provider_limit=provider_limit)
        changes: list[ImagePlaceholder] = []
        sent: list[ImageSource] = []
        replacements: dict[Position, str | BinaryContent] = {}
        for item in items:
            ref, pos = item.ref, item.pos
            if pos in selected:
                replacements[pos] = resolved[ref.url]
                projection.visible.append(item.key or ref.identifier)
                sent.append({"source_id": ref.identifier, "turn_id": item.turn, "call_id": item.call_id})
                continue
            state = states.get(pos)
            new = state is None
            if state is None:
                state = "unsent" if item.protected else "offloaded"
                if item.key and item.key not in uncertain:
                    projection.delta[item.key] = "unsent" if item.protected else "+".join(reasons)
            text = _placeholder(item, state)
            projection.placeholders[id(messages[pos[0]].parts[pos[1]]), pos[2]] = text
            replacements[pos] = text
            changes.append({
                "source_id": ref.identifier, "turn_id": item.turn, "call_id": item.call_id,
                "state": state, "new": new, "temporary": new and item.key not in projection.delta,
                "reasons": reasons if new else (marked[pos].split("+") if state == "offloaded" else []),
            })
        if not summary:
            selection.pixels = resolved
        projection.messages = replace_images(messages, replacements)
        projection.budget = {
            "sent_count": len(selected), "sent_bytes": sum(sizes[p] for p in selected),
            "byte_limit": MAX_REQUEST_BYTES, "count_limit": MAX_REQUEST_IMAGES,
            "new_count": sum(c["new"] for c in changes), "reasons": reasons, "items": changes, "sent": sent,
        }
        return projection

    async def prepare_model_request(
        self, ctx: RunContext[None], request_context: ModelRequestContext,
    ) -> ModelRequestContext:
        """没有压缩能力的独立调用也使用相同的选图规则。"""
        self._pending = await self.project(request_context.messages)
        return replace(request_context, messages=self._pending.messages)

    async def after_model_request(
        self, ctx: RunContext[None], *, request_context: ModelRequestContext, response: ModelResponse,
    ) -> ModelResponse:
        if self._pending:
            self._pending.annotate(response)
            self._pending = None
        return response
