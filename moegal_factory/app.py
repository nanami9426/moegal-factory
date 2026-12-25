import asyncio
import logging
import sys
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from uuid import UUID

import asyncpg
import httpx
from filesystem_service.contracts import WorkspaceError
from fastapi import FastAPI
from openai import AsyncOpenAI
from pydantic_ai.models import create_async_httpx2_client
from pydantic_ai.providers import Provider

from .auth.http import install_auth
from .auth.routes import router as auth_router
from .auth.store import AuthStore
from .chat.routes import router as chat_router
from .chat.service import Sessions
from .chat.store import ChatStore
from .config import ROOT, Settings, Upstream
from .tunnel import open_tunnel
from .database import initialize
from .harness.agent import create_agent, create_provider, create_title_agent
from .harness.trajectory import upstream_request, upstream_response
from .harness.web import open_web
from .http import install_http_handlers
from .jobs.mcp import MCPExecutor
from .jobs.native import NativeExecutor
from .jobs.windows import WindowsCommands
from .models.catalog import ModelCatalog
from .models.routes import router as model_router
from .runtime.powershell import get_shell_path
from .workspaces.upload_routes import router as upload_router
from .workspaces.file_routes import router as file_router
from .workspaces.local import local_client
from .workspaces.routes import router as workspace_router
from .workspaces.store import Workspaces
from .web import WebUI


def filesystem_client(settings):
    return httpx.AsyncClient(base_url=settings.url, trust_env=False, timeout=5,
                             headers={"Authorization": "Bearer " + settings.token.get_secret_value()})


async def reconcile(sessions):
    projects = sessions.workspaces
    while True:
        try:
            rows = await projects.pool.fetch("SELECT id,owner_id,state FROM workspaces WHERE state <> 'active'")
            for row in rows:
                try:
                    if row["state"] == "creating":
                        await projects.finish_creation(row["owner_id"], UUID(row["id"]))
                    else:
                        await sessions.delete_workspace(UUID(row["id"]), row["owner_id"])
                except Exception as exc:
                    logging.getLogger(__name__).warning("Pending project operation (%s)", type(exc).__name__)
            await sessions.uploads.recover()
            await sessions.workspaces.recover_sessions()
        except (asyncpg.PostgresError, OSError, TimeoutError, WorkspaceError) as exc:
            logging.getLogger(__name__).warning("Project recovery unavailable (%s)", type(exc).__name__)
        await asyncio.sleep(30)


async def monitor_jobs(app):
    sessions = app.state.sessions
    while True:
        try:
            await sessions.poll_jobs(app.state.agent, app.state.catalog)
        except Exception:
            logging.getLogger(__name__).exception("Background job reconciliation will retry")
        await asyncio.sleep(1)


async def monitor_stops(sessions):
    while True:
        sessions.stop_changed.clear()
        try:
            pending = await sessions.reconcile_stops()
        except Exception:
            logging.getLogger(__name__).exception("Chat stop reconciliation will retry")
            pending = True
        try:
            await asyncio.wait_for(sessions.stop_changed.wait(), timeout=1 if pending else 30)
        except TimeoutError:
            pass


async def dispatch_messages(app):
    sessions = app.state.sessions
    while True:
        sessions.queue_changed.clear()
        try:
            await sessions.dispatch_messages(app.state.agent, app.state.catalog)
        except Exception:
            logging.getLogger(__name__).exception("Message queue dispatch will retry")
        try:
            await asyncio.wait_for(sessions.queue_changed.wait(), timeout=15)
        except TimeoutError:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    settings = Settings.load()
    app.state.server = settings.server
    web = ROOT / "frontend" / "dist"
    if (web / "index.html").is_file() and not getattr(app.state, "web_mounted", False):
        app.mount("/", WebUI(web), name="web")
        app.state.web_mounted = True
    async with AsyncExitStack() as stack:
        if settings.ssh.enabled:
            await stack.enter_async_context(open_tunnel(settings))
        pool = await stack.enter_async_context(asyncpg.create_pool(
            settings.database.dsn.get_secret_value(), min_size=1, max_size=5, timeout=5, command_timeout=10))
        await initialize(pool)
        client = None
        if settings.filesystem.enabled:
            client = await stack.enter_async_context(filesystem_client(settings.filesystem))
        app.state.auth = AuthStore(pool)
        shell_path = get_shell_path()
        local = None
        if sys.platform == "win32" or shell_path:
            local = await stack.enter_async_context(local_client(settings.native.workspace_root))
        app.state.workspaces = Workspaces(pool, client, local_client=local)
        async def connect_upstream(name: str, config: Upstream) -> Provider[AsyncOpenAI] | None:
            if not config.enabled:
                return None
            upstream = await stack.enter_async_context(create_async_httpx2_client())
            upstream.event_hooks["request"].append(upstream_request)
            upstream.event_hooks["response"].append(upstream_response)
            return create_provider(name, config, upstream)

        providers = {}
        for name, config in settings.model.providers.items():
            if (connected := await connect_upstream(name, config)) is not None:
                providers[name] = connected
        if not providers:
            app.state.agent = app.state.catalog = title_agent = None
        else:
            app.state.catalog = ModelCatalog(settings.model, providers)
            app.state.agent = await stack.enter_async_context(create_agent(app.state.catalog))
            title_agent = await stack.enter_async_context(create_title_agent(app.state.catalog))
        store = ChatStore(pool)
        await store.install_guard()
        sandbox = await stack.enter_async_context(filesystem_client(settings.sandbox)) if settings.sandbox.enabled else None
        web_client = await stack.enter_async_context(open_web(settings.model))
        secrets = (*(item.api_key for item in settings.model.providers.values()),
                   settings.filesystem.token, settings.sandbox.token, settings.database.dsn,
                   *(server.token for server in settings.mcp.servers.values()))
        windows = WindowsCommands(settings.native.workspace_root, app.state.workspaces) if shell_path else None
        sessions = Sessions(
            store, title_agent, app.state.workspaces, sandbox,
            windows=windows, mcp=settings.mcp, default_model_id=settings.model.default_model,
            trace_secrets=[value.get_secret_value() for value in secrets], web=web_client,
        )
        # 已下线的类型只能清理旧任务和读取阶段日志，不能重新派发。
        history = await pool.fetch(
            "SELECT DISTINCT kind FROM moegal_jobs WHERE backend='native' AND kind <> 'shell'"
        )
        if windows or history:
            native = NativeExecutor(settings.native, windows=windows)
            sessions.jobs.executors.register(
                "native", native, kinds=native.kinds, allows=native.allows, committed=native.committed,
                historical=frozenset(row["kind"] for row in history),
            )
            stack.push_async_callback(native.close)
        for name, server in settings.mcp.servers.items():
            if not server.enabled or not server.background_tools:
                continue
            executor = MCPExecutor(name, server, sessions.uploads)
            sessions.jobs.executors.register(
                f"mcp.{name}", executor, kinds=executor.kinds, environment=server.environment,
                allows=executor.allows, committed=executor.committed,
            )
            stack.push_async_callback(executor.close)
        await sessions.traces.install()
        app.state.sessions = sessions
        recovery = asyncio.create_task(reconcile(sessions))
        jobs = asyncio.create_task(monitor_jobs(app))
        stops = asyncio.create_task(monitor_stops(sessions))
        messages = asyncio.create_task(dispatch_messages(app))
        try:
            yield
        finally:
            recovery.cancel()
            jobs.cancel()
            stops.cancel()
            messages.cancel()
            await asyncio.gather(recovery, jobs, stops, messages, return_exceptions=True)
            await sessions.close()


app = FastAPI(title="Moegal Factory Agent", lifespan=lifespan)
install_auth(app)
install_http_handlers(app)
app.include_router(auth_router)
app.include_router(workspace_router)
app.include_router(file_router)
app.include_router(model_router)
app.include_router(chat_router)
app.include_router(upload_router)
