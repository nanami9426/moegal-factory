from uvicorn import main as uvicorn_cli


if __name__ == "__main__":
    uvicorn_cli(default_map={"app": "moegal_factory.app:app", "port": 5000})
