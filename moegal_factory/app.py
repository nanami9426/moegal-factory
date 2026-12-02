import asyncio
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import FastAPI

from .agent import MissingProviderKey, create_agent, create_provider, create_title_agent
from .api.chat import router as chat_router
from .api.http import install_http_handlers
from .api.models import router as model_router
from .api.sessions import router as session_router
from .auth.http import install_auth
from .auth.routes import router as auth_router
from .auth.store import AuthStore
from .database import database_path, migrate_chat_ownership
from .models import ModelCatalog
from .sessions import Sessions
from .workspaces.routes import router as workspace_router
from .workspaces.store import Workspaces


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    path = database_path()
    await asyncio.to_thread(migrate_chat_ownership, path)
    app.state.auth = await asyncio.to_thread(AuthStore, path)
    app.state.workspaces = await asyncio.to_thread(Workspaces, path)
    async with AsyncExitStack() as stack:
        try:
            provider = create_provider()
        except MissingProviderKey:
            app.state.agent = app.state.catalog = title_agent = None
        else:
            app.state.agent = await stack.enter_async_context(create_agent(provider))
            title_agent = await stack.enter_async_context(create_title_agent(provider))
            app.state.catalog = ModelCatalog(provider)
        sessions = Sessions(title_agent, app.state.workspaces)
        await asyncio.to_thread(sessions.store.install_workspace_guard)
        app.state.sessions = sessions
        try:
            yield
        finally:
            await sessions.close()


app = FastAPI(title="Moegal Factory Agent", lifespan=lifespan)
install_auth(app)
install_http_handlers(app)
app.include_router(auth_router)
app.include_router(workspace_router)
app.include_router(model_router)
app.include_router(session_router)
app.include_router(chat_router)
