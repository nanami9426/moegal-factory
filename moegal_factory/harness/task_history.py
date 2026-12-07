"""Budget the history of answered background tasks in a model request."""
from collections import Counter
from dataclasses import dataclass

from pydantic_ai.messages import DataCapabilityPart, ModelRequest, ModelResponse
from pydantic_ai.models import render_capability_parts
from pydantic_ai_harness.compaction import estimate_token_count

from ..chat.jobs import TaskEvent


@dataclass(kw_only=True)
class TaskOverview(DataCapabilityPart[str], namespace="moegal", tag="task_history"):
    """Counts for older terminal notices omitted from this checkpoint."""


_LABELS = {"completed": "成功", "failed": "失败", "timed_out": "超时", "cancelled": "取消", "interrupted": "中断"}


def _tokens(parts):
    # Count the actual frames too, including each job ID in the opening tag.
    return estimate_token_count(render_capability_parts([ModelRequest(parts=parts)]))


def _old_results(transcript, tail):
    """Yield the latest delivery of each eligible job, newest first."""
    # A carried checkpoint request has no run ID. Only original deliveries in the
    # tail establish recency; an unfinished receiving run is protected separately.
    recent = {(m.run_id, p.job_id, p.content) for m in tail if m.run_id for p in m.parts
              if isinstance(p, TaskEvent) and p.stage == 2}
    finished_runs = set()
    seen = set()
    for message in reversed(transcript):
        if isinstance(message, ModelResponse) and message.run_id and (message.metadata or {}).get("moegal_model") is not None:
            finished_runs.add(message.run_id)
        if not isinstance(message, ModelRequest):
            continue
        for part in reversed(message.parts):
            if not isinstance(part, TaskEvent) or part.stage != 2 or part.job_id in seen:
                continue
            seen.add(part.job_id)
            if message.run_id not in finished_runs or (message.run_id, part.job_id, part.content) in recent:
                continue
            outcome = part.terminal_result()
            if outcome is not None:
                yield part, outcome


def bounded_task_history(transcript, tail, budget):
    """Return eligible IDs and the single set of notices to carry, in reading order."""
    eligible = set()
    counts = Counter()
    details = []
    newest = None
    for part, outcome in _old_results(transcript, tail):
        eligible.add(part.job_id)
        if newest is None:
            newest = part
        state = outcome["state"]
        if not counts:
            detail = part.compact_result()
            if _tokens([item for _, item in details] + [detail]) <= budget:
                details.append((state, detail))
                continue
        counts[state] += 1

    if not counts:
        return eligible, [item for _, item in reversed(details)]

    def overview(text):
        return TaskOverview(content=text, source=newest.source, timestamp=newest.timestamp,
                            record_id=f"task-history-{newest.record_id}")

    while True:
        by_state = "、".join(f"{label} {counts[key]}" for key, label in _LABELS.items() if counts[key])
        total = f"已折叠 {counts.total()} 个后台任务"
        note = overview(f"{total}（{by_state}）。可用 search_tasks 回查。")
        notices = [note, *(item for _, item in reversed(details))]
        if _tokens(notices) <= budget:
            return eligible, notices
        if not details:
            short = overview(total)
            return eligible, [short] if _tokens([short]) <= budget else []
        state, _ = details.pop()
        counts[state] += 1
