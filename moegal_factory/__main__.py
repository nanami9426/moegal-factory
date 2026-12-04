import uvicorn

from .config import Settings

if __name__ == "__main__":
    server = Settings.load().server
    uvicorn.run("moegal_factory.app:app", host=server.host, port=server.port)
