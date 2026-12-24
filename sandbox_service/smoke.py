"""On-host checks in disposable projects and chats. Run with the coordinator venv."""
import base64
import time
from concurrent.futures import ThreadPoolExecutor
import shutil
from uuid import uuid4

import httpx

from filesystem_service.config import Settings as FilesystemSettings
from .config import Settings


def network_probe(mode: str) -> str:
    """生成供前后台沙箱执行的联网验收命令，以退出码报告结果。

    Args:
        mode: 节点配置中的 Docker 网络模式。
    """
    if mode != "none":
        return "curl --fail --silent --show-error --max-time 10 --output /dev/null https://example.com/"
    return """curl --version >/dev/null && python - <<'PY'
import errno
import socket
assert {name for _, name in socket.if_nameindex()} == {"lo"}
try:
    socket.create_connection(("198.51.100.1", 443), 1)
except OSError as exc:
    assert exc.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH), exc
else:
    raise AssertionError("Unexpected outbound connection")
PY"""


def publish_original(gateway: httpx.Client, owner: str, kind: str, scope: str):
    """用网关账号将测试原件从草稿发布到目标目录。

    Args:
        gateway: 已通过认证的文件网关客户端。
        owner: 测试账号 ID。
        kind: 普通聊天使用 session，项目使用 project。
        scope: 对应的聊天或项目 ID。
    """
    item = str(uuid4())
    draft = f"/staging/{owner}/{item}"
    dest = f"/uploads/{kind}/{owner}/{scope}/{item}"
    content = b"original"
    try:
        gateway.put(draft, params={"size": len(content)}, content=content).raise_for_status()
        gateway.put(dest + "/reservation").raise_for_status()
        gateway.put(dest, params={"name": "original.bin"}).raise_for_status()
    finally:
        gateway.delete(draft).raise_for_status()


def main():
    config = Settings.load()
    filesystem = FilesystemSettings.load()
    assert config.root == filesystem.workspace_root
    import pwd
    user = pwd.getpwnam(config.account)
    client = httpx.Client(base_url=f"http://{config.host}:{config.port}", timeout=120, trust_env=False,
                          headers={"Authorization": "Bearer " + config.token})
    gateway = httpx.Client(base_url=f"http://{filesystem.host}:{filesystem.port}", timeout=30, trust_env=False,
                           headers={"Authorization": "Bearer " + filesystem.token})
    owner, other, project, foreign = (str(uuid4()) for _ in range(4))
    paths = [config.root / owner / project, config.root / other / foreign]
    # 项目与聊天故意使用相同编号，验证两套路径、租约、删除范围互不影响。
    example_session, sibling_session = project, str(uuid4())
    session_url = f"/sessions/{owner}/{example_session}"
    session_dir = config.root / ".sessions" / owner / example_session
    private = config.root / ".uploads" / "session" / owner / example_session / "user_upload"
    shared = config.root / ".uploads" / "project" / owner / project / "user_upload"
    turns = []
    background = f"/jobs/{owner}/{uuid4()}"
    session_job = f"/jobs/{owner}/{uuid4()}"
    def new(who):
        path = f"/turns/{who}/{uuid4()}"
        turns.append(path)
        return path
    def execute(turn, cmd, project=None, call=None, session=None):
        return client.put(f"{turn}/commands/{call or uuid4()}", json={"project": project, "command": cmd, "session": session})
    def close(turn):
        client.delete(turn).raise_for_status()

    try:
        for who, workspace in ((owner, project), (other, foreign)):
            gateway.put(f"/workspaces/{who}/{workspace}").raise_for_status()
            client.put(f"/quota/{who}/{workspace}").raise_for_status()
        assert httpx.get(f"http://{config.host}:{config.port}/health", trust_env=False).status_code == 401
        ephemeral = new(owner)
        check = execute(ephemeral, "pwd; id -u; ls -A; echo local > temporary").json()
        assert check["stdout"].splitlines() == ["/workspace", str(user.pw_uid)], check
        assert execute(ephemeral, "cat temporary").json()["stdout"] == "local\n"
        image = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aZFcAAAAASUVORK5CYII="
        assert execute(ephemeral, f"printf '%s' '{image}' | base64 -d > render.png; ln -s render.png render-link.png").json()["exit_code"] == 0
        assert client.get(ephemeral + "/image", params={"path": "render.png"}).raise_for_status().content == base64.b64decode(image)
        assert client.get(ephemeral + "/image", params={"path": "render-link.png"}).status_code == 404
        assert client.get(ephemeral + "/image", params={"path": "../render.png"}).status_code == 404
        assert client.get(ephemeral.replace(owner, other, 1) + "/image", params={"path": "render.png"}).status_code == 404
        second = new(owner)
        parallel = execute(second, "test ! -e temporary")
        if config.foreground_slots > 1:
            assert parallel.raise_for_status().json()["exit_code"] == 0, parallel.text
        else:
            assert parallel.status_code == 409 and "Retry-After" in parallel.headers
        close(second)
        for target in ("/workspace", "/tmp"):
            fit = max(1, config.disk_mib // 2)
            assert execute(ephemeral, f"fallocate -l {fit}M {target}/within-limit && rm {target}/within-limit").json()["exit_code"] == 0
            quota = execute(ephemeral, f"fallocate -l {config.disk_mib + 1}M {target}/over-limit").json()
            assert quota["exit_code"] != 0 and any(msg in quota["stderr"].lower() for msg in ("quota", "no space")), quota
        close(ephemeral)
        fresh = new(other)
        assert execute(fresh, "test ! -e temporary").json()["exit_code"] == 0
        close(fresh)
        assert execute(new(other), "true", project).status_code == 404

        # 没有上传或网关预创建时，首条命令也能建立持久目录，原件挂载点仍然只读。
        initial = new(owner)
        write = (
            "set -eu; test -d user_upload; if touch user_upload/not-allowed; then exit 7; fi; "
            "echo persistent > first.txt; "
            f"printf '%s' '{image}' | base64 -d > render.png"
        )
        check = execute(initial, write, session=example_session).raise_for_status().json()
        assert check["exit_code"] == 0, check
        assert session_dir.stat().st_uid == user.pw_uid and not (paths[0] / "first.txt").exists()
        assert not (private / "not-allowed").exists()
        assert gateway.delete(session_url).status_code == 409
        assert client.get(initial + "/image", params={"path": "render.png"}).content == base64.b64decode(image)
        read = {"action": "read_file", "session": example_session, "path": "first.txt"}
        assert client.post(initial + "/files", json=read).raise_for_status().json()["content"] == "persistent\n"
        wrong = {**read, "path": "memory/MEMORY.md", "action": "write_file", "content": "forbidden"}
        assert client.post(initial + "/files", json=wrong).status_code == 403
        conflict = execute(new(owner), "true", session=example_session)
        assert conflict.status_code == 409 and "Retry-After" in conflict.headers
        quota = execute(initial, f"fallocate -l {config.project_mib + 1}M over-limit", session=example_session).json()
        assert quota["exit_code"] != 0 and any(msg in quota["stderr"].lower() for msg in ("quota", "no space")), quota
        close(initial)
        gateway.put(session_url).raise_for_status()
        saved = gateway.get(session_url + "/file", params={"path": "first.txt"}).raise_for_status().json()
        assert saved["content"] == "persistent\n", saved
        isolated = new(owner)
        assert execute(isolated, "test ! -e first.txt", session=sibling_session).json()["exit_code"] == 0
        close(isolated)
        for kind, scope, originals in (("session", example_session, private), ("project", project, shared)):
            publish_original(gateway, owner, kind, scope)
            sample = originals / "original.bin"
            assert sample.stat().st_uid == user.pw_uid and sample.read_bytes() == b"original"
            # 即使测试文件本身可写，只读挂载也必须拒绝修改。
            originals.chmod(0o777)
            sample.chmod(0o666)
        check_original = (
            "set -eu; test \"$(cat user_upload/original.bin)\" = original; "
            "cp user_upload/original.bin copied; "
            "if (echo changed > user_upload/original.bin) || mv user_upload/original.bin user_upload/renamed "
            "|| rm user_upload/original.bin || touch user_upload/new; then exit 9; fi"
        )
        reading = new(owner)
        assert execute(reading, "cat first.txt", session=example_session).json()["stdout"] == "persistent\n"
        assert execute(reading, check_original, session=example_session).json()["exit_code"] == 0
        close(reading)
        # 设备号在 gVisor 内会改变。命令前取得的管理版本在内容未变时仍然有效。
        query = {"path": "copied"}
        meta = gateway.get(session_url + "/file-info", params=query).raise_for_status().json()
        editing = new(owner)
        assert execute(editing, "pwd", session=example_session).json()["exit_code"] == 0
        copy = dict(action="copy", path="copied", destination="second.txt", expected_version=meta["version"])
        request = dict(action="manage_file", session=example_session, path="copied", operation=copy)
        client.post(editing + "/files", json=request).raise_for_status()
        assert execute(editing, "echo added >> copied", session=example_session).json()["exit_code"] == 0
        copy["destination"] = "third.txt"
        assert client.post(editing + "/files", json=request).status_code == 409
        close(editing)
        persistent = new(owner)
        assert execute(persistent, check_original, project).json()["exit_code"] == 0
        # 复现先由命令建目录、再由同轮工具写记忆。网关仍应拒绝外部访问。
        assert execute(persistent, "mkdir -p memory", project).json()["exit_code"] == 0
        memory = {"project": project, "path": "memory/MEMORY.md", "action": "write_file", "content": "记忆索引"}
        endpoint = persistent + "/files"
        assert gateway.get(f"/workspaces/{owner}/{project}/files").status_code == 409
        saved = client.post(endpoint, json=memory).raise_for_status().json()
        assert client.post(endpoint, json=memory).status_code == 409
        query = {"project": project, "path": memory["path"], "action": "read_file"}
        assert client.post(endpoint, json=query).raise_for_status().json() == {**saved, "content": memory["content"]}
        assert execute(persistent, "cat memory/MEMORY.md", project).json()["stdout"] == memory["content"]
        assert client.post(endpoint, json={**memory, "path": "user_upload/original.bin"}).status_code == 403
        assert client.post(endpoint, json={**query, "project": foreign}).status_code == 404
        again = new(owner)
        next_call = str(uuid4())
        read_saved = "cat result; rm result"
        conflict = execute(again, read_saved, project, next_call)
        assert conflict.status_code == 409 and "Retry-After" in conflict.headers, conflict.text
        if config.foreground_slots > 1:
            independent = new(other)
            assert execute(independent, "pwd", foreign).json()["stdout"] == "/workspace\n"
            close(independent)
        call = str(uuid4())
        cmd = "echo saved >> result; printf error >&2; exit 7"
        result = execute(persistent, cmd, project, call).json()
        assert result["exit_code"] == 7 and result["stderr"] == "error", result
        assert execute(persistent, cmd, project, call).json() == result
        assert (paths[0] / "result").read_text() == "saved\n"
        probe = network_probe(config.network_mode)
        network = execute(persistent, probe, project).json()
        assert network["exit_code"] == 0, network
        capped = execute(persistent, "python -c 'print(1_000_000 * chr(120))'", project).json()
        assert capped["truncated"] and len(capped["stdout"]) == 8192, capped["status"]
        # 使用独立测试项目验证配置的实际硬配额，fallocate 不需要写入同等大小的数据。
        assert execute(persistent, f"fallocate -l {max(1, config.project_mib // 2)}M over-limit", project).json()["exit_code"] == 0
        quota = execute(persistent, f"fallocate -l {config.project_mib + 1}M over-limit", project).json()
        assert quota["exit_code"] != 0 and any(msg in quota["stderr"].lower() for msg in ("quota", "no space")), quota
        close(persistent)
        assert client.post(endpoint, json=query).status_code == 410
        stored = gateway.get(f"/workspaces/{owner}/{project}/file", params={"path": memory["path"]})
        assert stored.raise_for_status().json()["version"] == saved["version"]
        assert execute(again, read_saved, project, next_call).json()["stdout"] == "saved\n"
        close(again)
        body = {"session": str(uuid4()), "command": check_original + "; echo started; while [ ! -e release ]; do sleep 0.1; done; cat release",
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
        # 后台任务读取前台保存的文件，文件区可在新容器和后续轮次之间复用。
        client.put(session_job, json={"session": example_session, "description": "验证会话原件和网络",
                                      "command": check_original + "; cp first.txt background.txt\n" + probe}).raise_for_status()
        deadline = time.monotonic() + 45
        while (job := client.get(session_job).json())["state"] in {"queued", "starting", "running"}:
            assert time.monotonic() < deadline, job
            time.sleep(.1)
        assert job["state"] == "completed" and job["result"]["exit_code"] == 0, job
        after = new(owner)
        assert execute(after, "cat background.txt", session=example_session).json()["stdout"] == "persistent\n"
        close(after)
        assert private.joinpath("original.bin").read_bytes() == shared.joinpath("original.bin").read_bytes() == b"original"
        gateway.delete(session_url).raise_for_status()
        assert not session_dir.exists() and not private.parent.exists() and shared.is_dir()
        assert execute(new(owner), "pwd", session=example_session).status_code == 404
        assert not session_dir.exists()
        active = new(owner)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(execute, active, "touch running; sleep 45; touch finished", project)
            deadline = time.monotonic() + 30
            while not (paths[0] / "running").exists() and time.monotonic() < deadline:
                time.sleep(.1)
            assert (paths[0] / "running").exists()
            if config.foreground_slots > 1:
                sibling = new(owner)
                assert execute(sibling, "echo independent > own-file").json()["exit_code"] == 0
            client.delete(f"/projects/{owner}/{project}/sandboxes").raise_for_status()
            assert future.result(timeout=10).json()["status"] == "interrupted"
            if config.foreground_slots > 1:
                assert execute(sibling, "cat own-file").json()["stdout"] == "independent\n"
                close(sibling)
        assert not (paths[0] / "finished").exists()
        assert not (paths[0] / "result").exists()
        # 用网关的服务账号清理经过真实挂载的项目，验证原件和挂载点一起回收。
        gateway.delete(f"/workspaces/{owner}/{project}").raise_for_status()
        assert not paths[0].exists() and not shared.parent.exists()
        paths[0].parent.rmdir()
        print("PASS  authentication, persistent sessions, session and project uploads, temporary isolation, turn reuse, "
              "turn file tools, memory persistence, cross-owner rejection, live bind mount, "
              f"quota enforcement, idempotency, network mode {config.network_mode}, output bound, cleanup")
    finally:
        client.delete(background, params={"discard": True}).raise_for_status()
        client.delete(session_job, params={"discard": True}).raise_for_status()
        for turn in turns:
            close(turn)
        for session in (example_session, sibling_session):
            gateway.delete(f"/sessions/{owner}/{session}").raise_for_status()
        for path in paths:
            marker = config.root / ".leases" / (".".join(path.parts[-2:]) + ".busy")
            leases = marker.parent.glob(".".join(path.parts[-2:]) + ".job.*")
            if not marker.exists() and not any(leases) and path.is_dir():
                shutil.rmtree(path)
                path.parent.rmdir()
        if shared.parent.is_dir():
            shutil.rmtree(shared.parent)
        gateway.close()
        client.close()


if __name__ == "__main__":
    main()
