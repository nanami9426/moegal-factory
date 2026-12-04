from uvicorn import main

if __name__ == "__main__":
    main(default_map={"app": "filesystem_service.app:app", "host": "127.0.0.1", "port": 5001})
