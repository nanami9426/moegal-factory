"""Durable FIFO for commands whose lifetime is independent of a chat turn."""

import asyncio
import json
import logging
import time
from contextlib import suppress

from fastapi import HTTPException

log = logging.getLogger(__name__)
ACTIVE = ("queued", "starting", "running")


class BackgroundJobs:
    def __init__(self, coordinator):
        self.coordinator = coordinator
        self.runtime = coordinator.runtime
        self.db = coordinator.db
        self.workers = {}
        self.stopping = False
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS jobs(
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, session TEXT NOT NULL, project TEXT,
                command TEXT NOT NULL, description TEXT NOT NULL, state TEXT NOT NULL,
                queued INTEGER NOT NULL, created REAL NOT NULL, admitted REAL, started REAL,
                sid TEXT, result TEXT, cleanup INTEGER NOT NULL DEFAULT 0);
            CREATE INDEX IF NOT EXISTS jobs_schedule ON jobs(state,created);
            CREATE TABLE IF NOT EXISTS cancelled_jobs(id TEXT PRIMARY KEY, owner TEXT);
            CREATE TABLE IF NOT EXISTS deleted_sessions(owner TEXT, session TEXT, PRIMARY KEY(owner,session));
            CREATE TRIGGER IF NOT EXISTS cancel_session_queue AFTER INSERT ON deleted_sessions BEGIN
                UPDATE jobs SET state='cancelled' WHERE owner=NEW.owner AND session=NEW.session AND state='queued';
            END;
            CREATE TABLE IF NOT EXISTS job_logs(
                id TEXT NOT NULL, seq INTEGER NOT NULL, stream TEXT, content TEXT, at REAL,
                PRIMARY KEY(id,seq));
            CREATE TRIGGER IF NOT EXISTS trim_job_logs AFTER INSERT ON job_logs BEGIN
                DELETE FROM job_logs WHERE id=NEW.id AND seq<=NEW.seq-128;
            END;
        """)

    def row(self, owner, job):
        row = self.db.execute("SELECT * FROM jobs WHERE id=? AND owner=?", (job, owner)).fetchone()
        if row is None:
            raise HTTPException(404, "任务不存在。")
        return row

    def status(self, owner, job):
        row = self.row(owner, job)
        return {**{key: row[key] for key in ("id", "state", "created", "admitted", "started")},
                "queued": bool(row["queued"]), "result": json.loads(row["result"]) if row["result"] else None}

    def logs(self, owner, job, after, recent=False):
        self.row(owner, job)
        if recent:
            last = self.db.execute("SELECT MAX(seq) FROM job_logs WHERE id=?", (job,)).fetchone()[0] or 0
            after = max(after, last - 4)
        rows = self.db.execute("SELECT seq,stream,content,at FROM job_logs WHERE id=? AND seq>? ORDER BY seq LIMIT 128",
                               (job, after)).fetchall()
        return {"entries": [dict(row) for row in rows], "truncated": bool(rows and rows[0]["seq"] > after + 1)}

    def append_log(self, job, stream, text):
        self.db.execute("""INSERT INTO job_logs SELECT ?,COALESCE(MAX(seq),0)+1,?,?,? FROM job_logs WHERE id=?""",
                        (job, stream, text, time.time(), job))


    def submit(self, owner, session, job, project, command, description):
        if (self.db.execute("SELECT 1 FROM cancelled_jobs WHERE id=?", (job,)).fetchone()
                or self.db.execute("SELECT 1 FROM deleted_sessions WHERE owner=? AND session=?", (owner, session)).fetchone()):
            raise HTTPException(410, "任务已取消。")
        old = self.db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
        if old:
            if (old["owner"], old["session"], old["project"], old["command"]) != (owner, session, project, command):
                raise HTTPException(409, "任务编号已使用。")
            return self.status(owner, job)
        if project:
            self.runtime.project(owner, project)
        now = time.time()
        self.db.execute("""INSERT INTO jobs(id,owner,session,project,command,description,state,queued,created)
                           VALUES(?,?,?,?,?,?,'queued',1,?)""", (job, owner, session, project, command, description, now))
        self.schedule(new_job=job)
        return self.status(owner, job)

    def schedule(self, new_job=None):
        if self.stopping:
            return
        occupied = self.db.execute("SELECT count(*) FROM jobs WHERE state IN ('starting','running') OR cleanup=1").fetchone()[0]
        slots = max(0, self.runtime.config.background_slots - occupied)
        rows = self.db.execute("SELECT * FROM jobs WHERE state='queued' ORDER BY rowid LIMIT ?", (slots,)).fetchall()
        for row in rows:
            job = row["id"]
            self.db.execute("UPDATE jobs SET state='starting',queued=?,admitted=? WHERE id=?",
                            (job != new_job, time.time(), job))
            self.workers[job] = asyncio.create_task(self.run(row))
            self.workers[job].add_done_callback(lambda _, key=job: self.workers.pop(key, None))

    def finish(self, job, state, result=None):
        if result is None:
            rows = self.db.execute("SELECT seq,stream,content FROM job_logs WHERE id=? ORDER BY seq DESC LIMIT 8",
                                   (job,)).fetchall()
            logs = {name: "".join(r["content"] for r in reversed(rows) if r["stream"] == name)
                    for name in ("stdout", "stderr")}
            result = {key: value[-8192:] for key, value in logs.items()}
            result.update(exit_code=None, truncated=bool(rows and rows[-1]["seq"] > 1) or any(len(s) > 8192 for s in logs.values()))
        self.db.execute("UPDATE jobs SET state=?,result=? WHERE id=?",
                        (state, json.dumps(result, ensure_ascii=False) if result else None, job))

    async def run(self, row):
        job, owner, project = row["id"], row["owner"], row["project"]
        seconds = self.runtime.config.background_seconds
        try:
            directory = None
            if project:
                directory = self.runtime.project(owner, project)
                self.runtime.quota(self.coordinator.quota_db, owner, project)
            self.db.execute("UPDATE jobs SET cleanup=1 WHERE id=?", (job,))
            if project:
                try:
                    async with asyncio.timeout(45):
                        while True:
                            try:
                                self.coordinator.acquire(owner, project, job, background=True)
                                break
                            except HTTPException as exc:
                                if exc.status_code != 409:
                                    raise
                                await asyncio.sleep(.1)
                except BaseException:
                    self.db.execute("UPDATE jobs SET cleanup=0 WHERE id=?", (job,))
                    raise
            uploads = self.runtime.upload_source(owner, project, row["session"])
            sid = await self.runtime.create('job-' + job, directory, seconds + 120, uploads=uploads)
            self.db.execute("UPDATE jobs SET sid=? WHERE id=?", (sid, job))
            async with asyncio.timeout(45):
                while not self.runtime.containers('job-' + job):
                    await asyncio.sleep(.1)
            container = self.runtime.inspect('job-' + job, sid, directory, uploads=uploads)
            self.db.execute("UPDATE jobs SET state='running',started=? WHERE id=?", (time.time(), job))
            result = await self.runtime.execute(container, row["command"], seconds,
                                                lambda stream, text: self.append_log(job, stream, text))
            self.finish(job, "completed" if result["exit_code"] == 0 else "failed", result)
        except TimeoutError:
            self.finish(job, "timed_out")
        except asyncio.CancelledError:
            self.finish(job, "interrupted" if self.stopping else "cancelled")
        except Exception:
            log.exception("Background command %s failed", job)
            self.finish(job, "failed", {"stderr": "沙箱启动或执行失败。"})
        finally:
            await self.cleanup(job)
            self.schedule()

    async def cleanup(self, job):
        row = self.db.execute("SELECT * FROM jobs WHERE id=? AND cleanup=1", (job,)).fetchone()
        if not row:
            return
        try:
            if row["sid"]:
                with suppress(Exception):
                    await self.runtime.service.kill_sandbox(row["sid"])
            ids = self.runtime.containers('job-' + job)
            if ids:
                from .runtime import output
                await asyncio.to_thread(output, "docker", "rm", "-f", *ids)
            if self.runtime.containers('job-' + job):
                return
            # A timed-out create can still materialize later. Keep its lease until its TTL expires.
            if not row["sid"] and time.time() < row["admitted"] + self.runtime.config.background_seconds + 180:
                return
            if row["project"]:
                self.coordinator.job_marker(row["owner"], row["project"], job).unlink(missing_ok=True)
            self.db.execute("UPDATE jobs SET cleanup=0 WHERE id=?", (job,))
        except Exception:
            log.exception("Background sandbox cleanup deferred for %s", job)

    async def cancel(self, owner, job):
        if not self.db.execute("SELECT 1 FROM jobs WHERE id=?", (job,)).fetchone():
            self.db.execute("INSERT OR IGNORE INTO cancelled_jobs VALUES(?,?)", (job, owner))
            return {"id": job, "state": "cancelled", "queued": False}
        row = self.row(owner, job)
        if row["state"] in ACTIVE:
            self.finish(job, "cancelled")
            if task := self.workers.get(job):
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        return self.status(owner, job)

    async def discard(self, owner, job, session=None):
        if session:
            self.db.execute("INSERT OR IGNORE INTO deleted_sessions VALUES(?,?)", (owner, session))

        result = await self.cancel(owner, job)
        self.db.execute("INSERT OR IGNORE INTO cancelled_jobs VALUES(?,?)", (job, owner))
        self.db.execute("DELETE FROM job_logs WHERE id=?", (job,))
        self.db.execute("DELETE FROM jobs WHERE id=? AND cleanup=0", (job,))
        return {"id": job, "state": result["state"]}

    async def cancel_project(self, owner, project):
        self.db.execute("UPDATE jobs SET state='cancelled' WHERE owner=? AND project=? AND state='queued'", (owner, project))
        for row in self.db.execute("SELECT id FROM jobs WHERE owner=? AND project=? AND state IN ('starting','running')",
                                   (owner, project)).fetchall():
            await self.cancel(owner, row["id"])
        await self.collect()

    async def collect(self, *, recover=False):
        if recover:
            for row in self.db.execute("SELECT id FROM jobs WHERE state IN ('starting','running')").fetchall():
                self.finish(row["id"], "interrupted")
        for row in self.db.execute("SELECT id FROM jobs WHERE cleanup=1 AND state NOT IN ('starting','running')").fetchall():
            if row["id"] not in self.workers:
                await self.cleanup(row["id"])
        self.db.execute("DELETE FROM jobs WHERE cleanup=0 AND id IN (SELECT id FROM cancelled_jobs)")
        self.schedule()

    async def shutdown(self):
        self.stopping = True
        tasks = list(self.workers.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
