"""On-host integration checks in two disposable projects. Run with the coordinator venv."""
import os
import time
from concurrent.futures import ThreadPoolExecutor
import shutil
from uuid import uuid4

import httpx

from .config import Settings


def main():
    config = Settings.load()
    import pwd
    user = pwd.getpwnam(config.account)
    client = httpx.Client(base_url=f"http://{config.host}:{config.port}", timeout=120, trust_env=False,
                          headers={"Authorization": "Bearer " + config.token})
    owner, other, project, foreign = (str(uuid4()) for _ in range(4))
    paths = [config.root / owner / project, config.root / other / foreign]
    turns = []
    background = f"/jobs/{owner}/{uuid4()}"
    def new(who):
        path = f"/turns/{who}/{uuid4()}"
        turns.append(path)
        return path
    def execute(turn, cmd, project=None, call=None):
        return client.put(f"{turn}/commands/{call or uuid4()}", json={"project": project, "command": cmd})
    def close(turn):
        client.delete(turn).raise_for_status()

    try:
        for path in paths:
            path.mkdir(mode=0o700, parents=True)
            os.chown(path, user.pw_uid, user.pw_gid)
            client.put("/quota/" + "/".join(path.parts[-2:])).raise_for_status()
        assert httpx.get(f"http://{config.host}:{config.port}/health", trust_env=False).status_code == 401
        ephemeral = new(owner)
        check = execute(ephemeral, "pwd; id -u; ls -A; echo local > temporary").json()
        assert check["stdout"].splitlines() == ["/workspace", str(user.pw_uid)], check
        assert execute(ephemeral, "cat temporary").json()["stdout"] == "local\n"
        assert execute(new(other), "true").status_code == 409
        for target in ("/workspace", "/tmp"):
            quota = execute(ephemeral, f"fallocate -l 160M {target}/over-limit").json()
            assert quota["exit_code"] != 0 and any(msg in quota["stderr"].lower() for msg in ("quota", "no space")), quota
        close(ephemeral)
        fresh = new(other)
        assert execute(fresh, "test ! -e temporary").json()["exit_code"] == 0
        close(fresh)
        assert execute(new(other), "true", project).status_code == 404
        persistent = new(owner)
        call = str(uuid4())
        cmd = "echo saved >> result; printf error >&2; exit 7"
        result = execute(persistent, cmd, project, call).json()
        assert result["exit_code"] == 7 and result["stderr"] == "error", result
        assert execute(persistent, cmd, project, call).json() == result
        assert (paths[0] / "result").read_text() == "saved\n"
        network = execute(persistent, """python - <<'PY'
import socket
print(socket.if_nameindex())
try: socket.create_connection(('198.51.100.1', 443), 1)
except OSError as e: print(e.errno)
PY""", project).json()
        assert network["stdout"].splitlines()[-1] in {"101", "113"}, network
        assert "lo" in network["stdout"] and "eth0" not in network["stdout"] and network["exit_code"] == 0, network
        capped = execute(persistent, "python -c 'print(1_000_000 * chr(120))'", project).json()
        assert capped["truncated"] and len(capped["stdout"]) == 8192, capped["status"]
        # Fallocate reserves blocks without writing 300 MiB onto the shared disk.
        assert execute(persistent, "fallocate -l 240M over-limit", project).json()["exit_code"] == 0
        quota = execute(persistent, "fallocate -l 300M over-limit", project).json()
        assert quota["exit_code"] != 0 and any(msg in quota["stderr"].lower() for msg in ("quota", "no space")), quota
        close(persistent)
        again = new(owner)
        assert execute(again, "cat result; rm result", project).json()["stdout"] == "saved\n"
        close(again)
        body = {"session": str(uuid4()), "command": "echo started; while [ ! -e release ]; do sleep 0.1; done; cat release",
                "description": "验证共享目录", "project": project}
        receipt = client.put(background, json=body)
        receipt.raise_for_status()
        assert receipt.json()["queued"] is False, receipt.text
        deadline = time.monotonic() + 45
        while not client.get(background + "/logs").json()["entries"]:
            assert time.monotonic() < deadline, "Missing live output"
            time.sleep(.2)
        foreground = new(owner)
        assert execute(foreground, "echo released > release", project).json()["exit_code"] == 0
        close(foreground)
        while (job := client.get(background).json())["state"] in {"starting", "running"}:
            assert time.monotonic() < deadline, job
            time.sleep(.2)
        assert job["state"] == "completed" and job["result"]["stdout"] == "started\nreleased\n", job
        assert client.put(background, json=body).json() == job
        active = new(owner)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(execute, active, "touch running; sleep 45; touch finished", project)
            deadline = time.monotonic() + 30
            while not (paths[0] / "running").exists() and time.monotonic() < deadline:
                time.sleep(.1)
            assert (paths[0] / "running").exists()
            client.delete(f"/projects/{owner}/{project}/sandboxes").raise_for_status()
            assert future.result(timeout=10).json()["status"] == "interrupted"
        assert not (paths[0] / "finished").exists()
        assert not (paths[0] / "result").exists()
        print("PASS  authentication, temporary isolation, turn reuse, cross-owner rejection, live bind mount, "
              "quota enforcement, idempotency, offline network, output bound, cleanup")
    finally:
        client.delete(background, params={"discard": True}).raise_for_status()
        for turn in turns:
            close(turn)
        for path in paths:
            marker = config.root / ".leases" / (".".join(path.parts[-2:]) + ".busy")
            leases = marker.parent.glob(".".join(path.parts[-2:]) + ".job.*")
            if not marker.exists() and not any(leases) and path.is_dir():
                shutil.rmtree(path)
                path.parent.rmdir()
        client.close()


if __name__ == "__main__":
    main()
