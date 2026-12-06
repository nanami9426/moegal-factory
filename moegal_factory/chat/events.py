import asyncio
import json
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping

from .schemas import SessionDetail, Turn


class SessionChanges:
    def __init__(self):
        self.revision = 0
        self.changed = asyncio.Event()

    def notify(self, *, snapshot: bool) -> None:
        if snapshot:
            self.revision += 1
        self.changed.set()
        self.changed = asyncio.Event()

    async def stream(self, key: str, read_detail: Callable[[], Awaitable[SessionDetail | None]],
                     live: Mapping[tuple[str, str], Turn]) -> AsyncGenerator[str, None]:
        revision = -1
        offsets: dict[str, tuple[int, int]] = {}
        while True:
            changed = self.changed
            if revision != self.revision:
                revision = self.revision
                detail = await read_detail()
                if detail is None:
                    yield "data: " + json.dumps({"type": "deleted", "session_id": key}) + "\n\n"
                    return
                if revision != self.revision:
                    revision = -1
                    continue
                offsets = {t.id: (len(t.thinking), len(t.assistant)) for t in detail.turns if t.status == "streaming"}
                yield 'data: {"type":"snapshot","session":' + detail.model_dump_json() + '}\n\n'
                stopping = detail.last_stop and detail.last_stop.outcome == "stopping"
                compacting = detail.compaction_status in ("queued", "running")
                if not any((offsets, detail.title_pending, detail.tasks_pending, detail.queued_messages, stopping, compacting)):
                    return
            else:
                for tid, (thinking_offset, answer_offset) in offsets.items():
                    turn = live.get((key, tid))
                    if turn is None:
                        continue
                    thinking, answer = turn.thinking, turn.assistant
                    offsets[tid] = (len(thinking), len(answer))
                    for kind, content, offset in (("thinking_delta", thinking, thinking_offset), ("delta", answer, answer_offset)):
                        if len(content) > offset:
                            payload = {"type": kind, "turn_id": tid, "text": content[offset:]}
                            yield "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"
            try:
                await asyncio.wait_for(changed.wait(), timeout=15)
            except TimeoutError:
                yield ": keep-alive\n\n"
