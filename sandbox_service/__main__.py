import uvicorn

from .config import Settings

if __name__ == "__main__":
    settings = Settings.load()
    uvicorn.run("sandbox_service.app:app", host=settings.host, port=settings.port, access_log=False)
