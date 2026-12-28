import asyncio
import json
import unittest
from datetime import UTC, datetime, time, timedelta
from uuid import uuid4
from unittest.mock import patch
from zoneinfo import ZoneInfo

import httpx
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    CompactionPart, ModelMessagesTypeAdapter, ModelRequest, ModelResponse, OperatorSource, TextPart, ToolCallPart,
    ToolReturnPart, UserPromptPart,
)
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models import render_capability_parts
from pydantic_ai.usage import RequestUsage
from pydantic_ai_harness.compaction import estimate_token_count

from moegal_factory.app import app
from moegal_factory.chat.jobs import TaskEvent
from moegal_factory.chat.stops import UserStopEvent
from moegal_factory.harness.compaction import ContextCompaction, ContextWindowFull, _prune
from moegal_factory.harness.summary import SUMMARY_FOCUS
from moegal_factory.harness.task_history import TaskOverview
from moegal_factory.harness.trajectory import RunTrace
from moegal_factory.models.catalog import ModelOption
from tests.services import sign_in, test_services


def parts(messages, kind):
    return [p for m in messages for p in m.parts if isinstance(p, kind)]


def history():
    return [ModelRequest(parts=[UserPromptPart("旧问题")]), ModelResponse(parts=[TextPart("旧回答" * 1000)]),
            ModelRequest(parts=[UserPromptPart("最近的问题")]), ModelResponse(parts=[TextPart("最近的回答")])]


class CompactionTests(unittest.IsolatedAsyncioTestCase):
    def test_old_user_cancelled_job_keeps_reason_and_bounded_error(self):
        job, run = str(uuid4()), str(uuid4())
        source = OperatorSource()
        payload = {"state": "cancelled", "ended_by": "user", "original_request": "导出",
                   "result": {"exit_code": None, "stderr": "无关日志" * 100 + "用户中止", "stdout": "输出"}}
        receipt = TaskEvent(job_id=job, stage=1, source=source, content="已提交")
        outcome = TaskEvent(job_id=job, stage=2, source=source, content=json.dumps(payload))
        messages = [ModelRequest(parts=[p], run_id=run) for p in (receipt, outcome)]
        messages.append(ModelResponse(parts=[TextPart("已中止")], run_id=run, metadata={"moegal_model": {}}))

        compact, keep = _prune(messages, 2, messages, 1024)
        self.assertEqual(keep, 1)
        self.assertEqual(len(compact), 2)
        self.assertEqual(json.loads(compact[0].parts[0].content),
                         {"state": "cancelled", "ended_by": "user", "compacted": True,
                          "result": {"exit_code": None, "stderr_tail": payload["result"]["stderr"][-256:]}})
        self.assertEqual(_prune(compact, 1, messages, 1024), (compact, keep))

    def test_overview_deduplicates_and_fits_small_budgets(self):
        run = str(uuid4())
        source = OperatorSource()
        events = [TaskEvent(job_id=str(uuid4()), stage=2, source=source,
                            content=json.dumps({"state": state, "description": "大批量导出" * 80}))
                  for state in ("failed", "completed", "timed_out", "cancelled", "interrupted")]
        unknown = TaskEvent(job_id=str(uuid4()), stage=2, source=source, content="legacy")
        raw = [ModelRequest(parts=[*events, events[0], unknown], run_id=run),
               ModelResponse(parts=[TextPart("已回复")], run_id=run, metadata={"moegal_model": {}})]
        compact, _ = _prune(raw, 1, raw, 100)
        note, = parts(compact, TaskOverview)
        self.assertEqual(note.content, "已折叠 5 个后台任务（成功 1、失败 1、超时 1、取消 1、中断 1）。可用 search_tasks 回查。")
        self.assertEqual(parts(compact, TaskEvent), [unknown])

        short = TaskOverview(content="已折叠 5 个后台任务", source=source)
        budget = estimate_token_count(render_capability_parts([ModelRequest(parts=[short])]))
        total_only, _ = _prune(compact, 1, raw, budget)
        self.assertEqual([n.content for n in parts(total_only, TaskOverview)], [short.content])
        minimal, _ = _prune(total_only, 1, raw, budget - 1)
        self.assertEqual(parts(minimal, TaskOverview), [])
        self.assertEqual(parts(minimal, TaskEvent), [unknown])
        restored, _ = _prune(minimal, 1, raw, 100)
        self.assertEqual(parts(restored, TaskOverview), [note])

    def test_recent_deliveries_keep_raw_output_but_checkpoint_copies_get_budgeted(self):
        run = str(uuid4())
        event = TaskEvent(job_id=str(uuid4()), stage=2, source=OperatorSource(),
                          content=json.dumps({"state": "failed", "result": {"stderr": "full error"}}))
        answer = ModelResponse(parts=[TextPart("已回复")], run_id=run, metadata={"moegal_model": {}})
        raw = [ModelRequest(parts=[UserPromptPart("前一问")]), ModelRequest(parts=[event], run_id=run), answer]
        recent, _ = _prune(raw, 1, raw, 0)
        self.assertEqual(parts(recent, TaskEvent), [event])
        old_checkpoint = [raw[0], ModelRequest(parts=[event]), answer]
        folded, keep = _prune(old_checkpoint, 1, raw, 0)
        self.assertEqual(parts(folded, TaskEvent), [])
        self.assertEqual(keep, 1)

    async def test_auto_only_budgets_notices_when_under_pressure(self):
        run = str(uuid4())
        event = TaskEvent(job_id=str(uuid4()), stage=2, source=OperatorSource(),
                          content=json.dumps({"state": "completed", "result": {"stdout": "saved stdout"}}))
        raw = [ModelRequest(parts=[event], run_id=run),
               ModelResponse(parts=[TextPart("已回复")], run_id=run, metadata={"moegal_model": {}}),
               ModelRequest(parts=[UserPromptPart("继续")])]
        def unexpected(*_):
            self.fail("Trimming the old notices alone should suffice")
        model = FunctionModel(unexpected)
        cap = ContextCompaction(ModelOption(id="test", name="测试", context_window=120000), "session")
        self.assertIs(await cap.reduce(raw, model, "auto"), raw)
        receipts = [TaskEvent(job_id=str(uuid4()), stage=2, source=event.source,
                              content=json.dumps({"state": "completed", "result": {"stdout": "x" * 4000}}))
                    for _ in range(200)]
        raw[0] = ModelRequest(parts=receipts, run_id=run)
        view = await cap.reduce(raw, model, "auto")
        note, = parts(view, TaskOverview)
        details = parts(view, TaskEvent)
        self.assertIn(f"成功 {200 - len(details)}", note.content)
        self.assertLessEqual(estimate_token_count(render_capability_parts([ModelRequest(parts=[note, *details])])), 1024)

    async def test_old_job_results_fold_across_checkpoints_but_open_turn_keeps_failure(self):
        for count in (20, 200):
            with self.subTest(old_tasks=count):
                await self.check_task_budget(count)

    async def check_task_budget(self, count):
        choice = ModelOption(id="test", name="测试", context_window=40000)
        jobs = [str(uuid4()) for _ in range(count + 1)]
        source = OperatorSource()
        transcript = []
        for i, job in enumerate(jobs[:-1]):
            run = str(uuid4())
            payload = {"description": "导出动作", "state": "completed", "original_request": "很长的旧提问" * 100,
                       "result": {"exit_code": 0, "path": f"out/{i}.glb", "stdout": "OLD_EXPORT_LOG" * 200}}
            transcript.extend([
                ModelRequest(parts=[UserPromptPart("导出")], run_id=run),
                ModelRequest(parts=[TaskEvent(job_id=job, stage=1, content="已提交", source=source),
                                    TaskEvent(job_id=job, stage=2, content=json.dumps(payload), source=source)], run_id=run),
                ModelResponse(parts=[TextPart("已导出")], run_id=run, metadata={"moegal_model": choice.model_dump()}),
            ])
        current = str(uuid4())
        failure = TaskEvent(job_id=jobs[-1], stage=2, source=source,
                            content=json.dumps({"state": "failed", "result": {"stderr": "Missing bone: Root"}}))
        stop = UserStopEvent(stop_ids="stop", source=source, content="用户中止了之前的工作")
        transcript.extend([
            ModelRequest(parts=[UserPromptPart("只查原因，别重新导出"), stop, failure], run_id=current),
            ModelResponse(parts=[ToolCallPart("inspect", {}, tool_call_id="inspect-1")], run_id=current),
            ModelRequest(parts=[ToolReturnPart("inspect", "detail " * 4000, tool_call_id="inspect-1")], run_id=current),
        ])
        original = ModelMessagesTypeAdapter.dump_json(transcript)
        model = FunctionModel(lambda m, i: ModelResponse(parts=[TextPart("旧任务交接")]))
        cap = ContextCompaction(choice, "session")
        first = await cap.reduce(transcript, model, "overflow")
        self.assertTrue(parts(first, CompactionPart))
        self.assertIn("只查原因，别重新导出", [p.content for p in parts(first, UserPromptPart)])
        self.assertEqual([p.tool_call_id for p in parts(first, ToolCallPart)], ["inspect-1"])
        self.assertEqual([p.tool_call_id for p in parts(first, ToolReturnPart)], ["inspect-1"])
        self.assertIn(stop, parts(first, UserStopEvent))
        events = parts(first, TaskEvent)
        self.assertTrue(all(p.stage == 2 for p in events))
        self.assertIn(failure, events)
        details = [p for p in events if p != failure]
        self.assertGreater(len(details), 0)
        self.assertLess(len(details), count)
        self.assertEqual([p.job_id for p in details], jobs[count - len(details):count])
        overview, = parts(first, TaskOverview)
        self.assertIn(f"成功 {count - len(details)}", overview.content)
        rendered = render_capability_parts([ModelRequest(parts=[overview, *details])])
        self.assertLessEqual(estimate_token_count(rendered), choice.context_window // 100)
        for event in details:
            i = jobs.index(event.job_id)
            self.assertEqual(json.loads(event.content), {"description": "导出动作", "state": "completed", "compacted": True,
                                                        "result": {"exit_code": 0, "path": f"out/{i}.glb"}})
        self.assertEqual(ModelMessagesTypeAdapter.dump_json(transcript), original)

        # Simulate loading an older checkpoint that carried notices together, losing their run IDs.
        anchor = ModelResponse(parts=[TextPart("交接")], run_id=current)
        transcript.append(anchor)
        legacy = ModelMessagesTypeAdapter.validate_json(ModelMessagesTypeAdapter.dump_json([*first, anchor]))
        notices = next(m for m in legacy if overview in m.parts)
        old_events = [p for p in parts(transcript, TaskEvent) if p.job_id != failure.job_id and p.stage == 2]
        notices.parts = [*old_events, *(p for p in notices.parts if p not in [overview, *details])]
        restored = ContextCompaction(choice, "session", legacy)
        next_request = [*transcript, ModelRequest(parts=[UserPromptPart("继续检查")], run_id=current)]
        again = await restored.reduce(restored.project(next_request), model, "overflow", transcript=next_request)
        self.assertNotIn(b"OLD_EXPORT_LOG", ModelMessagesTypeAdapter.dump_json(again))
        self.assertEqual(parts(again, TaskOverview), [overview])
        self.assertCountEqual(parts(again, TaskEvent), events)
        self.assertIn(failure, parts(again, TaskEvent))
        self.assertIn(stop, parts(again, UserStopEvent))

        calls = []
        def observe(messages, info):
            calls.append(ModelMessagesTypeAdapter.dump_json(messages))
            return ModelResponse(parts=[TextPart("继续排查")])
        # Exercise provider-facing message rendering after restoring the compact view.
        final = ModelResponse(parts=[TextPart("已收到错误")], run_id=current, metadata={"moegal_model": choice.model_dump()})
        view = ModelMessagesTypeAdapter.validate_json(ModelMessagesTypeAdapter.dump_json([*again, final]))
        await Agent(FunctionModel(observe)).run("下一步", message_history=[*next_request, final],
                                                capabilities=[ContextCompaction(choice, "session", view)])
        self.assertFalse(b"OLD_EXPORT_LOG" in calls[-1])
        self.assertFalse(jobs[0].encode() in calls[-1])
        self.assertTrue(overview.content.encode() in calls[-1])
        self.assertTrue("继续检查".encode() in calls[-1])
        self.assertTrue(b"Missing bone: Root" in calls[-1])

    async def test_only_current_prompt_cannot_be_reduced(self):
        calls = []
        def reject(messages, _info):
            calls.append(messages)
            raise ModelHTTPError(400, "test", {"code": "context_length_exceeded"})
        cap = ContextCompaction(ModelOption(id="test", name="test", context_window=500), "test")
        with self.assertRaises(ContextWindowFull):
            await Agent(FunctionModel(reject)).run("当前提问" * 100, capabilities=[cap])
        self.assertEqual(len(calls), 1)
        self.assertIsNone(cap.stats)

    def test_only_old_versioned_reads_and_logs_are_pruned(self):
        def read(version):
            return ToolReturnPart("read_file", {"path": "a", "version": version, "content": "x" * 500})
        raw = [ModelRequest(parts=[read("1"), read("2"), ToolReturnPart("run_command", {
            "status": "failed", "exit_code": 1, "stderr": "top" + "x" * 3000 + "bottom"})]),
               ModelRequest(parts=[read("2")])]
        (older, recent), _ = _prune(raw, 1, raw, 1024)
        self.assertEqual(older.parts[0], raw[0].parts[0])
        self.assertLess(len(older.parts[1].content["content"]), 100)
        self.assertEqual(raw[0].parts[1].content["content"], "x" * 500)
        log = older.parts[2].content
        self.assertEqual((log["exit_code"], log["status"]), (1, "failed"))
        self.assertTrue(log["stderr"].startswith("top") and log["stderr"].endswith("bottom"))
        self.assertIs(recent, raw[-1])

    async def test_overflow_retries_after_tool_return_without_reexecuting_tool(self):
        calls = []
        executions = []

        def respond(messages, info):
            if parts(messages, UserPromptPart)[-1].content == SUMMARY_FOCUS:
                self.assertEqual(info.model_settings["tool_choice"], "none")
                return ModelResponse(parts=[TextPart("旧问答摘要")])
            if not parts(messages, ToolReturnPart):
                return ModelResponse(parts=[ToolCallPart("execute", {}, tool_call_id="one")])
            calls.append(messages)
            if not parts(messages, CompactionPart):
                raise ModelHTTPError(400, "test", {"code": "context_length_exceeded"})
            return ModelResponse(parts=[TextPart("完成")])

        cap = ContextCompaction(ModelOption(id="test", name="test", context_window=100000), "test")
        headers = {}
        def collect(_, header, data):
            headers[header["id"]] = header
        cap.trace = RunTrace(collect, "test", str(uuid4()))
        agent = Agent(FunctionModel(respond))
        @agent.tool_plain
        def execute() -> str:
            executions.append(1)
            return "已执行"
        result = await agent.run("当前任务", message_history=history(), capabilities=[cap, cap.trace])
        self.assertEqual((len(calls), executions, result.output), (2, [1], "完成"))
        self.assertEqual(cap.stats.trigger, "overflow")
        self.assertIn("当前任务", [p.content for p in parts(calls[-1], UserPromptPart)])
        self.assertEqual([p.tool_call_id for p in parts(calls[-1], ToolCallPart)], ["one"])
        self.assertFalse(parts(result.conversation.messages, CompactionPart))
        attempts = [r for r in headers.values() if r["kind"] == "model" and r["purpose"] == "回复"]
        self.assertEqual([(r["step"], r["request_attempt"], r["status"]) for r in attempts],
                         [(1, 1, "completed"), (2, 1, "failed"), (2, 2, "completed")])
        cap.settle(False)
        self.assertEqual([r["checkpoint"] for r in headers.values() if r["kind"] == "compaction"], ["discarded"])

    async def test_auto_checkpoint_reusable_with_canonical_messages(self):
        seen = []
        raw = history()
        def respond(messages, info):
            if parts(messages, UserPromptPart)[-1].content == SUMMARY_FOCUS:
                self.assertIn("旧回答", str(messages))
                return ModelResponse(parts=[TextPart("历史摘要")])
            seen.append(messages)
            return ModelResponse(parts=[TextPart("继续")])
        choice = ModelOption(id="test", name="test", context_window=1000)
        cap = ContextCompaction(choice, "test")
        agent = Agent(FunctionModel(respond))
        result = await agent.run("下一问", message_history=raw, capabilities=[cap])
        self.assertEqual(cap.stats.trigger, "auto")
        self.assertLess(cap.stats.after_tokens, cap.stats.before_tokens)
        self.assertTrue(parts(seen[-1], CompactionPart))
        restored = ContextCompaction(choice, "test", cap.view)
        await agent.run("再次继续", conversation=result.conversation, capabilities=[restored])
        self.assertEqual(len(parts(seen[-1], CompactionPart)), 1)
        self.assertFalse(parts(result.conversation.messages, CompactionPart))


class StoredCompactionTests(unittest.IsolatedAsyncioTestCase):
    local = False

    async def asyncSetUp(self):
        await self.enterAsyncContext(test_services(local=self.local))
        self.enterContext(patch("moegal_factory.app.create_provider"))
        self.enterContext(patch("moegal_factory.app.create_title_agent", return_value=Agent(FunctionModel(
            lambda m, i: ModelResponse(parts=[TextPart("测试")])))))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:5000"))

    async def first_chat(self):
        await sign_in(self.client, self.local)
        response = await self.client.post("/chat", json={"message": "第一问"})
        response.raise_for_status()
        return response.json()["session_id"]

    async def test_search_saved_tasks_by_description_after_restart(self):
        zone = ZoneInfo("Asia/Shanghai")
        # Monday in the browser, still Sunday for a client using the UTC default.
        submitted_at = datetime(2026, 12, 6, 16, 15, tzinfo=UTC)
        clock = self.enterContext(patch("moegal_factory.chat.service.datetime", wraps=datetime))
        clock.now.return_value = submitted_at
        today = submitted_at.astimezone(zone).date()
        this_monday = today - timedelta(days=today.weekday())
        last_monday = this_monday - timedelta(days=7)
        tuesday = datetime.combine(last_monday + timedelta(days=1), time(10), zone)
        warning = "根骨骼缺少旋转关键帧"
        question = "上周导出女主待机动作时，那个警告是什么？"
        jobs = [str(uuid4()) for _ in range(200)]
        calls = []

        def respond(messages, info):
            returned = [p for p in messages[-1].parts if isinstance(p, ToolReturnPart)]
            if returned and returned[0].tool_name == "search_tasks":
                candidates = returned[0].content["items"]
                self.assertEqual([r["id"] for r in candidates], [jobs[1], jobs[0]])
                return ModelResponse(parts=[ToolCallPart("get_task_result", {"job_id": r["id"]}) for r in candidates])
            if returned:
                calls.extend(p.tool_name for p in returned)
                page = parts(messages, ToolReturnPart)[0].content["items"]
                results = {p.content["id"]: p.content["result"] for p in returned}
                found = next(r for r in page if results[r["id"]]["stderr"])
                return ModelResponse(parts=[TextPart(found["created"] + " " + results[found["id"]]["stderr"])])
            prompt = parts(messages, UserPromptPart)[-1].content
            if prompt == question:
                self.assertTrue(parts(messages, CompactionPart))
                wire = ModelMessagesTypeAdapter.dump_json(messages)
                self.assertFalse(jobs[0].encode() in wire)
                self.assertTrue(b"<task_history>" in wire)
                visible = sum(j.encode() in wire for j in jobs)
                self.assertGreater(visible, 0)
                self.assertTrue(f"成功 {len(jobs) - visible}".encode() in wire)
                self.assertIn(f"{today}，时区为 Asia/Shanghai", str(messages))
                calls.append("search_tasks")
                return ModelResponse(parts=[ToolCallPart("search_tasks", {"keywords": ["女主", "待机"],
                    "created_from": last_monday.isoformat(), "created_before": this_monday.isoformat()})])
            if prompt == "第一问":
                self.assertIn(f"{submitted_at.date()}，时区为 UTC", str(messages))
                return ModelResponse(parts=[TextPart("旧的会话内容。" * 400)])
            return ModelResponse(parts=[TextPart("已交接")])

        self.enterContext(patch("moegal_factory.app.create_agent", return_value=Agent(FunctionModel(respond))))
        async def idle(app):
            await asyncio.Event().wait()
        self.enterContext(patch("moegal_factory.app.monitor_jobs", new=idle))
        sandbox = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: self.fail(f"Unexpected sandbox action: {request.method}"))))
        async with app.router.lifespan_context(app):
            sid = await self.first_chat()
            if not self.local:
                app.state.sessions.sandbox = sandbox
            pool = app.state.sessions.jobs.pool
            owner = (await self.client.get("/auth/me")).raise_for_status().json()["id"]
            route = ("native", "windows.shell", "windows") if self.local else ("sandbox", "shell", "sandbox")
            await pool.executemany("""INSERT INTO moegal_jobs(id,owner,session_id,turn_id,model,description,command,prompt,
                created,state,snapshot,delivered,backend,kind,execution_environment)
                VALUES($1,$2,$3,'old','test',$4,'render','导出',$5,'completed',$6,0,$7,$8,$9)""",
                [(job, owner, sid, "导出女主待机动作" if i < 2 else "导出场景",
                  tuesday if i == 0 else tuesday + timedelta(days=2),
                  json.dumps({"result": {"exit_code": 0, "stderr": warning if i == 0 else ""}}), *route)
                 for i, job in enumerate(jobs)])
            (await self.client.post("/chat", json={"session_id": sid, "message": "继续"})).raise_for_status()
            self.assertEqual(await pool.fetchval("SELECT count(*) FROM moegal_jobs WHERE session_id=$1 AND delivered=2", sid), 200)
            (await self.client.post("/chat", json={"session_id": sid, "message": "下一步"})).raise_for_status()
            path = "/sessions/" + sid
            for attempt in range(2):
                (await self.client.post(path + "/compact", json={"request_id": str(uuid4())})).raise_for_status()
                async with asyncio.timeout(30):
                    while (status := (await self.client.get(path)).json()["compaction_status"]) in ("queued", "running"):
                        await asyncio.sleep(.05)
                self.assertIn(status, ("completed", "unchanged") if attempt else ("completed",))
        async with app.router.lifespan_context(app):
            if not self.local:
                app.state.sessions.sandbox = sandbox
            answer = await self.client.post("/chat", json={"session_id": sid, "message": question, "timezone": zone.key})
            answer.raise_for_status()
            self.assertEqual(answer.json()["reply"], tuesday.isoformat() + " " + warning)
            self.assertEqual(calls, ["search_tasks", "get_task_result", "get_task_result"])
            self.assertEqual(await app.state.sessions.jobs.pool.fetchval(
                "SELECT count(*) FROM moegal_jobs WHERE session_id=$1", sid), 200)

    async def test_auto_checkpoint_commits_with_streamed_turn(self):
        seen = []
        def respond(messages, info):
            prompt = parts(messages, UserPromptPart)[-1].content
            if prompt == "第一问":
                return ModelResponse(parts=[TextPart("旧答复。" * 500)], usage=RequestUsage(input_tokens=30, output_tokens=1900))
            if prompt == SUMMARY_FOCUS:
                return ModelResponse(parts=[TextPart("交接摘要")])
            seen.append(messages)
            return ModelResponse(parts=[TextPart("继续")])
        async def stream(messages, info):
            seen.append(messages)
            yield "本轮完成"
        agent = Agent(FunctionModel(respond, stream_function=stream))
        self.enterContext(patch("moegal_factory.app.create_agent", return_value=agent))
        choice = ModelOption(id="deepseek::deepseek-flash", name="测试模型", context_window=1000)
        self.enterContext(patch("moegal_factory.chat.routes.select_model", return_value=(choice, None)))
        await self.enterAsyncContext(app.router.lifespan_context(app))
        client = self.client
        sid = await self.first_chat()
        path = "/sessions/" + sid
        (await client.put(path + "/turns/" + str(uuid4()), json={"message": "第二问"})).raise_for_status()
        async with asyncio.timeout(20):
            while (detail := (await client.get(path)).json())["turns"][-1]["status"] == "streaming":
                await asyncio.sleep(.05)
        self.assertEqual(detail["turns"][-1]["status"], "completed")
        self.assertEqual(detail["last_compaction"]["trigger"], "auto")
        (await client.post("/chat", json={"session_id": sid, "message": "第三问"})).raise_for_status()
        self.assertEqual(len(seen), 2)
        self.assertTrue(all(len(parts(messages, CompactionPart)) == 1 for messages in seen))
        self.assertEqual(detail["turns"][0]["assistant"], "旧答复。" * 500)
        rows = (await client.get(path + "/trajectory")).json()["items"]
        event = next(r for r in rows if r["kind"] == "compaction")
        self.assertEqual((event["label"], event["checkpoint"]), ("自动压缩", "saved"))
        self.assertTrue(any(r["kind"] == "model" and r["purpose"] == "压缩摘要" for r in rows))
        self.assertTrue(any(c["label"] == "压缩摘要" for r in rows for c in r.get("contexts", [])))

    async def test_reply_then_one_manual_compaction_then_queued_message(self):
        events = []
        reply_started, finish_reply = asyncio.Event(), asyncio.Event()
        summary_started, finish_summary = asyncio.Event(), asyncio.Event()
        async def respond(messages, info):
            prompt = parts(messages, UserPromptPart)[-1].content
            if prompt == SUMMARY_FOCUS:
                events.append("摘要")
                summary_started.set()
                await finish_summary.wait()
                return ModelResponse(parts=[TextPart("摘要完成")])
            return ModelResponse(parts=[TextPart("旧结果。" * 500)])
        async def stream(messages, info):
            prompt = parts(messages, UserPromptPart)[-1].content
            events.append(prompt)
            if prompt == "处理中":
                reply_started.set()
                await finish_reply.wait()
            else:
                self.assertTrue(parts(messages, CompactionPart))
                self.assertIn(f"{queued_date}，时区为 Pacific/Honolulu", str(messages))
            yield "回复完成"
        agent = Agent(FunctionModel(respond, stream_function=stream))
        self.enterContext(patch("moegal_factory.app.create_agent", return_value=agent))
        await self.enterAsyncContext(app.router.lifespan_context(app))
        client = self.client
        sid = await self.first_chat()
        path = "/sessions/" + sid
        async with asyncio.timeout(30):
            (await client.put(path + "/turns/" + str(uuid4()), json={"message": "处理中"})).raise_for_status()
            await reply_started.wait()
            queued = await client.put(path + "/turns/" + str(uuid4()), json={"message": "排队", "timezone": "Pacific/Honolulu"})
            self.assertEqual(len(queued.json()["queued_messages"]), 1)
            sent_at = datetime.fromisoformat(queued.json()["queued_messages"][0]["sent_at"])
            queued_date = sent_at.astimezone(ZoneInfo("Pacific/Honolulu")).date()
            for _ in range(2):
                op = await client.post(path + "/compact", json={"request_id": str(uuid4())})
                self.assertEqual(op.json()["compaction_status"], "queued")
            finish_reply.set()
            await summary_started.wait()
            detail = (await client.get(path)).json()
            self.assertEqual(detail["compaction_status"], "running")
            self.assertEqual(len(detail["queued_messages"]), 1)
            finish_summary.set()
            while len(detail["turns"]) < 3 or detail["turns"][-1]["status"] == "streaming":
                await asyncio.sleep(.05)
                detail = (await client.get(path)).json()
        self.assertEqual(detail["turns"][-1]["status"], "completed")
        self.assertEqual(events, ["处理中", "摘要", "排队"])
        rows = (await client.get(path + "/trajectory")).json()["items"]
        events = [r for r in rows if r["kind"] == "compaction"]
        self.assertEqual([(r["purpose"], r["checkpoint"]) for r in events], [("会话维护", "saved")])

    async def test_restart_uses_checkpoint_and_preserves_transcript(self):
        summaries = []
        interrupted = asyncio.Event()
        seen = []
        old = "第一轮记录。" * 300
        async def respond(messages, _info):
            prompt = parts(messages, UserPromptPart)[-1].content
            if prompt == SUMMARY_FOCUS:
                summaries.append(prompt)
                if len(summaries) == 1:
                    interrupted.set()
                    await asyncio.Event().wait()
                return ModelResponse(parts=[TextPart("交接摘要")])
            seen.append(messages)
            return ModelResponse(parts=[TextPart(old if prompt == "第一问" else "完成")])
        agent = Agent(FunctionModel(respond))
        self.enterContext(patch("moegal_factory.app.create_agent", return_value=agent))
        client = self.client
        async with app.router.lifespan_context(app):
            sid = await self.first_chat()
            path = "/sessions/" + sid
            (await client.post("/chat", json={"session_id": sid, "message": "第二问"})).raise_for_status()
            operation = {"request_id": str(uuid4())}
            self.assertEqual((await client.post(path + "/compact", json=operation)).status_code, 202)
            await asyncio.wait_for(interrupted.wait(), timeout=15)
        async with app.router.lifespan_context(app):
            async with asyncio.timeout(25):
                while (detail := (await client.get(path)).json())["compaction_status"] in ("queued", "running"):
                    await asyncio.sleep(.05)
            self.assertEqual(detail["compaction_status"], "completed")
            self.assertEqual(detail["turns"][0]["assistant"], old)
            self.assertEqual(detail["last_compaction"]["trigger"], "manual")
        async with app.router.lifespan_context(app):
            response = await client.post(path + "/compact", json=operation)
            self.assertEqual(response.json()["compaction_status"], "completed")
            (await client.post("/chat", json={"session_id": sid, "message": "继续"})).raise_for_status()
            self.assertEqual(len(summaries), 2)
            self.assertEqual([p.content for p in parts(seen[-1], CompactionPart)], ["交接摘要"])
            self.assertEqual(len((await client.get(path)).json()["turns"]), 3)
