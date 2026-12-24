"""将后台 Bash 命令交给 Sandbox 节点，保持原有的幂等提交与取消协议。"""

import httpx

from .executors import ExecutorUnavailable, JobRejected, JobRequest


_REJECTED = {404, 409, 410, 422}


def _rejection(response: httpx.Response, *, submitting: bool) -> dict:
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    status = response.status_code
    if submitting and status == 404 and detail == "Not Found":
        reason = "沙箱节点缺少后台任务提交接口，请更新 Sandbox 服务。"
    elif isinstance(detail, str) and detail != "Not Found":
        reason = detail[:240]
    elif status == 422:
        reason = "沙箱拒绝了任务参数。"
        if isinstance(detail, list):
            fields = [str(item["loc"][-1])[:64] for item in detail if isinstance(item, dict) and item.get("loc")]
            if fields:
                reason += "请检查 " + "、".join(fields[:5]) + "。"
    else:
        reason = "沙箱拒绝了提交请求。" if submitting else "无法在沙箱节点找到此任务。"
    return {
        "phase": "submit" if submitting else "status",
        "http_status": status,
        "stderr": f"{reason}（HTTP {status}）",
    }


def _read(response: httpx.Response) -> dict:
    try:
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise ExecutorUnavailable from exc
    if not isinstance(data, dict):
        raise ExecutorUnavailable
    return data


def _snapshot(response: httpx.Response, *, submitting: bool = False) -> dict:
    if response.status_code in _REJECTED:
        raise JobRejected(_rejection(response, submitting=submitting))
    return _read(response)


class SandboxExecutor:
    """仅通过配置好的 Sandbox 服务执行后台命令。

    Args:
        client: 带有节点地址和服务凭据的 HTTP 客户端，生命周期由 Harness 管理。
    """

    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client

    async def _request(
        self,
        method: str,
        job: JobRequest,
        *,
        suffix: str = "",
        params: dict | None = None,
        body: dict | None = None,
    ) -> httpx.Response:
        if job.kind != "shell":
            raise ExecutorUnavailable("Sandbox 只接受 shell 任务。")
        path = f"/jobs/{job.owner}/{job.id}{suffix}"
        try:
            return await self.client.request(method, path, params=params, json=body)
        except httpx.HTTPError as exc:
            # 回执丢失时节点可能已执行，交由调度器使用同一任务编号重试。
            raise ExecutorUnavailable from exc

    async def submit(self, job: JobRequest) -> dict:
        body = {
            "session": job.session_id,
            "project": job.project,
            "command": job.payload.get("command"),
            "description": job.description,
        }
        return _snapshot(await self._request("PUT", job, body=body), submitting=True)

    async def status(self, job: JobRequest) -> dict:
        return _snapshot(await self._request("GET", job))

    async def cancel(self, job: JobRequest, *, discard: bool, submitting: bool) -> dict:
        """回收已删除会话的任务，或核实用户手动取消后的真实终态。

        Args:
            job: 已登记的后台命令。
            discard: 删除会话或项目时，同时清除节点记录。
            submitting: 提交尚未确认，此时查询不到任务仍可能有在途的提交。
        """
        params = {"discard": True, "session": job.session_id} if discard else None
        response = await self._request("DELETE", job, params=params)
        if not discard and response.status_code in _REJECTED:
            # 取消与自然结束可能同时发生。仅已确认提交后的 404 可判定为记录丢失。
            response = await self._request("GET", job)
            if response.status_code != 404 or submitting:
                return _read(response)
        return _snapshot(response)

    async def logs(
        self,
        job: JobRequest,
        *,
        after: int,
        recent: bool,
        terminal: bool,
    ) -> dict:
        """读取一页日志，已结束且节点记录过期时返回空页。

        Args:
            job: 已按会话和账号校验的任务。
            after: 已读取的最后一个日志序号。
            recent: 是否只取最近的日志。
            terminal: Harness 是否已保存任务终态。
        """
        response = await self._request("GET", job, suffix="/logs", params={"after": after, "recent": recent})
        if response.status_code == 404 and terminal:
            return {"entries": [], "truncated": False}
        return _read(response)
