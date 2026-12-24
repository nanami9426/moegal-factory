"""持久化图片引用在最后一步才展开成模型可见的视觉内容。"""

import asyncio
import hashlib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from typing import TypeGuard
from uuid import UUID, uuid4

from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import BinaryContent, ImageUrl, ModelMessage, ModelRequest, ModelResponse, ToolReturnPart, UserPromptPart
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.tools import RunContext

from filesystem_service.contracts import WorkspaceError
from filesystem_service.images import MAX_REQUEST_BYTES, MAX_REQUEST_IMAGES, normalize_image
from ..workspaces.uploads import UploadRef, UploadScope, Uploads

PREFIX = "moegal-image://"
SNAPSHOT_LIMIT = 64 * 1024 * 1024
Position = tuple[int, int, int]


def image_reference(kind: str, item: str, mime: str, *, turn: str | None = None) -> ImageUrl:
    return ImageUrl(PREFIX + kind + "/" + item, media_type=mime, identifier=item,
                    vendor_metadata={"moegal_turn": turn})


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
        content.append(image_reference("upload", ref.id, ref.media_type, turn=turn))
    return content


def image_count(messages: Sequence[ModelMessage]) -> int:
    return min(MAX_REQUEST_IMAGES, sum(1 for _ in image_items(messages)))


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
            await db.execute("SELECT pg_advisory_xact_lock(hashtextextended($1,1))", self.session)
            if await db.fetchval("SELECT 1 FROM moegal_deleted_sessions WHERE session_id=$1", self.session):
                raise WorkspaceError(410, "聊天已删除。")
            item = await db.fetchval("""SELECT id FROM moegal_image_snapshots
                WHERE session_id=$1 AND owner=$2 AND digest=$3""", self.session, self.scope.owner, digest)
            if not item:
                used = await db.fetchval("""SELECT coalesce(sum(octet_length(data)),0) FROM moegal_image_snapshots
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

    async def prepare_model_request(self, ctx: RunContext[None], request_context: ModelRequestContext) -> ModelRequestContext:
        """保护本轮图片，按从新到旧的顺序填充预算；不改写持久会话。"""
        messages = request_context.messages
        found = list(image_items(messages))
        if not found:
            return request_context
        replacements: dict[Position, str | BinaryContent] = {}
        used, count = 0, 0
        resolved = {}
        exhausted = False
        for pos, ref in sorted(found, key=lambda pair: (
            bool(self.turn and (pair[1].vendor_metadata or {}).get("moegal_turn") == self.turn), pair[0]
        ), reverse=True):
            item = ref.identifier
            if not self.supports_images:
                replacements[pos] = f"[图片 {item}：当前模型不支持视觉输入]"
            elif exhausted or count >= MAX_REQUEST_IMAGES or used >= MAX_REQUEST_BYTES:
                replacements[pos] = f"[历史图片 {item} 已卸载，可用 read_image 重新读取]"
            else:
                try:
                    if ref.url not in resolved:
                        resolved[ref.url] = await self.resolve(ref)
                    data, mime, _, _ = resolved[ref.url]
                except WorkspaceError as exc:
                    if exc.status not in (404, 410, 413, 415):
                        raise
                    replacements[pos] = f"[图片 {item} 已删除或不可读取：{exc}]"
                    continue
                if used + len(data) > MAX_REQUEST_BYTES:
                    # 保留连续的近端图片，不为填满零碎空间继续解码所有更早原件。
                    exhausted = True
                    replacements[pos] = f"[历史图片 {item} 已卸载，可用 read_image 重新读取]"
                    continue
                used += len(data)
                count += 1
                replacements[pos] = BinaryContent(data=data, media_type=mime, identifier=item)
        return replace(request_context, messages=replace_images(messages, replacements))
