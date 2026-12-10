import asyncio
import json
import hashlib
import logging
import os
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager, suppress
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from .config import STATE, Settings
from .jobs import BackgroundJobs

log = logging.getLogger(__name__)


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project: UUID | None = None
    session: UUID | None = None
    command: str = Field(min_length=1, max_length=8192)


class BackgroundCommand(Command):
    session: UUID
    description: str = Field(min_length=1, max_length=64)


class Coordinator:
    def __init__(self, runtime):
        self.runtime = runtime
        self.tasks: dict[str, asyncio.Task] = {}
        self.db = sqlite3.connect(STATE / "sessions.sqlite", isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS turns(turn TEXT PRIMARY KEY, owner TEXT, project TEXT,
                started REAL, sid TEXT, closed INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS calls(turn TEXT, id TEXT, command TEXT, result TEXT, started REAL,
                PRIMARY KEY(turn,id));
            CREATE INDEX IF NOT EXISTS turns_owner ON turns(owner,started);

        """)
        columns = {row["name"] for row in self.db.execute("PRAGMA table_info(turns)")}
        for name in ("session", "upload_source"):
            if name not in columns:
                self.db.execute(f"ALTER TABLE turns ADD COLUMN {name} TEXT")
        self.quota_db = sqlite3.connect(runtime.config.root / ".quota.sqlite", isolation_level=None)
        self.quota_db.execute("""CREATE TABLE IF NOT EXISTS projects(id INTEGER PRIMARY KEY, owner TEXT,
                              project TEXT, UNIQUE(owner,project))""")
        directory = runtime.config.root / ".leases"
        directory.mkdir(mode=0o700, exist_ok=True)
        os.chown(directory, runtime.uid, runtime.gid)
        self.leases = directory
        self.jobs = BackgroundJobs(self)

    def row(self, turn):
        return self.db.execute("SELECT * FROM turns WHERE turn=?", (turn,)).fetchone()

    def lease(self, owner, project):
        return self.leases / f"{owner}.{project}"

    def job_marker(self, owner, project, job):
        return self.leases / f"{owner}.{project}.job.{job}"

    def acquire(self, owner, project, turn, *, background=False):
        import fcntl
        path = self.lease(owner, project)
        with path.open("a+b") as lock:
            os.fchown(lock.fileno(), self.runtime.uid, self.runtime.gid)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise HTTPException(409, "工作区正在使用。") from None
            self.runtime.project(owner, project)
            marker = self.job_marker(owner, project, turn) if background else path.with_name(path.name + ".busy")
            try:
                with marker.open("x") as stream:
                    stream.write(turn)
                    stream.flush()
                    os.fsync(stream.fileno())
            except FileExistsError:
                raise HTTPException(409, "工作区正在使用。") from None

    async def retire(self, row):
        if not row or row["closed"] == 1:
            return
        turn = row["turn"]
        self.db.execute("UPDATE turns SET closed=-1 WHERE turn=?", (turn,))
        ids = self.runtime.containers(turn)
        # Wait out an indeterminate provisioning request before releasing its mount.
        if not row["sid"] and not ids and time.time() < row["started"] + 355:
            return
        if row["sid"]:
            with suppress(Exception):
                await self.runtime.service.kill_sandbox(row["sid"])
        ids = self.runtime.containers(turn)
        if ids:
            from .runtime import output
            output("docker", "rm", "-f", *ids)
        if self.runtime.containers(turn):
            raise RuntimeError("Container removal incomplete")
        if row["project"]:
            path = self.lease(row["owner"], row["project"])
            marker = path.with_name(path.name + ".busy")
            if marker.exists() and marker.read_text() == turn:
                marker.unlink()
        self.db.execute("UPDATE turns SET closed=1 WHERE turn=?", (turn,))

    async def reap(self, recovery=False):
        for row in self.db.execute("SELECT * FROM turns WHERE closed<>1").fetchall():
            if row["turn"] not in self.tasks and (recovery or row["closed"] == -1 or time.time() > row["started"] + 300):
                await self.retire(row)
        cutoff = time.time() - 86400
        self.db.execute("DELETE FROM calls WHERE turn IN (SELECT turn FROM turns WHERE closed=1 AND started<?)", (cutoff,))
        self.db.execute("DELETE FROM turns WHERE closed=1 AND started<?", (cutoff,))

    async def run(self, owner, turn, call, body):
        """在本轮的前台沙箱执行命令，按轮次登记名额与取消任务。

        Args:
            owner: 已鉴权的用户 ID。
            turn: 前台沙箱所属的轮次 ID。
            call: 用于核对重复提交的命令 ID。
            body: 命令内容及绑定的项目、会话。
        """
        project = str(body.project) if body.project else None
        row = self.row(turn)
        session = str(body.session) if body.session else None
        if row and (row["owner"], row["project"], row["session"]) != (owner, project, session):
            raise HTTPException(404, "未知的执行轮次。")
        old = self.db.execute("SELECT command,result FROM calls WHERE turn=? AND id=?", (turn, call)).fetchone()
        if old:
            if old["command"] == body.command and old["result"]:
                return json.loads(old["result"])
            raise HTTPException(409, "命令已提交，请核对结果。")
        if row and (row["closed"] or time.time() >= row["started"] + 300):
            raise HTTPException(410, "本轮沙箱已关闭。")
        if turn in self.tasks:
            raise HTTPException(409, "本轮已有命令正在执行。")
        count, = self.db.execute("""SELECT count(*) FROM calls JOIN turns USING(turn)
            WHERE owner=? AND calls.started>?""", (owner, time.time()-3600)).fetchone()
        if count >= 60 or self.db.execute("SELECT count(*) FROM calls WHERE turn=?", (turn,)).fetchone()[0] >= 16:
            raise HTTPException(429, "本轮或本小时命令次数已达上限。")
        directory = self.runtime.project(owner, project) if project else None
        if not row:
            # 从检查到登记轮次之间没有 await；新轮次占名额，复用已打开的轮次无需再占一个。
            if project and self.db.execute("SELECT 1 FROM turns WHERE owner=? AND project=? AND closed<>1",
                                           (owner, project)).fetchone():
                raise HTTPException(409, "另一个前台沙箱正在使用此项目。", headers={"Retry-After": "2"})
            if self.db.execute("SELECT count(*) FROM turns WHERE closed<>1").fetchone()[0] >= self.runtime.config.foreground_slots:
                raise HTTPException(409, "节点的前台沙箱名额已满。", headers={"Retry-After": "2"})
            if project:
                self.runtime.quota(self.quota_db, owner, project)
            uploads = self.runtime.upload_source(owner, project, session)
            self.db.execute("INSERT INTO turns(turn,owner,project,session,upload_source,started) VALUES(?,?,?,?,?,?)",
                            (turn, owner, project, session, str(uploads) if uploads else None, time.time()))
            try:
                if project:
                    self.acquire(owner, project, turn)
            except HTTPException as exc:
                # 网关持锁时尚未登记命令，也没有容器或租约，可安全地再次申请同一轮次。
                self.db.execute("DELETE FROM turns WHERE turn=?", (turn,))
                if exc.status_code == 409:
                    raise HTTPException(409, exc.detail, headers={"Retry-After": "2"}) from exc
                raise
            except BaseException:
                self.db.execute("UPDATE turns SET closed=1 WHERE turn=?", (turn,))
                raise
        self.db.execute("INSERT INTO calls VALUES(?,?,?,NULL,?)", (turn, call, body.command, time.time()))
        self.tasks[turn] = asyncio.current_task()
        try:
            current = self.row(turn)
            sid, uploads = current["sid"], current["upload_source"]
            if not sid:
                sid = await self.runtime.create(turn, directory, uploads=uploads)
                self.db.execute("UPDATE turns SET sid=? WHERE turn=?", (sid, turn))
            async with asyncio.timeout(45):
                while not self.runtime.containers(turn):
                    await asyncio.sleep(.1)
                container = self.runtime.inspect(turn, sid, directory, uploads=uploads)
            remaining = self.row(turn)["started"] + 300 - time.time()
            result = await self.runtime.execute(container, body.command, min(60, remaining))
        except (asyncio.CancelledError, TimeoutError):
            await self.retire(self.row(turn))
            result = dict(status="interrupted", stdout="", stderr="命令已中止。", exit_code=None, truncated=False)
        except Exception:
            log.exception("Sandbox command failed")
            await self.retire(self.row(turn))
            result = dict(status="failed", stdout="", stderr="沙箱启动或执行失败。", exit_code=None, truncated=False)
        finally:
            self.tasks.pop(turn)
        self.db.execute("UPDATE calls SET result=? WHERE turn=? AND id=?", (json.dumps(result), turn, call))
        return result

    async def close(self, owner, turn):
        row = self.row(turn)
        if not row:
            self.db.execute("INSERT INTO turns(turn,owner,started,closed) VALUES(?,?,?,1)", (turn, owner, time.time()))
            return
        if row["owner"] != owner:
            raise HTTPException(404)
        if task := self.tasks.get(turn):
            if not task.cancelling():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await self.retire(self.row(turn))


@asynccontextmanager
async def lifespan(api):
    from .runtime import control
    config = Settings.load()
    async with control(config) as runtime:
        manager = Coordinator(runtime)
        api.state.manager, api.state.token = manager, config.token
        await manager.reap(recovery=True)
        await manager.jobs.collect(recover=True)
        async def collect():
            while True:
                await asyncio.sleep(3)
                try:
                    await manager.jobs.collect()
                    await manager.reap()
                except Exception:
                    log.exception("Sandbox cleanup will be retried")
        collector = asyncio.create_task(collect())
        try:
            yield
        finally:
            collector.cancel()
            await asyncio.gather(collector, return_exceptions=True)
            await manager.jobs.shutdown()
            await manager.reap(recovery=True)
            manager.db.close()
            manager.quota_db.close()


def authorize(request: Request, authorization: str = Header(default="")):
    token = app.state.token
    if request.url.path.startswith("/quota/"):
        limited = hashlib.sha256(("quota/" + token).encode()).hexdigest()
        if secrets.compare_digest(authorization.encode(), ("Bearer " + limited).encode()):
            return
    if not secrets.compare_digest(authorization.encode(), ("Bearer " + token).encode()):
        raise HTTPException(401)


app = FastAPI(lifespan=lifespan, dependencies=[Depends(authorize)], docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/health")
def health():
    try:
        app.state.manager.runtime.check()
    except Exception:
        raise HTTPException(503, "沙箱运行环境不可用。") from None
    return {"service": "sandbox", "capabilities": ["background_jobs"]}


@app.put("/quota/{owner}/{project}")
async def quota(owner: UUID, project: UUID):
    manager = app.state.manager
    manager.runtime.quota(manager.quota_db, str(owner), str(project))
    return Response(status_code=204)


@app.put("/turns/{owner}/{turn}/commands/{call}")
async def run(owner: UUID, turn: UUID, call: UUID, body: Command):
    try:
        return await app.state.manager.run(str(owner), str(turn), str(call), body)
    except FileNotFoundError:
        raise HTTPException(404, "工作区不可用。") from None


@app.delete("/turns/{owner}/{turn}")
async def close(owner: UUID, turn: UUID):
    await app.state.manager.close(str(owner), str(turn))
    return Response(status_code=204)


@app.get("/turns/{owner}/{turn}/image")
async def read_image(owner: UUID, turn: UUID, path: str):
    manager = app.state.manager
    key = str(turn)
    row = manager.row(key)
    if not row or row["owner"] != str(owner):
        raise HTTPException(404, "沙箱不存在。")
    if "\x00" in path or not path or len(path.encode("utf-8")) > 4096:
        raise HTTPException(422, "图片路径无效。")
    if row["closed"] or not row["sid"] or time.time() >= row["started"] + 300:
        raise HTTPException(410, "本轮沙箱已关闭。")
    if key in manager.tasks:
        raise HTTPException(409, "本轮已有操作正在执行。")
    manager.tasks[key] = asyncio.current_task()
    try:
        directory = manager.runtime.project(row["owner"], row["project"]) if row["project"] else None
        container = manager.runtime.inspect(key, row["sid"], directory, uploads=row["upload_source"])
        data = await manager.runtime.read_image(container, path)
        return Response(data, media_type="application/octet-stream")
    except FileNotFoundError:
        raise HTTPException(404, "图片不存在或不是普通文件。") from None
    except OverflowError:
        raise HTTPException(413, "图片原件超过 32 MiB。") from None
    except TimeoutError:
        raise HTTPException(503, "读取图片超时。") from None
    finally:
        manager.tasks.pop(key, None)

@app.put("/jobs/{owner}/{job}")
async def submit_job(owner: UUID, job: UUID, body: BackgroundCommand):
    try:
        return app.state.manager.jobs.submit(str(owner), str(body.session), str(job), str(body.project) if body.project else None,
                                             body.command, body.description)
    except FileNotFoundError:
        raise HTTPException(404, "工作区不可用。") from None


@app.get("/jobs/{owner}/{job}")
async def job_status(owner: UUID, job: UUID):
    return app.state.manager.jobs.status(str(owner), str(job))


@app.get("/jobs/{owner}/{job}/logs")
async def job_logs(owner: UUID, job: UUID, after: int = 0, recent: bool = False):
    return app.state.manager.jobs.logs(str(owner), str(job), max(0, after), recent)


@app.delete("/jobs/{owner}/{job}")
async def cancel_job(owner: UUID, job: UUID, discard: bool = False, session: UUID | None = None):
    jobs = app.state.manager.jobs
    if discard:
        return await jobs.discard(str(owner), str(job), str(session) if session else None)
    return await jobs.cancel(str(owner), str(job))


@app.delete("/projects/{owner}/{project}/sandboxes")
async def close_project(owner: UUID, project: UUID):
    manager = app.state.manager
    await manager.jobs.cancel_project(str(owner), str(project))
    rows = manager.db.execute("SELECT turn FROM turns WHERE owner=? AND project=? AND closed<>1",
                              (str(owner), str(project))).fetchall()
    for row in rows:
        await manager.close(str(owner), row["turn"])
        if manager.row(row["turn"])["closed"] != 1:
            raise HTTPException(409, "等待沙箱回收。")
    return Response(status_code=204)
